#!/usr/bin/env python3
"""End-to-end tests for ``cdp_toolkit.py`` using headless Chrome.

Run from this directory: ``python3 test_cdp_toolkit.py -v``.

These are behavioral tests, not source-text checks.  They exercise capture,
GraphQL SDL/record extraction, live source search/window, page snapshot,
breakpoint hooks (args + return value), generated client, and the MCP server.
Negative cases prove each probe can fail.
"""
from __future__ import annotations

import base64
import hashlib
import importlib.util
import json
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import cdp_toolkit
import extract_network

HERE = Path(__file__).resolve().parent

INDEX_HTML = """<!doctype html>
<html>
<head><title>Toolkit Test</title></head>
<body>
  <form id="search" action="/submit" method="post">
    <input name="q" value="hello">
    <button type="submit">Go</button>
  </form>
  <a href="/next">Next page</a>
  <script>localStorage.setItem("demo", "1");</script>
  <script src="/app.js"></script>
</body>
</html>
"""

APP_JS = """function __testAdd(a, b) {
  return a + b;
}
window.__testAdd = __testAdd;
window.__ready = true;
fetch('/dml/graphql.json?ses=abc123&currencyCode=AUD', {
  method: 'POST',
  headers: {'Content-Type': 'application/json'},
  body: JSON.stringify({
    operationName: 'GetItems',
    query: 'query GetItems { items { id name } }',
    variables: {}
  })
}).then(function (r) { return r.json(); }).then(function (d) {
  window.__items = d.data.items;
});
"""

AUTH_HTML = """<!doctype html>
<html><head><title>Auth</title></head>
<body>
<script>
  localStorage.setItem('saved', 'yes');
  fetch('/api/whoami?token=' + encodeURIComponent(localStorage.getItem('token') || ''), {
    headers: {'X-Page': '1'}
  }).then(function (r) { return r.json(); }).then(function (d) {
    window.__whoami = d;
  });
</script>
</body></html>
"""

SESSION_HTML = """<!doctype html>
<html><head><title>Session Rotate</title></head>
<body>
<script>
  Promise.all([
    fetch('/api/session?ses=tokenA').then(function (r) { return r.json(); }),
    fetch('/api/session?ses=tokenB').then(function (r) { return r.json(); })
  ]).then(function (d) { window.__sessions = d; });
</script>
</body></html>
"""

REALTIME_HTML = """<!doctype html>
<html><head><title>Realtime</title></head>
<body>
<script>
  window.__ws = new WebSocket('ws://' + location.host + '/ws');
  window.__ws.onopen = function () { window.__ws.send('ping'); };
  window.__ws.onmessage = function (e) { window.__wsMsg = e.data; };
  window.__es = new EventSource('/events');
  window.__es.onmessage = function (e) { window.__esMsg = e.data; };
</script>
</body></html>
"""

SWEEP_HTML = """<!doctype html>
<html><head><title>Sweep</title></head>
<body>
<script>
  window.__page = 0;
  async function fetchPage(n) {
    var r = await fetch('/dml/graphql.json', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({
        operationName: 'GetPage',
        query: 'query GetPage($page: Int!) { page(page: $page) { items { id name } totalRecords } }',
        variables: {page: n}
      })
    });
    return r.json();
  }
  window.__readyPromise = fetchPage(1).then(function (d) {
    window.__page = 1;
    window.__sweep = d.data.page;
  });
  window.__next = async function () {
    window.__page += 1;
    var d = await fetchPage(window.__page);
    window.__sweep = d.data.page;
    return window.__page <= 3;
  };
</script>
</body></html>
"""

# A signed-in page: every call needs the session cookie and the token, which is
# written as a literal in the page's script.
ORDERS_TOKEN = "Tok-9f8e7d6c5b4a"
ORDERS_SESSION = "Sess-1a2b3c4d5e6f7a8b9c0d"
ORDERS_HTML = """<!doctype html>
<html><head><title>Orders</title><meta name="csrf-token" content="%s"></head>
<body>
<script>
  var headers = {'content-type': 'application/json', 'x-csrf-token': '%s'};
  function gql(name, query, variables) {
    return fetch('/orders/graphql', {
      method: 'POST', headers: headers,
      body: JSON.stringify({operationName: name, query: query, variables: variables, extensions: {v: 1}})
    }).then(function (r) { return r.json(); });
  }
  gql('GetOrders', 'query GetOrders($page: Int!) { orders(page: $page) { id currencyCode } }', {page: 2});
  gql('SaveOrder', 'mutation SaveOrder { saveOrder { id } }', {});
  fetch('/orders/api/profile', {headers: headers});
  fetch('/orders/api/logout', {headers: headers});
</script>
</body></html>
""" % (ORDERS_TOKEN, ORDERS_TOKEN)
ORDERS_CALLS: list[str] = []

SLOW_HTML = """<!doctype html>
<html><head><title>Slow</title></head>
<body>
<script>
  setTimeout(function () {
    fetch('/dml/graphql.json', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({
        operationName: 'GetItems',
        query: 'query GetItems { items { id name } }',
        variables: {}
      })
    }).then(function (r) { return r.json(); }).then(function (d) {
      window.__slowItems = d.data.items;
    });
  }, 250);
</script>
</body></html>
"""


