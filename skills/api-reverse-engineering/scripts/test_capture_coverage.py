#!/usr/bin/env python3
"""Tests for capture_coverage.py: a made-up site that hides things, and made-up captures.

Run from this directory: `python3 test_capture_coverage.py -v`.
"""
from __future__ import annotations

import json
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import capture_coverage as coverage
import cdp_toolkit
import redact

HOME = """<!doctype html><title>Home</title>
<nav><button aria-expanded="false" onclick="
  this.setAttribute('aria-expanded', 'true');
  document.getElementById('m').innerHTML = '<a href=/manage/payouts.html>Payouts</a>'">Finance</button><div id="m"></div></nav>
<a href="/manage/orders.html">Orders</a> <a href="/manage/private.html">Private</a>
<a href="/manage/delete_property.html">Delete</a> <a href="/logout">Log out</a>
<button id="danger" aria-expanded="false" onclick="fetch('/api/danger')">Not in the navigation</button>
<script src="/app.js"></script>"""
APP = """const routes = ["/manage/statements.html"];
const q = 'query PayoutHistory($from: Date) { payoutHistory(from: $from) { id } }';
const m = 'mutation CancelOrder { cancelOrder { id } }';"""
ORDERS = """<!doctype html><title>Orders</title><script>
fetch('/graphql', {method: 'POST', headers: {'content-type': 'application/json'}, body: JSON.stringify({
  operationName: 'Orders', query: 'query Orders { orders { id } }', variables: {offset: 0, rowsPerPage: 3}})})</script>"""
LOGIN = "<!doctype html><title>Sign in</title><form><input type=password></form>"


