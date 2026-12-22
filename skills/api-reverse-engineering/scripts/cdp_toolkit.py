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
import importlib.util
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

import capture_coverage as coverage
import known_before
import capture_tools
import extract_network
import graphql_sdl
import redact

__version__ = "1.2.0"
MCP_PROTOCOL_VERSION = "2025-03-26"
# Keep in sync with TAB_LEASE_MS in src/utils/tabControl.ts.
TAB_LEASE_MS = 15 * 60 * 1000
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


def _tab_state(cdp_url: str, target_id: str) -> dict[str, Any]:
    """Read the state chrome-devtools-mcp --sharedBrowser keeps for a tab."""
    root = os.environ.get("CHROME_DEVTOOLS_MCP_TAB_STATE_DIR")
    base = Path(root) if root else Path.home() / ".cache/chrome-devtools-mcp/tabs"
    if not base.is_dir():
        return {}
    version = _http_json(cdp_url.rstrip("/") + "/json/version") or {}
    browser_id = str(version.get("webSocketDebuggerUrl") or "").rsplit("/", 1)[-1]
    path = base / Path(browser_id).name / f"{Path(target_id).name}.json"
    if not browser_id or not path.exists():
        return {}
    state = json.loads(path.read_text(encoding="utf-8"))
    return state if isinstance(state, dict) else {}


def _ancestor_pids() -> set[int]:
    listing = subprocess.run(
        ["ps", "-axo", "pid=,ppid="], capture_output=True, text=True, check=False
    ).stdout
    parents = {int(pid): int(ppid) for pid, ppid in (line.split() for line in listing.splitlines())}
    found: set[int] = set()
    pid = os.getpid()
    while pid > 1 and pid not in found:
        found.add(pid)
        pid = parents.get(pid, 0)
    return found


def tab_refusal(cdp_url: str, target_id: str) -> str | None:
    """Why this process must leave a tab alone, or None if it may use it."""
    state = _tab_state(cdp_url, target_id)
    hold = state.get("hold")
    if hold:
        return f"the user has control of this tab ({hold.get('reason')}); wait until they give it back"
    owner = state.get("owner") or {}
    if not owner or time.time() * 1000 - owner.get("lastUsed", 0) > TAB_LEASE_MS:
        return None
    try:
        os.kill(owner["pid"], 0)
    except ProcessLookupError:
        return None
    except PermissionError:
        pass
    # The MCP server and this script can belong to the same agent.
    if owner.get("agentPid") in _ancestor_pids():
        return None
    return f"another agent (process {owner['pid']}) is using this tab"


def connect_page(
    cdp_url: str,
    *,
    target_url: str | None = None,
    create_if_missing: bool = True,
    reuse_page: bool = True,
) -> tuple[CDPClient, dict[str, Any], bool]:
    """Return ``(client, target, created)`` for a page target."""
    if cdp_url.startswith("ws://") or cdp_url.startswith("wss://"):
        parts = urllib.parse.urlsplit(cdp_url)
        if parts.path.startswith("/devtools/page/"):
            http_base = f"{'https' if parts.scheme == 'wss' else 'http'}://{parts.netloc}"
            refusal = tab_refusal(http_base, parts.path.rsplit("/", 1)[-1])
            if refusal:
                raise CDPError(refusal)
        return CDPClient(cdp_url), {"id": "direct", "url": "", "webSocketDebuggerUrl": cdp_url}, False
    if not reuse_page:
        target = create_page(cdp_url)
        return CDPClient(target["webSocketDebuggerUrl"]), target, True
    pages = list_pages(cdp_url)
    if target_url:
        pages = [p for p in pages if target_url in (p.get("url") or "")]
        if not pages:
            raise CDPError(f"no page matching {target_url!r} at {cdp_url}")
    refusal = None
    for target in pages:
        refusal = tab_refusal(cdp_url, str(target["id"]))
        if refusal is None:
            return CDPClient(target["webSocketDebuggerUrl"]), target, False
    if target_url and refusal:
        raise CDPError(f"cannot use the page matching {target_url!r}: {refusal}")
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


_SESSION_COOKIE_NAMES = frozenset({"ses", "session", "sessionid", "sid", "sessiontoken"})