class _Handler(BaseHTTPRequestHandler):
    def log_message(self, *_args):  # keep test output clean
        return

    def _send(self, status: int, body: bytes, content_type: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:  # noqa: N802
        parsed = urlsplit(self.path)
        path = parsed.path
        if path == "/index.html":
            self._send(200, INDEX_HTML.encode(), "text/html; charset=utf-8")
        elif path == "/app.js":
            self._send(200, APP_JS.encode(), "application/javascript; charset=utf-8")
        elif path == "/auth.html":
            self._send(200, AUTH_HTML.encode(), "text/html; charset=utf-8")
        elif path == "/session-rotate.html":
            self._send(200, SESSION_HTML.encode(), "text/html; charset=utf-8")
        elif path == "/realtime.html":
            self._send(200, REALTIME_HTML.encode(), "text/html; charset=utf-8")
        elif path == "/sweep.html":
            self._send(200, SWEEP_HTML.encode(), "text/html; charset=utf-8")
        elif path == "/slow.html":
            self._send(200, SLOW_HTML.encode(), "text/html; charset=utf-8")
        elif path == "/orders.html":
            self._send(200, ORDERS_HTML.encode(), "text/html; charset=utf-8")
        elif path.startswith("/orders/api/"):
            self._orders(path.rsplit("/", 1)[1], {"name": "Test"})
        elif path == "/leave":
            self.send_response(302)
            self.send_header("Location", "http://localhost:%d/api/whoami" % self.server.server_address[1])
            self.end_headers()
        elif path == "/api/items":
            self._send(200, json.dumps({"items": [{"id": 1}]}).encode(), "application/json")
        elif path == "/api/whoami":
            query = parse_qs(parsed.query)
            payload = {
                "cookie": self.headers.get("Cookie", ""),
                "header": self.headers.get("X-Demo", ""),
                "page": self.headers.get("X-Page", ""),
                "token": query.get("token", [""])[0],
            }
            self._send(200, json.dumps(payload).encode(), "application/json")
        elif path == "/api/session":
            query = parse_qs(parsed.query)
            self._send(
                200,
                json.dumps({"token": query.get("ses", [""])[0]}).encode(),
                "application/json",
            )
        elif path == "/ws" and self.headers.get("Upgrade", "").lower() == "websocket":
            key = self.headers.get("Sec-WebSocket-Key")
            if not key:
                self._send(400, b"missing key", "text/plain")
                return
            accept = base64.b64encode(
                hashlib.sha1(
                    (key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode()
                ).digest()
            ).decode()
            self.send_response(101)
            self.send_header("Upgrade", "websocket")
            self.send_header("Connection", "Upgrade")
            self.send_header("Sec-WebSocket-Accept", accept)
            self.end_headers()
            self.wfile.write(b"\x81\x04pong")
            self.wfile.flush()
            time.sleep(0.2)
            self.close_connection = True
        elif path == "/events":
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()
            self.wfile.write(b"data: hello\n\n")
            self.wfile.flush()
            time.sleep(0.4)
            self.close_connection = True
        elif path == "/next":
            self._send(200, b"next", "text/plain")
        else:
            self._send(404, b"not found", "text/plain")

    def _orders(self, name: str, payload: dict) -> None:
        ORDERS_CALLS.append(name)
        signed_in = f"sid={ORDERS_SESSION}" in self.headers.get("Cookie", "")
        if not signed_in or self.headers.get("X-Csrf-Token") != ORDERS_TOKEN:
            self._send(401, b'{"error": "sign in"}', "application/json")
        else:
            self._send(200, json.dumps(payload).encode(), "application/json")

    def do_POST(self) -> None:  # noqa: N802
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length)
        path = urlsplit(self.path).path
        if path == "/orders/graphql":
            request = json.loads(raw)
            if request["operationName"] == "GetOrders":
                # Fails unless the recorded variables and extensions are sent.
                orders = [{"id": request["variables"]["page"] * 10 + request["extensions"]["v"], "currencyCode": "AUD"}]
                self._orders("GetOrders", {"data": {"orders": orders}})
            else:
                self._orders(request["operationName"], {"data": {"saveOrder": {"id": 1}}})
            return
        if path == "/dml/graphql.json":
            try:
                request_payload = json.loads(raw.decode("utf-8") or "{}")
            except (UnicodeDecodeError, json.JSONDecodeError):
                request_payload = {}
            operation = request_payload.get("operationName")
            if operation == "GetPage":
                variables = request_payload.get("variables") or {}
                page = int(variables.get("page") or 1)
                pages = {
                    1: [{"id": 1, "name": "a"}, {"id": 2, "name": "b"}],
                    2: [{"id": 2, "name": "b"}, {"id": 3, "name": "c"}],
                    3: [{"id": 4, "name": "d"}, {"id": 5, "name": "e"}],
                }
                payload = {
                    "data": {
                        "page": {"items": pages.get(page, []), "totalRecords": 5}
                    }
                }
            else:
                payload = {
                    "data": {
                        "items": [{"id": 1, "name": "alpha"}, {"id": 2, "name": "beta"}]
                    }
                }
            self._send(200, json.dumps(payload).encode(), "application/json")
        elif path == "/submit":
            self._send(200, json.dumps({"ok": True}).encode(), "application/json")
        else:
            self._send(404, b"not found", "text/plain")


class CDPToolkitTests(unittest.TestCase):
    server: ThreadingHTTPServer
    chrome: cdp_toolkit.ChromeProcess
    base_url: str
    page_target: dict

    @classmethod
    def setUpClass(cls) -> None:
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        cls.server_thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.server_thread.start()
        cls.base_url = f"http://127.0.0.1:{cls.server.server_address[1]}"
        try:
            cls.chrome = cdp_toolkit.launch_chrome(headless=True)
        except Exception as exc:  # pragma: no cover - environment guard
            cls.server.shutdown()
            raise unittest.SkipTest(f"headless Chrome unavailable: {exc}")
        cls.page_target = cdp_toolkit.create_page(cls.chrome.cdp_url, cls.base_url + "/index.html")
        time.sleep(1.2)

    @classmethod
    def tearDownClass(cls) -> None:
        try:
            cls.chrome.close()
        finally:
            cls.server.shutdown()
            cls.server.server_close()

    def test_list_pages_and_negative(self) -> None:
        pages = cdp_toolkit.list_pages(self.chrome.cdp_url)
        self.assertTrue(any((p.get("url") or "").startswith(self.base_url) for p in pages), pages)
        with self.assertRaises(Exception):
            cdp_toolkit.list_pages("http://127.0.0.1:1")

    def test_capture_har_sdl_records_and_sources(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            summary = cdp_toolkit.capture_page(
                self.base_url + "/index.html",
                td,
                cdp_url=self.chrome.cdp_url,
                wait_ms=900,
                timeout=20,
            )
            self.assertGreaterEqual(summary["request_count"], 3, summary)
            har_path = Path(summary["har"])
            capture_path = Path(summary["capture_json"])
            self.assertTrue(har_path.exists())
            self.assertTrue(capture_path.exists())
            self.assertTrue(summary["graphql"]["query_count"] >= 1, summary["graphql"])
            sdl_path = Path(summary["graphql"]["sdl_path"])
            self.assertTrue(sdl_path.exists())
            self.assertIn("items", sdl_path.read_text(encoding="utf-8"))
            self.assertIn("GetItems", [op["name"] for op in summary["graphql"]["operations"]])
            record = summary["records"]["GetItems"]
            self.assertTrue(record["ok"], record)
            self.assertEqual(record["record_count"], 2, record)
            self.assertEqual(Path(record["records_path"]).read_text(encoding="utf-8").count("\n"), 2)
            self.assertEqual(record["array_path"], "$.items")

            captures = extract_network.load_captures(har_path)
            gql = [c for c in captures if c.operation_name == "GetItems"]
            self.assertEqual(len(gql), 1)
            self.assertIn("GetItems", gql[0].request_body or "")
            self.assertEqual(len(gql[0].response_json["data"]["items"]), 2)

            index = json.loads((Path(td) / "sources" / "index.json").read_text(encoding="utf-8"))
            app_entry = next(item for item in index if item["url"].endswith("/app.js"))
            app_source = (Path(td) / "sources" / app_entry["file"]).read_text(encoding="utf-8")
            self.assertIn("function __testAdd", app_source)
            self.assertIn("__testAdd", app_source)

        with tempfile.TemporaryDirectory() as td:
            with self.assertRaises(cdp_toolkit.CDPError):
                cdp_toolkit.capture_page(
                    "http://127.0.0.1:1/unreachable",
                    td,
                    cdp_url=self.chrome.cdp_url,
                    wait_ms=50,
                    timeout=5,
                )

    def test_live_source_search_and_window(self) -> None:
        result = cdp_toolkit.search_sources(
            self.chrome.cdp_url, "__testAdd", target_url=self.base_url
        )
        self.assertGreaterEqual(result["match_count"], 1, result)
        self.assertGreaterEqual(result["scripts_searched"], 1, result)
        match = result["matches"][0]
        self.assertTrue(match["url"].endswith("/app.js"), match)
        self.assertIn("__testAdd", match["snippet"])
        self.assertGreaterEqual(match["line"], 1)

        miss = cdp_toolkit.search_sources(
            self.chrome.cdp_url, "definitely_not_in_any_script_xyz", target_url=self.base_url
        )
        self.assertEqual(miss["match_count"], 0, miss)
        self.assertFalse(miss["truncated"])

        window = cdp_toolkit.get_source_window(
            self.chrome.cdp_url,
            self.base_url + "/app.js",
            match["line"],
            before=2,
            after=4,
            target_url=self.base_url,
        )
        self.assertIn("function __testAdd", window["window"])
        self.assertIn("return a + b;", window["window"])
        self.assertIn(">", window["window"])
        self.assertEqual(window["url"], self.base_url + "/app.js")

        with self.assertRaises(cdp_toolkit.CDPError):
            cdp_toolkit.get_source_window(
                self.chrome.cdp_url,
                self.base_url + "/missing.js",
                1,
                target_url=self.base_url,
            )
        with self.assertRaises(ValueError):
            cdp_toolkit.get_source_window(
                self.chrome.cdp_url,
                self.base_url + "/app.js",
                99999,
                target_url=self.base_url,
            )

    def test_snapshot_page(self) -> None:
        snap = cdp_toolkit.snapshot_page(self.chrome.cdp_url, target_url=self.base_url)
        self.assertTrue(snap["url"].startswith(self.base_url + "/index.html"), snap)
        self.assertEqual(snap["title"], "Toolkit Test")
        self.assertEqual(len(snap["forms"]), 1)
        self.assertTrue(snap["forms"][0]["action"].endswith("/submit"))
        self.assertEqual(snap["forms"][0]["fields"][0]["name"], "q")
        self.assertTrue(any(link["href"].endswith("/next") for link in snap["links"]))
        self.assertTrue(any(script["src"].endswith("/app.js") for script in snap["scripts"]))
        self.assertEqual(snap["storage"]["local"].get("demo"), "1")
        self.assertTrue(any(r.endswith("/app.js") for r in snap["resources"]))

    def test_hook_captures_args_and_return(self) -> None:
        call = cdp_toolkit.run_hook(
            self.chrome.cdp_url,
            "window.__testAdd",
            trigger="window.__testAdd(2, 3)",
            target_url=self.base_url,
            timeout=8,
        )
        self.assertTrue(call["done"], call)
        self.assertEqual(call["captures"][0]["args"], [2, 3], call)
        self.assertEqual(call["errors"], [], call)

        ret = cdp_toolkit.run_hook(
            self.chrome.cdp_url,
            "window.__testAdd",
            trigger="window.__testAdd(10, 5)",
            capture_return=True,
            target_url=self.base_url,
            timeout=8,
        )
        self.assertTrue(ret["done"], ret)
        self.assertEqual(ret["pairs"][0]["args"], [10, 5], ret)
        self.assertEqual(ret["pairs"][0]["returnValue"], 15, ret)

        miss = cdp_toolkit.run_hook(
            self.chrome.cdp_url,
            "window.__testAdd",
            trigger="1 + 1",
            target_url=self.base_url,
            timeout=0.3,
        )
        self.assertFalse(miss["done"], miss)
        self.assertEqual(miss["captures"], [])

        with self.assertRaises(cdp_toolkit.CDPError):
            cdp_toolkit.run_hook(
                self.chrome.cdp_url,
                "123",
                trigger="1",
                target_url=self.base_url,
                timeout=2,
            )

    def test_export_client(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            summary = cdp_toolkit.capture_page(
                self.base_url + "/index.html",
                Path(td) / "capture",
                cdp_url=self.chrome.cdp_url,
                wait_ms=900,
                timeout=20,
            )
            client_dir = Path(td) / "client"
            exported = cdp_toolkit.export_client(summary["har"], client_dir)
            self.assertGreaterEqual(exported["endpoint_count"], 1, exported)
            api = json.loads((client_dir / "api.json").read_text(encoding="utf-8"))
            endpoint = next(e for e in api["endpoints"] if e["operationName"] == "GetItems")
            self.assertEqual(endpoint["method"], "POST")
            self.assertEqual(endpoint["query"]["currencyCode"], "AUD")
            self.assertEqual(endpoint["query"]["ses"], "[REDACTED]")
            self.assertIn("ses", endpoint["query"])
            self.assertNotIn("abc123", (client_dir / "api.json").read_text(encoding="utf-8"))
            self.assertNotIn("abc123", (client_dir / "secrets.template.json").read_text(encoding="utf-8"))
            self.assertNotIn("abc123", str(endpoint["headers"].get(":path", "")))
            secrets = json.loads((client_dir / "secrets.template.json").read_text(encoding="utf-8"))
            self.assertIn("ses", secrets["query"])
            self.assertTrue((client_dir / "client.py").exists())

            # Generated client must be importable and actually call the live server.
            (client_dir / "secrets.json").write_text(
                json.dumps({"query": {"ses": "abc123"}}), encoding="utf-8"
            )
            spec = importlib.util.spec_from_file_location("generated_client", client_dir / "client.py")
            assert spec and spec.loader
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            self.assertIn(endpoint["name"], module.list_endpoints())
            response = getattr(module, endpoint["name"])()
            self.assertEqual(len(response["data"]["items"]), 2, response)

            with self.assertRaises(ValueError):
                cdp_toolkit.export_client(summary["har"], Path(td) / "bad", site="https://no-such.example")

    def _capture_orders(self, td: str) -> tuple[Path, Path]:
        host = urlsplit(self.base_url).hostname
        state = Path(td) / "state.json"
        state.write_text(
            json.dumps(
                {
                    "cookies": [
                        {"name": "sid", "value": ORDERS_SESSION, "domain": host, "path": "/", "httpOnly": True},
                        {"name": "sid", "value": "other-site-secret", "domain": "example.com", "path": "/"},
                    ],
                    "origins": [],
                }
            ),
            encoding="utf-8",
        )
        out = Path(td) / "orders"
        cdp_toolkit.capture_page(
            self.base_url + "/orders.html",
            out,
            cdp_url=self.chrome.cdp_url,
            wait_ms=900,
            timeout=20,
            storage_state=state,
            storage_state_out=Path(td) / "saved.json",
        )
        return out, state

    def test_signed_in_client_and_verify(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            out, state = self._capture_orders(td)
            client_dir = Path(td) / "client"
            exported = cdp_toolkit.export_client(out / "capture.har", client_dir, with_session=state)
            self.assertEqual(
                sorted(exported["endpoints"]),
                [
                    "get_orders_api_logout",
                    "get_orders_api_profile",
                    "post_orders_graphql_getorders",
                    "post_orders_graphql_saveorder",
                ],
            )
            self.assertGreaterEqual(exported["skipped_requests"], 1)
            secrets_path = client_dir / "secrets.json"
            secrets = json.loads(secrets_path.read_text(encoding="utf-8"))
            self.assertEqual([c["value"] for c in secrets["cookies"]], [ORDERS_SESSION])
            self.assertEqual(secrets["headers"]["x-csrf-token"], ORDERS_TOKEN)
            self.assertEqual(secrets_path.stat().st_mode & 0o777, 0o600)
            self.assertEqual((client_dir / ".gitignore").read_text(encoding="utf-8"), "secrets.json\n")
            for name in ("api.json", "client.py", "secrets.template.json"):
                text = (client_dir / name).read_text(encoding="utf-8")
                self.assertNotIn(ORDERS_TOKEN, text)
                self.assertNotIn(ORDERS_SESSION, text)

            # Only the read-only endpoints are called.
            ORDERS_CALLS.clear()
            result = cdp_toolkit.verify_client(client_dir)
            self.assertTrue(result["ok"], result)
            self.assertEqual(sorted(ORDERS_CALLS), ["GetOrders", "profile"])
            self.assertEqual((result["verified"], result["skipped"]), (2, 2), result)
            cdp_toolkit.verify_client(client_dir, allow=["post_orders_graphql_saveorder"])
            self.assertIn("SaveOrder", ORDERS_CALLS)
            self.assertNotIn("logout", ORDERS_CALLS)
            with self.assertRaises(ValueError):
                cdp_toolkit.verify_client(client_dir, allow=["no_such_endpoint"])

            # An ended session stops the check after the first refused call.
            secrets["cookies"][0]["expires"] = 1
            secrets_path.write_text(json.dumps(secrets), encoding="utf-8")
            ORDERS_CALLS.clear()
            ended = subprocess.run(
                [sys.executable, str(HERE / "cdp_toolkit.py"), "verify-client", str(client_dir)],
                text=True,
                capture_output=True,
                timeout=25,
            )
            self.assertEqual(ended.returncode, 1, ended.stderr)
            self.assertEqual(len(ORDERS_CALLS), 1)
            self.assertIn("missing, expired", ended.stdout)
            self.assertNotIn(ORDERS_TOKEN, ended.stdout)

            # A redirect to another site must not take the session along.
            spec = importlib.util.spec_from_file_location("orders_client", client_dir / "client.py")
            assert spec and spec.loader
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            module.ENDPOINTS["leave"] = {"method": "GET", "path": "/leave"}
            with self.assertRaisesRegex(module.SessionError, "Redirected to"):
                module.call("leave")

    def test_redacted_copies_hold_no_credentials(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            out, _state = self._capture_orders(td)
            self.assertIn(ORDERS_TOKEN, (out / "capture.har").read_text(encoding="utf-8"))
            for path in (out / "redacted").iterdir():
                text = path.read_text(encoding="utf-8")
                self.assertNotIn(ORDERS_TOKEN, text, path.name)
                self.assertNotIn(ORDERS_SESSION, text, path.name)
            har = (out / "redacted" / "capture.har").read_text(encoding="utf-8")
            self.assertIn("currencyCode", har)
            self.assertIn("AUD", har)
            for state_path in (out / "storage-state.json", Path(td) / "saved.json"):
                self.assertEqual(state_path.stat().st_mode & 0o777, 0o600)

    def test_read_only_rules(self) -> None:
        def reason(method: str, path: str = "/x", query: dict | None = None, body: object = None, op: str | None = None):
            return cdp_toolkit._why_not_read_only(
                {"method": method, "path": path, "query": query or {}, "requestBody": body, "operationName": op}
            )

        for path in ("/api/orders", "/settings", "/address", "/api/resets-list", "/payments"):
            self.assertIsNone(reason("GET", path), path)
        for path in ("/logout", "/api/deleteOrder/3", "/api/sign-out", "/api/order_cancel"):
            self.assertIsNotNone(reason("GET", path), path)
        self.assertIsNotNone(reason("GET", "/api", {"action": "deleteItem"}))
        self.assertIsNotNone(reason("PUT"))
        self.assertIsNotNone(reason("POST", body={"a": 1}))
        for document, safe in (
            ("query A { a }", True),
            ("{ a }", True),
            ('query A { a(text: "mutation {") } # mutation', True),
            ("fragment F on T { a } query A { ...F }", True),
            ("mutation A { a }", False),
            ("query A { a } mutation B { b }", False),
            ("subscription A { a }", False),
            ("query A { a", False),
        ):
            self.assertEqual(reason("POST", body={"query": document}, op="A") is None, safe, document)
        self.assertIsNotNone(reason("POST", body={"extensions": {"persistedQuery": {}}}, op="A"))

    def test_evidence_manifest_redaction_expectations_and_negative(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            out = Path(td) / "capture"
            summary = cdp_toolkit.capture_page(
                self.base_url + "/index.html",
                out,
                cdp_url=self.chrome.cdp_url,
                wait_ms=700,
                timeout=20,
                expected={"GetItems": 2},
            )
            self.assertTrue(summary["ok"], summary)
            self.assertTrue(summary["verification"]["ok"], summary)
            self.assertEqual(summary["verification"]["actual"], {"GetItems": 2})
            self.assertTrue((out / "manifest.json").exists())
            self.assertTrue((out / "redacted" / "capture.json").exists())
            self.assertTrue((out / "redacted" / "capture.har").exists())
            verified = cdp_toolkit.verify_capture(out)
            self.assertTrue(verified["ok"], verified)
            self.assertGreaterEqual(verified["checked_files"], 4, verified)

            raw_capture = (out / "capture.json").read_text(encoding="utf-8")
            self.assertIn("abc123", raw_capture)
            redacted_capture = (out / "redacted" / "capture.json").read_text(encoding="utf-8")
            self.assertNotIn("abc123", redacted_capture)
            self.assertIn("currencyCode=AUD", redacted_capture)
            redacted_har = (out / "redacted" / "capture.har").read_text(encoding="utf-8")
            self.assertNotIn("abc123", redacted_har)
            self.assertIn("currencyCode", redacted_har)
            manifest = json.loads((out / "manifest.json").read_text(encoding="utf-8"))
            self.assertEqual(manifest["verification"]["expected"], {"GetItems": 2})
            self.assertEqual(manifest["records"]["GetItems"]["record_count"], 2)

            # Tampering with a raw file must fail manifest verification.
            records_path = Path(summary["records"]["GetItems"]["records_path"])
            records_path.write_text(records_path.read_text(encoding="utf-8") + '{"id": 999}\n', encoding="utf-8")
            tampered = cdp_toolkit.verify_capture(out)
            self.assertFalse(tampered["ok"], tampered)
            self.assertTrue(any("sha256 mismatch" in item for item in tampered["failures"]), tampered)

            # Count mismatch is a failed check, not a warning; strict raises.
            mismatch_dir = Path(td) / "mismatch"
            mismatch = cdp_toolkit.capture_page(
                self.base_url + "/index.html",
                mismatch_dir,
                cdp_url=self.chrome.cdp_url,
                wait_ms=500,
                timeout=20,
                expected="GetItems=3",
            )
            self.assertFalse(mismatch["ok"], mismatch)
            self.assertFalse(mismatch["verification"]["checks"][0]["ok"])
            self.assertEqual(mismatch["verification"]["checks"][0]["actual"], 2)
            self.assertFalse(cdp_toolkit.verify_capture(mismatch_dir)["ok"])
            with self.assertRaises(cdp_toolkit.CDPError):
                cdp_toolkit.capture_page(
                    self.base_url + "/index.html",
                    Path(td) / "strict-mismatch",
                    cdp_url=self.chrome.cdp_url,
                    wait_ms=300,
                    timeout=20,
                    expected="GetItems=3",
                    strict=True,
                )

    def test_wait_for_operation_and_negative(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            summary = cdp_toolkit.capture_page(
                self.base_url + "/slow.html",
                Path(td) / "slow",
                cdp_url=self.chrome.cdp_url,
                wait_ms=300,
                timeout=20,
                wait_for_operation="GetItems",
                wait_for_operation_timeout=3,
            )
            self.assertTrue(summary["ok"], summary)
            self.assertEqual(summary["records"]["GetItems"]["record_count"], 2, summary)
            with self.assertRaises(cdp_toolkit.CDPError):
                cdp_toolkit.capture_page(
                    self.base_url + "/index.html",
                    Path(td) / "missing-op",
                    cdp_url=self.chrome.cdp_url,
                    wait_ms=100,
                    timeout=20,
                    wait_for_operation="NoSuchOperation",
                    wait_for_operation_timeout=0.4,
                )

    def test_storage_state_extra_headers_and_session_rotation(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            state_path = Path(td) / "state.json"
            state_path.write_text(
                json.dumps(
                    {
                        "cookies": [
                            {
                                "name": "auth_cookie",
                                "value": "cookie-secret",
                                "url": self.base_url + "/",
                            }
                        ],
                        "origins": [
                            {
                                "origin": self.base_url,
                                "localStorage": [{"name": "token", "value": "local-secret"}],
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )
            out = Path(td) / "auth"
            saved_state = Path(td) / "saved-state.json"
            summary = cdp_toolkit.capture_page(
                self.base_url + "/auth.html",
                out,
                cdp_url=self.chrome.cdp_url,
                wait_ms=600,
                timeout=20,
                storage_state=state_path,
                storage_state_out=saved_state,
                extra_headers={"X-Demo": "injected"},
            )
            self.assertTrue(summary["ok"], summary)
            self.assertEqual(summary["storage_state_out"], str(saved_state))
            manifest = json.loads((out / "manifest.json").read_text(encoding="utf-8"))
            self.assertEqual(manifest["appliedStorageState"], {"cookies": 1, "origins": 1})
            captures = extract_network.load_captures(summary["capture_json"])
            who = next(c for c in captures if urlsplit(c.url).path == "/api/whoami")
            data = who.response_json
            self.assertIn("auth_cookie=cookie-secret", data["cookie"])
            self.assertEqual(data["header"], "injected")
            self.assertEqual(data["page"], "1")
            self.assertEqual(data["token"], "local-secret")

            saved = json.loads(saved_state.read_text(encoding="utf-8"))
            cookie = next(item for item in saved["cookies"] if item["name"] == "auth_cookie")
            self.assertEqual(cookie["value"], "cookie-secret")
            origin = next(item for item in saved["origins"] if item["origin"] == self.base_url)
            local = {item["name"]: item["value"] for item in origin["localStorage"]}
            self.assertEqual(local.get("token"), "local-secret")
            self.assertEqual(local.get("saved"), "yes")

            redacted = (out / "redacted" / "capture.json").read_text(encoding="utf-8")
            self.assertNotIn("cookie-secret", redacted)
            self.assertNotIn("local-secret", redacted)
            redacted_state = (out / "redacted" / "storage-state.json").read_text(encoding="utf-8")
            self.assertNotIn("cookie-secret", redacted_state)
            self.assertNotIn("local-secret", redacted_state)

            with self.assertRaises(ValueError):
                cdp_toolkit.capture_page(
                    self.base_url + "/auth.html",
                    Path(td) / "bad-state",
                    cdp_url=self.chrome.cdp_url,
                    wait_ms=50,
                    storage_state={"bad": "state"},
                )

        with tempfile.TemporaryDirectory() as td:
            summary = cdp_toolkit.capture_page(
                self.base_url + "/session-rotate.html",
                Path(td) / "rotate",
                cdp_url=self.chrome.cdp_url,
                wait_ms=600,
                timeout=20,
            )
            self.assertTrue(summary["ok"], summary)
            self.assertEqual(summary["session"]["distinct_tokens"], 2, summary["session"])
            self.assertTrue(summary["session"]["rotated"], summary["session"])
            self.assertIn("ses", summary["session"]["cookie_names"])

    def test_websocket_and_sse_capture(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            out = Path(td) / "realtime"
            summary = cdp_toolkit.capture_page(
                self.base_url + "/realtime.html",
                out,
                cdp_url=self.chrome.cdp_url,
                wait_ms=900,
                timeout=20,
            )
            self.assertTrue(summary["ok"], summary)
            self.assertGreaterEqual(summary["web_sockets"]["count"], 1, summary)
            self.assertGreaterEqual(summary["web_sockets"]["frame_count"], 1, summary)
            self.assertGreaterEqual(summary["event_sources"]["count"], 1, summary)
            self.assertGreaterEqual(summary["event_sources"]["event_count"], 1, summary)
            capture_doc = json.loads((out / "capture.json").read_text(encoding="utf-8"))
            ws_frames = [
                frame
                for socket in capture_doc["webSockets"]
                for frame in socket.get("frames") or []
            ]
            self.assertTrue(any(frame.get("payloadData") == "pong" for frame in ws_frames), ws_frames)
            sse_events = [
                event
                for source in capture_doc["eventSources"]
                for event in source.get("events") or []
            ]
            self.assertTrue(any(event.get("data") == "hello" for event in sse_events), sse_events)
            manifest = json.loads((out / "manifest.json").read_text(encoding="utf-8"))
            self.assertGreaterEqual(manifest["webSockets"]["frameCount"], 1)
            self.assertGreaterEqual(manifest["eventSources"]["eventCount"], 1)

    def test_sweep_pagination_dedupe_and_negative(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            out = Path(td) / "sweep"
            result = cdp_toolkit.sweep_capture(
                self.base_url + "/sweep.html",
                out,
                step_js="window.__next()",
                operation="GetPage",
                id_field="id",
                max_pages=6,
                expected_total=5,
                cdp_url=self.chrome.cdp_url,
                wait_ms=350,
                timeout=20,
                wait_for_operation="GetPage",
                wait_for_operation_timeout=3,
            )
            self.assertTrue(result["ok"], result)
            self.assertEqual(result["collected"], 5, result)
            self.assertEqual(result["duplicates"], 1, result)
            self.assertEqual(result["page_count"], 3, result)
            self.assertEqual(result["stop_reason"], "expected_total_reached", result)
            combined = Path(result["combined"]).read_text(encoding="utf-8").splitlines()
            self.assertEqual(len(combined), 5)
            self.assertTrue((out / "redacted" / "combined-GetPage.jsonl").exists())
            self.assertTrue(cdp_toolkit.verify_capture(out)["ok"])

            negative = cdp_toolkit.sweep_capture(
                self.base_url + "/sweep.html",
                Path(td) / "sweep-short",
                step_js="window.__next()",
                operation="GetPage",
                id_field="id",
                max_pages=1,
                expected_total=5,
                cdp_url=self.chrome.cdp_url,
                wait_ms=200,
                timeout=20,
                wait_for_operation="GetPage",
                wait_for_operation_timeout=3,
            )
            self.assertFalse(negative["ok"], negative)
            self.assertEqual(negative["collected"], 2, negative)
            self.assertEqual(negative["stop_reason"], "max_pages", negative)
            self.assertFalse(negative["verification"]["checks"][0]["ok"])

    def test_crawl_resume_and_failure(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            out = Path(td) / "crawl"
            urls = [self.base_url + "/index.html", self.base_url + "/api/items"]
            first = cdp_toolkit.crawl_urls(
                urls,
                out,
                cdp_url=self.chrome.cdp_url,
                wait_ms=400,
                timeout=20,
            )
            self.assertTrue(first["ok"], first)
            self.assertEqual(first["completed"], urls, first)
            self.assertEqual(first["failed"], [], first)
            state = json.loads((out / "crawl-state.json").read_text(encoding="utf-8"))
            self.assertEqual(state["urls"][urls[0]]["status"], "ok")
            self.assertEqual(state["urls"][urls[1]]["status"], "ok")
            self.assertTrue(cdp_toolkit.verify_capture(out)["ok"])

            second = cdp_toolkit.crawl_urls(
                urls,
                out,
                cdp_url=self.chrome.cdp_url,
                wait_ms=200,
                timeout=20,
            )
            self.assertTrue(second["ok"], second)
            self.assertEqual(second["skipped"], urls, second)
            self.assertEqual(second["completed"], [], second)

            fail_out = Path(td) / "crawl-fail"
            unreachable = "http://127.0.0.1:1/unreachable"
            failed = cdp_toolkit.crawl_urls(
                [urls[0], unreachable],
                fail_out,
                cdp_url=self.chrome.cdp_url,
                wait_ms=100,
                timeout=2,
            )
            self.assertFalse(failed["ok"], failed)
            self.assertEqual(len(failed["failed"]), 1, failed)
            fail_state = json.loads((fail_out / "crawl-state.json").read_text(encoding="utf-8"))
            self.assertEqual(fail_state["urls"][unreachable]["status"], "error")
            self.assertIn("error", fail_state["urls"][unreachable])

    def test_mcp_server(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            capture_dir = str(Path(td) / "mcp-capture")
            requests = [
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {"protocolVersion": "2025-03-26", "capabilities": {}, "clientInfo": {"name": "test"}},
                },
                {"jsonrpc": "2.0", "method": "notifications/initialized"},
                {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
                {
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "tools/call",
                    "params": {"name": "list_pages", "arguments": {}},
                },
                {
                    "jsonrpc": "2.0",
                    "id": 4,
                    "method": "tools/call",
                    "params": {
                        "name": "search_sources",
                        "arguments": {"query": "__testAdd", "target_url": self.base_url},
                    },
                },
                {
                    "jsonrpc": "2.0",
                    "id": 5,
                    "method": "tools/call",
                    "params": {"name": "no_such_tool", "arguments": {}},
                },
                {
                    "jsonrpc": "2.0",
                    "id": 6,
                    "method": "tools/call",
                    "params": {
                        "name": "capture_page",
                        "arguments": {
                            "url": self.base_url + "/index.html",
                            "out_dir": capture_dir,
                            "cdp_url": self.chrome.cdp_url,
                            "wait_ms": 700,
                        },
                    },
                },
                {
                    "jsonrpc": "2.0",
                    "id": 7,
                    "method": "tools/call",
                    "params": {
                        "name": "sweep_capture",
                        "arguments": {
                            "url": self.base_url + "/sweep.html",
                            "out_dir": str(Path(td) / "mcp-sweep"),
                            "step_js": "window.__next()",
                            "operation": "GetPage",
                            "id_field": "id",
                            "max_pages": 2,
                            "expected_total": 3,
                            "cdp_url": self.chrome.cdp_url,
                            "wait_ms": 250,
                            "wait_for_operation": "GetPage",
                        },
                    },
                },
                {
                    "jsonrpc": "2.0",
                    "id": 8,
                    "method": "tools/call",
                    "params": {
                        "name": "crawl_urls",
                        "arguments": {
                            "urls": [self.base_url + "/index.html"],
                            "out_dir": str(Path(td) / "mcp-crawl"),
                            "cdp_url": self.chrome.cdp_url,
                            "wait_ms": 300,
                        },
                    },
                },
                {
                    "jsonrpc": "2.0",
                    "id": 9,
                    "method": "tools/call",
                    "params": {
                        "name": "verify_capture",
                        "arguments": {"capture_dir": capture_dir},
                    },
                },
                {
                    "jsonrpc": "2.0",
                    "id": 10,
                    "method": "tools/call",
                    "params": {
                        "name": "diff_captures",
                        "arguments": {
                            "baseline_path": str(Path(capture_dir) / "capture.json"),
                            "current_path": str(Path(capture_dir) / "capture.json"),
                        },
                    },
                },
                {
                    "jsonrpc": "2.0",
                    "id": 11,
                    "method": "tools/call",
                    "params": {
                        "name": "replay_conformance",
                        "arguments": {
                            "har_path": str(Path(capture_dir) / "capture.har")
                        },
                    },
                },
                {"jsonrpc": "2.0", "id": 12, "method": "shutdown", "params": {}},
                {"jsonrpc": "2.0", "method": "exit"},
            ]
            payload = "\n".join(json.dumps(item) for item in requests) + "\n"
            proc = subprocess.run(
                [sys.executable, str(HERE / "cdp_toolkit.py"), "mcp", "--cdp", self.chrome.cdp_url],
                input=payload,
                text=True,
                capture_output=True,
                timeout=25,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            replies = [json.loads(line) for line in proc.stdout.splitlines() if line.strip()]
            by_id = {reply["id"]: reply for reply in replies if "id" in reply}
            self.assertEqual(by_id[1]["result"]["serverInfo"]["name"], "api-reverse-engineering-toolkit")
            tool_names = {tool["name"] for tool in by_id[2]["result"]["tools"]}
            self.assertTrue(
                {
                    "capture_page",
                    "sweep_capture",
                    "crawl_urls",
                    "verify_capture",
                    "diff_captures",
                    "replay_conformance",
                    "search_sources",
                    "run_hook",
                    "export_client",
                    "verify_client",
                    "graphql_sdl",
                }
                <= tool_names
            )
            pages_payload = json.loads(by_id[3]["result"]["content"][0]["text"])
            self.assertTrue(any((p.get("url") or "").startswith(self.base_url) for p in pages_payload))
            search_payload = json.loads(by_id[4]["result"]["content"][0]["text"])
            self.assertGreaterEqual(search_payload["match_count"], 1, search_payload)
            self.assertFalse(by_id[4]["result"]["isError"])
            self.assertTrue(by_id[5]["result"]["isError"])
            self.assertIn("unknown tool", by_id[5]["result"]["content"][0]["text"])
            capture_payload = json.loads(by_id[6]["result"]["content"][0]["text"])
            self.assertTrue(Path(capture_payload["har"]).exists())
            self.assertEqual(capture_payload["records"]["GetItems"]["record_count"], 2)
            self.assertFalse(by_id[6]["result"]["isError"])

            sweep_payload = json.loads(by_id[7]["result"]["content"][0]["text"])
            self.assertTrue(sweep_payload["ok"], sweep_payload)
            self.assertEqual(sweep_payload["collected"], 3, sweep_payload)
            self.assertFalse(by_id[7]["result"]["isError"])
            crawl_payload = json.loads(by_id[8]["result"]["content"][0]["text"])
            self.assertTrue(crawl_payload["ok"], crawl_payload)
            self.assertEqual(crawl_payload["completed"], [self.base_url + "/index.html"])
            verify_payload = json.loads(by_id[9]["result"]["content"][0]["text"])
            self.assertTrue(verify_payload["ok"], verify_payload)
            diff_payload = json.loads(by_id[10]["result"]["content"][0]["text"])
            self.assertFalse(diff_payload["changed"], diff_payload)
            self.assertFalse(diff_payload["breaking"], diff_payload)
            conformance_payload = json.loads(by_id[11]["result"]["content"][0]["text"])
            self.assertTrue(conformance_payload["ok"], conformance_payload)
            self.assertGreaterEqual(conformance_payload["checked"], 1, conformance_payload)
            self.assertFalse(by_id[11]["result"]["isError"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
