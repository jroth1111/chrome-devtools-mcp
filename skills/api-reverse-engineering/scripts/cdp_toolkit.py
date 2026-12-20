#!/usr/bin/env python3
"""Unified, stdlib-only reverse-engineering toolkit distilled from the
dogfooded projects.

It combines the mechanisms that made the best tools effective:

- ``chrome-devtools-mcp`` / ``rever-browser`` / ``mcp-chrome``: CDP network
  capture with exact response bodies, HAR export, generated Python client.
- ``ghostwire``: invisible breakpoint hooks on function calls.
- ``Wirebrowser``: live script-source search and source windows.
- ``Browser.RE Toolkit``: one-shot page inventory (forms, links, storage,
  scripts, resources).
- ``spectral``: deterministic GraphQL SDL inference from captured operations
  (no LLM key; uses ``graphql_sdl.py``).
- ``api-reverse-engineer``: boundary-aware redaction (uses ``redact.py``).

Run ``python3 cdp_toolkit.py --help`` for the CLI, or ``python3 cdp_toolkit.py
mcp`` for an MCP stdio server exposing the same operations as tools.

Only the Python standard library is required. Chrome/Chromium must be
installed for the CDP commands.
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import itertools
import json
import os
import queue
import re
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

import extract_network
import graphql_sdl
import redact

__version__ = "1.0.0"
MCP_PROTOCOL_VERSION = "2025-03-26"
_WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"


class CDPError(RuntimeError):
    """Raised when Chrome DevTools Protocol or Chrome launch fails."""


# ---------------------------------------------------------------------------
# Minimal RFC 6455 WebSocket client (stdlib only)
# ---------------------------------------------------------------------------


class _WebSocket:
    def __init__(self, url: str, timeout: float = 20.0) -> None:
        parts = urllib.parse.urlsplit(url)
        if parts.scheme not in {"ws", "wss"}:
            raise CDPError(f"unsupported websocket URL: {url}")
        host = parts.hostname or "127.0.0.1"
        port = parts.port or (443 if parts.scheme == "wss" else 80)
        self.sock = socket.create_connection((host, port), timeout=timeout)
        key = base64.b64encode(os.urandom(16)).decode("ascii")
        path = parts.path or "/"
        if parts.query:
            path += "?" + parts.query
        request = (
            f"GET {path} HTTP/1.1\r\n"
            f"Host: {host}:{port}\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            "Sec-WebSocket-Version: 13\r\n\r\n"
        )
        self.sock.sendall(request.encode("ascii"))
        head = bytearray()
        while b"\r\n\r\n" not in head:
            chunk = self.sock.recv(4096)
            if not chunk:
                raise CDPError("websocket handshake closed early")
            head.extend(chunk)
            if len(head) > 65536:
                raise CDPError("websocket handshake too large")
        raw_head, rest = bytes(head).split(b"\r\n\r\n", 1)
        lines = raw_head.decode("iso-8859-1").split("\r\n")
        if not lines or " 101 " not in lines[0] + " ":
            raise CDPError(f"websocket handshake failed: {lines[0] if lines else raw_head!r}")
        headers = {}
        for line in lines[1:]:
            if ":" in line:
                name, value = line.split(":", 1)
                headers[name.strip().lower()] = value.strip()
        expected = base64.b64encode(
            hashlib.sha1((key + _WS_GUID).encode("ascii")).digest()
        ).decode("ascii")
        if headers.get("sec-websocket-accept") != expected:
            raise CDPError("websocket handshake accept mismatch")
        self._buf = bytearray(rest)
        self._send_lock = threading.Lock()
        self._closed = False
        self.sock.settimeout(None)

    def _read_exact(self, n: int) -> bytes:
        while len(self._buf) < n:
            chunk = self.sock.recv(65536)
            if not chunk:
                raise EOFError("websocket closed")
            self._buf.extend(chunk)
        out = bytes(self._buf[:n])
        del self._buf[:n]
        return out

    def _send_frame(self, opcode: int, payload: bytes) -> None:
        header = bytearray([0x80 | opcode])
        length = len(payload)
        if length < 126:
            header.append(0x80 | length)
        elif length <= 0xFFFF:
            header.append(0x80 | 126)
            header.extend(struct.pack("!H", length))
        else:
            header.append(0x80 | 127)
            header.extend(struct.pack("!Q", length))
        mask = os.urandom(4)
        header.extend(mask)
        masked = bytes(byte ^ mask[i % 4] for i, byte in enumerate(payload))
        with self._send_lock:
            if self._closed:
                raise EOFError("websocket closed")
            self.sock.sendall(bytes(header) + masked)

    def send(self, text: str) -> None:
        self._send_frame(0x1, text.encode("utf-8"))

    def recv(self) -> str | None:
        fragments: list[bytes] = []
        while True:
            b1, b2 = self._read_exact(2)
            fin = bool(b1 & 0x80)
            opcode = b1 & 0x0F
            masked = bool(b2 & 0x80)
            length = b2 & 0x7F
            if length == 126:
                length = struct.unpack("!H", self._read_exact(2))[0]
            elif length == 127:
                length = struct.unpack("!Q", self._read_exact(8))[0]
            mask = self._read_exact(4) if masked else None
            payload = self._read_exact(length) if length else b""
            if mask:
                payload = bytes(byte ^ mask[i % 4] for i, byte in enumerate(payload))
            if opcode == 0x8:  # close
                return None
            if opcode == 0x9:  # ping
                self._send_frame(0xA, payload)
                continue
            if opcode == 0xA:  # pong
                continue
            if opcode in (0x1, 0x2, 0x0):
                fragments.append(payload)
                if fin:
                    data = b"".join(fragments)
                    return data.decode("utf-8", errors="replace")
                continue

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            self._send_frame(0x8, b"")
        except Exception:
            pass
        try:
            self.sock.shutdown(socket.SHUT_RDWR)
        except Exception:
            pass
        try:
            self.sock.close()
        except Exception:
            pass


# ---------------------------------------------------------------------------
# CDP client
# ---------------------------------------------------------------------------


class CDPClient:
    """Thread-safe JSON-RPC client for a single CDP target."""

    def __init__(self, ws_url: str, timeout: float = 20.0) -> None:
        self.ws_url = ws_url
        self.timeout = timeout
        self.ws = _WebSocket(ws_url, timeout=timeout)
        self._ids = itertools.count(1)
        self._replies: dict[int, dict[str, Any]] = {}
        self._cond = threading.Condition()
        self._handlers: dict[str, list[Callable[[dict[str, Any]], None]]] = defaultdict(list)
        self._events: queue.Queue[dict[str, Any] | None] = queue.Queue()
        self._closed = False
        self._error: Exception | None = None
        self.handler_errors: list[str] = []
        self._reader = threading.Thread(target=self._read_loop, daemon=True)
        self._dispatcher = threading.Thread(target=self._dispatch_loop, daemon=True)
        self._reader.start()
        self._dispatcher.start()

    @property
    def closed(self) -> bool:
        return self._closed

    def _read_loop(self) -> None:
        try:
            while not self._closed:
                raw = self.ws.recv()
                if raw is None:
                    break
                try:
                    message = json.loads(raw)
                except json.JSONDecodeError:
                    continue
                if not isinstance(message, dict):
                    continue
                if "id" in message:
                    with self._cond:
                        self._replies[int(message["id"])] = message
                        self._cond.notify_all()
                elif "method" in message:
                    self._events.put(message)
        except Exception as exc:  # socket closed / EOF
            self._error = exc
        finally:
            with self._cond:
                self._closed = True
                self._cond.notify_all()
            self._events.put(None)

    def _dispatch_loop(self) -> None:
        while True:
            message = self._events.get()
            if message is None:
                return
            method = message.get("method")
            params = message.get("params")
            if not isinstance(params, dict):
                params = {}
            for handler in list(self._handlers.get(method, [])):
                try:
                    handler(params)
                except Exception as exc:
                    self.handler_errors.append(f"{method}: {type(exc).__name__}: {exc}")

    def on(self, method: str, handler: Callable[[dict[str, Any]], None]) -> None:
        self._handlers[method].append(handler)

    def send(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        message_id = next(self._ids)
        payload = {"id": message_id, "method": method, "params": params or {}}
        try:
            self.ws.send(json.dumps(payload, separators=(",", ":")))
        except Exception as exc:
            raise CDPError(f"{method}: websocket send failed: {exc}") from exc
        wait = self.timeout if timeout is None else timeout
        with self._cond:
            found = self._cond.wait_for(
                lambda: message_id in self._replies or self._closed, timeout=wait
            )
            reply = self._replies.pop(message_id, None)
            error = self._error
        if not found:
            raise CDPError(f"{method}: timed out after {wait:.1f}s")
        if reply is None:
            detail = f": {error}" if error else ""
            raise CDPError(f"{method}: connection closed{detail}")
        if "error" in reply:
            err = reply["error"]
            raise CDPError(f"{method}: {err.get('message', err)} (code {err.get('code')})")
        result = reply.get("result")
        return result if isinstance(result, dict) else {}

    def evaluate(
        self,
        expression: str,
        *,
        await_promise: bool = False,
        return_by_value: bool = True,
        timeout: float | None = None,
    ) -> Any:
        result = self.send(
            "Runtime.evaluate",
            {
                "expression": expression,
                "awaitPromise": await_promise,
                "returnByValue": return_by_value,
                "silent": True,
            },
            timeout=timeout,
        )
        if result.get("exceptionDetails"):
            details = result["exceptionDetails"]
            text = details.get("text") or "JavaScript evaluation failed"
            exception = details.get("exception") or {}
            description = exception.get("description")
            raise CDPError(f"evaluate failed: {text}{': ' + description if description else ''}")
        remote = result.get("result") or {}
        if return_by_value:
            return remote.get("value")
        return remote

    def close(self) -> None:
        if self._closed:
            try:
                self.ws.close()
            except Exception:
                pass
            return
        self._closed = True
        self._events.put(None)
        try:
            self.ws.close()
        except Exception:
            pass
        with self._cond:
            self._cond.notify_all()


# ---------------------------------------------------------------------------
# Chrome process / page helpers
# ---------------------------------------------------------------------------


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def find_chrome() -> str:
    env = os.environ.get("CHROME_PATH")
    candidates = [
        env,
        "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
        "/Applications/Chromium.app/Contents/MacOS/Chromium",
        "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
    ]
    for name in ("google-chrome", "google-chrome-stable", "chromium", "chromium-browser", "chrome"):
        found = shutil.which(name)
        if found:
            candidates.append(found)
    for candidate in candidates:
        if candidate and Path(candidate).is_file() and os.access(candidate, os.X_OK):
            return candidate
    raise CDPError(
        "Chrome/Chromium not found; set CHROME_PATH or pass --chrome"
    )


def _http_json(url: str, *, method: str = "GET", timeout: float = 3.0) -> Any:
    request = urllib.request.Request(url, method=method)
    with urllib.request.urlopen(request, timeout=timeout) as response:
        raw = response.read()
    return json.loads(raw.decode("utf-8")) if raw else None


def list_pages(cdp_url: str) -> list[dict[str, Any]]:
    base = cdp_url.rstrip("/")
    if base.startswith("ws://") or base.startswith("wss://"):
        return [{"id": "direct", "type": "page", "url": "", "title": "", "webSocketDebuggerUrl": base}]
    items = _http_json(base + "/json/list")
    if not isinstance(items, list):
        raise CDPError(f"{cdp_url}: /json/list did not return a list")
    pages = []
    for item in items:
        if not isinstance(item, dict) or item.get("type") != "page":
            continue
        if not item.get("webSocketDebuggerUrl"):
            continue
        pages.append(
            {
                "id": item.get("id"),
                "type": item.get("type"),
                "url": item.get("url"),
                "title": item.get("title"),
                "webSocketDebuggerUrl": item.get("webSocketDebuggerUrl"),
            }
        )
    return pages


def create_page(cdp_url: str, url: str = "about:blank") -> dict[str, Any]:
    base = cdp_url.rstrip("/")
    if base.startswith("ws://") or base.startswith("wss://"):
        return {"id": "direct", "type": "page", "url": url, "webSocketDebuggerUrl": base}
    endpoint = base + "/json/new?" + urllib.parse.quote(url, safe=":/?&=#")
    try:
        target = _http_json(endpoint, method="PUT")
    except urllib.error.HTTPError as exc:
        if exc.code not in {405, 501}:
            raise CDPError(f"cannot create page at {cdp_url}: HTTP {exc.code}") from exc
        target = _http_json(endpoint, method="GET")
    if not isinstance(target, dict) or not target.get("webSocketDebuggerUrl"):
        raise CDPError(f"{cdp_url}: /json/new returned no webSocketDebuggerUrl")
    return target


def close_page(cdp_url: str, target_id: str | None) -> None:
    if not target_id or target_id == "direct":
        return
    base = cdp_url.rstrip("/")
    if base.startswith("ws://") or base.startswith("wss://"):
        return
    try:
        _http_json(base + f"/json/close/{urllib.parse.quote(str(target_id))}")
    except Exception:
        pass


def connect_page(
    cdp_url: str,
    *,
    target_url: str | None = None,
    create_if_missing: bool = True,
    reuse_page: bool = True,
) -> tuple[CDPClient, dict[str, Any], bool]:
    """Return ``(client, target, created)`` for a page target."""
    if cdp_url.startswith("ws://") or cdp_url.startswith("wss://"):
        return CDPClient(cdp_url), {"id": "direct", "url": "", "webSocketDebuggerUrl": cdp_url}, False
    if not reuse_page:
        target = create_page(cdp_url)
        return CDPClient(target["webSocketDebuggerUrl"]), target, True
    pages = list_pages(cdp_url)
    if target_url:
        pages = [p for p in pages if target_url in (p.get("url") or "")]
        if not pages:
            raise CDPError(f"no page matching {target_url!r} at {cdp_url}")
    if pages:
        target = pages[0]
        return CDPClient(target["webSocketDebuggerUrl"]), target, False
    if not create_if_missing:
        raise CDPError(f"no page targets at {cdp_url}")
    target = create_page(cdp_url)
    return CDPClient(target["webSocketDebuggerUrl"]), target, True


class ChromeProcess:
    def __init__(
        self,
        process: subprocess.Popen[bytes],
        port: int,
        user_data_dir: Path,
        cdp_url: str,
    ) -> None:
        self.process = process
        self.port = port
        self.user_data_dir = user_data_dir
        self.cdp_url = cdp_url

    def close(self) -> None:
        if self.process.poll() is None:
            self.process.terminate()
            try:
                self.process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                self.process.kill()
                try:
                    self.process.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    pass
        shutil.rmtree(self.user_data_dir, ignore_errors=True)


def launch_chrome(
    *,
    chrome_path: str | None = None,
    headless: bool = True,
    port: int = 0,
    timeout: float = 15.0,
) -> ChromeProcess:
    binary = chrome_path or find_chrome()
    chosen_port = port or _free_port()
    user_data_dir = Path(tempfile.mkdtemp(prefix="cdp-toolkit-"))
    args = [
        binary,
        f"--remote-debugging-port={chosen_port}",
        f"--user-data-dir={user_data_dir}",
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-background-networking",
        "--disable-component-update",
        "--disable-sync",
        "--metrics-recording-only",
        "--disable-features=Translate,MediaRouter",
        "--window-size=1280,900",
    ]
    if headless:
        args.append("--headless=new")
    if sys.platform.startswith("linux"):
        args.append("--no-sandbox")
    args.append("about:blank")
    process = subprocess.Popen(
        args,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    cdp_url = f"http://127.0.0.1:{chosen_port}"
    deadline = time.time() + timeout
    last_error: Exception | None = None
    while time.time() < deadline:
        if process.poll() is not None:
            shutil.rmtree(user_data_dir, ignore_errors=True)
            raise CDPError(f"Chrome exited during startup with code {process.returncode}")
        try:
            version = _http_json(cdp_url + "/json/version", timeout=1.0)
            if isinstance(version, dict) and version.get("Browser"):
                return ChromeProcess(process, chosen_port, user_data_dir, cdp_url)
        except Exception as exc:
            last_error = exc
            time.sleep(0.1)
    process.terminate()
    shutil.rmtree(user_data_dir, ignore_errors=True)
    raise CDPError(f"Chrome did not expose CDP on {cdp_url}: {last_error}")


# ---------------------------------------------------------------------------
# Page capture (chrome-devtools-mcp + rever-browser + mcp-chrome + spectral)
# ---------------------------------------------------------------------------


def _header_value(headers: dict[str, Any], name: str) -> str:
    wanted = name.lower()
    for key, value in headers.items():
        if str(key).lower() == wanted:
            return str(value)
    return ""


def _har_headers(headers: dict[str, Any]) -> list[dict[str, str]]:
    return [{"name": str(k), "value": str(v)} for k, v in headers.items()]


def _iso_time(wall_time: Any) -> str:
    try:
        stamp = float(wall_time)
    except (TypeError, ValueError):
        stamp = time.time()
    return datetime.fromtimestamp(stamp, timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _safe_filename(url: str, script_id: str, used: set[str]) -> str:
    path = urllib.parse.urlsplit(url).path if url else ""
    name = Path(path).name if path else ""
    if not name:
        name = f"inline-{script_id}"
    name = re.sub(r"[^A-Za-z0-9._-]+", "_", name).strip("._") or "script"
    if "." not in name:
        name += ".js"
    if name in used:
        digest = hashlib.sha1((url or script_id).encode("utf-8")).hexdigest()[:8]
        stem, dot, suffix = name.rpartition(".")
        name = f"{stem}-{digest}.{suffix}" if dot else f"{name}-{digest}"
    used.add(name)
    return name


def capture_page(
    url: str,
    out_dir: str | Path,
    *,
    cdp_url: str | None = None,
    chrome_path: str | None = None,
    headless: bool = True,
    wait_ms: int = 1500,
    timeout: float = 30.0,
    save_sources: bool = True,
    reuse_page: bool = False,
    target_url: str | None = None,
) -> dict[str, Any]:
    """Capture a page from ``document_start`` and write HAR + artifacts."""
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    browser: ChromeProcess | None = None
    client: CDPClient | None = None
    created_target: dict[str, Any] | None = None
    started = time.time()
    try:
        if cdp_url is None:
            browser = launch_chrome(chrome_path=chrome_path, headless=headless)
            active_cdp = browser.cdp_url
            target = create_page(active_cdp, "about:blank")
            created_target = target
            client = CDPClient(target["webSocketDebuggerUrl"], timeout=timeout)
        else:
            active_cdp = cdp_url
            client, target, created = connect_page(
                active_cdp,
                target_url=target_url,
                create_if_missing=True,
                reuse_page=reuse_page,
            )
            if created:
                created_target = target

        entries: dict[str, dict[str, Any]] = {}
        scripts: dict[str, dict[str, Any]] = {}
        exceptions: list[dict[str, Any]] = []
        loaded = threading.Event()
        last_activity = [time.time()]

        def touch() -> None:
            last_activity[0] = time.time()

        def on_request(params: dict[str, Any]) -> None:
            touch()
            request_id = str(params.get("requestId") or "")
            request = params.get("request") if isinstance(params.get("request"), dict) else {}
            entry = entries.setdefault(request_id, {"requestId": request_id})
            entry.update(
                {
                    "url": request.get("url", ""),
                    "method": request.get("method", "GET"),
                    "request": request,
                    "headers": request.get("headers") if isinstance(request.get("headers"), dict) else {},
                    "postData": request.get("postData"),
                    "resourceType": params.get("type") or entry.get("resourceType"),
                    "started": params.get("timestamp"),
                    "wallTime": params.get("wallTime"),
                    "hasPostData": bool(request.get("hasPostData")),
                }
            )
            if params.get("redirectResponse"):
                entry.setdefault("redirects", []).append(params["redirectResponse"])

        def on_response(params: dict[str, Any]) -> None:
            touch()
            request_id = str(params.get("requestId") or "")
            response = params.get("response") if isinstance(params.get("response"), dict) else {}
            entry = entries.setdefault(request_id, {"requestId": request_id})
            entry.update(
                {
                    "response": response,
                    "status": response.get("status"),
                    "statusText": response.get("statusText"),
                    "mimeType": response.get("mimeType"),
                    "responseHeaders": response.get("headers") if isinstance(response.get("headers"), dict) else {},
                    "responseTimestamp": params.get("timestamp"),
                }
            )

        def on_finished(params: dict[str, Any]) -> None:
            touch()
            request_id = str(params.get("requestId") or "")
            entry = entries.setdefault(request_id, {"requestId": request_id})
            entry["finished"] = params.get("timestamp")
            entry["encodedDataLength"] = params.get("encodedDataLength")

        def on_failed(params: dict[str, Any]) -> None:
            touch()
            request_id = str(params.get("requestId") or "")
            entry = entries.setdefault(request_id, {"requestId": request_id})
            entry["failed"] = params.get("errorText") or "loading failed"

        def on_script(params: dict[str, Any]) -> None:
            script_id = str(params.get("scriptId") or "")
            if script_id:
                scripts[script_id] = {
                    "scriptId": script_id,
                    "url": params.get("url") or "",
                    "startLine": params.get("startLine", 0),
                    "endLine": params.get("endLine", 0),
                    "length": params.get("length", 0),
                    "isModule": params.get("isModule", False),
                    "sourceMapURL": params.get("sourceMapURL") or "",
                }

        client.on("Network.requestWillBeSent", on_request)
        client.on("Network.responseReceived", on_response)
        client.on("Network.loadingFinished", on_finished)
        client.on("Network.loadingFailed", on_failed)
        client.on("Page.loadEventFired", lambda _p: loaded.set())
        client.on("Runtime.exceptionThrown", lambda p: exceptions.append(p))
        if save_sources:
            client.on("Debugger.scriptParsed", on_script)

        client.send("Page.enable")
        client.send("Network.enable", {"maxPostDataSize": 10 * 1024 * 1024})
        client.send("Runtime.enable")
        if save_sources:
            client.send("Debugger.enable")
        navigation = client.send("Page.navigate", {"url": url})
        if navigation.get("errorText"):
            raise CDPError(f"navigation failed: {navigation['errorText']}")
        if not loaded.wait(timeout):
            raise CDPError(f"timed out after {timeout:.1f}s waiting for load event")
        if wait_ms > 0:
            time.sleep(wait_ms / 1000.0)
        idle_deadline = time.time() + 3.0
        while time.time() < idle_deadline and time.time() - last_activity[0] < 0.35:
            time.sleep(0.05)

        page_info = client.evaluate("({url: location.href, title: document.title})")
        if not isinstance(page_info, dict):
            page_info = {"url": url, "title": ""}

        # Fetch exact response bodies while the page is alive.
        for request_id, entry in entries.items():
            if not entry.get("response"):
                continue
            try:
                body_result = client.send("Network.getResponseBody", {"requestId": request_id})
                body = body_result.get("body")
                if body is not None:
                    entry["responseBody"] = body
                    entry["base64Encoded"] = bool(body_result.get("base64Encoded"))
            except CDPError:
                pass

        # HAR 1.2 export.
        har_entries: list[dict[str, Any]] = []
        capture_requests: list[dict[str, Any]] = []
        total_duration_ms = 0.0
        for entry in entries.values():
            req = entry.get("request") if isinstance(entry.get("request"), dict) else {}
            req_headers = entry.get("headers") if isinstance(entry.get("headers"), dict) else {}
            resp_headers = entry.get("responseHeaders") if isinstance(entry.get("responseHeaders"), dict) else {}
            url_value = str(entry.get("url") or req.get("url") or "")
            method = str(entry.get("method") or req.get("method") or "GET").upper()
            post_data = entry.get("postData")
            body = entry.get("responseBody")
            is_base64 = bool(entry.get("base64Encoded"))
            status = entry.get("status")
            mime = entry.get("mimeType") or _header_value(resp_headers, "content-type") or ""
            started_ts = entry.get("started")
            finished_ts = entry.get("finished")
            duration_ms = 0.0
            if isinstance(started_ts, (int, float)) and isinstance(finished_ts, (int, float)):
                duration_ms = max(0.0, (float(finished_ts) - float(started_ts)) * 1000.0)
            total_duration_ms += duration_ms

            request_obj: dict[str, Any] = {
                "method": method,
                "url": url_value,
                "httpVersion": "HTTP/1.1",
                "headers": _har_headers(req_headers),
                "queryString": [
                    {"name": k, "value": v}
                    for k, v in urllib.parse.parse_qsl(
                        urllib.parse.urlsplit(url_value).query, keep_blank_values=True
                    )
                ],
                "cookies": [],
                "headersSize": -1,
                "bodySize": len(post_data.encode("utf-8")) if isinstance(post_data, str) else 0,
            }
            if isinstance(post_data, str) and post_data:
                request_obj["postData"] = {
                    "mimeType": _header_value(req_headers, "content-type"),
                    "text": post_data,
                }
            content_obj: dict[str, Any] = {
                "size": len(body.encode("utf-8")) if isinstance(body, str) else 0,
                "mimeType": mime,
            }
            if isinstance(body, str):
                content_obj["text"] = body
                if is_base64:
                    content_obj["encoding"] = "base64"
            response_obj: dict[str, Any] = {
                "status": int(status) if isinstance(status, (int, float)) else 0,
                "statusText": entry.get("statusText") or "",
                "httpVersion": "HTTP/1.1",
                "headers": _har_headers(resp_headers),
                "cookies": [],
                "content": content_obj,
                "redirectURL": "",
                "headersSize": -1,
                "bodySize": content_obj["size"],
            }
            har_entries.append(
                {
                    "startedDateTime": _iso_time(entry.get("wallTime")),
                    "time": round(duration_ms, 3),
                    "request": request_obj,
                    "response": response_obj,
                    "cache": {},
                    "timings": {"send": 0, "wait": 0, "receive": 0},
                    "_resourceType": entry.get("resourceType") or "",
                }
            )
            capture_requests.append(
                {
                    "requestId": entry.get("requestId"),
                    "url": url_value,
                    "method": method,
                    "statusCode": int(status) if isinstance(status, (int, float)) else None,
                    "status": int(status) if isinstance(status, (int, float)) else None,
                    "mimeType": mime,
                    "requestBody": post_data if isinstance(post_data, str) else None,
                    "responseBody": body if isinstance(body, str) else None,
                    "base64Encoded": is_base64,
                    "durationMs": round(duration_ms, 3),
                    "resourceType": entry.get("resourceType") or "",
                }
            )

        har_doc = {
            "log": {
                "version": "1.2",
                "creator": {"name": "cdp_toolkit", "version": __version__},
                "entries": har_entries,
            }
        }
        har_path = out / "capture.har"
        har_path.write_text(json.dumps(har_doc, ensure_ascii=False, indent=2), encoding="utf-8")
        capture_path = out / "capture.json"
        capture_doc = {
            "url": page_info.get("url") or url,
            "title": page_info.get("title") or "",
            "capturedAt": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
            "requestCount": len(capture_requests),
            "totalDurationMs": round(total_duration_ms, 3),
            "backend": "cdp",
            "requests": capture_requests,
        }
        capture_path.write_text(json.dumps(capture_doc, ensure_ascii=False, indent=2), encoding="utf-8")

        # Deterministic GraphQL SDL + record extraction.
        captures = extract_network.load_captures(capture_path)
        sdl, gql_summary = graphql_sdl.build_sdl(captures)
        graphql_info: dict[str, Any] = {
            "query_count": gql_summary.get("query_count", 0),
            "operations": gql_summary.get("operations", []),
            "sdl_bytes": gql_summary.get("sdl_bytes", 0),
            "errors": gql_summary.get("errors", []),
        }
        if gql_summary.get("query_count", 0) > 0:
            sdl_path = out / "schema.graphql"
            sdl_path.write_text(sdl, encoding="utf-8")
            graphql_info["sdl_path"] = str(sdl_path)
        operation_names: list[str] = []
        for item in gql_summary.get("operations", []):
            name = item.get("name") if isinstance(item, dict) else None
            if isinstance(name, str) and name and name not in operation_names:
                operation_names.append(name)
        record_summaries: dict[str, Any] = {}
        for op_name in operation_names:
            summary, rows = extract_network.extract_records(captures, operation=op_name)
            if not summary.get("ok"):
                record_summaries[op_name] = summary
                continue
            slug = re.sub(r"[^A-Za-z0-9_.-]+", "-", op_name).strip("-") or "operation"
            records_path = out / f"records-{slug}.jsonl"
            with records_path.open("w", encoding="utf-8") as handle:
                for row in rows:
                    handle.write(json.dumps(row, ensure_ascii=False) + "\n")
            summary = dict(summary)
            summary["records_path"] = str(records_path)
            record_summaries[op_name] = summary

        # Save script sources for offline source search.
        source_info: dict[str, Any] | None = None
        if save_sources:
            source_dir = out / "sources"
            source_dir.mkdir(exist_ok=True)
            used_names: set[str] = set()
            index: list[dict[str, Any]] = []
            for script_id, meta in scripts.items():
                try:
                    source_result = client.send("Debugger.getScriptSource", {"scriptId": script_id})
                    source_text = source_result.get("scriptSource")
                except CDPError:
                    source_text = None
                if not isinstance(source_text, str):
                    continue
                if not meta.get("url") and not source_text:
                    continue
                filename = _safe_filename(str(meta.get("url") or ""), script_id, used_names)
                (source_dir / filename).write_text(source_text, encoding="utf-8")
                index.append(
                    {
                        "scriptId": script_id,
                        "url": meta.get("url") or f"scriptId://{script_id}",
                        "file": filename,
                        "bytes": len(source_text.encode("utf-8")),
                        "startLine": meta.get("startLine", 0),
                        "endLine": meta.get("endLine", 0),
                        "isModule": meta.get("isModule", False),
                        "sourceMapURL": meta.get("sourceMapURL", ""),
                    }
                )
            index_path = source_dir / "index.json"
            index_path.write_text(json.dumps(index, ensure_ascii=False, indent=2), encoding="utf-8")
            source_info = {"count": len(index), "dir": str(source_dir), "index": str(index_path)}

        return {
            "url": page_info.get("url") or url,
            "title": page_info.get("title") or "",
            "out_dir": str(out),
            "request_count": len(capture_requests),
            "duration_ms": round((time.time() - started) * 1000.0, 1),
            "har": str(har_path),
            "capture_json": str(capture_path),
            "graphql": graphql_info,
            "records": record_summaries,
            "sources": source_info,
            "exceptions": len(exceptions),
            "handler_errors": client.handler_errors[:10],
        }
    finally:
        if client is not None:
            try:
                client.close()
            except Exception:
                pass
        if browser is not None:
            browser.close()
        elif cdp_url is not None and created_target is not None:
            close_page(cdp_url, created_target.get("id"))


# ---------------------------------------------------------------------------
# Live source search / source window (Wirebrowser mechanism)
# ---------------------------------------------------------------------------


_VENDOR_MARKERS = (
    "node_modules",
    "/vendor/",
    "vendor.",
    "chunk-vendors",
    "polyfill",
    "react-dom.production",
    "react.production",
)


def _is_vendor_url(url: str) -> bool:
    lower = url.lower()
    return any(marker in lower for marker in _VENDOR_MARKERS)


def _collect_scripts(
    client: CDPClient,
    *,
    timeout: float = 2.0,
    quiet: float = 0.35,
) -> dict[str, dict[str, Any]]:
    scripts: dict[str, dict[str, Any]] = {}
    last = [time.time()]

    def on_script(params: dict[str, Any]) -> None:
        script_id = str(params.get("scriptId") or "")
        if not script_id:
            return
        scripts[script_id] = {
            "scriptId": script_id,
            "url": params.get("url") or "",
            "startLine": params.get("startLine", 0),
            "endLine": params.get("endLine", 0),
            "length": params.get("length", 0),
            "isModule": params.get("isModule", False),
            "sourceMapURL": params.get("sourceMapURL") or "",
        }
        last[0] = time.time()

    client.on("Debugger.scriptParsed", on_script)
    client.send("Debugger.enable")
    start = time.time()
    while time.time() - start < timeout:
        time.sleep(0.05)
        if scripts and time.time() - last[0] >= quiet:
            break
    return scripts


def search_sources(
    cdp_url: str,
    query: str,
    *,
    regex: bool = False,
    match_case: bool = False,
    include_vendor: bool = False,
    url_filter: str | None = None,
    max_results: int = 30,
    target_url: str | None = None,
    timeout: float = 20.0,
) -> dict[str, Any]:
    if not query:
        raise ValueError("query must not be empty")
    flags = 0 if match_case else re.IGNORECASE
    try:
        pattern = re.compile(query if regex else re.escape(query), flags)
    except re.error as exc:
        raise ValueError(f"invalid regex: {exc}") from exc
    client, _target, _created = connect_page(cdp_url, target_url=target_url)
    try:
        scripts = _collect_scripts(client)
        matches: list[dict[str, Any]] = []
        searched = 0
        truncated = False
        for script_id, meta in scripts.items():
            url = meta.get("url") or f"scriptId://{script_id}"
            if url.startswith("chrome-extension://") or url.startswith("devtools://"):
                if not include_vendor:
                    continue
            if url_filter and url_filter not in url:
                continue
            if not include_vendor and _is_vendor_url(url):
                continue
            try:
                source = client.send("Debugger.getScriptSource", {"scriptId": script_id}).get("scriptSource")
            except CDPError:
                continue
            if not isinstance(source, str):
                continue
            searched += 1
            for line_no, line in enumerate(source.splitlines(), start=1):
                for match in pattern.finditer(line):
                    if len(matches) >= max_results:
                        truncated = True
                        break
                    start = max(0, match.start() - 80)
                    end = min(len(line), match.end() + 80)
                    snippet = line[start:end]
                    if start > 0:
                        snippet = "…" + snippet
                    if end < len(line):
                        snippet += "…"
                    matches.append(
                        {
                            "url": url,
                            "scriptId": script_id,
                            "line": line_no,
                            "column": match.start() + 1,
                            "match": match.group(0)[:200],
                            "snippet": snippet,
                        }
                    )
                if truncated:
                    break
            if truncated:
                break
        return {
            "query": query,
            "regex": regex,
            "match_case": match_case,
            "scripts_searched": searched,
            "match_count": len(matches),
            "truncated": truncated,
            "matches": matches,
        }
    finally:
        client.close()


def _pick_script(scripts: dict[str, dict[str, Any]], wanted: str) -> dict[str, Any]:
    for meta in scripts.values():
        url = meta.get("url") or f"scriptId://{meta['scriptId']}"
        if url == wanted:
            return meta
    matches = []
    for meta in scripts.values():
        url = meta.get("url") or f"scriptId://{meta['scriptId']}"
        if wanted and wanted in url:
            matches.append(meta)
    if len(matches) == 1:
        return matches[0]
    if not matches:
        raise CDPError(f"script not found: {wanted}")
    raise CDPError(f"script name is ambiguous ({len(matches)} matches): {wanted}")


def get_source_window(
    cdp_url: str,
    script_url: str,
    line: int,
    *,
    col: int | None = None,
    before: int = 10,
    after: int = 30,
    max_line_chars: int = 300,
    target_url: str | None = None,
) -> dict[str, Any]:
    if line < 1:
        raise ValueError("line is 1-based and must be >= 1")
    client, _target, _created = connect_page(cdp_url, target_url=target_url)
    try:
        scripts = _collect_scripts(client)
        meta = _pick_script(scripts, script_url)
        source = client.send("Debugger.getScriptSource", {"scriptId": meta["scriptId"]}).get("scriptSource")
        if not isinstance(source, str):
            raise CDPError(f"no source for script: {script_url}")
        lines = source.splitlines()
        if line > len(lines):
            raise ValueError(f"line {line} is beyond end of script ({len(lines)} lines)")
        first = max(1, line - max(0, before))
        last = min(len(lines), line + max(0, after))
        rendered: list[str] = []
        for number in range(first, last + 1):
            text = lines[number - 1]
            if max_line_chars > 0 and len(text) > max_line_chars:
                if col is not None and number == line:
                    start = max(0, col - 1 - max_line_chars // 2)
                else:
                    start = 0
                end = min(len(text), start + max_line_chars)
                text = ("…" if start > 0 else "") + text[start:end] + ("…" if end < len(text) else "")
            marker = ">" if number == line else " "
            rendered.append(f"{number:6d} {marker} {text}")
        return {
            "url": meta.get("url") or f"scriptId://{meta['scriptId']}",
            "scriptId": meta["scriptId"],
            "line": line,
            "col": col,
            "total_lines": len(lines),
            "first_line": first,
            "last_line": last,
            "window": "\n".join(rendered),
        }
    finally:
        client.close()


# ---------------------------------------------------------------------------
# Page snapshot (Browser.RE Toolkit mechanism)
# ---------------------------------------------------------------------------


_SNAPSHOT_JS = r"""
(() => {
  const forms = Array.from(document.forms).map((form) => ({
    action: form.action || location.href,
    method: (form.method || "get").toUpperCase(),
    fields: Array.from(form.elements).map((el) => ({
      tag: (el.tagName || "").toLowerCase(),
      name: el.name || "",
      type: el.type || "",
      value: el.type === "password" ? "[REDACTED]" : (el.value ?? ""),
    })),
  }));
  const links = Array.from(document.querySelectorAll("a[href]")).slice(0, 200).map((a) => ({
    text: (a.innerText || "").trim().slice(0, 120),
    href: a.href,
  }));
  const scripts = Array.from(document.scripts).map((s) => ({
    src: s.src || "",
    inline: !s.src && !!s.textContent,
    bytes: (s.textContent || "").length,
  }));
  const storage = { local: {}, session: {} };
  try { storage.local = Object.fromEntries(Object.entries(localStorage).slice(0, 100)); } catch (e) {}
  try { storage.session = Object.fromEntries(Object.entries(sessionStorage).slice(0, 100)); } catch (e) {}
  const resources = performance.getEntriesByType("resource").map((r) => r.name).slice(0, 300);
  return {
    url: location.href,
    title: document.title,
    forms,
    links,
    scripts,
    storage,
    resources,
  };
})()
"""


def snapshot_page(cdp_url: str, *, target_url: str | None = None) -> dict[str, Any]:
    client, _target, _created = connect_page(cdp_url, target_url=target_url)
    try:
        client.send("Runtime.enable")
        value = client.evaluate(_SNAPSHOT_JS)
        if not isinstance(value, dict):
            raise CDPError("snapshot evaluation returned no object")
        return value
    finally:
        client.close()


# ---------------------------------------------------------------------------
# Invisible breakpoint hook (ghostwire mechanism)
# ---------------------------------------------------------------------------


_ARGS_EXPR = r"""
(function () {
  function enc(v, depth) {
    if (v === null || typeof v !== "object") return v;
    if (depth > 2) return String(v);
    if (Array.isArray(v)) return v.slice(0, 50).map(function (x) { return enc(x, depth + 1); });
    var out = {};
    var keys = Object.keys(v).slice(0, 50);
    for (var i = 0; i < keys.length; i++) {
      var key = keys[i];
      try { out[key] = enc(v[key], depth + 1); } catch (e) { out[key] = String(v[key]); }
    }
    return out;
  }
  return JSON.stringify(Array.prototype.slice.call(arguments).map(function (a) { return enc(a, 0); }));
}).apply(null, arguments)
"""


def _remote_value(value: Any) -> Any:
    if not isinstance(value, dict):
        return value
    if "value" in value:
        return value["value"]
    if "unserializableValue" in value:
        return value["unserializableValue"]
    return value.get("description")


class _HookTracer:
    def __init__(self, client: CDPClient, expression: str, capture_return: bool) -> None:
        self.client = client
        self.expression = expression
        self.capture_return = capture_return
        self.captures: list[dict[str, Any]] = []
        self.pairs: list[dict[str, Any]] = []
        self.pending_args: list[Any] | None = None
        self.function_bp: str | None = None
        self.return_bps: dict[str, dict[str, Any]] = {}
        self.done = threading.Event()
        self.errors: list[str] = []
        self._install()

    def _install(self) -> None:
        remote = self.client.evaluate(self.expression, return_by_value=False)
        if not isinstance(remote, dict) or remote.get("type") != "function" or not remote.get("objectId"):
            raise CDPError(f"expression is not a function: {self.expression!r}")
        self.object_id = remote["objectId"]
        bp = self.client.send("Debugger.setBreakpointOnFunctionCall", {"objectId": self.object_id})
        self.function_bp = bp.get("breakpointId")
        if self.capture_return:
            props = self.client.send(
                "Runtime.getProperties", {"objectId": self.object_id, "ownProperties": False}
            )
            location = None
            for item in props.get("internalProperties", []):
                if item.get("name") == "[[FunctionLocation]]":
                    location = (item.get("value") or {}).get("value")
                    break
            if not isinstance(location, dict):
                raise CDPError(f"cannot locate function: {self.expression!r}")
            possible = self.client.send(
                "Debugger.getPossibleBreakpoints",
                {
                    "start": {
                        "scriptId": location["scriptId"],
                        "lineNumber": location.get("lineNumber", 0),
                        "columnNumber": location.get("columnNumber", 0),
                    },
                    "restrictToFunction": True,
                },
            )
            for candidate in possible.get("locations", []):
                if candidate.get("type") != "return":
                    continue
                set_bp = self.client.send(
                    "Debugger.setBreakpoint",
                    {
                        "location": {
                            "scriptId": candidate["scriptId"],
                            "lineNumber": candidate.get("lineNumber", 0),
                            "columnNumber": candidate.get("columnNumber", 0),
                        }
                    },
                )
                self.return_bps[str(set_bp.get("breakpointId"))] = set_bp.get("actualLocation") or candidate
        self.client.on("Debugger.paused", self._on_paused)

    def _evaluate_args(self, frame: dict[str, Any]) -> list[Any]:
        result = self.client.send(
            "Debugger.evaluateOnCallFrame",
            {
                "callFrameId": frame["callFrameId"],
                "expression": _ARGS_EXPR,
                "returnByValue": True,
                "silent": True,
            },
        )
        if result.get("exceptionDetails"):
            raise CDPError(str(result["exceptionDetails"].get("text") or "argument serialization failed"))
        value = (result.get("result") or {}).get("value")
        if not isinstance(value, str):
            return []
        try:
            decoded = json.loads(value)
        except json.JSONDecodeError:
            return []
        return decoded if isinstance(decoded, list) else []

    def _on_paused(self, params: dict[str, Any]) -> None:
        frames = params.get("callFrames") or []
        frame = frames[0] if frames else {}
        hit = {str(bp) for bp in (params.get("hitBreakpoints") or [])}
        is_return = bool(hit & set(self.return_bps))
        try:
            if is_return:
                value = _remote_value(frame.get("returnValue"))
                pair = {"args": self.pending_args or [], "returnValue": value}
                self.pairs.append(pair)
                self.captures.append({"kind": "return", **pair})
                self.pending_args = None
                self.done.set()
            else:
                args = self._evaluate_args(frame) if frame.get("callFrameId") else []
                self.captures.append({"kind": "call", "args": args})
                if self.capture_return:
                    self.pending_args = args
                else:
                    self.done.set()
        except Exception as exc:
            self.errors.append(f"{type(exc).__name__}: {exc}")
            self.done.set()
        finally:
            try:
                self.client.send("Debugger.resume", {"terminateOnBailout": False})
            except CDPError as exc:
                self.errors.append(f"resume: {exc}")

    def remove(self) -> None:
        for bp in [self.function_bp, *self.return_bps.keys()]:
            if bp:
                try:
                    self.client.send("Debugger.removeBreakpoint", {"breakpointId": bp})
                except CDPError:
                    pass


def run_hook(
    cdp_url: str,
    expression: str,
    *,
    trigger: str | None = None,
    capture_return: bool = False,
    timeout: float = 10.0,
    target_url: str | None = None,
) -> dict[str, Any]:
    client, _target, _created = connect_page(cdp_url, target_url=target_url)
    tracer: _HookTracer | None = None
    trigger_error: str | None = None
    try:
        client.send("Runtime.enable")
        client.send("Debugger.enable")
        tracer = _HookTracer(client, expression, capture_return)
        if trigger:
            try:
                client.evaluate(trigger, await_promise=True, return_by_value=True, timeout=timeout)
            except CDPError as exc:
                trigger_error = str(exc)
        if trigger or capture_return:
            tracer.done.wait(timeout=timeout)
        return {
            "expression": expression,
            "trigger": trigger,
            "capture_return": capture_return,
            "done": tracer.done.is_set(),
            "captures": tracer.captures,
            "pairs": tracer.pairs,
            "errors": [*tracer.errors, *([trigger_error] if trigger_error else [])],
            "handler_errors": client.handler_errors[:10],
        }
    finally:
        if tracer is not None:
            tracer.remove()
        client.close()


# ---------------------------------------------------------------------------
# Client export (rever-browser mechanism)
# ---------------------------------------------------------------------------


def _slug(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", value.lower()).strip("_") or "endpoint"


def _origin(url: str) -> str:
    parts = urllib.parse.urlsplit(url)
    if not parts.scheme or not parts.netloc:
        return ""
    return f"{parts.scheme}://{parts.netloc}"


def _load_har_headers(path: Path) -> list[dict[str, Any]]:
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return []
    entries = doc.get("log", {}).get("entries") if isinstance(doc, dict) else None
    if not isinstance(entries, list):
        return []
    out = []
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        request = entry.get("request") if isinstance(entry.get("request"), dict) else {}
        headers = request.get("headers") if isinstance(request.get("headers"), list) else []
        out.append(
            {
                str(h.get("name")): str(h.get("value"))
                for h in headers
                if isinstance(h, dict) and h.get("name") is not None
            }
        )
    return out


def export_client(
    har_path: str | Path,
    out_dir: str | Path,
    *,
    site: str | None = None,
) -> dict[str, Any]:
    """Turn a HAR/capture into ``api.json`` + stdlib ``client.py``."""
    source = Path(har_path)
    captures = extract_network.load_captures(source)
    if not captures:
        raise ValueError(f"no captures in {source}")
    header_list = _load_har_headers(source)

    def capture_origin(capture: extract_network.Capture) -> str:
        return _origin(capture.url)

    candidates = [c for c in captures if capture_origin(c)]
    if site:
        wanted = _origin(site) or site.rstrip("/")
        captures = [c for c in captures if c.url.startswith(wanted)]
        if not captures:
            raise ValueError(f"no captures for site {site!r}")
    else:
        counts: dict[str, int] = defaultdict(int)
        for capture in candidates:
            counts[capture_origin(capture)] += 1
        if not counts:
            raise ValueError(f"no absolute URLs in {source}")
        wanted = max(counts, key=counts.get)
        captures = [c for c in captures if capture_origin(c) == wanted]

    base_url = _origin(site) if site else wanted
    endpoint_map: dict[str, dict[str, Any]] = {}
    secrets_headers: dict[str, str] = {}
    secrets_query: dict[str, str] = {}
    for idx, capture in enumerate(captures):
        parsed = urllib.parse.urlsplit(capture.url)
        method = capture.method.upper()
        operation = capture.operation_name
        key_suffix = f" {operation}" if operation else ""
        group_key = f"{method} {parsed.path}{key_suffix}"
        query: dict[str, Any] = {}
        for name, value in urllib.parse.parse_qsl(parsed.query, keep_blank_values=True):
            if redact.is_sensitive_key(name):
                query[name] = "[REDACTED]"
                secrets_query[name] = "REPLACE_ME"
            else:
                query[name] = value
        raw_headers = header_list[idx] if idx < len(header_list) else {}
        headers: dict[str, str] = {}
        for name, value in raw_headers.items():
            if name.lower() in {"host", "content-length", "connection", "accept-encoding"}:
                continue
            if redact.is_sensitive_key(name):
                headers[name] = "[REDACTED]"
                secrets_headers[name] = "REPLACE_ME"
            else:
                headers[name] = redact.redact_string(value)
        name = _slug(f"{method} {parsed.path} {operation or ''}")
        endpoint = endpoint_map.get(name)
        if endpoint is None:
            response_keys: list[str] = []
            if isinstance(capture.response_json, dict):
                data = capture.response_json.get("data")
                if isinstance(data, dict):
                    response_keys = list(data.keys())
                else:
                    response_keys = list(capture.response_json.keys())
            body = capture.request_json if capture.request_json is not None else capture.request_body
            if body is not None:
                body = redact.redact_obj(body)
            endpoint = {
                "name": name,
                "method": method,
                "path": parsed.path or "/",
                "url": redact.redact_url(capture.url),
                "query": query,
                "headers": headers,
                "operationName": operation,
                "requestBody": body,
                "responseKeys": response_keys,
                "calls": 0,
                "status": capture.status,
            }
            endpoint_map[name] = endpoint
        endpoint["calls"] += 1
        if not endpoint.get("query") and query:
            endpoint["query"] = query
        if not endpoint.get("headers") and headers:
            endpoint["headers"] = headers

    endpoints = list(endpoint_map.values())
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    api_doc = {
        "generatedBy": f"cdp_toolkit {__version__}",
        "baseUrl": base_url,
        "site": base_url,
        "endpointCount": len(endpoints),
        "endpoints": endpoints,
    }
    (out / "api.json").write_text(json.dumps(api_doc, ensure_ascii=False, indent=2), encoding="utf-8")
    secrets_doc = {"headers": secrets_headers, "query": secrets_query}
    (out / "secrets.template.json").write_text(
        json.dumps(secrets_doc, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    lines: list[str] = [
        "#!/usr/bin/env python3",
        '"""Generated by cdp_toolkit.export_client. Stdlib only."""',
        "from __future__ import annotations",
        "",
        "import json",
        "import urllib.parse",
        "import urllib.request",
        "from pathlib import Path",
        "",
        f"BASE_URL = {base_url!r}",
        "",
        f"ENDPOINTS = {({e['name']: {k: e[k] for k in ('method', 'path', 'query', 'headers', 'operationName', 'requestBody')} for e in endpoints})!r}",
        "",
        "_SECRETS_PATH = Path(__file__).with_name('secrets.json')",
        "",
        "",
        "def _load_secrets():",
        "    try:",
        "        return json.loads(_SECRETS_PATH.read_text(encoding='utf-8'))",
        "    except (OSError, json.JSONDecodeError):",
        "        return {}",
        "",
        "",
        "def call(name, *, query_params=None, body=None, headers=None, timeout=20):",
        "    ep = ENDPOINTS[name]",
        "    params = dict(ep.get('query') or {})",
        "    params.update(query_params or {})",
        "    secrets = _load_secrets()",
        "    for key, value in (secrets.get('query') or {}).items():",
        "        if key in params and params[key] == '[REDACTED]':",
        "            params[key] = value",
        "    url = BASE_URL.rstrip('/') + ep['path']",
        "    pairs = [(k, v) for k, v in params.items() if v is not None and v != '[REDACTED]']",
        "    if pairs:",
        "        url += '?' + urllib.parse.urlencode(pairs, doseq=True)",
        "    merged_headers = dict(ep.get('headers') or {})",
        "    merged_headers.update(headers or {})",
        "    for key, value in (secrets.get('headers') or {}).items():",
        "        if merged_headers.get(key) == '[REDACTED]' or key not in merged_headers:",
        "            merged_headers[key] = value",
        "    data = None",
        "    if body is not None:",
        "        if isinstance(body, (dict, list)):",
        "            data = json.dumps(body).encode('utf-8')",
        "        else:",
        "            data = str(body).encode('utf-8')",
        "        merged_headers.setdefault('Content-Type', 'application/json')",
        "    req = urllib.request.Request(url, data=data, headers=merged_headers, method=ep['method'])",
        "    with urllib.request.urlopen(req, timeout=timeout) as resp:",
        "        raw = resp.read()",
        "        if not raw:",
        "            return None",
        "        text = raw.decode('utf-8', errors='replace')",
        "        ctype = resp.headers.get('content-type', '')",
        "        return json.loads(text) if 'json' in ctype or text.lstrip().startswith(('{', '[')) else text",
        "",
        "",
        "def list_endpoints():",
        "    return sorted(ENDPOINTS)",
        "",
    ]
    for ep in endpoints:
        fn_name = ep["name"]
        params = ["query_params=None", "headers=None", "timeout=20"]
        body_expr = "None"
        if ep["operationName"]:
            params.insert(0, "query=None")
            params.insert(1, "variables=None")
            body_expr = (
                "{'operationName': "
                + repr(ep["operationName"])
                + ", 'query': query or "
                + repr((ep.get("requestBody") or {}).get("query", "") if isinstance(ep.get("requestBody"), dict) else "")
                + ", 'variables': variables or {}}"
            )
        elif ep["requestBody"] is not None:
            params.insert(0, "body=None")
            body_expr = "body if body is not None else " + repr(ep["requestBody"])
        signature = ", ".join(["*"] + params)
        lines.append(f"def {fn_name}({signature}):")
        lines.append(f"    return call({fn_name!r}, body={body_expr}, query_params=query_params, headers=headers, timeout=timeout)")
        lines.append("")
        lines.append("")
    lines.extend(
        [
            "if __name__ == '__main__':",
            "    import sys",
            "    if len(sys.argv) < 2 or sys.argv[1] == '--list':",
            "        print('\\n'.join(list_endpoints()))",
            "        raise SystemExit(0)",
            "    endpoint = sys.argv[1]",
            "    if endpoint not in ENDPOINTS:",
            "        raise SystemExit(f'unknown endpoint: {endpoint}')",
            "    print(json.dumps(call(endpoint), ensure_ascii=False, indent=2))",
        ]
    )
    client_path = out / "client.py"
    client_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return {
        "out_dir": str(out),
        "base_url": base_url,
        "endpoint_count": len(endpoints),
        "endpoints": [e["name"] for e in endpoints],
        "api_json": str(out / "api.json"),
        "client_py": str(client_path),
        "secrets_template": str(out / "secrets.template.json"),
    }


# ---------------------------------------------------------------------------
# MCP stdio server
# ---------------------------------------------------------------------------


def _mcp_tools() -> list[dict[str, Any]]:
    def schema(properties: dict[str, Any], required: list[str] | None = None) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": properties,
            "required": required or [],
            "additionalProperties": False,
        }

    return [
        {
            "name": "capture_page",
            "description": "Capture a page from document_start via CDP: HAR, response bodies, GraphQL SDL, records, and script sources.",
            "inputSchema": schema(
                {
                    "url": {"type": "string"},
                    "out_dir": {"type": "string"},
                    "wait_ms": {"type": "integer", "default": 1500},
                    "cdp_url": {"type": "string"},
                    "headless": {"type": "boolean", "default": True},
                    "save_sources": {"type": "boolean", "default": True},
                },
                ["url", "out_dir"],
            ),
        },
        {
            "name": "list_pages",
            "description": "List page targets exposed by a CDP endpoint.",
            "inputSchema": schema({"cdp_url": {"type": "string"}}, ["cdp_url"]),
        },
        {
            "name": "search_sources",
            "description": "Search live page script sources and return line/column matches with snippets.",
            "inputSchema": schema(
                {
                    "cdp_url": {"type": "string"},
                    "query": {"type": "string"},
                    "regex": {"type": "boolean", "default": False},
                    "match_case": {"type": "boolean", "default": False},
                    "include_vendor": {"type": "boolean", "default": False},
                    "url_filter": {"type": "string"},
                    "max_results": {"type": "integer", "default": 30},
                    "target_url": {"type": "string"},
                },
                ["cdp_url", "query"],
            ),
        },
        {
            "name": "get_source_window",
            "description": "Return a numbered source window around a line in a live page script.",
            "inputSchema": schema(
                {
                    "cdp_url": {"type": "string"},
                    "url": {"type": "string"},
                    "line": {"type": "integer"},
                    "col": {"type": "integer"},
                    "before": {"type": "integer", "default": 10},
                    "after": {"type": "integer", "default": 30},
                    "max_line_chars": {"type": "integer", "default": 300},
                    "target_url": {"type": "string"},
                },
                ["cdp_url", "url", "line"],
            ),
        },
        {
            "name": "snapshot_page",
            "description": "Inventory the live page: forms, links, scripts, storage, resources.",
            "inputSchema": schema(
                {"cdp_url": {"type": "string"}, "target_url": {"type": "string"}},
                ["cdp_url"],
            ),
        },
        {
            "name": "run_hook",
            "description": "Set a breakpoint hook on a function expression, run a trigger, and capture arguments/return value without monkeypatching.",
            "inputSchema": schema(
                {
                    "cdp_url": {"type": "string"},
                    "expression": {"type": "string"},
                    "trigger": {"type": "string"},
                    "capture_return": {"type": "boolean", "default": False},
                    "timeout": {"type": "number", "default": 10},
                    "target_url": {"type": "string"},
                },
                ["cdp_url", "expression"],
            ),
        },
        {
            "name": "export_client",
            "description": "Generate api.json + stdlib client.py from a HAR or capture file.",
            "inputSchema": schema(
                {
                    "har_path": {"type": "string"},
                    "out_dir": {"type": "string"},
                    "site": {"type": "string"},
                },
                ["har_path", "out_dir"],
            ),
        },
        {
            "name": "extract_records",
            "description": "Extract a record array from HAR/JSONL/ghostwire/mcp-chrome captures and verify counts.",
            "inputSchema": schema(
                {
                    "path": {"type": "string"},
                    "operation": {"type": "string"},
                    "array_path": {"type": "string"},
                    "expect": {"type": "integer"},
                    "id_field": {"type": "string"},
                },
                ["path"],
            ),
        },
        {
            "name": "graphql_sdl",
            "description": "Infer GraphQL SDL deterministically from captured operations and responses.",
            "inputSchema": schema(
                {
                    "paths": {"type": "array", "items": {"type": "string"}},
                    "operation": {"type": "string"},
                },
                ["paths"],
            ),
        },
    ]


def _mcp_call(name: str, args: dict[str, Any], default_cdp: str | None) -> Any:
    if name == "capture_page":
        return capture_page(
            args["url"],
            args["out_dir"],
            cdp_url=args.get("cdp_url"),
            headless=bool(args.get("headless", True)),
            wait_ms=int(args.get("wait_ms", 1500)),
            save_sources=bool(args.get("save_sources", True)),
        )
    if name == "list_pages":
        cdp_url = args.get("cdp_url") or default_cdp
        if not cdp_url:
            raise ValueError("cdp_url is required (or start the server with --cdp)")
        return list_pages(cdp_url)
    if name in {"search_sources", "get_source_window", "snapshot_page", "run_hook"}:
        cdp_url = args.get("cdp_url") or default_cdp
        if not cdp_url:
            raise ValueError("cdp_url is required (or start the server with --cdp)")
    if name == "search_sources":
        return search_sources(
            cdp_url,
            args["query"],
            regex=bool(args.get("regex", False)),
            match_case=bool(args.get("match_case", False)),
            include_vendor=bool(args.get("include_vendor", False)),
            url_filter=args.get("url_filter"),
            max_results=int(args.get("max_results", 30)),
            target_url=args.get("target_url"),
        )
    if name == "get_source_window":
        return get_source_window(
            cdp_url,
            args["url"],
            int(args["line"]),
            col=args.get("col"),
            before=int(args.get("before", 10)),
            after=int(args.get("after", 30)),
            max_line_chars=int(args.get("max_line_chars", 300)),
            target_url=args.get("target_url"),
        )
    if name == "snapshot_page":
        return snapshot_page(cdp_url, target_url=args.get("target_url"))
    if name == "run_hook":
        return run_hook(
            cdp_url,
            args["expression"],
            trigger=args.get("trigger"),
            capture_return=bool(args.get("capture_return", False)),
            timeout=float(args.get("timeout", 10)),
            target_url=args.get("target_url"),
        )
    if name == "export_client":
        return export_client(args["har_path"], args["out_dir"], site=args.get("site"))
    if name == "extract_records":
        captures = extract_network.load_captures(args["path"])
        summary, rows = extract_network.extract_records(
            captures,
            operation=args.get("operation"),
            array_path=args.get("array_path"),
            id_field=args.get("id_field"),
            expect=args.get("expect"),
        )
        return {"summary": summary, "rows": rows}
    if name == "graphql_sdl":
        captures = []
        for path in args["paths"]:
            captures.extend(extract_network.load_captures(path))
        sdl, summary = graphql_sdl.build_sdl(captures, operation_filter=args.get("operation"))
        return {"summary": summary, "sdl": sdl}
    raise ValueError(f"unknown tool: {name}")


def _mcp_send(message: dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(message, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def serve_mcp(default_cdp: str | None = None) -> int:
    """Run a newline-delimited JSON-RPC MCP server on stdin/stdout."""
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            request = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(request, dict):
            continue
        method = request.get("method")
        request_id = request.get("id")
        is_notification = "id" not in request
        params = request.get("params") if isinstance(request.get("params"), dict) else {}
        try:
            if method == "initialize":
                result: Any = {
                    "protocolVersion": params.get("protocolVersion") or MCP_PROTOCOL_VERSION,
                    "capabilities": {"tools": {"listChanged": False}},
                    "serverInfo": {
                        "name": "api-reverse-engineering-toolkit",
                        "version": __version__,
                    },
                }
            elif method == "notifications/initialized":
                continue
            elif method == "ping":
                result = {}
            elif method == "tools/list":
                result = {"tools": _mcp_tools()}
            elif method == "tools/call":
                tool_name = params.get("name")
                arguments = params.get("arguments") if isinstance(params.get("arguments"), dict) else {}
                if not isinstance(tool_name, str):
                    raise ValueError("tools/call requires a tool name")
                try:
                    value = _mcp_call(tool_name, arguments, default_cdp)
                    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, indent=2)
                    result = {"content": [{"type": "text", "text": text}], "isError": False}
                except Exception as exc:
                    result = {
                        "content": [{"type": "text", "text": f"{type(exc).__name__}: {exc}"}],
                        "isError": True,
                    }
            elif method == "shutdown":
                result = None
            elif method == "exit":
                return 0
            else:
                if is_notification:
                    continue
                _mcp_send({"jsonrpc": "2.0", "id": request_id, "error": {"code": -32601, "message": f"method not found: {method}"}})
                continue
            if not is_notification:
                _mcp_send({"jsonrpc": "2.0", "id": request_id, "result": result})
        except Exception as exc:
            if not is_notification:
                _mcp_send(
                    {
                        "jsonrpc": "2.0",
                        "id": request_id,
                        "error": {"code": -32603, "message": f"{type(exc).__name__}: {exc}"},
                    }
                )
    return 0


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Unified stdlib CDP reverse-engineering toolkit (capture, source search, hooks, snapshot, client export, MCP)."
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("capture", help="Capture a page via CDP into HAR + artifacts.")
    p.add_argument("url")
    p.add_argument("out_dir")
    p.add_argument("--cdp", help="Attach to this CDP endpoint instead of launching Chrome.")
    p.add_argument("--chrome", help="Chrome/Chromium binary path.")
    p.add_argument("--wait-ms", type=int, default=1500)
    p.add_argument("--timeout", type=float, default=30.0)
    p.add_argument("--no-sources", action="store_true")
    p.add_argument("--no-headless", action="store_true")
    p.add_argument("--reuse-page", action="store_true")
    p.add_argument("--target-url")

    p = sub.add_parser("list-pages", help="List page targets at a CDP endpoint.")
    p.add_argument("--cdp", required=True)

    p = sub.add_parser("search-sources", help="Search live script sources.")
    p.add_argument("query")
    p.add_argument("--cdp", required=True)
    p.add_argument("--regex", action="store_true")
    p.add_argument("--match-case", action="store_true")
    p.add_argument("--include-vendor", action="store_true")
    p.add_argument("--url-filter")
    p.add_argument("--max-results", type=int, default=30)
    p.add_argument("--target-url")

    p = sub.add_parser("get-source-window", help="Show a numbered source window.")
    p.add_argument("--cdp", required=True)
    p.add_argument("--url", required=True)
    p.add_argument("--line", type=int, required=True)
    p.add_argument("--col", type=int)
    p.add_argument("--before", type=int, default=10)
    p.add_argument("--after", type=int, default=30)
    p.add_argument("--max-line-chars", type=int, default=300)
    p.add_argument("--target-url")

    p = sub.add_parser("snapshot", help="Inventory forms/links/scripts/storage/resources.")
    p.add_argument("--cdp", required=True)
    p.add_argument("--target-url")

    p = sub.add_parser("hook", help="Breakpoint-hook a function expression.")
    p.add_argument("expression")
    p.add_argument("--cdp", required=True)
    p.add_argument("--trigger")
    p.add_argument("--capture-return", action="store_true")
    p.add_argument("--timeout", type=float, default=10.0)
    p.add_argument("--target-url")

    p = sub.add_parser("export-client", help="Generate api.json + client.py from a HAR/capture.")
    p.add_argument("har_path")
    p.add_argument("out_dir")
    p.add_argument("--site")

    p = sub.add_parser("mcp", help="Run MCP stdio server.")
    p.add_argument("--cdp", help="Default CDP endpoint for browser tools.")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    try:
        if args.command == "capture":
            result = capture_page(
                args.url,
                args.out_dir,
                cdp_url=args.cdp,
                chrome_path=args.chrome,
                headless=not args.no_headless,
                wait_ms=args.wait_ms,
                timeout=args.timeout,
                save_sources=not args.no_sources,
                reuse_page=args.reuse_page,
                target_url=args.target_url,
            )
            print(json.dumps(result, ensure_ascii=False, indent=2))
            return 0
        if args.command == "list-pages":
            print(json.dumps(list_pages(args.cdp), ensure_ascii=False, indent=2))
            return 0
        if args.command == "search-sources":
            result = search_sources(
                args.cdp,
                args.query,
                regex=args.regex,
                match_case=args.match_case,
                include_vendor=args.include_vendor,
                url_filter=args.url_filter,
                max_results=args.max_results,
                target_url=args.target_url,
            )
            print(json.dumps(result, ensure_ascii=False, indent=2))
            return 0
        if args.command == "get-source-window":
            result = get_source_window(
                args.cdp,
                args.url,
                args.line,
                col=args.col,
                before=args.before,
                after=args.after,
                max_line_chars=args.max_line_chars,
                target_url=args.target_url,
            )
            print(result["window"])
            return 0
        if args.command == "snapshot":
            print(json.dumps(snapshot_page(args.cdp, target_url=args.target_url), ensure_ascii=False, indent=2))
            return 0
        if args.command == "hook":
            result = run_hook(
                args.cdp,
                args.expression,
                trigger=args.trigger,
                capture_return=args.capture_return,
                timeout=args.timeout,
                target_url=args.target_url,
            )
            print(json.dumps(result, ensure_ascii=False, indent=2))
            return 0
        if args.command == "export-client":
            result = export_client(args.har_path, args.out_dir, site=args.site)
            print(json.dumps(result, ensure_ascii=False, indent=2))
            return 0
        if args.command == "mcp":
            return serve_mcp(args.cdp)
    except Exception as exc:
        print(f"error: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
