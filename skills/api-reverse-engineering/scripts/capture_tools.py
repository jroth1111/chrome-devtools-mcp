#!/usr/bin/env python3
"""Evidence, regression-diff, and replay-conformance helpers for cdp_toolkit.

Stdlib only.  These close the post-capture happy paths:

- ``verify_capture`` checks a capture directory against its ``manifest.json``
  (file sizes + SHA-256 hashes + count verification).
- ``diff_captures`` compares two captures for operation, field, schema, count,
  and endpoint regressions.
- ``replay_conformance`` starts an ephemeral strict HAR replay server, replays
  every captured JSON/GraphQL request (including mutations), and compares the
  response to the captured baseline.
"""
from __future__ import annotations

import hashlib
import json
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Iterable

import extract_network
import graphql_sdl
import har_replay
import redact

MANIFEST_SCHEMA = "cdp-toolkit-manifest/1"


def parse_expectations(values: dict[str, int] | Iterable[str] | str | None) -> dict[str, int]:
    """Normalize ``{"Op": N}`` or repeated ``"Op=N"`` strings into a dict."""
    if values is None:
        return {}
    if isinstance(values, dict):
        out: dict[str, int] = {}
        for key, value in values.items():
            name = str(key).strip()
            if not name:
                raise ValueError("expectation operation name must not be empty")
            try:
                number = int(value)
            except (TypeError, ValueError) as exc:
                raise ValueError(f"expectation for {name!r} must be an integer: {value!r}") from exc
            if number < 0:
                raise ValueError(f"expectation for {name!r} must be >= 0: {number}")
            out[name] = number
        return out
    if isinstance(values, str):
        values = [values]
    out = {}
    for item in values:
        text = str(item).strip()
        if not text:
            continue
        if "=" not in text:
            raise ValueError(f"expectation must be NAME=COUNT: {text!r}")
        name, raw = text.rsplit("=", 1)
        name = name.strip()
        if not name:
            raise ValueError(f"expectation operation name must not be empty: {text!r}")
        try:
            number = int(raw.strip())
        except ValueError as exc:
            raise ValueError(f"expectation for {name!r} must be an integer: {raw!r}") from exc
        if number < 0:
            raise ValueError(f"expectation for {name!r} must be >= 0: {number}")
        out[name] = number
    return out


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def file_record(root: Path, path: Path) -> dict[str, Any]:
    try:
        relative = path.relative_to(root)
    except ValueError:
        relative = Path(path.name)
    return {
        "path": relative.as_posix(),
        "bytes": path.stat().st_size,
        "sha256": sha256_file(path),
    }


def manifest_file_records(root: Path, *, exclude: Iterable[str] = ()) -> list[dict[str, Any]]:
    """Return sorted hash records for every file under *root* except excludes."""
    excluded = {item.strip("/") for item in exclude}
    records: list[dict[str, Any]] = []
    for path in sorted(root.rglob("*")):
        if not path.is_file():
            continue
        rel = path.relative_to(root).as_posix()
        if rel in excluded or rel.startswith("redacted/") or rel == "manifest.json":
            continue
        records.append(file_record(root, path))
    return records