class _Site(BaseHTTPRequestHandler):
    asked: list[str] = []

    def log_message(self, *_args):
        return

    def _send(self, body: str, kind: str = "text/html", status: int = 200, **headers: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        for name, value in headers.items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(body.encode())

    def do_GET(self) -> None:  # noqa: N802
        self.asked.append(self.path)
        path = self.path.split("?")[0]
        if path == "/home.html":
            self._send(HOME)
        elif path == "/app.js":
            self._send(APP, "text/javascript")
        elif path == "/manage/orders.html":
            self._send(ORDERS)
        elif path == "/manage/private.html":
            self._send("", status=302, Location="/login")
        elif path == "/login":
            self._send(LOGIN)
        else:
            self._send("<!doctype html><title>Page</title>")

    def do_POST(self) -> None:  # noqa: N802
        self.rfile.read(int(self.headers.get("Content-Length", 0)))
        rows = [{"id": f"order-{n}"} for n in range(3)]
        self._send(json.dumps({"data": {"orders": {"totalRecords": 5, "rows": rows}}}), "application/json")


def _request(name: str, variables: dict, data: object, status: int | None = 200, **extra: object) -> dict:
    return {
        "url": "https://shop.test/graphql", "method": "POST", "statusCode": status, "mimeType": "application/json",
        "resourceType": "XHR", "requestBody": json.dumps({"operationName": name, "variables": variables}),
        "responseBody": json.dumps({"data": data, **extra}),
    }


class CoverageTest(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.dir = Path(temp.name)

    def _report(self, *requests: dict, **options: object) -> dict:
        (self.dir / "capture.json").write_text(json.dumps({"url": "https://shop.test/a.html", "requests": list(requests)}))
        return coverage.build_coverage([self.dir], **options)

    @staticmethod
    def _open(report: dict) -> set[tuple[str, str]]:
        return {(item["name"].split(" ")[0], item["status"]) for item in report["open"]}

    def test_crawl_finds_hidden_pages_and_is_not_fooled(self) -> None:
        server = ThreadingHTTPServer(("127.0.0.1", 0), _Site)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        base = f"http://127.0.0.1:{server.server_address[1]}"
        _Site.asked.clear()

        plain = cdp_toolkit.crawl_urls([base + "/home.html?account=7"], self.dir / "plain", wait_ms=200)
        self.assertTrue(plain["ok"])
        self.assertEqual(plain["result"], "open_items")
        names = {item["name"] for item in plain["coverage"]["open"]}
        self.assertLessEqual({"/manage/orders.html", "/manage/statements.html", "PayoutHistory"}, names)
        self.assertNotIn("/manage/payouts.html", names, "the closed menu hides it")
        self.assertIn("closed menu: Finance", json.dumps(json.loads(Path(plain["coverage"]["path"]).read_text())["unopened_controls"]))

        found = cdp_toolkit.crawl_urls([base + "/home.html?account=7"], self.dir / "found", wait_ms=200, discover=5)
        self.assertEqual(found["discovery"]["stopped"], "nothing_new", found["discovery"])
        for path in ("orders", "payouts", "statements"):
            self.assertIn(f"{base}/manage/{path}.html?account=7", found["discovery"]["opened"])
        self.assertFalse(found["ok"], "one page landed on the sign-in page")
        report = json.loads(Path(found["coverage"]["path"]).read_text())
        self.assertLessEqual(
            {("Orders", "short"), ("PayoutHistory", "never_called"), ("/manage/private.html", "sign_in")}, self._open(report)
        )
        self.assertLessEqual(
            {"page:/manage/delete_property.html", "page:/logout", "operation:CancelOrder"}, set(report["held_back"])
        )
        for path in ("/manage/delete_property.html", "/logout", "/api/danger"):
            self.assertNotIn(path, " ".join(_Site.asked))

        limited = cdp_toolkit.crawl_urls([base + "/home.html"], self.dir / "limited", wait_ms=100, discover=5, max_pages=1)
        self.assertEqual(limited["discovery"]["stopped"], "page_limit")
        self.assertEqual(len(limited["discovery"]["opened"]), 1)

    def test_clean_capture_has_no_known_gaps_but_lists_blind_spots(self) -> None:
        report = self._report(_request("Orders", {}, {"orders": {"total": 2, "rows": [{"id": "aaaa1"}, {"id": "aaaa2"}]}}))
        self.assertEqual(report["result"], "no_known_gaps", report["open"])
        self.assertTrue(report["blind_spots"])

    def test_nothing_captured_is_never_clean(self) -> None:
        for options in ({}, {"focus": "zzz"}, {"skip": {".": "all of it"}}):
            report = self._report(**options)
            self.assertFalse(report["ok"])
            self.assertEqual([item["status"] for item in report["open"]], ["no_data_seen"])

    def test_pages_are_merged_and_repeats_do_not_hide_missing_rows(self) -> None:
        def page(offset: int, ids: list[str]) -> dict:
            return _request("Orders", {"offset": offset}, {"orders": {"total": 4, "rows": [{"id": i} for i in ids]}})

        good = self._report(page(0, ["a1", "a2"]), page(2, ["a3", "a4"]))
        self.assertTrue(good["ok"], good["open"])
        bad = self._report(page(0, ["a1", "a2"]), page(2, ["a2", "a3"]))
        self.assertEqual(self._open(bad), {("Orders", "short")})
        self.assertIn("1 rows came twice", bad["open"][0]["why"])

    def test_total_belongs_to_the_longest_list(self) -> None:
        def page(offset: int, rows: int) -> dict:
            return _request("Orders", {"offset": offset}, {"total": 3, "rows": [{"id": f"{offset}{n}"} for n in range(rows)], "shops": [{"id": "s1"}]})

        report = self._report(page(0, 3), page(3, 0))
        self.assertTrue(report["ok"], report["open"])

    def test_short_last_page_is_not_counted_as_another_list(self) -> None:
        def page(offset: int, rows: int, total: int) -> dict:
            return _request("Orders", {"offset": offset}, {"total": total, "shops": [{"id": "s1"}], "rows": [{"id": f"{offset}{n}"} for n in range(rows)]})

        good = self._report(page(0, 3, 4), page(3, 1, 4))
        self.assertTrue(good["ok"], good["open"])
        bad = self._report(page(0, 3, 5), page(3, 1, 5))
        self.assertIn("4 different rows of 5", bad["open"][0]["why"])

    def test_more_rows_than_the_total(self) -> None:
        def page(offset: int, ids: str, total: int) -> dict:
            return _request("Orders", {"offset": offset}, {"count": total, "rows": [{"id": f"id-{i}"} for i in ids]})

        report = self._report(page(0, "abc", 4), page(3, "de", 4))
        self.assertEqual(self._open(report), {("Orders", "over_total")})
        self.assertIn("5 different rows, but the server says 4", report["open"][0]["why"])
        # A count of the rows on each page is not a total.
        self.assertTrue(self._report(page(0, "abc", 3), page(3, "de", 2))["ok"])

    def test_answers_that_are_not_data(self) -> None:
        report = self._report(
            _request("Slow", {}, None, status=None),
            _request("Broken", {}, None, errors=[{"message": "no access"}]),
            _request("Empty", {}, {"payouts": []}),
            _request("Next", {}, {"rows": [{"id": "a"}], "pageInfo": {"hasNextPage": True}}),
            _request("Full", {"rowsPerPage": 2}, {"rows": [{"id": "a"}, {"id": "b"}]}),
        )
        self.assertEqual(
            self._open(report),
            {("Slow", "unfinished"), ("Broken", "failed"), ("Empty", "empty"), ("Next", "more_pages"), ("Full", "full_page")},
        )

    def test_scope_and_lists_that_disagree(self) -> None:
        def shops(name: str, numbers: range) -> dict:
            return _request(name, {}, {"shops": [{"id": 1000 + n} for n in numbers]})

        report = self._report(shops("AllShops", range(10)), shops("PaidShops", range(3, 12)), _request("Payouts", {"shopId": 1001}, {"sum": 1}))
        self.assertEqual(self._open(report), {("AllShops", "disagree"), ("PaidShops", "disagree"), ("AllShops", "partial_scope")})
        self.assertEqual([i["ids"] for i in report["open"] if i["status"] == "disagree"], [["1010", "1011"], ["1000", "1001", "1002"]])

    def test_focus_and_skip_are_counted(self) -> None:
        empty = [_request("Payouts", {}, {"rows": []}), _request("Banners", {}, {"rows": []})]
        focused = self._report(*empty, focus="payout")
        self.assertEqual(focused["open_count"], 1)
        self.assertEqual(focused["states"]["out_of_focus"], 1)
        skipped = self._report(*empty, skip={"Banners": "ads", "Payouts": "new account"})
        self.assertTrue(skipped["ok"])
        self.assertEqual(skipped["states"]["skipped"], 2)
        with self.assertRaises(ValueError):
            self._report(*empty, skip={"Payouts": " "})
        with self.assertRaises(FileNotFoundError):
            coverage.build_coverage([self.dir / "missing"])

    def test_sign_in_landing(self) -> None:
        self.assertTrue(coverage.landed_on_sign_in("https://a.test/x", "https://account.a.test/sign-in?op=1"))
        self.assertTrue(coverage.landed_on_sign_in("https://a.test/x", "https://a.test/x", password_field=True))
        self.assertFalse(coverage.landed_on_sign_in("https://a.test/login", "https://a.test/login", password_field=True))
        self.assertFalse(coverage.landed_on_sign_in("https://a.test/x", "https://a.test/y"))

    def test_redact_token_inside_an_encoded_url(self) -> None:
        for text in ("https://a.test/?back=https%3A%2F%2Fb.test%2F%3Fses%3Dabc123%26lang%3Den", "x%253Fses%253Dabc123%2526lang"):
            for clean in (redact.redact_text(text), redact.redact_url(text)):
                self.assertNotIn("abc123", clean)
                self.assertIn("lang", clean)


if __name__ == "__main__":
    unittest.main(verbosity=2)
