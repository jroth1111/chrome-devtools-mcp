#!/usr/bin/env python3
"""Replay HAR responses on localhost for deterministic tool dogfooding.

Why: authenticated sessions expire/rotate.  A HAR captured once can be replayed
at a stable localhost origin so any browser automation tool can be compared on
identical responses.

Usage:
  python3 har_replay.py --har bookings.har --port 8765
  python3 har_replay.py --har bookings.har payments.har payouts.har --port 8765

GraphQL POST requests are routed by ``operationName`` (from the request JSON)
to the matching captured response.  Unknown GraphQL operations return
``{"data":{}}``; unknown non-GraphQL POSTs return ``{}`` unless ``--strict``.
Unknown GETs return 404.  Captured HTML/JS/JSON bodies have their original
origins rewritten to the local replay origin.
"""
from __future__ import annotations

import argparse
import base64
import json
import sys
import threading
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Iterable
from urllib.parse import urlsplit

TEXT_MIME_PREFIXES = ("text/",)
TEXT_MIME_SUFFIXES = ("javascript", "json", "xml", "ecmascript", "graphql")


@dataclass
class ReplayEntry:
    method: str
    path: str
    query: str
    full_path: str
    url: str
    status: int
    headers: dict[str, str]
    mime: str
    body: bytes
    request_body: bytes
    origin: str

    @property
    def is_text(self) -> bool:
        mime = self.mime.lower()
        return mime.startswith(TEXT_MIME_PREFIXES) or any(mime.endswith(suffix) for suffix in TEXT_MIME_SUFFIXES)


def _decode_body(content: dict[str, Any]) -> bytes:
    text = content.get("text", "")
    if text is None:
        return b""
    if content.get("encoding") == "base64":
        try:
            return base64.b64decode(text)
        except (ValueError, TypeError):
            return str(text).encode("utf-8", "replace")
    return str(text).encode("utf-8", "replace")


def _headers_from_har(response: dict[str, Any]) -> dict[str, str]:
    out: dict[str, str] = {}
    for header in response.get("headers", []) or []:
        if not isinstance(header, dict):
            continue
        name = header.get("name")
        value = header.get("value")
        if isinstance(name, str) and value is not None:
            out[name] = str(value)
    return out


def _entry_from_har(entry: dict[str, Any], origin_filter: str | None) -> ReplayEntry | None:
    request = entry.get("request") if isinstance(entry.get("request"), dict) else {}
    response = entry.get("response") if isinstance(entry.get("response"), dict) else {}
    url = request.get("url")
    if not isinstance(url, str) or not url:
        return None
    parsed = urlsplit(url)
    origin = f"{parsed.scheme}://{parsed.netloc}"
    if origin_filter and origin != origin_filter.rstrip("/"):
        return None
    content = response.get("content") if isinstance(response.get("content"), dict) else {}
    mime = str(content.get("mimeType") or "")
    headers = _headers_from_har(response)
    if not mime:
        mime = headers.get("Content-Type") or headers.get("content-type") or "application/octet-stream"
    method = str(request.get("method") or "GET").upper()
    path = parsed.path or "/"
    query = parsed.query
    full_path = f"{path}?{query}" if query else path
    status = response.get("status")
    try:
        status_int = int(status) if status is not None else 200
    except (TypeError, ValueError):
        status_int = 200
    post_data = request.get("postData") if isinstance(request.get("postData"), dict) else {}
    request_body = str(post_data.get("text") or "").encode("utf-8", "replace")
    return ReplayEntry(
        method=method,
        path=path,
        query=query,
        full_path=full_path,
        url=url,
        status=status_int,
        headers=headers,
        mime=mime,
        body=_decode_body(content),
        request_body=request_body,
        origin=origin,
    )