def verify_capture(capture_dir: str | Path) -> dict[str, Any]:
    """Verify manifest hashes/sizes and the capture's own count checks."""
    root = Path(capture_dir)
    manifest_path = root if root.is_file() else root / "manifest.json"
    base = manifest_path.parent
    failures: list[str] = []
    checked = 0
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except OSError as exc:
        return {"ok": False, "manifest": str(manifest_path), "checked_files": 0, "failures": [f"manifest: {exc}"]}
    except json.JSONDecodeError as exc:
        return {"ok": False, "manifest": str(manifest_path), "checked_files": 0, "failures": [f"manifest JSON: {exc}"]}
    if not isinstance(manifest, dict):
        return {"ok": False, "manifest": str(manifest_path), "checked_files": 0, "failures": ["manifest is not an object"]}
    if manifest.get("schema") != MANIFEST_SCHEMA:
        failures.append(f"unexpected manifest schema: {manifest.get('schema')!r}")

    verification = manifest.get("verification")
    if not isinstance(verification, dict):
        failures.append("manifest has no verification block")
    elif not verification.get("ok"):
        failures.append("capture verification.ok is false")
        checks = verification.get("checks")
        if isinstance(checks, list):
            for check in checks:
                if isinstance(check, dict) and not check.get("ok", True):
                    failures.append(
                        "check failed: "
                        + str(check.get("name") or "unnamed")
                        + " "
                        + json.dumps({k: v for k, v in check.items() if k not in {"name", "ok"}}, ensure_ascii=False)
                    )

    for section in ("rawFiles", "redactedFiles"):
        entries = manifest.get(section)
        if not isinstance(entries, list):
            failures.append(f"manifest {section} is not a list")
            continue
        for entry in entries:
            if not isinstance(entry, dict) or not isinstance(entry.get("path"), str):
                failures.append(f"invalid {section} entry: {entry!r}")
                continue
            rel = entry["path"]
            path = (base / rel).resolve()
            try:
                path.relative_to(base.resolve())
            except ValueError:
                failures.append(f"{section} path escapes capture dir: {rel}")
                continue
            if not path.is_file():
                failures.append(f"missing {section} file: {rel}")
                continue
            checked += 1
            size = path.stat().st_size
            if entry.get("bytes") != size:
                failures.append(f"size mismatch for {rel}: manifest {entry.get('bytes')} != actual {size}")
            digest = sha256_file(path)
            if entry.get("sha256") != digest:
                failures.append(f"sha256 mismatch for {rel}: manifest {entry.get('sha256')} != actual {digest}")
    return {
        "ok": not failures,
        "manifest": str(manifest_path),
        "checked_files": checked,
        "failures": failures,
        "verification": verification if isinstance(verification, dict) else None,
    }


def _graphql_operations(captures: Iterable[extract_network.Capture]) -> list[str]:
    names: set[str] = set()
    for capture in captures:
        if capture.operation_name:
            names.add(capture.operation_name)
            continue
        if isinstance(capture.response_json, dict):
            data = capture.response_json.get("data")
            if isinstance(data, dict):
                names.update(str(key) for key in data.keys())
    return sorted(names)


def _collect_field_paths(rows: list[Any], *, max_depth: int = 6) -> set[str]:
    paths: set[str] = set()

    def walk(value: Any, prefix: str, depth: int) -> None:
        if depth > max_depth:
            return
        if isinstance(value, dict):
            for key, child in value.items():
                child_path = f"{prefix}.{key}" if prefix else str(key)
                paths.add(child_path)
                walk(child, child_path, depth + 1)
        elif isinstance(value, list):
            for item in value[:5]:
                walk(item, f"{prefix}[]", depth + 1)

    for row in rows[:20]:
        walk(row, "", 0)
    return paths


def _endpoint_signature(capture: extract_network.Capture) -> str:
    parsed = urllib.parse.urlsplit(capture.url)
    path = parsed.path or "/"
    return f"{capture.method.upper()} {path}" + (f" {capture.operation_name}" if capture.operation_name else "")


def _sdl_lines(sdl: str) -> set[str]:
    return {line.strip() for line in sdl.splitlines() if line.strip() and not line.strip().startswith("#")}


