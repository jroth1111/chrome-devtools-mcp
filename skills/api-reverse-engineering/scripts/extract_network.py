#!/usr/bin/env python3
"""Extract records from captures produced by any of the dogfooded tools.

Supported inputs:
  * HAR (``log.entries``) - chrome-devtools-mcp, Playwright, rever-browser, etc.
  * ghostwire JSON (``network`` list)
  * mcp-chrome JSON (``requests`` list, responseBody / base64Encoded)
  * api-reverse-engineer JSONL (``request`` / ``response`` per line)
  * raw GraphQL response JSON, raw body files, or a normalized JSON list
  * chrome-devtools-mcp saved ``.network-response`` files

The extractor finds the GraphQL operation response, recursively locates the
largest array of records under it, and reports a count that can be checked
against an expected value.  It does not scrape the DOM.

Examples:
  python3 extract_network.py bookings.har --operation searchReservations --expect 16
  python3 extract_network.py capture.jsonl --operation searchReservations --out rows.jsonl --redact
  python3 extract_network.py bookings.har --list-arrays
"""
from __future__ import annotations

import argparse
import base64
import json
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable, Iterator

try:  # executed as a script
    from redact import redact_obj, redact_url
except ImportError:  # imported as a package
    from .redact import redact_obj, redact_url  # type: ignore

ID_FIELD_CANDIDATES = (
    "id",
    "reservationId",
    "bookingId",
    "payoutId",
    "propertyId",
    "hotelId",
    "uuid",
    "reservation_id",
    "booking_id",
    "payout_id",
    "property_id",
)

TOTAL_FIELD_NAMES = frozenset({"totalRecords", "totalCount", "total", "totalResults"})


class CaptureError(ValueError):
    """Raised when an input file cannot be interpreted as a capture."""


@dataclass
class Capture:
    source: str
    index: int
    url: str
    method: str
    status: int | None
    request_body: str | None
    response_body: str | None
    request_json: Any = None
    response_json: Any = None

    @property
    def operation_name(self) -> str | None:
        if isinstance(self.request_json, dict):
            op = self.request_json.get("operationName")
            if isinstance(op, str) and op:
                return op
        if isinstance(self.response_json, dict):
            data = self.response_json.get("data")
            if isinstance(data, dict) and len(data) == 1:
                only = next(iter(data))
                if isinstance(only, str):
                    return only
        return None


def _json_loads_maybe(text: str | None) -> Any:
    if text is None:
        return None
    if not isinstance(text, str):
        return text
    stripped = text.strip()
    if not stripped or stripped[0] not in "[{":
        return None
    try:
        return json.loads(stripped)
    except json.JSONDecodeError:
        return None


def _to_text(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, str):
        return value
    if isinstance(value, (dict, list)):
        return json.dumps(value, ensure_ascii=False)
    return str(value)


def _decode_base64_text(value: str) -> str:
    try:
        raw = base64.b64decode(value, validate=False)
        return raw.decode("utf-8", errors="replace")
    except (ValueError, TypeError):
        return value


def _make_capture(
    source: str,
    index: int,
    *,
    url: Any = "",
    method: Any = "GET",
    status: Any = None,
    request_body: Any = None,
    response_body: Any = None,
    request_base64: bool = False,
    response_base64: bool = False,
) -> Capture:
    req_text = _to_text(request_body)
    resp_text = _to_text(response_body)
    if request_base64 and isinstance(req_text, str):
        req_text = _decode_base64_text(req_text)
    if response_base64 and isinstance(resp_text, str):
        resp_text = _decode_base64_text(resp_text)
    status_int: int | None
    try:
        status_int = int(status) if status is not None and not isinstance(status, bool) else None
    except (TypeError, ValueError):
        status_int = None
    return Capture(
        source=source,
        index=index,
        url=str(url or ""),
        method=str(method or "GET").upper(),
        status=status_int,
        request_body=req_text,
        response_body=resp_text,
        request_json=_json_loads_maybe(req_text),
        response_json=_json_loads_maybe(resp_text),
    )


def _load_har(source: str, doc: dict[str, Any]) -> list[Capture]:
    log = doc.get("log")
    entries = log.get("entries") if isinstance(log, dict) else None
    if not isinstance(entries, list):
        raise CaptureError(f"{source}: HAR has no log.entries list")
    captures: list[Capture] = []
    for idx, entry in enumerate(entries):
        if not isinstance(entry, dict):
            continue
        request = entry.get("request") if isinstance(entry.get("request"), dict) else {}
        response = entry.get("response") if isinstance(entry.get("response"), dict) else {}
        content = response.get("content") if isinstance(response.get("content"), dict) else {}
        body = content.get("text")
        if content.get("encoding") == "base64" and isinstance(body, str):
            body = _decode_base64_text(body)
        post_data = request.get("postData") if isinstance(request.get("postData"), dict) else {}
        captures.append(
            _make_capture(
                source,
                idx,
                url=request.get("url"),
                method=request.get("method"),
                status=response.get("status"),
                request_body=post_data.get("text"),
                response_body=body,
            )
        )
    return captures