@dataclass
class HARReplay:
    entries: list[ReplayEntry] = field(default_factory=list)
    origins: list[str] = field(default_factory=list)
    strict: bool = False
    verbose: bool = False
    _by_method_path: dict[tuple[str, str], list[ReplayEntry]] = field(default_factory=dict, init=False)
    _by_full: dict[tuple[str, str], ReplayEntry] = field(default_factory=dict, init=False)
    _by_path: dict[str, list[ReplayEntry]] = field(default_factory=dict, init=False)
    _gql: dict[str, list[ReplayEntry]] = field(default_factory=dict, init=False)

    def __post_init__(self) -> None:
        if not self.origins:
            seen: list[str] = []
            for entry in self.entries:
                if entry.origin not in seen:
                    seen.append(entry.origin)
            self.origins = seen
        for entry in self.entries:
            self._by_method_path.setdefault((entry.method, entry.path), []).append(entry)
            self._by_full.setdefault((entry.method, entry.full_path), entry)
            self._by_path.setdefault(entry.path, []).append(entry)
            if entry.method == "POST":
                try:
                    body = json.loads(entry.request_body.decode("utf-8", "replace"))
                except json.JSONDecodeError:
                    body = None
                if isinstance(body, dict):
                    op = body.get("operationName")
                    if isinstance(op, str) and op:
                        self._gql.setdefault(op, []).append(entry)

    @classmethod
    def from_files(cls, paths: Iterable[str | Path], *, origin: str | None = None, strict: bool = False, verbose: bool = False) -> "HARReplay":
        entries: list[ReplayEntry] = []
        origin_filter = origin.rstrip("/") if origin else None
        for path in paths:
            p = Path(path)
            try:
                doc = json.loads(p.read_text(encoding="utf-8", errors="replace"))
            except OSError as exc:
                raise ValueError(f"{p}: {exc}") from exc
            except json.JSONDecodeError as exc:
                raise ValueError(f"{p}: invalid HAR JSON: {exc}") from exc
            log = doc.get("log") if isinstance(doc, dict) else None
            har_entries = log.get("entries") if isinstance(log, dict) else None
            if not isinstance(har_entries, list):
                raise ValueError(f"{p}: HAR has no log.entries list")
            for raw in har_entries:
                if not isinstance(raw, dict):
                    continue
                entry = _entry_from_har(raw, origin_filter)
                if entry is not None:
                    entries.append(entry)
        if not entries:
            raise ValueError("no HAR entries matched" + (f" origin {origin_filter}" if origin_filter else ""))
        return cls(entries=entries, origins=[origin_filter] if origin_filter else [], strict=strict, verbose=verbose)

    def rewrite_body(self, entry: ReplayEntry, local_origin: str) -> bytes:
        if not entry.is_text or not entry.body:
            return entry.body
        text = entry.body.decode("utf-8", "replace")
        changed = False
        for original in self.origins:
            if original and original in text:
                text = text.replace(original, local_origin)
                changed = True
        return text.encode("utf-8") if changed else entry.body

    def select_entry(self, method: str, path: str, full_path: str, request_body: bytes) -> ReplayEntry | None:
        if method == "POST":
            try:
                payload = json.loads(request_body.decode("utf-8", "replace"))
            except json.JSONDecodeError:
                payload = None
            if isinstance(payload, dict):
                op = payload.get("operationName")
                if isinstance(op, str) and op:
                    if op in self._gql:
                        return self._gql[op][0]
                    if "query" in payload or path.endswith("graphql.json"):
                        return None
            exact = self._by_full.get((method, full_path))
            if exact is not None:
                return exact
            entries = self._by_method_path.get((method, path))
            if entries:
                return entries[0]
            if path.endswith("graphql.json") or (isinstance(payload, dict) and "query" in payload):
                return None
            return None
        exact = self._by_full.get((method, full_path))
        if exact is not None:
            return exact
        entries = self._by_method_path.get((method, path))
        if entries:
            return entries[0]
        # A HEAD can be answered from a captured GET.
        if method == "HEAD":
            entries = self._by_method_path.get(("GET", path))
            if entries:
                return entries[0]
        return None

    def make_handler(self) -> type[BaseHTTPRequestHandler]:
        replay = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, fmt: str, *args: Any) -> None:
                if replay.verbose:
                    sys.stderr.write("%s %s\n" % (self.command, self.path[:160]))

            @property
            def local_origin(self) -> str:
                host, port = self.server.server_address[:2]
                return f"http://{host}:{port}"

            def _write(self, code: int, body: bytes, headers: dict[str, str] | None = None, head_only: bool = False) -> None:
                self.send_response(code)
                sent: set[str] = set()
                for name, value in (headers or {}).items():
                    lower = name.lower()
                    if lower in {"content-encoding", "content-length", "transfer-encoding", "connection", "set-cookie"}:
                        continue
                    if lower in sent:
                        continue
                    self.send_header(name, value)
                    sent.add(lower)
                if "content-type" not in sent:
                    self.send_header("Content-Type", "application/octet-stream")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.send_header("Access-Control-Allow-Origin", "*")
                self.end_headers()
                if not head_only:
                    self.wfile.write(body)

            def _serve_entry(self, entry: ReplayEntry, head_only: bool = False) -> None:
                body = replay.rewrite_body(entry, self.local_origin)
                headers = dict(entry.headers)
                for name, value in list(headers.items()):
                    if name.lower() == "location":
                        rewritten = value
                        for original in replay.origins:
                            if original in rewritten:
                                rewritten = rewritten.replace(original, self.local_origin)
                        headers[name] = rewritten
                self._write(entry.status, body, headers, head_only=head_only)

            def do_GET(self) -> None:  # noqa: N802
                parsed = urlsplit(self.path)
                full = f"{parsed.path}?{parsed.query}" if parsed.query else parsed.path
                entry = replay.select_entry("GET", parsed.path or "/", full, b"")
                if entry is None:
                    self._write(404, b"not found: " + (parsed.path or "/").encode(), {"Content-Type": "text/plain"})
                    return
                self._serve_entry(entry)

            def do_HEAD(self) -> None:  # noqa: N802
                parsed = urlsplit(self.path)
                full = f"{parsed.path}?{parsed.query}" if parsed.query else parsed.path
                entry = replay.select_entry("HEAD", parsed.path or "/", full, b"")
                if entry is None:
                    self._write(404, b"not found", {"Content-Type": "text/plain"}, head_only=True)
                    return
                self._serve_entry(entry, head_only=True)

            def do_POST(self) -> None:  # noqa: N802
                parsed = urlsplit(self.path)
                full = f"{parsed.path}?{parsed.query}" if parsed.query else parsed.path
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length) if length else b""
                entry = replay.select_entry("POST", parsed.path or "/", full, raw)
                if entry is not None:
                    self._serve_entry(entry)
                    return
                if replay.strict:
                    self._write(404, b"not found: " + (parsed.path or "/").encode(), {"Content-Type": "text/plain"})
                    return
                is_graphql = parsed.path.endswith("graphql.json")
                if not is_graphql and raw:
                    try:
                        payload = json.loads(raw.decode("utf-8", "replace"))
                    except json.JSONDecodeError:
                        payload = None
                    is_graphql = isinstance(payload, dict) and ("query" in payload or "operationName" in payload)
                if is_graphql:
                    self._write(200, b'{"data":{}}', {"Content-Type": "application/json"})
                else:
                    self._write(200, b"{}", {"Content-Type": "application/json"})

            def do_OPTIONS(self) -> None:  # noqa: N802
                self.send_response(204)
                self.send_header("Access-Control-Allow-Origin", "*")
                self.send_header("Access-Control-Allow-Headers", "*")
                self.send_header("Access-Control-Allow-Methods", "GET,POST,OPTIONS,HEAD")
                self.send_header("Content-Length", "0")
                self.end_headers()

        return Handler

    def start(self, host: str = "127.0.0.1", port: int = 0) -> ThreadingHTTPServer:
        server = ThreadingHTTPServer((host, port), self.make_handler())
        server.replay = self  # type: ignore[attr-defined]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        return server

    @staticmethod
    def url_for(server: ThreadingHTTPServer, path: str = "/") -> str:
        host, port = server.server_address[:2]
        return f"http://{host}:{port}{path}"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Replay HAR responses on localhost.")
    parser.add_argument("--har", nargs="+", required=True, type=Path, help="HAR files to replay")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--origin", help="Only replay entries from this origin (e.g. https://admin.booking.com)")
    parser.add_argument("--strict", action="store_true", help="Return 404 for unknown POSTs instead of empty JSON")
    parser.add_argument("--verbose", action="store_true", help="Log every request to stderr")
    args = parser.parse_args(argv)

    try:
        replay = HARReplay.from_files(args.har, origin=args.origin, strict=args.strict, verbose=args.verbose)
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    server = replay.start(args.host, args.port)
    host, port = server.server_address[:2]
    print(f"serving {len(replay.entries)} entries from {len(replay.origins)} origin(s) on http://{host}:{port}", flush=True)
    try:
        threading.Event().wait()
    except KeyboardInterrupt:
        pass
    finally:
        server.shutdown()
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