def diff_captures(baseline_path: str | Path, current_path: str | Path) -> dict[str, Any]:
    """Compare two captures and report regressions vs informational changes."""
    base = extract_network.load_captures(baseline_path)
    curr = extract_network.load_captures(current_path)
    base_ops = _graphql_operations(base)
    curr_ops = _graphql_operations(curr)
    operations_added = sorted(set(curr_ops) - set(base_ops))
    operations_removed = sorted(set(base_ops) - set(curr_ops))

    base_counts: dict[str, Any] = {}
    curr_counts: dict[str, Any] = {}
    counts_changed: list[dict[str, Any]] = []
    fields_added: dict[str, list[str]] = {}
    fields_removed: dict[str, list[str]] = {}
    for op in sorted(set(base_ops) | set(curr_ops)):
        b_summary, b_rows = extract_network.extract_records(base, operation=op) if op in base_ops else ({}, [])
        c_summary, c_rows = extract_network.extract_records(curr, operation=op) if op in curr_ops else ({}, [])
        if op in base_ops:
            base_counts[op] = {
                "record_count": b_summary.get("record_count", 0),
                "unique_count": b_summary.get("unique_count", 0),
            }
        if op in curr_ops:
            curr_counts[op] = {
                "record_count": c_summary.get("record_count", 0),
                "unique_count": c_summary.get("unique_count", 0),
            }
        if op in base_ops and op in curr_ops:
            b_count = int(b_summary.get("record_count") or 0)
            c_count = int(c_summary.get("record_count") or 0)
            if b_count != c_count or b_summary.get("unique_count") != c_summary.get("unique_count"):
                counts_changed.append({"operation": op, "baseline": b_count, "current": c_count})
            b_fields = _collect_field_paths(b_rows)
            c_fields = _collect_field_paths(c_rows)
            added = sorted(c_fields - b_fields)
            removed = sorted(b_fields - c_fields)
            if added:
                fields_added[op] = added
            if removed:
                fields_removed[op] = removed

    base_sdl, _ = graphql_sdl.build_sdl(base)
    curr_sdl, _ = graphql_sdl.build_sdl(curr)
    schema_added = sorted(_sdl_lines(curr_sdl) - _sdl_lines(base_sdl))
    schema_removed = sorted(_sdl_lines(base_sdl) - _sdl_lines(curr_sdl))

    base_endpoints = {_endpoint_signature(capture) for capture in base}
    curr_endpoints = {_endpoint_signature(capture) for capture in curr}
    endpoints_added = sorted(curr_endpoints - base_endpoints)
    endpoints_removed = sorted(base_endpoints - curr_endpoints)
    counts_decreased = [
        item for item in counts_changed if item["current"] < item["baseline"]
    ]
    breaking_reasons: list[str] = []
    if operations_removed:
        breaking_reasons.append("operations_removed")
    if endpoints_removed:
        breaking_reasons.append("endpoints_removed")
    if schema_removed:
        breaking_reasons.append("schema_removed")
    if any(fields_removed.values()):
        breaking_reasons.append("fields_removed")
    if counts_decreased:
        breaking_reasons.append("counts_decreased")
    changed = bool(
        operations_added
        or operations_removed
        or counts_changed
        or fields_added
        or fields_removed
        or schema_added
        or schema_removed
        or endpoints_added
        or endpoints_removed
    )
    return {
        "baseline": str(baseline_path),
        "current": str(current_path),
        "changed": changed,
        "breaking": bool(breaking_reasons),
        "breaking_reasons": breaking_reasons,
        "operations_added": operations_added,
        "operations_removed": operations_removed,
        "endpoints_added": endpoints_added,
        "endpoints_removed": endpoints_removed,
        "counts": {"baseline": base_counts, "current": curr_counts, "changed": counts_changed},
        "fields_added": fields_added,
        "fields_removed": fields_removed,
        "schema": {"added": schema_added, "removed": schema_removed},
        "ok": not breaking_reasons,
    }


def _replace_origin(value: Any, local_origin: str, original_origin: str) -> Any:
    if isinstance(value, str):
        return value.replace(local_origin, original_origin)
    if isinstance(value, list):
        return [_replace_origin(item, local_origin, original_origin) for item in value]
    if isinstance(value, dict):
        return {key: _replace_origin(item, local_origin, original_origin) for key, item in value.items()}
    return value