def _load_ghostwire(source: str, doc: dict[str, Any]) -> list[Capture]:
    network = doc.get("network")
    if not isinstance(network, list):
        raise CaptureError(f"{source}: ghostwire document has no network list")
    captures: list[Capture] = []
    for idx, entry in enumerate(network):
        if not isinstance(entry, dict):
            continue
        body_b64 = bool(entry.get("body_b64"))
        request_body = entry.get("post")
        if request_body is None:
            request_body = entry.get("requestBody")
        captures.append(
            _make_capture(
                source,
                idx,
                url=entry.get("url"),
                method=entry.get("method"),
                status=entry.get("status"),
                request_body=request_body,
                response_body=entry.get("body"),
                response_base64=body_b64,
            )
        )
    return captures


def _load_mcp_chrome(source: str, doc: dict[str, Any]) -> list[Capture]:
    requests = doc.get("requests")
    if not isinstance(requests, list):
        raise CaptureError(f"{source}: mcp-chrome document has no requests list")
    captures: list[Capture] = []
    for idx, entry in enumerate(requests):
        if not isinstance(entry, dict):
            continue
        status = entry.get("statusCode")
        if status is None:
            raw_status = entry.get("status")
            status = raw_status if isinstance(raw_status, int) else None
        captures.append(
            _make_capture(
                source,
                idx,
                url=entry.get("url"),
                method=entry.get("method"),
                status=status,
                request_body=entry.get("requestBody"),
                response_body=entry.get("responseBody"),
                response_base64=bool(entry.get("base64Encoded")),
            )
        )
    return captures


def _load_jsonl(source: str, text: str) -> list[Capture]:
    captures: list[Capture] = []
    for idx, line in enumerate(text.splitlines()):
        if not line.strip():
            continue
        try:
            item = json.loads(line)
        except json.JSONDecodeError as exc:
            raise CaptureError(f"{source}:{idx + 1}: invalid JSONL: {exc}") from exc
        if not isinstance(item, dict):
            continue
        if isinstance(item.get("request"), dict) or isinstance(item.get("response"), dict):
            req = item.get("request") if isinstance(item.get("request"), dict) else {}
            resp = item.get("response") if isinstance(item.get("response"), dict) else {}
            req_body = req.get("bodyRaw")
            if req_body is None:
                req_body = req.get("body")
            resp_body = resp.get("bodyRaw")
            if resp_body is None:
                resp_body = resp.get("body")
            captures.append(
                _make_capture(
                    source,
                    idx,
                    url=req.get("url"),
                    method=req.get("method"),
                    status=resp.get("status"),
                    request_body=req_body,
                    response_body=resp_body,
                )
            )
        else:
            captures.append(_normalized_capture(source, idx, item))
    return captures


def _normalized_capture(source: str, idx: int, item: dict[str, Any]) -> Capture:
    return _make_capture(
        source,
        idx,
        url=item.get("url") or item.get("requestUrl"),
        method=item.get("method") or item.get("requestMethod"),
        status=item.get("status") or item.get("statusCode"),
        request_body=item.get("requestBody") or item.get("request_body"),
        response_body=item.get("responseBody") or item.get("response_body"),
        request_base64=bool(item.get("requestBase64") or item.get("request_base64")),
        response_base64=bool(item.get("responseBase64") or item.get("response_base64")),
    )


def load_captures(path: str | Path) -> list[Capture]:
    """Load a capture file into a list of normalized Capture objects."""
    p = Path(path)
    try:
        text = p.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        raise CaptureError(f"{p}: {exc}") from exc
    source = str(p)

    if p.suffix.lower() in {".graphql", ".gql"}:
        return [
            Capture(
                source=source,
                index=0,
                url="",
                method="POST",
                status=None,
                request_body=text,
                response_body=None,
                request_json={"query": text},
                response_json=None,
            )
        ]

    stripped = text.lstrip()
    if not stripped:
        raise CaptureError(f"{p}: empty file")

    if p.suffix.lower() == ".jsonl":
        return _load_jsonl(source, text)

    try:
        doc = json.loads(text)
    except json.JSONDecodeError:
        # A raw body file (.network-response or a saved JSON fragment).
        return [_make_capture(source, 0, response_body=text)]

    if isinstance(doc, dict):
        if isinstance(doc.get("log"), dict) and isinstance(doc["log"].get("entries"), list):
            return _load_har(source, doc)
        if isinstance(doc.get("network"), list):
            return _load_ghostwire(source, doc)
        if isinstance(doc.get("requests"), list):
            return _load_mcp_chrome(source, doc)
        if isinstance(doc.get("request"), dict) or isinstance(doc.get("response"), dict):
            return _load_jsonl(source, text)
        # A single GraphQL response, or a generic JSON object.
        return [_make_capture(source, 0, response_body=text)]
    if isinstance(doc, list):
        if doc and all(isinstance(x, dict) for x in doc):
            return [_normalized_capture(source, idx, item) for idx, item in enumerate(doc)]
        return [_make_capture(source, 0, response_body=text)]
    return [_make_capture(source, 0, response_body=text)]