def load_storage_state(
    source: str | Path | list[Any] | dict[str, Any] | None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Load Playwright storage state or a cookie list into CDP-ready pieces.

    Returns ``(cookies, origins)`` where ``origins`` is a list of
    ``{"origin": str, "localStorage": [{"name": str, "value": str}, ...]}``.
    """
    if source is None:
        return [], []
    if isinstance(source, (str, Path)):
        path = Path(source)
        try:
            doc = json.loads(path.read_text(encoding="utf-8"))
        except OSError as exc:
            raise ValueError(f"cannot read storage state {path}: {exc}") from exc
        except json.JSONDecodeError as exc:
            raise ValueError(f"invalid storage state JSON {path}: {exc}") from exc
    else:
        doc = source
    if isinstance(doc, list):
        raw_cookies, raw_origins = doc, []
    elif isinstance(doc, dict) and "cookies" in doc:
        raw_cookies = doc.get("cookies") or []
        raw_origins = doc.get("origins") or []
    elif isinstance(doc, dict) and "name" in doc and "value" in doc:
        raw_cookies, raw_origins = [doc], []
    else:
        raise ValueError("storage state must be a Playwright state object, cookie list, or single cookie")
    if not isinstance(raw_cookies, list):
        raise ValueError("storage state cookies must be a list")
    if not isinstance(raw_origins, list):
        raise ValueError("storage state origins must be a list")

    cookies: list[dict[str, Any]] = []
    for raw in raw_cookies:
        if not isinstance(raw, dict):
            continue
        name = raw.get("name")
        value = raw.get("value")
        if not isinstance(name, str) or value is None:
            continue
        cookie: dict[str, Any] = {"name": name, "value": str(value)}
        if raw.get("url"):
            cookie["url"] = str(raw["url"])
        else:
            domain = raw.get("domain")
            if not isinstance(domain, str) or not domain:
                continue
            cookie["domain"] = domain
            cookie["path"] = str(raw.get("path") or "/")
        for key in ("secure", "httpOnly"):
            if isinstance(raw.get(key), bool):
                cookie[key] = raw[key]
        same_site = raw.get("sameSite")
        if isinstance(same_site, str) and same_site in {"Strict", "Lax", "None"}:
            cookie["sameSite"] = same_site
        expires = raw.get("expires", raw.get("expirationDate"))
        if isinstance(expires, (int, float)) and not isinstance(expires, bool) and expires > 0:
            cookie["expires"] = float(expires)
        cookies.append(cookie)

    origins: list[dict[str, Any]] = []
    for raw in raw_origins:
        if not isinstance(raw, dict) or not isinstance(raw.get("origin"), str):
            continue
        items: list[dict[str, str]] = []
        local_storage = raw.get("localStorage")
        if isinstance(local_storage, dict):
            local_storage = [{"name": k, "value": v} for k, v in local_storage.items()]
        if isinstance(local_storage, list):
            for item in local_storage:
                if isinstance(item, dict) and isinstance(item.get("name"), str) and item.get("value") is not None:
                    items.append({"name": item["name"], "value": str(item["value"])})
        origins.append({"origin": raw["origin"], "localStorage": items})
    return cookies, origins


def _storage_state_script(origins: list[dict[str, Any]]) -> str | None:
    payload: dict[str, list[list[str]]] = {}
    for origin in origins:
        items = origin.get("localStorage")
        if not isinstance(items, list) or not items:
            continue
        payload[str(origin["origin"])] = [
            [str(item.get("name")), str(item.get("value"))]
            for item in items
            if isinstance(item, dict) and item.get("name") is not None
        ]
    if not payload:
        return None
    return (
        "(function () { var states = "
        + json.dumps(payload, ensure_ascii=False)
        + "; try { var items = states[location.origin]; if (items) { for (var i = 0; i < items.length; i++) localStorage.setItem(items[i][0], items[i][1]); } } catch (e) {} })();"
    )


def _apply_storage_state(client: CDPClient, state: Any) -> tuple[int, int]:
    cookies, origins = load_storage_state(state)
    if cookies:
        client.send("Network.setCookies", {"cookies": cookies})
    script = _storage_state_script(origins)
    if script:
        client.send("Page.addScriptToEvaluateOnNewDocument", {"source": script})
    return len(cookies), len(origins)


def _capture_storage_state(client: CDPClient) -> dict[str, Any]:
    try:
        cookies = client.send("Network.getAllCookies").get("cookies") or []
    except CDPError:
        cookies = []
    clean_cookies = []
    for cookie in cookies:
        if not isinstance(cookie, dict):
            continue
        item = {
            "name": cookie.get("name"),
            "value": cookie.get("value"),
            "domain": cookie.get("domain"),
            "path": cookie.get("path") or "/",
            "expires": cookie.get("expires", -1),
            "httpOnly": bool(cookie.get("httpOnly")),
            "secure": bool(cookie.get("secure")),
        }
        if cookie.get("sameSite") in {"Strict", "Lax", "None"}:
            item["sameSite"] = cookie["sameSite"]
        if item["name"] is not None and item["value"] is not None:
            clean_cookies.append(item)
    origins: list[dict[str, Any]] = []
    try:
        local = client.evaluate(
            "(() => { try { return {origin: location.origin, items: Object.entries(localStorage)}; } catch (e) { return null; } })()"
        )
    except CDPError:
        local = None
    if isinstance(local, dict) and isinstance(local.get("items"), list):
        origins.append(
            {
                "origin": local.get("origin") or "",
                "localStorage": [
                    {"name": str(pair[0]), "value": str(pair[1])}
                    for pair in local["items"]
                    if isinstance(pair, list) and len(pair) == 2
                ],
            }
        )
    return {"cookies": clean_cookies, "origins": origins}


def _entry_operation_name(entry: dict[str, Any]) -> str | None:
    post_data = entry.get("postData")
    if not isinstance(post_data, str):
        request = entry.get("request")
        if isinstance(request, dict):
            post_data = request.get("postData")
    if not isinstance(post_data, str) or not post_data.strip():
        return None
    try:
        payload = json.loads(post_data)
    except json.JSONDecodeError:
        return None
    if isinstance(payload, dict) and isinstance(payload.get("operationName"), str):
        return payload["operationName"] or None
    return None


def _session_tokens(entries: dict[str, dict[str, Any]]) -> dict[str, Any]:
    values: set[str] = set()
    names: set[str] = set()

    def scan_query(url: str) -> None:
        try:
            query = urllib.parse.urlsplit(url).query
        except ValueError:
            return
        for key, value in urllib.parse.parse_qsl(query, keep_blank_values=True):
            norm = re.sub(r"[^a-z0-9]", "", key.lower())
            if norm in _SESSION_COOKIE_NAMES and value:
                names.add(norm)
                values.add(value)

    def scan_cookie_header(value: str) -> None:
        for part in value.split(";"):
            if "=" not in part:
                continue
            key, raw = part.split("=", 1)
            norm = re.sub(r"[^a-z0-9]", "", key.strip().lower())
            if norm in _SESSION_COOKIE_NAMES and raw.strip():
                names.add(norm)
                values.add(raw.strip())

    for entry in entries.values():
        scan_query(str(entry.get("url") or ""))
        for key, value in (entry.get("headers") or {}).items():
            if str(key).lower() == "cookie":
                scan_cookie_header(str(value))
        for key, value in (entry.get("responseHeaders") or {}).items():
            if str(key).lower() == "set-cookie":
                scan_cookie_header(str(value))
    return {
        "cookie_names": sorted(names),
        "distinct_tokens": len(values),
        "rotated": len(values) > 1,
    }


def _write_private(path: Path, text: str) -> None:
    """Write a file that holds credentials so that only the user can read it."""
    path.unlink(missing_ok=True)
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w", encoding="utf-8") as handle:
        handle.write(text)


def _redact_har_doc(doc: dict[str, Any]) -> dict[str, Any]:
    out = json.loads(json.dumps(doc, ensure_ascii=False))
    entries = out.get("log", {}).get("entries") if isinstance(out.get("log"), dict) else None
    if isinstance(entries, list):
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            for side in ("request", "response"):
                obj = entry.get(side)
                if not isinstance(obj, dict):
                    continue
                if isinstance(obj.get("url"), str):
                    obj["url"] = redact.redact_url(obj["url"])
                headers = obj.get("headers")
                if isinstance(headers, list):
                    for header in headers:
                        if not isinstance(header, dict):
                            continue
                        name = str(header.get("name") or "")
                        if redact.is_sensitive_key(name):
                            header["value"] = redact.REDACTED
                        elif isinstance(header.get("value"), str):
                            header["value"] = redact.redact_string(header["value"])
                if side == "request":
                    query_string = obj.get("queryString")
                    if isinstance(query_string, list):
                        for item in query_string:
                            if isinstance(item, dict) and redact.is_sensitive_key(str(item.get("name") or "")):
                                item["value"] = redact.REDACTED
                    post_data = obj.get("postData")
                    if isinstance(post_data, dict) and isinstance(post_data.get("text"), str):
                        post_data["text"] = redact.redact_text(post_data["text"])
                else:
                    content = obj.get("content")
                    if isinstance(content, dict) and isinstance(content.get("text"), str):
                        content["text"] = redact.redact_text(content["text"])
    return redact.redact_obj(out)


def _redact_storage_state(state: dict[str, Any]) -> dict[str, Any]:
    out = json.loads(json.dumps(state, ensure_ascii=False))
    for cookie in out.get("cookies") or []:
        if isinstance(cookie, dict) and "value" in cookie:
            cookie["value"] = redact.REDACTED
    for origin in out.get("origins") or []:
        if not isinstance(origin, dict):
            continue
        items = origin.get("localStorage")
        if isinstance(items, list):
            for item in items:
                if not isinstance(item, dict):
                    continue
                if redact.is_sensitive_key(str(item.get("name") or "")):
                    item["value"] = redact.REDACTED
    return out


def _redact_capture_doc(doc: dict[str, Any]) -> dict[str, Any]:
    out = json.loads(json.dumps(doc, ensure_ascii=False))
    for request in out.get("requests") or []:
        if not isinstance(request, dict):
            continue
        if isinstance(request.get("url"), str):
            request["url"] = redact.redact_url(request["url"])
        for key in ("requestBody", "responseBody"):
            if isinstance(request.get(key), str):
                request[key] = redact.redact_text(request[key])
    for socket_info in out.get("webSockets") or []:
        if not isinstance(socket_info, dict):
            continue
        for frame in socket_info.get("frames") or []:
            if isinstance(frame, dict) and isinstance(frame.get("payloadData"), str):
                payload = frame["payloadData"]
                if payload.lstrip().startswith(("{", "[")):
                    frame["payloadData"] = redact.redact_text(payload)
                else:
                    frame["payloadData"] = redact.redact_string(payload)
    return redact.redact_obj(out)


def _write_manifest(
    out: Path,
    *,
    kind: str,
    url: str,
    title: str,
    captured_at: str,
    request_count: int,
    duration_ms: float,
    operations: list[str],
    records: dict[str, Any],
    expected: dict[str, int],
    session: dict[str, Any] | None,
    web_sockets: list[dict[str, Any]] | None,
    event_sources: list[dict[str, Any]] | None,
    sources: dict[str, Any] | None,
    verification: dict[str, Any],
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    raw_files = capture_tools.manifest_file_records(out)
    redacted_dir = out / "redacted"
    redacted_files: list[dict[str, Any]] = []
    if redacted_dir.is_dir():
        for path in sorted(redacted_dir.rglob("*")):
            if path.is_file():
                redacted_files.append(capture_tools.file_record(out, path))
    manifest: dict[str, Any] = {
        "schema": capture_tools.MANIFEST_SCHEMA,
        "generatedBy": f"cdp_toolkit {__version__}",
        "kind": kind,
        "capturedAt": captured_at,
        "url": redact.redact_url(url),
        "title": title,
        "requestCount": request_count,
        "durationMs": round(duration_ms, 1),
        "operations": operations,
        "records": records,
        "expected": expected,
        "session": session,
        "webSockets": {
            "count": len(web_sockets or []),
            "frameCount": sum(len(item.get("frames") or []) for item in (web_sockets or [])),
        },
        "eventSources": {
            "count": len(event_sources or []),
            "eventCount": sum(len(item.get("events") or []) for item in (event_sources or [])),
        },
        "sources": sources,
        "verification": verification,
        "rawFiles": raw_files,
        "redactedFiles": redacted_files,
    }
    if extra:
        manifest.update(extra)
    manifest_path = out / "manifest.json"
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    return manifest


# What the page offers but the capture did not use. Links keep no query string,
# because it can hold a session token.
_LINKS_JS = """[...new Set([...document.querySelectorAll('a[href], area[href]')]
  .filter(a => a.origin === location.origin && !a.hasAttribute('download'))
  .map(a => a.origin + a.pathname))]"""
_PAGE_PROBE_JS = """(() => {
  const shown = e => e.checkVisibility ? e.checkVisibility() : !!e.getClientRects().length;
  const name = e => (e.getAttribute('aria-label') || e.innerText || e.name || e.id || e.tagName)
    .trim().replace(/\\s+/g, ' ').slice(0, 60);
  const controls = [];
  const add = (kind, e) => { if (controls.length < 200) controls.push(kind + ': ' + name(e)); };
  document.querySelectorAll('[aria-expanded="false"], details:not([open]) > summary')
    .forEach(e => shown(e) && add('closed menu', e));
  document.querySelectorAll('[role=tab]:not([aria-selected="true"])').forEach(e => shown(e) && add('unopened tab', e));
  document.querySelectorAll('select').forEach(e => shown(e) && e.options.length > 1
    && add('list with ' + e.options.length + ' options', {getAttribute: () => e.getAttribute('aria-label'), name: e.name, id: e.id, tagName: 'select'}));
  document.querySelectorAll('button, a, [role=button]').forEach(e => shown(e)
    && /^(?:(?:show|view|load|see) (?:more|all)|more|next)\\b/i.test(name(e)) && add('more', e));
  return {
    links: ${LINKS},
    controls: [...new Set(controls)],
    passwordField: [...document.querySelectorAll('input[type=password]')].filter(shown).length === 1,
  };
})()""".replace("${LINKS}", _LINKS_JS)
_OPEN_MENUS_JS = """(async () => {
  const links = new Set(), opened = [];
  const collect = () => ${LINKS}.forEach(l => links.add(l));
  const here = location.href;
  const menus = [...document.querySelectorAll('nav, header, [role=navigation], [role=menubar]')]
    .flatMap(e => [...e.querySelectorAll('button[aria-expanded="false"], [role=button][aria-expanded="false"], [role=menuitem][aria-expanded="false"]')])
    .filter((e, i, all) => all.indexOf(e) === i && !e.closest('form') && !(e.tagName === 'A' && e.getAttribute('href')));
  for (const menu of menus.slice(0, 30)) {
    if (location.href !== here) break;
    menu.click();
    await new Promise(r => setTimeout(r, 250));
    collect();
    opened.push((menu.getAttribute('aria-label') || menu.innerText || '').trim().replace(/\\s+/g, ' ').slice(0, 60));
    if (menu.getAttribute('aria-expanded') === 'true') menu.click();
  }
  return {opened, links: [...links]};
})()""".replace("${LINKS}", _LINKS_JS)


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
    storage_state: str | Path | list[Any] | dict[str, Any] | None = None,
    storage_state_out: str | Path | None = None,
    extra_headers: dict[str, str] | None = None,
    wait_for_operation: str | None = None,
    wait_for_operation_timeout: float | None = None,
    expected: dict[str, int] | list[str] | str | None = None,
    strict: bool = False,
    navigate: bool = True,
    action_js: str | None = None,
    open_menus: bool = False,
) -> dict[str, Any]:
    """Capture a page from ``document_start`` and write HAR + artifacts.

    open_menus clicks the closed menus in the page's navigation and keeps the
    links that show up. Nothing else on the page is clicked.
    """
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
        web_sockets: dict[str, dict[str, Any]] = {}
        event_sources: dict[str, dict[str, Any]] = {}
        loaded = threading.Event()
        last_activity = [time.time()]
        expectations = capture_tools.parse_expectations(expected)

        def touch() -> None:
            last_activity[0] = time.time()

        def on_ws_created(params: dict[str, Any]) -> None:
            touch()
            request_id = str(params.get("requestId") or "")
            if request_id:
                web_sockets[request_id] = {
                    "requestId": request_id,
                    "url": params.get("url") or "",
                    "frames": [],
                    "closed": False,
                    "errors": [],
                }

        def on_ws_frame(direction: str) -> Callable[[dict[str, Any]], None]:
            def handler(params: dict[str, Any]) -> None:
                touch()
                request_id = str(params.get("requestId") or "")
                socket_info = web_sockets.setdefault(
                    request_id,
                    {"requestId": request_id, "url": "", "frames": [], "closed": False, "errors": []},
                )
                frame = params.get("response") if isinstance(params.get("response"), dict) else {}
                socket_info["frames"].append(
                    {
                        "direction": direction,
                        "timestamp": params.get("timestamp"),
                        "opcode": frame.get("opcode"),
                        "payloadData": frame.get("payloadData"),
                    }
                )

            return handler

        def on_ws_closed(params: dict[str, Any]) -> None:
            touch()
            request_id = str(params.get("requestId") or "")
            if request_id in web_sockets:
                web_sockets[request_id]["closed"] = True

        def on_ws_error(params: dict[str, Any]) -> None:
            touch()
            request_id = str(params.get("requestId") or "")
            if request_id in web_sockets:
                web_sockets[request_id]["errors"].append(params.get("errorMessage") or "websocket error")

        def on_sse(params: dict[str, Any]) -> None:
            touch()
            request_id = str(params.get("requestId") or "")
            source_info = event_sources.setdefault(
                request_id, {"requestId": request_id, "url": "", "events": []}
            )
            source_info["events"].append(
                {
                    "timestamp": params.get("timestamp"),
                    "eventName": params.get("eventName"),
                    "eventId": params.get("eventId"),
                    "data": params.get("data"),
                }
            )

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
        client.on("Network.webSocketCreated", on_ws_created)
        client.on("Network.webSocketFrameSent", on_ws_frame("sent"))
        client.on("Network.webSocketFrameReceived", on_ws_frame("received"))
        client.on("Network.webSocketClosed", on_ws_closed)
        client.on("Network.webSocketFrameError", on_ws_error)
        client.on("Network.eventSourceMessageReceived", on_sse)
        client.on("Page.loadEventFired", lambda _p: loaded.set())
        client.on("Runtime.exceptionThrown", lambda p: exceptions.append(p))
        if save_sources:
            client.on("Debugger.scriptParsed", on_script)

        client.send("Page.enable")
        client.send("Network.enable", {"maxPostDataSize": 10 * 1024 * 1024})
        client.send("Runtime.enable")
        if save_sources:
            client.send("Debugger.enable")
        if extra_headers:
            client.send("Network.setExtraHTTPHeaders", {"headers": {str(k): str(v) for k, v in extra_headers.items()}})
        applied_cookies = 0
        applied_origins = 0
        if storage_state is not None:
            applied_cookies, applied_origins = _apply_storage_state(client, storage_state)
        action_result: Any = None
        if navigate:
            navigation = client.send("Page.navigate", {"url": url})
            if navigation.get("errorText"):
                raise CDPError(f"navigation failed: {navigation['errorText']}")
            if not loaded.wait(timeout):
                raise CDPError(f"timed out after {timeout:.1f}s waiting for load event")
        if action_js:
            action_result = client.evaluate(
                action_js, await_promise=True, return_by_value=True, timeout=timeout
            )
        if wait_for_operation and action_result is not False:
            op_deadline = time.time() + (
                float(wait_for_operation_timeout)
                if wait_for_operation_timeout is not None
                else min(float(timeout), 10.0)
            )
            found_operation = False
            while time.time() < op_deadline:
                if any(_entry_operation_name(item) == wait_for_operation for item in entries.values()):
                    found_operation = True
                    break
                time.sleep(0.05)
            if not found_operation:
                raise CDPError(f"timed out waiting for operation {wait_for_operation!r}")
        if wait_ms > 0:
            time.sleep(wait_ms / 1000.0)
        idle_deadline = time.time() + 3.0
        while time.time() < idle_deadline and time.time() - last_activity[0] < 0.35:
            time.sleep(0.05)

        opened_menus: list[str] = []
        menu_links: list[str] = []
        if open_menus:
            # Some links are only in the page while their menu is open.
            menus = client.evaluate(_OPEN_MENUS_JS, await_promise=True, return_by_value=True, timeout=timeout)
            if isinstance(menus, dict):
                opened_menus, menu_links = menus.get("opened") or [], menus.get("links") or []
            time.sleep(0.5)
        page_info = client.evaluate("({url: location.href, title: document.title})")
        probe = client.evaluate(_PAGE_PROBE_JS, return_by_value=True)
        probe = probe if isinstance(probe, dict) else {}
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
        captured_at = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
        session_summary = _session_tokens(entries)
        web_socket_list = list(web_sockets.values())
        event_source_list = list(event_sources.values())
        for source_info in event_source_list:
            if not source_info.get("url"):
                entry = entries.get(str(source_info.get("requestId") or ""))
                if isinstance(entry, dict):
                    source_info["url"] = str(entry.get("url") or "")
        page_doc = {
            "requestedUrl": url,
            "signIn": coverage.landed_on_sign_in(url, str(page_info.get("url") or url), bool(probe.get("passwordField"))),
            "links": sorted(set(probe.get("links") or []) | set(menu_links)),
            "openedMenus": opened_menus,
            "controls": probe.get("controls") or [],
        }
        capture_doc = {
            "url": page_info.get("url") or url,
            "title": page_info.get("title") or "",
            "capturedAt": captured_at,
            "page": page_doc,
            "requestCount": len(capture_requests),
            "totalDurationMs": round(total_duration_ms, 3),
            "backend": "cdp",
            "requests": capture_requests,
            "webSockets": web_socket_list,
            "eventSources": event_source_list,
            "session": session_summary,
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
        for op_name in expectations:
            if op_name not in record_summaries:
                record_summaries[op_name] = {
                    "operation": op_name,
                    "record_count": 0,
                    "unique_count": 0,
                    "ok": False,
                    "missing": True,
                }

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

        storage_state_written: str | None = None
        if storage_state_out is not None:
            state = _capture_storage_state(client)
            state_path = Path(storage_state_out)
            state_path.parent.mkdir(parents=True, exist_ok=True)
            _write_private(state_path, json.dumps(state, ensure_ascii=False, indent=2))
            storage_state_written = str(state_path)
            raw_state_path = out / "storage-state.json"
            _write_private(raw_state_path, json.dumps(state, ensure_ascii=False, indent=2))

        # Redacted copies + evidence manifest. A credential in a header can also
        # be written in a script or a response, so its value is removed everywhere.
        known_secrets = redact.secret_values([har_doc, capture_doc, extra_headers or {}])
        if storage_state is not None:
            known_secrets |= redact.secret_values(load_storage_state(storage_state))
        if storage_state_written:
            known_secrets |= redact.secret_values(state)
        secret_pattern = redact.secret_pattern(known_secrets)
        redacted_dir = out / "redacted"
        redacted_dir.mkdir(exist_ok=True)
        (redacted_dir / "capture.json").write_text(
            json.dumps(redact.scrub(_redact_capture_doc(capture_doc), secret_pattern), ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        (redacted_dir / "capture.har").write_text(
            json.dumps(redact.scrub(_redact_har_doc(har_doc), secret_pattern), ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        if gql_summary.get("query_count", 0) > 0:
            (redacted_dir / "schema.graphql").write_text(
                redact.scrub(redact.redact_text(sdl), secret_pattern), encoding="utf-8"
            )
        for op_name, summary in record_summaries.items():
            records_path = summary.get("records_path")
            if not isinstance(records_path, str):
                continue
            src_path = Path(records_path)
            rows = [
                json.loads(line)
                for line in src_path.read_text(encoding="utf-8").splitlines()
                if line.strip()
            ]
            slug = re.sub(r"[^A-Za-z0-9_.-]+", "-", op_name).strip("-") or "operation"
            with (redacted_dir / f"records-{slug}.jsonl").open("w", encoding="utf-8") as handle:
                for row in rows:
                    handle.write(
                        json.dumps(redact.scrub(redact.redact_obj(row), secret_pattern), ensure_ascii=False) + "\n"
                    )
        if storage_state_written:
            state = json.loads((out / "storage-state.json").read_text(encoding="utf-8"))
            (redacted_dir / "storage-state.json").write_text(
                json.dumps(redact.scrub(_redact_storage_state(state), secret_pattern), ensure_ascii=False, indent=2),
                encoding="utf-8",
            )

        checks: list[dict[str, Any]] = []
        if secret_pattern is not None:
            leaking = [
                path.name
                for path in sorted(redacted_dir.iterdir())
                if path.is_file() and secret_pattern.search(path.read_text(encoding="utf-8"))
            ]
            if leaking:
                checks.append(
                    {
                        "name": "redacted_copies",
                        "ok": False,
                        "detail": f"a credential is still in redacted/: {', '.join(leaking)}",
                    }
                )
        actual_counts: dict[str, int] = {}
        for op_name, expected_count in expectations.items():
            summary = record_summaries.get(op_name) or {}
            actual = int(summary.get("record_count") or 0)
            actual_counts[op_name] = actual
            ok = actual == expected_count and not summary.get("missing", False)
            unique = summary.get("unique_count")
            if ok and isinstance(unique, int) and unique != actual:
                ok = False
                detail = f"duplicate records: unique {unique} != count {actual}"
            else:
                detail = "" if ok else f"expected {expected_count}, got {actual}"
            checks.append(
                {
                    "name": f"records:{op_name}",
                    "ok": ok,
                    "expected": expected_count,
                    "actual": actual,
                    "detail": detail,
                }
            )
        if page_doc["signIn"]:
            checks.append(
                {
                    "name": "signed_in",
                    "ok": False,
                    "detail": "the browser ended on a sign-in page, so the requested page was not captured",
                }
            )
        if not checks:
            checks.append({"name": "capture", "ok": True, "detail": f"{len(capture_requests)} requests"})
        verification = {
            "ok": all(check.get("ok") for check in checks),
            "expected": expectations,
            "actual": actual_counts,
            "checks": checks,
        }
        manifest = _write_manifest(
            out,
            kind="capture",
            url=page_info.get("url") or url,
            title=page_info.get("title") or "",
            captured_at=captured_at,
            request_count=len(capture_requests),
            duration_ms=(time.time() - started) * 1000.0,
            operations=operation_names,
            records=record_summaries,
            expected=expectations,
            session=session_summary,
            web_sockets=web_socket_list,
            event_sources=event_source_list,
            sources=source_info,
            verification=verification,
            extra={
                "storageState": storage_state_written,
                "actionResult": action_result,
                "appliedStorageState": {"cookies": applied_cookies, "origins": applied_origins},
            },
        )
        result = {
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
            "session": session_summary,
            "web_sockets": {"count": len(web_socket_list), "frame_count": sum(len(item.get("frames") or []) for item in web_socket_list)},
            "event_sources": {"count": len(event_source_list), "event_count": sum(len(item.get("events") or []) for item in event_source_list)},
            "ok": verification["ok"],
            "sign_in": page_doc["signIn"],
            "verification": verification,
            "manifest": str(out / "manifest.json"),
            "redacted_dir": str(redacted_dir),
            "storage_state_out": storage_state_written,
            "action_result": action_result,
        }
        if strict and not verification["ok"]:
            raise CDPError(f"capture verification failed: {json.dumps(verification, ensure_ascii=False)}")
        return result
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
# Pagination sweep (pagination/filter happy path)
# ---------------------------------------------------------------------------


def _read_jsonl(path: Path) -> list[Any]:
    rows: list[Any] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.strip():
            rows.append(json.loads(line))
    return rows


def _row_key(row: Any, id_field: str | None) -> str:
    if id_field and isinstance(row, dict) and id_field in row:
        return json.dumps(row[id_field], sort_keys=True, ensure_ascii=False)
    return json.dumps(row, sort_keys=True, ensure_ascii=False)


def sweep_capture(
    url: str,
    out_dir: str | Path,
    *,
    step_js: str,
    operation: str | None = None,
    id_field: str | None = None,
    max_pages: int = 10,
    expected_total: int | None = None,
    cdp_url: str | None = None,
    chrome_path: str | None = None,
    headless: bool = True,
    wait_ms: int = 500,
    timeout: float = 30.0,
    wait_for_operation: str | None = None,
    wait_for_operation_timeout: float | None = None,
    storage_state: str | Path | list[Any] | dict[str, Any] | None = None,
    extra_headers: dict[str, str] | None = None,
    stop_on_no_new: bool = True,
) -> dict[str, Any]:
    """Capture page 1, then repeat ``step_js`` and capture until done.

    Rows are read from the per-page ``records-<operation>.jsonl`` files, deduped
    by ``id_field`` (or whole-row JSON), and reconciled against
    ``expected_total`` when supplied.  Every page keeps its own raw capture,
    manifest, and redacted copy.
    """
    if max_pages < 1:
        raise ValueError("max_pages must be >= 1")
    if not step_js:
        raise ValueError("step_js must not be empty")
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    browser: ChromeProcess | None = None
    page: dict[str, Any] | None = None
    active_cdp = cdp_url
    started = time.time()
    try:
        if cdp_url is None:
            browser = launch_chrome(chrome_path=chrome_path, headless=headless)
            active_cdp = browser.cdp_url
        assert active_cdp is not None
        page = create_page(active_cdp, "about:blank")
        page_ws = page["webSocketDebuggerUrl"]
        chosen_operation = operation
        combined: list[Any] = []
        seen_keys: set[str] = set()
        detected_id_field = id_field
        pages: list[dict[str, Any]] = []
        duplicates = 0
        stop_reason = "max_pages"
        for index in range(max_pages):
            page_dir = out / f"page-{index + 1:04d}"
            if index == 0:
                capture = capture_page(
                    url,
                    page_dir,
                    cdp_url=page_ws,
                    headless=headless,
                    wait_ms=wait_ms,
                    timeout=timeout,
                    save_sources=False,
                    storage_state=storage_state,
                    extra_headers=extra_headers,
                    wait_for_operation=wait_for_operation,
                    wait_for_operation_timeout=wait_for_operation_timeout,
                )
            else:
                capture = capture_page(
                    url,
                    page_dir,
                    cdp_url=page_ws,
                    headless=headless,
                    wait_ms=wait_ms,
                    timeout=timeout,
                    save_sources=False,
                    navigate=False,
                    action_js=step_js,
                    extra_headers=extra_headers,
                    wait_for_operation=wait_for_operation,
                    wait_for_operation_timeout=wait_for_operation_timeout,
                )
            if chosen_operation is None:
                candidates = [
                    name
                    for name, summary in (capture.get("records") or {}).items()
                    if isinstance(summary, dict) and summary.get("records_path")
                ]
                if candidates:
                    chosen_operation = candidates[0]
            summary = (capture.get("records") or {}).get(chosen_operation or "") if chosen_operation else None
            rows: list[Any] = []
            if isinstance(summary, dict) and isinstance(summary.get("records_path"), str):
                rows = _read_jsonl(Path(summary["records_path"]))
                if not detected_id_field and isinstance(summary.get("id_field"), str):
                    detected_id_field = summary["id_field"]
            new_rows = 0
            for row in rows:
                key = _row_key(row, detected_id_field)
                if key in seen_keys:
                    duplicates += 1
                    continue
                seen_keys.add(key)
                combined.append(row)
                new_rows += 1
            action_result = capture.get("action_result")
            pages.append(
                {
                    "index": index + 1,
                    "dir": str(page_dir),
                    "record_count": len(rows),
                    "new_rows": new_rows,
                    "duplicates": len(rows) - new_rows,
                    "total_records_fields": (summary or {}).get("total_records_fields", []),
                    "action_result": action_result,
                    "manifest": capture.get("manifest"),
                }
            )
            if action_result is False:
                stop_reason = "action_returned_false"
                break
            if index > 0 and not rows and stop_on_no_new:
                stop_reason = "empty_page"
                break
            if index > 0 and new_rows == 0 and stop_on_no_new:
                stop_reason = "no_new_rows"
                break
            if expected_total is not None and len(combined) >= expected_total:
                stop_reason = "expected_total_reached"
                break
            if index + 1 >= max_pages:
                stop_reason = "max_pages"
        if chosen_operation is None:
            raise CDPError("no operation with a record array was captured")
        slug = re.sub(r"[^A-Za-z0-9_.-]+", "-", chosen_operation).strip("-") or "operation"
        combined_path = out / f"combined-{slug}.jsonl"
        with combined_path.open("w", encoding="utf-8") as handle:
            for row in combined:
                handle.write(json.dumps(row, ensure_ascii=False) + "\n")
        redacted_dir = out / "redacted"
        redacted_dir.mkdir(exist_ok=True)
        known_secrets: set[str] = set()
        for path in out.rglob("capture.har"):
            if path.parent.name != "redacted":
                known_secrets |= redact.secret_values(json.loads(path.read_text(encoding="utf-8")))
        secret_pattern = redact.secret_pattern(known_secrets)
        with (redacted_dir / f"combined-{slug}.jsonl").open("w", encoding="utf-8") as handle:
            for row in combined:
                handle.write(json.dumps(redact.scrub(redact.redact_obj(row), secret_pattern), ensure_ascii=False) + "\n")
        checks: list[dict[str, Any]] = []
        if expected_total is not None:
            checks.append(
                {
                    "name": "expected_total",
                    "ok": len(combined) == expected_total,
                    "expected": expected_total,
                    "actual": len(combined),
                }
            )
        else:
            checks.append({"name": "records_found", "ok": len(combined) > 0, "actual": len(combined)})
        if detected_id_field:
            unique_ids = len({_row_key(row, detected_id_field) for row in combined})
            checks.append(
                {
                    "name": "unique_ids",
                    "ok": unique_ids == len(combined),
                    "unique": unique_ids,
                    "actual": len(combined),
                    "id_field": detected_id_field,
                }
            )
        verification = {
            "ok": all(check.get("ok") for check in checks),
            "expected_total": expected_total,
            "collected": len(combined),
            "unique": len(seen_keys),
            "pages": len(pages),
            "checks": checks,
        }
        manifest = _write_manifest(
            out,
            kind="sweep",
            url=url,
            title="",
            captured_at=datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
            request_count=sum(
                json.loads(Path(item["manifest"]).read_text(encoding="utf-8")).get("requestCount", 0)
                for item in pages
                if item.get("manifest") and Path(item["manifest"]).is_file()
            ),
            duration_ms=(time.time() - started) * 1000.0,
            operations=[chosen_operation],
            records={chosen_operation: {"record_count": len(combined), "unique_count": len(seen_keys)}},
            expected={chosen_operation: expected_total} if expected_total is not None else {},
            session=None,
            web_sockets=None,
            event_sources=None,
            sources=None,
            verification=verification,
            extra={
                "operation": chosen_operation,
                "id_field": detected_id_field,
                "stop_reason": stop_reason,
                "duplicates": duplicates,
                "pages": pages,
                "combined": str(combined_path),
            },
        )
        return {
            "url": redact.redact_url(url),
            "out_dir": str(out),
            "operation": chosen_operation,
            "id_field": detected_id_field,
            "page_count": len(pages),
            "collected": len(combined),
            "duplicates": duplicates,
            "stop_reason": stop_reason,
            "combined": str(combined_path),
            "pages": pages,
            "verification": verification,
            "ok": verification["ok"],
            "manifest": str(out / "manifest.json"),
            "duration_ms": round((time.time() - started) * 1000.0, 1),
        }
    finally:
        if page is not None and active_cdp:
            close_page(active_cdp, page.get("id"))
        if browser is not None:
            browser.close()


# ---------------------------------------------------------------------------
# Resumable URL crawl (reverseloom disk-spooling/resume happy path)
# ---------------------------------------------------------------------------


def _undiscovered(out: Path, tried: list[str], **options: Any) -> list[str]:
    """Pages the captures name that were not tried, with the first URL's parameters."""
    seed = urllib.parse.urlsplit(tried[0])
    try:
        report = coverage.build_coverage([out], removal_test=False, **options)
    except FileNotFoundError:
        return []
    paths = {urllib.parse.urlsplit(item).path for item in tried}
    return [
        urllib.parse.urlunsplit((seed.scheme, seed.netloc, path, seed.query, ""))
        for path in coverage.pages_to_open(report)
        if path not in paths
    ]


def _crawl_coverage(out: Path, **options: Any) -> dict[str, Any]:
    path = out / "coverage.json"
    previous, note = known_before.earlier_report(path, [out])
    try:
        report = coverage.build_coverage([out], previous=previous, **options)
    except FileNotFoundError:
        return {"result": "nothing_captured", "ok": False}
    report["blind_spots"] += [note] if note else []
    _write_private(path, json.dumps(report, ensure_ascii=False, indent=2))
    return {**coverage.summarize(report, 15), "path": str(path)}


def crawl_urls(
    urls: list[str],
    out_dir: str | Path,
    *,
    cdp_url: str | None = None,
    chrome_path: str | None = None,
    headless: bool = True,
    wait_ms: int = 1000,
    timeout: float = 30.0,
    storage_state: str | Path | list[Any] | dict[str, Any] | None = None,
    extra_headers: dict[str, str] | None = None,
    save_sources: bool = False,
    resume: bool = True,
    wait_for_operation: str | None = None,
    discover: int = 0,
    max_pages: int = 50,
    focus: str | None = None,
    skip: str | Path | dict[str, str] | None = None,
    expected: str | Path | list[Any] | dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Capture a list of URLs with a resumable ``crawl-state.json``.

    ok says that every page was captured, not that nothing is missing: read
    coverage for that. discover also opens the pages that the captured ones
    name, for up to that many rounds and max_pages new pages. Pages whose name
    suggests an action are listed, not opened.

    expected lists what should be there according to another source. A copy is
    kept before the first page opens, so later runs are judged by it as well.
    """
    out = Path(out_dir)
    kept = known_before.freeze(out / known_before.FROZEN, expected) if expected is not None else None
    out.mkdir(parents=True, exist_ok=True)
    if kept:
        _write_private(out / known_before.FROZEN, kept)
    state_path = out / "crawl-state.json"
    state: dict[str, Any] = {"schema": "cdp-toolkit-crawl/1", "urls": {}}
    if resume and state_path.is_file():
        try:
            loaded = json.loads(state_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict) and isinstance(loaded.get("urls"), dict):
                state = loaded
        except (OSError, json.JSONDecodeError):
            pass
    unique_urls: list[str] = []
    for item in urls:
        if item and item not in unique_urls:
            unique_urls.append(item)
    browser: ChromeProcess | None = None
    active_cdp = cdp_url
    started = time.time()
    completed: list[str] = []
    skipped: list[str] = []
    failed: list[dict[str, str]] = []
    try:
        if cdp_url is None:
            browser = launch_chrome(chrome_path=chrome_path, headless=headless)
            active_cdp = browser.cdp_url
        assert active_cdp is not None
        index = -1
        rounds = 0
        discovered: list[str] = []
        stop_reason = "not_requested" if discover <= 0 else "round_limit"
        queue_: list[str] = list(unique_urls)
        while True:
            if not queue_:
                if rounds >= discover:
                    break
                queue_ = _undiscovered(out, unique_urls, focus=focus, skip=skip)
                if not queue_:
                    stop_reason = "nothing_new"
                    break
                room = max_pages - len(discovered)
                if len(queue_) > room:
                    stop_reason = "page_limit"
                    queue_ = queue_[:room]
                    discover = 0
                    if not queue_:
                        break
                rounds += 1
                discovered.extend(queue_)
                unique_urls.extend(queue_)
            url = queue_.pop(0)
            index += 1
            existing = state["urls"].get(url)
            if resume and isinstance(existing, dict) and existing.get("status") == "ok":
                page_dir = existing.get("out_dir")
                if isinstance(page_dir, str) and Path(page_dir).is_dir():
                    skipped.append(url)
                    continue
            digest = hashlib.sha1(url.encode("utf-8")).hexdigest()[:8]
            page_dir = out / "pages" / f"{index:03d}-{digest}"
            try:
                capture = capture_page(
                    url,
                    page_dir,
                    cdp_url=active_cdp,
                    headless=headless,
                    wait_ms=wait_ms,
                    timeout=timeout,
                    save_sources=save_sources,
                    storage_state=storage_state,
                    extra_headers=extra_headers,
                    wait_for_operation=wait_for_operation,
                    open_menus=stop_reason != "not_requested",
                )
                if capture.get("sign_in"):
                    raise CDPError("landed on a sign-in page; sign in and run the crawl again")
                state["urls"][url] = {
                    "status": "ok",
                    "out_dir": str(page_dir),
                    "request_count": capture.get("request_count"),
                    "records": {
                        name: summary.get("record_count", 0)
                        for name, summary in (capture.get("records") or {}).items()
                        if isinstance(summary, dict)
                    },
                    "ok": capture.get("ok"),
                    "manifest": capture.get("manifest"),
                    "capturedAt": capture.get("manifest") and json.loads(Path(capture["manifest"]).read_text(encoding="utf-8")).get("capturedAt"),
                }
                completed.append(url)
            except Exception as exc:
                error = f"{type(exc).__name__}: {exc}"
                state["urls"][url] = {"status": "error", "out_dir": str(page_dir), "error": error}
                failed.append({"url": url, "error": error})
            state["updatedAt"] = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
            state_path.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
        report = _crawl_coverage(out, focus=focus, skip=skip, expected=expected)
        checks = [{"name": "urls", "ok": not failed, "total": len(unique_urls), "failed": len(failed)}]
        verification = {"ok": not failed, "checks": checks}
        _write_manifest(
            out,
            kind="crawl",
            url="",
            title="",
            captured_at=datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
            request_count=sum(
                int(item.get("request_count") or 0)
                for item in state["urls"].values()
                if isinstance(item, dict)
            ),
            duration_ms=(time.time() - started) * 1000.0,
            operations=[],
            records={},
            expected={},
            session=None,
            web_sockets=None,
            event_sources=None,
            sources=None,
            verification=verification,
            extra={
                "state": str(state_path),
                "urls": unique_urls,
                "coverage": {key: report.get(key) for key in ("result", "open_count", "counts")},
            },
        )
        return {
            "result": report["result"],
            "coverage": report,
            "discovery": {"rounds": rounds, "opened": discovered, "stopped": stop_reason},
            "out_dir": str(out),
            "state_path": str(state_path),
            "total": len(unique_urls),
            "completed": completed,
            "skipped": skipped,
            "failed": failed,
            "verification": verification,
            "ok": verification["ok"],
            "manifest": str(out / "manifest.json"),
            "duration_ms": round((time.time() - started) * 1000.0, 1),
        }
    finally:
        if browser is not None:
            browser.close()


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


def _load_har_entries(path: Path) -> list[dict[str, Any]]:
    """Request headers and resource type of each HAR entry, in file order."""
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return []
    log_doc = doc.get("log") if isinstance(doc, dict) else None
    entries = log_doc.get("entries") if isinstance(log_doc, dict) else None
    if not isinstance(entries, list):
        return []
    out: list[dict[str, Any]] = []
    for entry in entries:
        entry = entry if isinstance(entry, dict) else {}
        request = entry.get("request") if isinstance(entry.get("request"), dict) else {}
        response = entry.get("response") if isinstance(entry.get("response"), dict) else {}
        content = response.get("content") if isinstance(response.get("content"), dict) else {}
        headers = request.get("headers") if isinstance(request.get("headers"), list) else []
        out.append(
            {
                "headers": {
                    str(h.get("name")): str(h.get("value"))
                    for h in headers
                    if isinstance(h, dict) and h.get("name") is not None
                },
                "resourceType": str(entry.get("_resourceType") or "").lower(),
                "mimeType": str(content.get("mimeType") or "").lower(),
            }
        )
    return out


_STATIC_MIME_RE = re.compile(r"^(?:text/(?:html|css|javascript)|image/|font/|audio/|video/|application/(?:x-)?(?:javascript|font))")
_STATIC_PATH_RE = re.compile(r"\.(?:html?|m?js|css|map|png|jpe?g|gif|svg|webp|avif|ico|woff2?|ttf|otf|mp4|webm)$", re.IGNORECASE)


def _is_api_call(capture: extract_network.Capture, entry: dict[str, Any]) -> bool:
    """Whether a captured request is an API call rather than a page or its files."""
    method = capture.method.upper()
    if method == "OPTIONS" or entry.get("resourceType") in {"websocket", "eventsource"}:
        return False
    if method != "GET" or capture.operation_name or capture.response_json is not None:
        return True
    if entry.get("resourceType") in {"xhr", "fetch"}:
        return True
    if _STATIC_MIME_RE.match(entry.get("mimeType") or ""):
        return False
    return not _STATIC_PATH_RE.search(urllib.parse.urlsplit(capture.url).path)


_CLIENT_TEMPLATE = r'''#!/usr/bin/env python3
"""Generated by cdp_toolkit.export_client. Stdlib only."""
from __future__ import annotations

import json
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

BASE_URL = __BASE_URL__

ENDPOINTS = __ENDPOINTS__

_SECRETS_PATH = Path(__file__).with_name('secrets.json')
_PLACEHOLDERS = ('', 'REPLACE_ME', '[REDACTED]')


class SessionError(RuntimeError):
    """The website did not accept the session or token."""


def _origin(url):
    parts = urllib.parse.urlsplit(url)
    return f'{parts.scheme}://{parts.netloc}'.lower()


class _SameSiteRedirect(urllib.request.HTTPRedirectHandler):
    """Never send the session to another website."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if _origin(newurl) != _origin(BASE_URL):
            raise SessionError(f'Redirected to {_origin(newurl)}, so the session may have ended. Nothing was sent there.')
        return super().redirect_request(req, fp, code, msg, headers, newurl)


_OPENER = urllib.request.build_opener(_SameSiteRedirect)


def _load_secrets():
    try:
        return json.loads(_SECRETS_PATH.read_text(encoding='utf-8'))
    except FileNotFoundError:
        return {}


def _cookie_header(cookies, path):
    base = urllib.parse.urlsplit(BASE_URL)
    host = (base.hostname or '').lower()
    secure = base.scheme == 'https' or host in ('localhost', '127.0.0.1', '::1')
    pairs = []
    for cookie in cookies or []:
        domain = str(cookie.get('domain') or host).lower()
        if domain.startswith('.'):
            matches = host == domain[1:] or host.endswith(domain)
        else:
            matches = host == domain
        scope = cookie.get('path') or '/'
        in_path = path == scope or path.startswith(scope if scope.endswith('/') else scope + '/')
        expires = float(cookie.get('expires') or 0)
        expired = 0 < expires <= time.time()
        if cookie.get('value') in _PLACEHOLDERS or not matches or not in_path or expired:
            continue
        if cookie.get('secure') and not secure:
            continue
        pairs.append(f"{cookie['name']}={cookie['value']}")
    return '; '.join(pairs)


def _body(name, *, query=None, variables=None):
    """The recorded GraphQL request, with the given parts replaced."""
    body = dict(ENDPOINTS[name]['requestBody'])
    if query is not None:
        body['query'] = query
    if variables is not None:
        body['variables'] = variables
    return body


def call(name, *, query_params=None, body=None, headers=None, timeout=20):
    ep = ENDPOINTS[name]
    params = dict(ep.get('query') or {})
    params.update(query_params or {})
    secrets = _load_secrets()
    for key, value in (secrets.get('query') or {}).items():
        if params.get(key) == '[REDACTED]' and value not in _PLACEHOLDERS:
            params[key] = value
    url = BASE_URL.rstrip('/') + ep['path']
    pairs = [(k, v) for k, v in params.items() if v is not None and v != '[REDACTED]']
    if pairs:
        url += '?' + urllib.parse.urlencode(pairs, doseq=True)
    merged = {key.lower(): value for key, value in (ep.get('headers') or {}).items()}
    for key, value in (secrets.get('headers') or {}).items():
        if value not in _PLACEHOLDERS:
            merged[key.lower()] = value
    cookies = _cookie_header(secrets.get('cookies'), ep['path'])
    if cookies:
        merged['cookie'] = cookies
    merged.update({key.lower(): value for key, value in (headers or {}).items()})
    merged = {k: v for k, v in merged.items() if '[REDACTED]' not in v and '%5BREDACTED%5D' not in v}
    data = None
    if body is not None:
        is_json = isinstance(body, (dict, list))
        text = json.dumps(body) if is_json else str(body)
        if '[REDACTED]' in text or '%5BREDACTED%5D' in text:
            raise ValueError(f'{name}: a private value was removed from the recorded body. Pass the full body.')
        data = text.encode('utf-8')
        is_json = is_json or text.lstrip().startswith(('{', '['))
        merged.setdefault('content-type', 'application/json' if is_json else 'application/x-www-form-urlencoded')
    req = urllib.request.Request(url, data=data, headers=merged, method=ep['method'])
    try:
        with _OPENER.open(req, timeout=timeout) as resp:
            raw = resp.read()
            ctype = resp.headers.get('content-type', '')
    except urllib.error.HTTPError as error:
        if error.code not in (401, 403):
            raise
        raise SessionError(
            f"{ep['method']} {ep['path']} returned HTTP {error.code}. The session or token in "
            'secrets.json is missing, expired or not allowed to do this.'
        ) from None
    if not raw:
        return None
    text = raw.decode('utf-8', errors='replace')
    return json.loads(text) if 'json' in ctype or text.lstrip().startswith(('{', '[')) else text


def list_endpoints():
    return sorted(ENDPOINTS)


__FUNCTIONS__
if __name__ == '__main__':
    if len(sys.argv) < 2 or sys.argv[1] == '--list':
        print('\n'.join(list_endpoints()))
        raise SystemExit(0)
    endpoint = sys.argv[1]
    if endpoint not in ENDPOINTS:
        raise SystemExit(f'unknown endpoint: {endpoint}')
    try:
        print(json.dumps(globals()[endpoint](), ensure_ascii=False, indent=2))
    except (SessionError, ValueError) as error:
        raise SystemExit(str(error))
'''


def _session_cookies(storage_state: str | Path | dict[str, Any], base_url: str) -> list[dict[str, Any]]:
    """The cookies in a saved session that a browser would send to *base_url*."""
    host = (urllib.parse.urlsplit(base_url).hostname or "").lower()
    cookies, _origins = load_storage_state(storage_state)
    selected = []
    for cookie in cookies:
        domain = str(cookie.get("domain") or urllib.parse.urlsplit(cookie.get("url", "")).hostname or "").lower()
        if host == domain.lstrip(".") or (domain.startswith(".") and host.endswith(domain)):
            selected.append(cookie)
    return selected


def export_client(
    har_path: str | Path,
    out_dir: str | Path,
    *,
    site: str | None = None,
    with_session: str | Path | None = None,
) -> dict[str, Any]:
    """Turn a HAR/capture into ``api.json`` + stdlib ``client.py``.

    With *with_session* (a saved storage state), ``secrets.json`` is also
    written, holding this site's cookies and the captured header and query
    credentials, so that the client works on a signed-in site.
    """
    source = Path(har_path)
    captures = extract_network.load_captures(source)
    if not captures:
        raise ValueError(f"no captures in {source}")
    entries = _load_har_entries(source)

    def entry_of(capture: extract_network.Capture) -> dict[str, Any]:
        return entries[capture.index] if capture.index < len(entries) else {}

    captures = [c for c in captures if _origin(c.url)]
    if not captures:
        raise ValueError(f"no absolute URLs in {source}")
    if site:
        base_url = _origin(site) or f"https://{site.strip('/')}"
        captures = [c for c in captures if _origin(c.url) == base_url]
        if not captures:
            raise ValueError(f"no captures for site {site!r}")
    total = len(captures)
    captures = [c for c in captures if _is_api_call(c, entry_of(c))] or captures
    if not site:
        counts: dict[str, int] = defaultdict(int)
        for capture in captures:
            counts[_origin(capture.url)] += 1
        base_url = max(counts, key=lambda origin: counts[origin])
        captures = [c for c in captures if _origin(c.url) == base_url]

    endpoint_map: dict[str, dict[str, Any]] = {}
    secret_headers: dict[str, str] = {}
    secret_query: dict[str, str] = {}
    cookie_names: dict[str, None] = {}
    for capture in captures:
        parsed = urllib.parse.urlsplit(capture.url)
        method = capture.method.upper()
        operation = capture.operation_name
        query: dict[str, Any] = {}
        for name, value in urllib.parse.parse_qsl(parsed.query, keep_blank_values=True):
            if redact.is_sensitive_key(name):
                query[name] = redact.REDACTED
                secret_query[name] = value
            elif name in query:
                previous = query[name]
                query[name] = [*(previous if isinstance(previous, list) else [previous]), value]
            else:
                query[name] = value
        headers: dict[str, str] = {}
        for name, value in entry_of(capture).get("headers", {}).items():
            lowered = name.lower()
            if name.startswith(":") or lowered in {"host", "content-length", "connection", "accept-encoding"}:
                continue
            if lowered == "cookie":
                for part in value.split(";"):
                    cookie_names[part.partition("=")[0].strip()] = None
            elif redact.is_sensitive_key(name):
                headers[name] = redact.REDACTED
                secret_headers[name] = value
            else:
                headers[name] = redact.redact_string(value)
        name = _slug(f"{method} {parsed.path} {operation or ''}")
        endpoint = endpoint_map.get(name)
        if endpoint is None:
            response_keys: list[str] = []
            if isinstance(capture.response_json, dict):
                data = capture.response_json.get("data")
                response_keys = list((data if isinstance(data, dict) else capture.response_json).keys())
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
                "responseIsJson": capture.response_json is not None,
                "calls": 0,
                "status": capture.status,
            }
            endpoint_map[name] = endpoint
        endpoint["calls"] += 1
        if not endpoint["query"] and query:
            endpoint["query"] = query
        if not endpoint["headers"] and headers:
            endpoint["headers"] = headers

    # The same credential can be written in a recorded query or body.
    pattern = redact.secret_pattern(
        redact.secret_values([{"name": k, "value": v} for k, v in {**secret_query, **secret_headers}.items()])
    )
    endpoints = redact.scrub(list(endpoint_map.values()), pattern)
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
    host = urllib.parse.urlsplit(base_url).hostname
    template = {
        "headers": {name: "REPLACE_ME" for name in secret_headers},
        "query": {name: "REPLACE_ME" for name in secret_query},
        "cookies": [
            {"name": name, "value": "REPLACE_ME", "domain": host, "path": "/"}
            for name in (cookie_names or {"SESSION_COOKIE_NAME": None})
        ],
    }
    (out / "secrets.template.json").write_text(json.dumps(template, ensure_ascii=False, indent=2), encoding="utf-8")

    # secrets.json holds a live session, so it must never be committed.
    gitignore = out / ".gitignore"
    ignored = gitignore.read_text(encoding="utf-8") if gitignore.exists() else ""
    if "secrets.json" not in ignored.splitlines():
        gitignore.write_text(ignored + ("\n" if ignored and not ignored.endswith("\n") else "") + "secrets.json\n", encoding="utf-8")

    secrets_path = out / "secrets.json"
    session_cookies: list[dict[str, Any]] = []
    if with_session is not None:
        session_cookies = _session_cookies(with_session, base_url)
        try:
            secrets = json.loads(secrets_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            secrets = {}
        for group, values in (("headers", secret_headers), ("query", secret_query)):
            fresh = {name: value for name, value in values.items() if value not in ("", redact.REDACTED)}
            secrets[group] = {**(secrets.get(group) or {}), **fresh}
        secrets["cookies"] = session_cookies
        _write_private(secrets_path, json.dumps(secrets, ensure_ascii=False, indent=2))

    fields = ("method", "path", "query", "headers", "operationName", "requestBody")
    functions: list[str] = []
    for ep in endpoints:
        name = ep["name"]
        params = ["query_params=None", "headers=None", "timeout=20"]
        body_expr = "None"
        if ep["operationName"] and isinstance(ep["requestBody"], dict):
            params = ["query=None", "variables=None", *params]
            body_expr = f"_body({name!r}, query=query, variables=variables)"
        elif ep["requestBody"] is not None:
            params = ["body=None", *params]
            body_expr = f"body if body is not None else ENDPOINTS[{name!r}]['requestBody']"
        functions.append(
            f"def {name}(*, {', '.join(params)}):\n"
            f"    return call({name!r}, body={body_expr}, query_params=query_params, headers=headers, timeout=timeout)\n\n"
        )
    # One pass, so that captured text cannot be taken for a placeholder.
    parts = {
        "__BASE_URL__": repr(base_url),
        "__ENDPOINTS__": repr({e["name"]: {k: e[k] for k in fields} for e in endpoints}),
        "__FUNCTIONS__": "\n".join(functions),
    }
    client_path = out / "client.py"
    client_path.write_text(
        re.sub("|".join(parts), lambda match: parts[match[0]], _CLIENT_TEMPLATE), encoding="utf-8"
    )
    return {
        "out_dir": str(out),
        "base_url": base_url,
        "endpoint_count": len(endpoints),
        "endpoints": [e["name"] for e in endpoints],
        "skipped_requests": total - len(captures),
        "api_json": str(out / "api.json"),
        "client_py": str(client_path),
        "secrets_template": str(out / "secrets.template.json"),
        "secrets_json": str(secrets_path) if with_session is not None else None,
        "session_cookies": len(session_cookies),
    }


_CHANGING_WORD_RE = re.compile(
    r"(?<![a-z])(?:log-?_?out|sign-?_?out|logoff|delete|remove|destroy|cancel|unsubscribe|revoke|confirm|approve"
    r"|accept|reject|decline|purchase|pay|reset|disable|enable|deactivate|activate|create|update|submit|save|send|add|set)(?![a-z])"
)


def _is_graphql_query(document: str) -> bool:
    """Whether a GraphQL document contains queries only."""
    text = re.sub(r'"""[\s\S]*?"""|"(?:\\.|[^"\\\n])*"|#[^\n]*', " ", document)
    depth = 0
    top = ""
    for char in text:
        if char in "{(":
            top += char if depth == 0 else ""
            depth += 1
        elif char in "})":
            depth -= 1
        elif depth == 0:
            top += char
    if depth != 0 or re.search(r"\b(?:mutation|subscription)\b", top):
        return False
    return top.lstrip().startswith("{") or re.search(r"\bquery\b", top) is not None


def _why_not_read_only(endpoint: dict[str, Any]) -> str | None:
    """Why calling *endpoint* could change something, or None when it only reads."""
    body = endpoint.get("requestBody")
    query = endpoint.get("query") or {}
    document = body.get("query") if isinstance(body, dict) else query.get("query")
    if endpoint["method"] in ("GET", "HEAD"):
        if endpoint.get("operationName") and isinstance(document, str) and not _is_graphql_query(document):
            return "it is not a GraphQL query"
        words = re.sub(r"([a-z])([A-Z])", r"\1 \2", " ".join([endpoint["path"], *map(str, query)])).lower()
        action = " ".join(str(v) for k, v in query.items() if k.lower() in ("action", "do", "cmd", "op", "method"))
        match = _CHANGING_WORD_RE.search(words + " " + re.sub(r"([a-z])([A-Z])", r"\1 \2", action).lower())
        return f"its address contains {match[0]!r}, so it may change something" if match else None
    if endpoint["method"] == "POST" and endpoint.get("operationName") and isinstance(document, str):
        return None if _is_graphql_query(document) else "it is not a GraphQL query"
    return f"{endpoint['method']} may change something"


def verify_client(
    client_dir: str | Path, *, allow: list[str] | None = None, timeout: float = 20.0
) -> dict[str, Any]:
    """Call the read-only endpoints of a generated client on the live site.

    Every other endpoint is skipped unless its name is in *allow*. The result
    holds no response data and no credentials.
    """
    client_dir = Path(client_dir)
    api = json.loads((client_dir / "api.json").read_text(encoding="utf-8"))
    endpoints = api["endpoints"]
    allowed = set(allow or [])
    unknown = allowed - {e["name"] for e in endpoints}
    if unknown:
        raise ValueError(f"unknown endpoint: {', '.join(sorted(unknown))}")
    spec = importlib.util.spec_from_file_location("generated_client", client_dir / "client.py")
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    write_bytecode, sys.dont_write_bytecode = sys.dont_write_bytecode, True
    try:
        spec.loader.exec_module(module)
    finally:
        sys.dont_write_bytecode = write_bytecode

    results: list[dict[str, Any]] = []
    refused = False
    for endpoint in endpoints:
        name = endpoint["name"]

        def add(status: str, detail: str = "") -> None:
            results.append({"name": name, "status": status, "detail": detail})

        reason = None if name in allowed else _why_not_read_only(endpoint)
        if reason is None and isinstance(endpoint.get("status"), int) and endpoint["status"] >= 400:
            reason = f"the recorded call failed too (HTTP {endpoint['status']})"
        if reason is None and refused:
            reason = "an earlier call was refused, so the session needs to be renewed first"
        if reason is not None:
            add("skipped", reason)
            continue
        try:
            response = getattr(module, name)(timeout=timeout)
        except module.SessionError as error:
            refused = "HTTP 403" not in str(error)
            add("failed", str(error))
            continue
        except urllib.error.HTTPError as error:
            add("failed", f"HTTP {error.code}")
            continue
        except Exception as error:
            add("failed", f"{type(error).__name__}: {redact.redact_string(str(error))}")
            continue
        if endpoint.get("responseIsJson") and isinstance(response, str):
            add("failed", "got a web page or text instead of JSON, so the session may have ended")
        elif isinstance(response, dict) and endpoint.get("operationName") and response.get("errors"):
            add("failed", "the response has GraphQL errors")
        else:
            data = response.get("data") if isinstance(response, dict) else None
            keys = data if isinstance(data, dict) else response if isinstance(response, dict) else {}
            missing = [key for key in endpoint.get("responseKeys") or [] if key not in keys]
            if missing:
                add("failed", f"missing from the response: {', '.join(missing)}")
            else:
                add("ok")
    tally = {status: sum(r["status"] == status for r in results) for status in ("ok", "failed", "skipped")}
    return {
        "ok": tally["ok"] > 0 and tally["failed"] == 0,
        "base_url": api["baseUrl"],
        "verified": tally["ok"],
        "failed": tally["failed"],
        "skipped": tally["skipped"],
        "endpoints": results,
        **({} if tally["ok"] or tally["failed"] else {"detail": "no endpoint could be checked safely"}),
    }


def verify_capture(capture_dir: str | Path) -> dict[str, Any]:
    return capture_tools.verify_capture(capture_dir)


def diff_captures(baseline_path: str | Path, current_path: str | Path) -> dict[str, Any]:
    return capture_tools.diff_captures(baseline_path, current_path)


def replay_conformance(
    har_path: str | Path,
    *,
    site: str | None = None,
    operation: str | None = None,
    expect: dict[str, int] | list[str] | str | None = None,
    timeout: float = 10.0,
) -> dict[str, Any]:
    return capture_tools.replay_conformance(
        har_path, site=site, operation=operation, expect=expect, timeout=timeout
    )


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
            "description": "Capture a page from document_start via CDP: HAR, response bodies, GraphQL SDL, records, script sources, WebSocket/SSE frames, redacted copies, and an evidence manifest.",
            "inputSchema": schema(
                {
                    "url": {"type": "string"},
                    "out_dir": {"type": "string"},
                    "wait_ms": {"type": "integer", "default": 1500},
                    "cdp_url": {"type": "string"},
                    "headless": {"type": "boolean", "default": True},
                    "save_sources": {"type": "boolean", "default": True},
                    "storage_state": {"type": "string"},
                    "save_storage_state": {"type": "string"},
                    "extra_headers": {"type": "object"},
                    "wait_for_operation": {"type": "string"},
                    "wait_for_operation_timeout": {"type": "number"},
                    "expected": {"type": "object"},
                    "navigate": {"type": "boolean", "default": True},
                    "action_js": {"type": "string"},
                },
                ["url", "out_dir"],
            ),
        },
        {
            "name": "sweep_capture",
            "description": "Capture page 1, then repeat step_js and capture pages until done; dedupe by id_field and reconcile expected_total.",
            "inputSchema": schema(
                {
                    "url": {"type": "string"},
                    "out_dir": {"type": "string"},
                    "step_js": {"type": "string"},
                    "operation": {"type": "string"},
                    "id_field": {"type": "string"},
                    "max_pages": {"type": "integer", "default": 10},
                    "expected_total": {"type": "integer"},
                    "cdp_url": {"type": "string"},
                    "headless": {"type": "boolean", "default": True},
                    "wait_ms": {"type": "integer", "default": 500},
                    "storage_state": {"type": "string"},
                    "wait_for_operation": {"type": "string"},
                },
                ["url", "out_dir", "step_js"],
            ),
        },
        {
            "name": "crawl_urls",
            "description": "Capture a list of URLs into a resumable crawl-state.json; skip completed URLs on rerun. ok means the pages were captured; result and coverage say what is still missing.",
            "inputSchema": schema(
                {
                    "urls": {"type": "array", "items": {"type": "string"}},
                    "out_dir": {"type": "string"},
                    "cdp_url": {"type": "string"},
                    "headless": {"type": "boolean", "default": True},
                    "wait_ms": {"type": "integer", "default": 1000},
                    "storage_state": {"type": "string"},
                    "resume": {"type": "boolean", "default": True},
                    "wait_for_operation": {"type": "string"},
                    "discover": {"type": "integer", "default": 0, "description": "Rounds of opening pages that the captured ones name. Also opens navigation menus."},
                    "max_pages": {"type": "integer", "default": 50, "description": "Most pages that discover may add."},
                    "focus": {"type": "string", "description": "Regex for what matters, such as 'payout|invoice'."},
                    "skip": {"type": "object", "description": "Regex to the reason it does not matter."},
                    "expected": {"type": "array", "items": {"type": "object"}, "description": "What should be there, written before the crawl from another source: [{name, source, found_by, rows}]. Kept in out_dir. See references/coverage.md."},
                },
                ["urls", "out_dir"],
            ),
        },
        {
            "name": "coverage",
            "description": "List what captures did NOT get: pages and calls the site names but nobody opened or called, lists shorter than the server's total, empty or unfinished answers, sign-in landings, IDs that one dataset has and a matching one lacks, also in plain JSON and CSV files, and datasets where a missing row would not have shown (not_checked). Run it before saying that data is complete. Offline.",
            "inputSchema": schema(
                {
                    "paths": {"type": "array", "items": {"type": "string"}, "description": "Capture, sweep, crawl or data directories (JSON, JSON lines, CSV) to judge together."},
                    "focus": {"type": "string", "description": "Regex for what matters, such as 'payout|invoice'."},
                    "skip": {"type": "object", "description": "Regex to the reason it does not matter."},
                    "rules": {"type": "object", "description": "must_exist, explained and ignore: which IDs must be where, and which gaps are fine. See references/coverage.md."},
                    "expected": {"type": "array", "items": {"type": "object"}, "description": "What should be there according to another source: [{name, source, found_by, rows}], or blocked and ask. Every item stays in the count."},
                    "previous": {"type": "string", "description": "Full report of an earlier run: what it had and this one lacks is open."},
                    "removal_test": {"type": "boolean", "default": True, "description": "Remove rows from a copy and see whether the comparison notices."},
                    "out": {"type": "string", "description": "File for the full report, with the missing IDs. A report there about the same paths is compared first."},
                    "limit": {"type": "integer", "default": 40},
                },
                ["paths"],
            ),
        },
        {
            "name": "verify_capture",
            "description": "Verify a capture directory manifest (hashes/sizes) and count verification block.",
            "inputSchema": schema({"capture_dir": {"type": "string"}}, ["capture_dir"]),
        },
        {
            "name": "diff_captures",
            "description": "Compare baseline and current captures for operation, field, schema, count, and endpoint regressions.",
            "inputSchema": schema(
                {"baseline_path": {"type": "string"}, "current_path": {"type": "string"}},
                ["baseline_path", "current_path"],
            ),
        },
        {
            "name": "replay_conformance",
            "description": "Replay captured JSON/GraphQL calls (including mutations) against a strict local replay server and compare responses.",
            "inputSchema": schema(
                {
                    "har_path": {"type": "string"},
                    "site": {"type": "string"},
                    "operation": {"type": "string"},
                    "expected": {"type": "object"},
                },
                ["har_path"],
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
            "description": "Generate api.json + stdlib client.py from a HAR or capture file. For a signed-in site, with_session is a saved storage state: secrets.json is then written with this site's cookies and captured tokens.",
            "inputSchema": schema(
                {
                    "har_path": {"type": "string"},
                    "out_dir": {"type": "string"},
                    "site": {"type": "string"},
                    "with_session": {"type": "string"},
                },
                ["har_path", "out_dir"],
            ),
        },
        {
            "name": "verify_client",
            "description": "Call a generated client's read-only endpoints on the live site and compare the responses with the recorded shape. Endpoints that may change something are skipped unless named in allow.",
            "inputSchema": schema(
                {
                    "client_dir": {"type": "string"},
                    "allow": {"type": "array", "items": {"type": "string"}},
                    "timeout": {"type": "number", "default": 20},
                },
                ["client_dir"],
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


def _coverage_command(paths: list[str], *, previous: Any, out: str | None, limit: int, **options: Any) -> dict[str, Any]:
    note = ""
    if out and previous is None:
        previous, note = known_before.earlier_report(Path(out), map(Path, paths))
    report = coverage.build_coverage(paths, previous=previous, **options)
    report["blind_spots"] += [note] if note else []
    summary = coverage.summarize(report, limit)
    if out:
        _write_private(Path(out), json.dumps(report, ensure_ascii=False, indent=2))
        summary["path"] = out
    return summary


def _mcp_call(name: str, args: dict[str, Any], default_cdp: str | None) -> Any:
    if name == "capture_page":
        return capture_page(
            args["url"],
            args["out_dir"],
            cdp_url=args.get("cdp_url"),
            headless=bool(args.get("headless", True)),
            wait_ms=int(args.get("wait_ms", 1500)),
            save_sources=bool(args.get("save_sources", True)),
            storage_state=args.get("storage_state"),
            storage_state_out=args.get("save_storage_state"),
            extra_headers=args.get("extra_headers"),
            wait_for_operation=args.get("wait_for_operation"),
            wait_for_operation_timeout=args.get("wait_for_operation_timeout"),
            expected=args.get("expected"),
            navigate=bool(args.get("navigate", True)),
            action_js=args.get("action_js"),
        )
    if name == "sweep_capture":
        return sweep_capture(
            args["url"],
            args["out_dir"],
            step_js=args["step_js"],
            operation=args.get("operation"),
            id_field=args.get("id_field"),
            max_pages=int(args.get("max_pages", 10)),
            expected_total=args.get("expected_total"),
            cdp_url=args.get("cdp_url"),
            headless=bool(args.get("headless", True)),
            wait_ms=int(args.get("wait_ms", 500)),
            storage_state=args.get("storage_state"),
            wait_for_operation=args.get("wait_for_operation"),
        )
    if name == "crawl_urls":
        return crawl_urls(
            args["urls"],
            args["out_dir"],
            cdp_url=args.get("cdp_url"),
            headless=bool(args.get("headless", True)),
            wait_ms=int(args.get("wait_ms", 1000)),
            storage_state=args.get("storage_state"),
            resume=bool(args.get("resume", True)),
            wait_for_operation=args.get("wait_for_operation"),
            discover=int(args.get("discover", 0)),
            max_pages=int(args.get("max_pages", 50)),
            focus=args.get("focus"),
            skip=args.get("skip"),
            expected=args.get("expected"),
        )
    if name == "coverage":
        return _coverage_command(
            args["paths"], focus=args.get("focus"), skip=args.get("skip"), rules=args.get("rules"), expected=args.get("expected"),
            previous=args.get("previous"), removal_test=bool(args.get("removal_test", True)), out=args.get("out"), limit=int(args.get("limit", 40)),
        )
    if name == "verify_capture":
        return verify_capture(args["capture_dir"])
    if name == "diff_captures":
        return diff_captures(args["baseline_path"], args["current_path"])
    if name == "replay_conformance":
        return replay_conformance(
            args["har_path"],
            site=args.get("site"),
            operation=args.get("operation"),
            expect=args.get("expected"),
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
        return export_client(
            args["har_path"], args["out_dir"], site=args.get("site"), with_session=args.get("with_session")
        )
    if name == "verify_client":
        return verify_client(args["client_dir"], allow=args.get("allow"), timeout=args.get("timeout", 20.0))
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
    p.add_argument("--storage-state", "--cookie-json", dest="storage_state", help="Playwright storage-state JSON or cookie list to inject before navigation.")
    p.add_argument("--save-storage-state", help="Write captured cookies/localStorage as Playwright storage state.")
    p.add_argument("--header", action="append", default=[], help="Extra HTTP header K: V (repeatable).")
    p.add_argument("--wait-for-operation", help="Wait until this GraphQL operationName is observed.")
    p.add_argument("--wait-for-operation-timeout", type=float)
    p.add_argument("--expect", action="append", default=[], help="Expected record count NAME=N (repeatable).")
    p.add_argument("--strict", action="store_true", help="Exit 1 when expectations fail.")
    p.add_argument("--action-js", help="Evaluate JS after attaching (for navigate=False captures).")
    p.add_argument("--no-navigate", action="store_true", help="Attach to the current page instead of navigating.")

    p = sub.add_parser("sweep", help="Capture paginated/filtered pages with step JS, dedupe, and total reconciliation.")
    p.add_argument("url")
    p.add_argument("out_dir")
    p.add_argument("--step-js", required=True, help="JS expression executed before each page after the first.")
    p.add_argument("--operation")
    p.add_argument("--id-field")
    p.add_argument("--max-pages", type=int, default=10)
    p.add_argument("--expected-total", type=int)
    p.add_argument("--cdp")
    p.add_argument("--chrome")
    p.add_argument("--wait-ms", type=int, default=500)
    p.add_argument("--timeout", type=float, default=30.0)
    p.add_argument("--wait-for-operation")
    p.add_argument("--storage-state", "--cookie-json", dest="storage_state")
    p.add_argument("--no-headless", action="store_true")
    p.add_argument("--strict", action="store_true")

    p = sub.add_parser("crawl", help="Capture multiple URLs with resumable crawl-state.json.")
    p.add_argument("urls", nargs="*")
    p.add_argument("--url-file", help="File with one URL per line.")
    p.add_argument("out_dir")
    p.add_argument("--cdp")
    p.add_argument("--chrome")
    p.add_argument("--wait-ms", type=int, default=1000)
    p.add_argument("--timeout", type=float, default=30.0)
    p.add_argument("--storage-state", "--cookie-json", dest="storage_state")
    p.add_argument("--no-resume", action="store_true")
    p.add_argument("--wait-for-operation")
    p.add_argument("--no-headless", action="store_true")

    p.add_argument("--discover", type=int, default=0, metavar="ROUNDS", help="Also open pages the captured ones name.")
    p.add_argument("--max-pages", type=int, default=50, help="Most pages --discover may add.")
    p.add_argument("--focus", help="Regex for what matters.")
    p.add_argument("--skip", help="JSON file: regex to the reason it does not matter.")
    p.add_argument("--expected", help="JSON file: what should be there according to another source. Kept in out_dir.")

    p = sub.add_parser("coverage", help="List what captures did not get. Exit 1 while anything is open or unchecked.")
    p.add_argument("paths", nargs="+", help="Capture, sweep, crawl or data directories (JSON, JSON lines, CSV).")
    p.add_argument("--focus", help="Regex for what matters.")
    p.add_argument("--skip", help="JSON file: regex to the reason it does not matter.")
    p.add_argument("--rules", help="JSON file: which IDs must exist where, and which gaps are fine.")
    p.add_argument("--expected", help="JSON file: what should be there according to another source.")
    p.add_argument("--previous", help="Full report of an earlier run: what it had and this one lacks is open.")
    p.add_argument("--no-removal-test", action="store_true", help="Do not test whether missing rows would be noticed.")
    p.add_argument("--out", help="File for the full report, with the missing IDs. A report there about the same paths is compared first.")
    p.add_argument("--limit", type=int, default=40)

    p = sub.add_parser("verify", help="Verify a capture/sweep/crawl manifest and hashes.")
    p.add_argument("capture_dir")

    p = sub.add_parser("diff", help="Compare two captures for regressions.")
    p.add_argument("baseline")
    p.add_argument("current")
    p.add_argument("--fail-on-change", action="store_true")

    p = sub.add_parser("conformance", help="Replay captured JSON/GraphQL calls and compare responses.")
    p.add_argument("har_path")
    p.add_argument("--site")
    p.add_argument("--operation")
    p.add_argument("--expect", action="append", default=[])
    p.add_argument("--strict", action="store_true", help="Exit 1 on any mismatch (also the default with --strict).")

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
    p.add_argument(
        "--with-session",
        metavar="STATE.json",
        help="Saved storage state; writes secrets.json with this site's cookies and captured tokens.",
    )

    p = sub.add_parser("verify-client", help="Call a generated client's read-only endpoints on the live site.")
    p.add_argument("client_dir")
    p.add_argument("--allow", action="append", metavar="NAME", help="Also call this endpoint, which may change something.")
    p.add_argument("--timeout", type=float, default=20.0)

    p = sub.add_parser("mcp", help="Run MCP stdio server.")
    p.add_argument("--cdp", help="Default CDP endpoint for browser tools.")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    try:
        if args.command == "capture":
            headers: dict[str, str] = {}
            for item in args.header:
                if ":" not in item:
                    raise ValueError(f"--header must be K: V, got {item!r}")
                key, value = item.split(":", 1)
                headers[key.strip()] = value.strip()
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
                storage_state=args.storage_state,
                storage_state_out=args.save_storage_state,
                extra_headers=headers or None,
                wait_for_operation=args.wait_for_operation,
                wait_for_operation_timeout=args.wait_for_operation_timeout,
                expected=args.expect or None,
                navigate=not args.no_navigate,
                action_js=args.action_js,
            )
            print(json.dumps(result, ensure_ascii=False, indent=2))
            return 0 if (not args.strict or result.get("ok")) else 1
        if args.command == "sweep":
            result = sweep_capture(
                args.url,
                args.out_dir,
                step_js=args.step_js,
                operation=args.operation,
                id_field=args.id_field,
                max_pages=args.max_pages,
                expected_total=args.expected_total,
                cdp_url=args.cdp,
                chrome_path=args.chrome,
                headless=not args.no_headless,
                wait_ms=args.wait_ms,
                timeout=args.timeout,
                wait_for_operation=args.wait_for_operation,
                storage_state=args.storage_state,
            )
            print(json.dumps(result, ensure_ascii=False, indent=2))
            return 0 if (not args.strict or result.get("ok")) else 1
        if args.command == "crawl":
            urls = list(args.urls)
            if args.url_file:
                urls.extend(
                    line.strip()
                    for line in Path(args.url_file).read_text(encoding="utf-8").splitlines()
                    if line.strip() and not line.lstrip().startswith("#")
                )
            if not urls:
                raise ValueError("crawl needs URLs or --url-file")
            result = crawl_urls(
                urls,
                args.out_dir,
                cdp_url=args.cdp,
                chrome_path=args.chrome,
                headless=not args.no_headless,
                wait_ms=args.wait_ms,
                timeout=args.timeout,
                storage_state=args.storage_state,
                resume=not args.no_resume,
                wait_for_operation=args.wait_for_operation,
                discover=args.discover,
                max_pages=args.max_pages,
                focus=args.focus,
                skip=args.skip,
                expected=args.expected,
            )
            print(json.dumps(result, ensure_ascii=False, indent=2))
            return 0 if result.get("ok") else 1
        if args.command == "coverage":
            result = _coverage_command(
                args.paths, focus=args.focus, skip=args.skip, rules=args.rules, expected=args.expected, previous=args.previous,
                removal_test=not args.no_removal_test, out=args.out, limit=args.limit,
            )
            print(json.dumps(result, ensure_ascii=False, indent=2))
            return 0 if result.get("ok") else 1
        if args.command == "verify":
            result = verify_capture(args.capture_dir)
            print(json.dumps(result, ensure_ascii=False, indent=2))
            return 0 if result.get("ok") else 1
        if args.command == "diff":
            result = diff_captures(args.baseline, args.current)
            print(json.dumps(result, ensure_ascii=False, indent=2))
            return 0 if (not args.fail_on_change or not result.get("changed")) else 1
        if args.command == "conformance":
            result = replay_conformance(
                args.har_path,
                site=args.site,
                operation=args.operation,
                expect=args.expect or None,
            )
            print(json.dumps(result, ensure_ascii=False, indent=2))
            return 0 if result.get("ok") else 1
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
            result = export_client(args.har_path, args.out_dir, site=args.site, with_session=args.with_session)
            print(json.dumps(result, ensure_ascii=False, indent=2))
            return 0
        if args.command == "verify-client":
            result = verify_client(args.client_dir, allow=args.allow, timeout=args.timeout)
            print(json.dumps(result, ensure_ascii=False, indent=2))
            return 0 if result["ok"] else 1
        if args.command == "mcp":
            return serve_mcp(args.cdp)
    except Exception as exc:
        print(f"error: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