def replay_conformance(
    har_path: str | Path,
    *,
    site: str | None = None,
    operation: str | None = None,
    expect: dict[str, int] | Iterable[str] | str | None = None,
    timeout: float = 10.0,
) -> dict[str, Any]:
    """Replay captured JSON/GraphQL calls against strict local replay and compare."""
    expectations = parse_expectations(expect)
    replay = har_replay.HARReplay.from_files([har_path], origin=site, strict=True)
    captures = extract_network.load_captures(har_path)
    origin_filter = site.rstrip("/") if site else None
    selected: list[extract_network.Capture] = []
    for capture in captures:
        if origin_filter:
            parsed = urllib.parse.urlsplit(capture.url)
            if f"{parsed.scheme}://{parsed.netloc}" != origin_filter:
                continue
        if operation and capture.operation_name != operation:
            continue
        if capture.response_json is None:
            continue
        if capture.status is not None and capture.status >= 400:
            continue
        selected.append(capture)
    if not selected:
        return {
            "ok": False,
            "checked": 0,
            "passed": 0,
            "failed": 0,
            "failures": ["no JSON/GraphQL captures selected"],
            "results": [],
        }
    server = replay.start("127.0.0.1", 0)
    host, port = server.server_address[:2]
    local_origin = f"http://{host}:{port}"
    results: list[dict[str, Any]] = []
    failures: list[str] = []
    synthetic: list[extract_network.Capture] = []
    try:
        for capture in selected:
            parsed = urllib.parse.urlsplit(capture.url)
            path = parsed.path or "/"
            target = local_origin + path
            if parsed.query:
                target += "?" + parsed.query
            body: bytes | None = None
            headers = {"Accept": "application/json"}
            if capture.request_body:
                body = capture.request_body.encode("utf-8")
                headers["Content-Type"] = "application/json"
            request = urllib.request.Request(target, data=body, headers=headers, method=capture.method.upper())
            original_origin = f"{parsed.scheme}://{parsed.netloc}"
            entry_result: dict[str, Any] = {
                "method": capture.method.upper(),
                "path": path,
                "operation": capture.operation_name,
                "status": None,
                "ok": False,
            }
            try:
                with urllib.request.urlopen(request, timeout=timeout) as response:
                    raw = response.read()
                    status = response.status
                entry_result["status"] = status
                text = raw.decode("utf-8", errors="replace")
                replayed = json.loads(text)
                normalized = _replace_origin(replayed, local_origin, original_origin)
                expected = _replace_origin(capture.response_json, local_origin, original_origin)
                if normalized != expected:
                    entry_result["error"] = "response body mismatch"
                    failures.append(f"{capture.method} {path}: response body mismatch")
                elif capture.status is not None and status != capture.status:
                    entry_result["error"] = f"status {status} != captured {capture.status}"
                    failures.append(f"{capture.method} {path}: {entry_result['error']}")
                else:
                    entry_result["ok"] = True
                synthetic.append(
                    extract_network._make_capture(
                        "replay",
                        len(synthetic),
                        url=capture.url,
                        method=capture.method,
                        status=status,
                        request_body=capture.request_body,
                        response_body=text,
                    )
                )
            except (urllib.error.URLError, urllib.error.HTTPError, json.JSONDecodeError) as exc:
                entry_result["error"] = f"{type(exc).__name__}: {exc}"
                failures.append(f"{capture.method} {path}: {entry_result['error']}")
            results.append(entry_result)
    finally:
        server.shutdown()
        server.server_close()

    for op_name, expected_count in expectations.items():
        summary, _rows = extract_network.extract_records(synthetic, operation=op_name, expect=expected_count)
        if not summary.get("ok"):
            failures.append(
                f"expectation {op_name}={expected_count} failed: actual {summary.get('record_count', 0)}"
            )
            results.append(
                {
                    "method": "EXPECT",
                    "path": op_name,
                    "operation": op_name,
                    "status": None,
                    "ok": False,
                    "error": f"expected {expected_count}, got {summary.get('record_count', 0)}",
                }
            )
        else:
            results.append(
                {
                    "method": "EXPECT",
                    "path": op_name,
                    "operation": op_name,
                    "status": None,
                    "ok": True,
                }
            )
    passed = sum(1 for item in results if item.get("ok"))
    failed = len(results) - passed
    return {
        "ok": not failures,
        "checked": len(selected),
        "passed": passed,
        "failed": failed,
        "failures": failures,
        "expect": expectations,
        "results": results,
    }