def _path_join(path: str, key: str) -> str:
    if key.isidentifier():
        return f"{path}.{key}"
    return f"{path}[{key!r}]"


def iter_arrays(obj: Any, path: str = "$") -> Iterator[tuple[str, list[Any]]]:
    """Yield (path, list) for every list in a JSON value.

    Only the first element of each list is traversed for nested arrays; that is
    enough to discover nested record containers without duplicating work across
    hundreds of rows.
    """
    if isinstance(obj, dict):
        for key, value in obj.items():
            yield from iter_arrays(value, _path_join(path, str(key)))
    elif isinstance(obj, list):
        yield path, obj
        if obj:
            yield from iter_arrays(obj[0], f"{path}[0]")
    else:
        return


def _dict_count(values: list[Any]) -> int:
    return sum(1 for value in values if isinstance(value, dict))


def best_record_array(obj: Any, array_path: str | None = None) -> tuple[str, list[Any]] | None:
    """Return the best record array under *obj*, or the requested path."""
    candidates: list[tuple[int, int, str, list[Any]]] = []
    for path, values in iter_arrays(obj):
        if array_path is not None and path != array_path and not path.endswith(array_path):
            continue
        if not values:
            continue
        dicts = _dict_count(values)
        if dicts == 0 and array_path is None:
            # Prefer arrays of objects; keep scalar arrays as a fallback.
            score = (0, len(values))
        else:
            score = (dicts, len(values))
        candidates.append((score[0], score[1], path, values))
    if not candidates:
        return None
    candidates.sort(key=lambda item: (item[0], item[1]), reverse=True)
    _dicts, _length, path, values = candidates[0]
    return path, values


def _collect_total_fields(obj: Any, path: str = "$") -> list[dict[str, Any]]:
    found: list[dict[str, Any]] = []
    if isinstance(obj, dict):
        for key, value in obj.items():
            child = _path_join(path, str(key))
            if key in TOTAL_FIELD_NAMES and isinstance(value, (int, float)) and not isinstance(value, bool):
                found.append({"path": child, "value": value})
            else:
                found.extend(_collect_total_fields(value, child))
    elif isinstance(obj, list):
        if obj:
            found.extend(_collect_total_fields(obj[0], f"{path}[0]"))
    return found


def _response_data_root(capture: Capture, operation: str | None) -> Any:
    resp = capture.response_json
    if isinstance(resp, dict) and isinstance(resp.get("data"), dict):
        data = resp["data"]
        if operation and operation in data:
            return data[operation]
        req_op = capture.operation_name
        if req_op and req_op in data:
            return data[req_op]
        if len(data) == 1:
            only = next(iter(data.values()))
            if isinstance(only, dict):
                return only
        return data
    if resp is not None:
        return resp
    return None


def _capture_matches_operation(capture: Capture, operation: str | None) -> bool:
    if operation is None:
        return True
    if capture.operation_name == operation:
        return True
    resp = capture.response_json
    return isinstance(resp, dict) and isinstance(resp.get("data"), dict) and operation in resp["data"]


def _detect_id_field(records: list[dict[str, Any]], requested: str | None) -> str | None:
    if requested:
        return requested if any(requested in row for row in records) else None
    for field in ID_FIELD_CANDIDATES:
        present = sum(1 for row in records if field in row and row[field] is not None)
        if present >= max(1, len(records) // 2):
            return field
    return None


def _unique_count(records: list[Any], id_field: str | None) -> int:
    if id_field:
        values = [json.dumps(row.get(id_field), sort_keys=True, ensure_ascii=False) for row in records if isinstance(row, dict)]
        if values:
            return len(set(values))
    values = [json.dumps(row, sort_keys=True, ensure_ascii=False) for row in records]
    return len(set(values))


def extract_records(
    captures: Iterable[Capture],
    *,
    operation: str | None = None,
    array_path: str | None = None,
    id_field: str | None = None,
    expect: int | None = None,
    redact: bool = False,
    sample: int = 2,
) -> tuple[dict[str, Any], list[Any]]:
    """Extract records and return ``(summary, records)``.

    ``summary['ok']`` is false when no array is found or when ``expect`` does
    not match the record count.  That makes a count mismatch a failing check,
    not a warning.
    """
    matched_captures: list[Capture] = []
    best: tuple[int, int, Capture, str, list[Any]] | None = None

    for capture in captures:
        if not _capture_matches_operation(capture, operation):
            continue
        root = _response_data_root(capture, operation)
        if root is None:
            continue
        found = best_record_array(root, array_path)
        if found is None:
            continue
        matched_captures.append(capture)
        path, values = found
        dicts = _dict_count(values)
        score = (dicts, len(values))
        if best is None or score > (best[0], best[1]):
            best = (dicts, len(values), capture, path, values)

    summary: dict[str, Any] = {
        "operation": operation,
        "matched_requests": len(matched_captures),
        "matched_sources": sorted({capture.source for capture in matched_captures}),
        "array_path": None,
        "record_count": 0,
        "unique_count": 0,
        "id_field": None,
        "expected": expect,
        "total_records_fields": [],
        "source": None,
        "source_index": None,
        "url": None,
        "method": None,
        "status": None,
        "ok": False,
        "sample_keys": [],
        "sample": [],
    }

    if best is None:
        return summary, []

    _dicts, _length, capture, path, records = best
    detected_id = _detect_id_field([row for row in records if isinstance(row, dict)], id_field)
    unique = _unique_count(records, detected_id)
    url = redact_url(capture.url) if redact else capture.url
    root = _response_data_root(capture, operation)
    total_fields = _collect_total_fields(root) if root is not None else []
    sample_records = redact_obj(records[:sample]) if redact else records[:sample]
    sample_keys = sorted({key for row in records[:20] if isinstance(row, dict) for key in row.keys()})

    summary.update(
        {
            "operation": operation or capture.operation_name,
            "array_path": path,
            "record_count": len(records),
            "unique_count": unique,
            "id_field": detected_id,
            "total_records_fields": total_fields,
            "source": capture.source,
            "source_index": capture.index,
            "url": url,
            "method": capture.method,
            "status": capture.status,
            "ok": (len(records) == expect) if expect is not None else (len(records) > 0),
            "sample_keys": sample_keys,
            "sample": sample_records,
        }
    )
    return summary, records


def list_arrays(captures: Iterable[Capture]) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for capture in captures:
        if capture.response_json is None:
            continue
        root = _response_data_root(capture, None)
        arrays = []
        for path, values in iter_arrays(root):
            if not values:
                continue
            arrays.append(
                {
                    "path": path,
                    "count": len(values),
                    "dict_count": _dict_count(values),
                    "sample_keys": sorted({key for row in values[:5] if isinstance(row, dict) for key in row.keys()}),
                }
            )
        if arrays:
            rows.append(
                {
                    "source": capture.source,
                    "source_index": capture.index,
                    "operation": capture.operation_name,
                    "url": capture.url,
                    "method": capture.method,
                    "status": capture.status,
                    "arrays": sorted(arrays, key=lambda item: (-item["dict_count"], -item["count"])),
                }
            )
    return rows


def _write_jsonl(path: Path, records: list[Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as fh:
        for record in records:
            fh.write(json.dumps(record, ensure_ascii=False) + "\n")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Extract GraphQL records from any capture format.")
    parser.add_argument("paths", nargs="+", type=Path, help="HAR, ghostwire/mcp-chrome JSON, ARE JSONL, or raw body")
    parser.add_argument("--operation", help="GraphQL operation name to select")
    parser.add_argument("--array-path", help="Explicit JSON path to the record array (e.g. $.data.x.items)")
    parser.add_argument("--id-field", help="Field used for dedupe/unique count")
    parser.add_argument("--expect", type=int, help="Expected record count; mismatch exits 1")
    parser.add_argument("--out", type=Path, help="Write extracted records as JSONL")
    parser.add_argument("--redact", action="store_true", help="Redact credentials in summary and records")
    parser.add_argument("--sample", type=int, default=2, help="Number of sample records in the summary")
    parser.add_argument("--list-arrays", action="store_true", help="List every record array in the captures")
    args = parser.parse_args(argv)

    captures: list[Capture] = []
    for path in args.paths:
        try:
            captures.extend(load_captures(path))
        except CaptureError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 2

    if args.list_arrays:
        print(json.dumps(list_arrays(captures), ensure_ascii=False, indent=2))
        return 0

    summary, records = extract_records(
        captures,
        operation=args.operation,
        array_path=args.array_path,
        id_field=args.id_field,
        expect=args.expect,
        redact=args.redact,
        sample=args.sample,
    )
    if args.out:
        if args.redact:
            records = [redact_obj(record) for record in records]
        _write_jsonl(args.out, records)
        summary["out"] = str(args.out)
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0 if summary["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
