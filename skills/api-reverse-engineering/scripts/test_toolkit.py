#!/usr/bin/env python3
"""Self-contained tests for the executable helpers (stdlib only).

Run from this directory: ``python3 test_toolkit.py``.
Includes negative cases: redaction must keep business codes, count mismatch
must fail, malformed GraphQL must fail, unknown replay requests must 404.
"""
from __future__ import annotations

import json
import tempfile
import unittest
import urllib.error
import urllib.request
from pathlib import Path

import capture_tools
import extract_network
import graphql_sdl
import har_replay
import redact


def _conformance_fixture() -> dict:
    return {
        "log": {
            "version": "1.2",
            "entries": [
                {
                    "request": {
                        "method": "POST",
                        "url": "https://app.test/graphql",
                        "headers": [{"name": "Content-Type", "value": "application/json"}],
                        "postData": {
                            "mimeType": "application/json",
                            "text": json.dumps(
                                {
                                    "operationName": "GetItems",
                                    "query": "query GetItems { items { id name } }",
                                    "variables": {},
                                }
                            ),
                        },
                    },
                    "response": {
                        "status": 200,
                        "headers": [{"name": "Content-Type", "value": "application/json"}],
                        "content": {
                            "mimeType": "application/json",
                            "text": json.dumps(
                                {"data": {"items": [{"id": 1, "name": "a"}, {"id": 2, "name": "b"}]}}
                            ),
                        },
                    },
                },
                {
                    "request": {
                        "method": "POST",
                        "url": "https://app.test/api/mutate",
                        "headers": [{"name": "Content-Type", "value": "application/json"}],
                        "postData": {
                            "mimeType": "application/json",
                            "text": json.dumps({"action": "update", "id": 1}),
                        },
                    },
                    "response": {
                        "status": 200,
                        "headers": [{"name": "Content-Type", "value": "application/json"}],
                        "content": {
                            "mimeType": "application/json",
                            "text": json.dumps({"ok": True, "updated": 1}),
                        },
                    },
                },
                {
                    "request": {"method": "GET", "url": "https://app.test/api/items", "headers": []},
                    "response": {
                        "status": 200,
                        "headers": [{"name": "Content-Type", "value": "application/json"}],
                        "content": {
                            "mimeType": "application/json",
                            "text": json.dumps({"items": [{"id": 1}]}),
                        },
                    },
                },
            ],
        }
    }


def _har_fixture() -> dict:
    return {
        "log": {
            "version": "1.2",
            "entries": [
                {
                    "request": {"method": "GET", "url": "https://app.test/index.html", "headers": []},
                    "response": {
                        "status": 200,
                        "headers": [{"name": "Content-Type", "value": "text/html"}],
                        "content": {
                            "mimeType": "text/html",
                            "text": '<html><script src="https://app.test/app.js"></script></html>',
                        },
                    },
                },
                {
                    "request": {"method": "GET", "url": "https://app.test/app.js", "headers": []},
                    "response": {
                        "status": 200,
                        "headers": [{"name": "Content-Type", "value": "application/javascript"}],
                        "content": {
                            "mimeType": "application/javascript",
                            "text": "console.log('https://app.test/x')",
                        },
                    },
                },
                {
                    "request": {
                        "method": "POST",
                        "url": "https://app.test/graphql",
                        "headers": [],
                        "postData": {
                            "mimeType": "application/json",
                            "text": json.dumps(
                                {
                                    "operationName": "GetItems",
                                    "query": "query GetItems { items { id } }",
                                }
                            ),
                        },
                    },
                    "response": {
                        "status": 200,
                        "headers": [{"name": "Content-Type", "value": "application/json"}],
                        "content": {
                            "mimeType": "application/json",
                            "text": json.dumps({"data": {"items": [{"id": 1}, {"id": 2}]}}),
                        },
                    },
                },
            ],
        }
    }


class ToolkitTests(unittest.TestCase):
    def test_redact_preserves_business_codes(self) -> None:
        src = {
            "currencyCode": "AUD",
            "countryCode": "AU",
            "propertyCountryCode": "AU",
            "statusCode": 200,
            "code": "secret-code",
            "csrf-token": "tok",
            "nested": {"apiKey": "k", "ses": "s", "currencyCode": "NZD"},
        }
        before = json.dumps(src, sort_keys=True)
        out = redact.redact_obj(src)
        self.assertEqual(json.dumps(src, sort_keys=True), before, "input mutated")
        for key in ("currencyCode", "countryCode", "propertyCountryCode", "statusCode"):
            self.assertEqual(out[key], src[key], key)
        for key in ("code", "csrf-token"):
            self.assertEqual(out[key], "[REDACTED]", key)
        self.assertEqual(out["nested"]["currencyCode"], "NZD")
        self.assertEqual(out["nested"]["ses"], "[REDACTED]")
        url = redact.redact_url(
            "https://admin.booking.com/x?ses=deadbeef&currencyCode=AUD&code=secret&countryCode=AU"
        )
        self.assertNotIn("deadbeef", url)
        self.assertNotIn("secret", url)
        self.assertIn("currencyCode=AUD", url)
        self.assertIn("countryCode=AU", url)

    def test_redact_literals_and_known_values(self) -> None:
        for text in (
            "{'x-csrf-token': 'abc-12345'}",
            'headers["x-csrf-token"] = "abc-12345"',
            'setRequestHeader("x-csrf-token", "abc-12345")',
            '<meta name="csrf-token" content="abc-12345">',
            '<input value="abc-12345" type="hidden" name="_csrf_token">',
        ):
            self.assertNotIn("abc-12345", redact.redact_text(text), text)
        for text in ('{currencyCode:"AUD-AUD", code:"ERR_ABCDEF"}', '<meta name="author" content="abc-12345">'):
            self.assertEqual(redact.redact_text(text), text)

        values = redact.secret_values(
            [
                {"csrf": "tok-1234", "currencyCode": "AUDAUD", "password": "Password", "token": "string"},
                {"name": "Set-Cookie", "value": "sid=abc-999; Path=/\ntheme=dark"},
                "csrf_token=q%2Fw12%3D&a=1",
            ]
        )
        self.assertEqual(values, {"tok-1234", "abc-999", "q/w12="})
        pattern = redact.secret_pattern(values)
        self.assertEqual(
            redact.scrub({"tok-1234": ["a tok-1234", "q%2Fw12%3D", "AUDAUD"]}, pattern),
            {"tok-1234": ["a [REDACTED]", "[REDACTED]", "AUDAUD"]},
        )
        self.assertIsNone(redact.secret_pattern(set()))

    def test_extract_har_and_negative_expect(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "fixture.har"
            path.write_text(json.dumps(_har_fixture()), encoding="utf-8")
            caps = extract_network.load_captures(path)
            summary, rows = extract_network.extract_records(caps, operation="GetItems", expect=2)
            self.assertTrue(summary["ok"], summary)
            self.assertEqual(summary["array_path"], "$.items")
            self.assertEqual(len(rows), 2)
            bad, _ = extract_network.extract_records(caps, operation="GetItems", expect=3)
            self.assertFalse(bad["ok"])
            missing, _ = extract_network.extract_records(caps, operation="NoSuchOp")
            self.assertFalse(missing["ok"])

    def test_extract_adapters(self) -> None:
        req = json.dumps({"operationName": "GetItems", "query": "query GetItems { items { id } }"})
        resp = json.dumps({"data": {"items": [{"id": 1}, {"id": 2}]}})
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            files = {
                "ghostwire.json": {
                    "network": [
                        {
                            "method": "POST",
                            "url": "https://x.test/graphql",
                            "status": 200,
                            "post": req,
                            "body": resp,
                        }
                    ]
                },
                "mcp.json": {
                    "requests": [
                        {
                            "method": "POST",
                            "url": "https://x.test/graphql",
                            "status": "complete",
                            "statusCode": 200,
                            "requestBody": req,
                            "responseBody": resp,
                            "base64Encoded": False,
                        }
                    ]
                },
            }
            for name, doc in files.items():
                path = td / name
                path.write_text(json.dumps(doc), encoding="utf-8")
                summary, rows = extract_network.extract_records(
                    extract_network.load_captures(path), operation="GetItems", expect=2
                )
                self.assertTrue(summary["ok"], (name, summary))
                self.assertEqual(len(rows), 2)
            are = td / "are.jsonl"
            are.write_text(
                json.dumps(
                    {
                        "request": {
                            "method": "POST",
                            "url": "https://x.test/graphql",
                            "bodyRaw": req,
                        },
                        "response": {
                            "status": 200,
                            "body": {"data": {"items": [{"id": 1}, {"id": 2}]}},
                        },
                    }
                )
                + "\n",
                encoding="utf-8",
            )
            summary, rows = extract_network.extract_records(
                extract_network.load_captures(are), operation="GetItems", expect=2
            )
            self.assertTrue(summary["ok"], summary)
            self.assertEqual(len(rows), 2)

    def test_har_replay_routing_and_negatives(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "fixture.har"
            path.write_text(json.dumps(_har_fixture()), encoding="utf-8")
            replay = har_replay.HARReplay.from_files([path])
            server = replay.start("127.0.0.1", 0)
            port = server.server_address[1]
            origin = f"http://127.0.0.1:{port}"
            try:
                with urllib.request.urlopen(origin + "/index.html") as response:
                    html = response.read().decode("utf-8", "replace")
                    self.assertEqual(response.status, 200)
                    self.assertIn(origin, html)

                body = json.dumps(
                    {"operationName": "GetItems", "query": "query GetItems { items { id } }"}
                ).encode()
                request = urllib.request.Request(
                    origin + "/graphql",
                    data=body,
                    headers={"Content-Type": "application/json"},
                )
                with urllib.request.urlopen(request) as response:
                    self.assertEqual(
                        json.loads(response.read()),
                        {"data": {"items": [{"id": 1}, {"id": 2}]}},
                    )

                unknown = json.dumps(
                    {"operationName": "UnknownOp", "query": "query UnknownOp { x }"}
                ).encode()
                request = urllib.request.Request(
                    origin + "/graphql",
                    data=unknown,
                    headers={"Content-Type": "application/json"},
                )
                with urllib.request.urlopen(request) as response:
                    self.assertEqual(json.loads(response.read()), {"data": {}})

                with self.assertRaises(urllib.error.HTTPError) as ctx:
                    urllib.request.urlopen(origin + "/missing")
                self.assertEqual(ctx.exception.code, 404)
                ctx.exception.close()
            finally:
                server.shutdown()
                server.server_close()

            strict = har_replay.HARReplay.from_files([path], strict=True)
            server = strict.start("127.0.0.1", 0)
            port = server.server_address[1]
            try:
                unknown = json.dumps(
                    {"operationName": "UnknownOp", "query": "query UnknownOp { x }"}
                ).encode()
                request = urllib.request.Request(
                    f"http://127.0.0.1:{port}/graphql",
                    data=unknown,
                    headers={"Content-Type": "application/json"},
                )
                with self.assertRaises(urllib.error.HTTPError) as ctx:
                    urllib.request.urlopen(request)
                self.assertEqual(ctx.exception.code, 404)
                ctx.exception.close()
            finally:
                server.shutdown()
                server.server_close()

    def test_manifest_verify_diff_and_conformance(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "cap"
            (root / "redacted").mkdir(parents=True)
            (root / "capture.json").write_text('{"ok": true}', encoding="utf-8")
            (root / "redacted" / "capture.json").write_text('{"ok": true}', encoding="utf-8")
            manifest = {
                "schema": capture_tools.MANIFEST_SCHEMA,
                "verification": {"ok": True, "checks": [{"name": "capture", "ok": True}]},
                "rawFiles": [capture_tools.file_record(root, root / "capture.json")],
                "redactedFiles": [
                    capture_tools.file_record(root, root / "redacted" / "capture.json")
                ],
            }
            (root / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
            self.assertTrue(capture_tools.verify_capture(root)["ok"])
            self.assertTrue(capture_tools.verify_capture(root / "manifest.json")["ok"])

            (root / "capture.json").write_text('{"ok": false}', encoding="utf-8")
            tampered = capture_tools.verify_capture(root)
            self.assertFalse(tampered["ok"])
            self.assertTrue(any("sha256 mismatch" in item for item in tampered["failures"]), tampered)

            # Negative: missing manifest, escaping path, and failed verification.
            self.assertFalse(capture_tools.verify_capture(Path(td) / "missing")["ok"])
            escape = dict(manifest)
            escape["rawFiles"] = [{"path": "../outside", "bytes": 1, "sha256": "x"}]
            (root / "manifest.json").write_text(json.dumps(escape), encoding="utf-8")
            escaped = capture_tools.verify_capture(root)
            self.assertFalse(escaped["ok"])
            self.assertTrue(any("escapes" in item for item in escaped["failures"]), escaped)

            failed = dict(manifest)
            failed["verification"] = {"ok": False, "checks": [{"name": "x", "ok": False}]}
            (root / "manifest.json").write_text(json.dumps(failed), encoding="utf-8")
            self.assertFalse(capture_tools.verify_capture(root)["ok"])

        with tempfile.TemporaryDirectory() as td:
            base_path = Path(td) / "base.har"
            same_path = Path(td) / "same.har"
            changed_path = Path(td) / "changed.har"
            fixture = _har_fixture()
            fixture["log"]["entries"][2]["response"]["content"]["text"] = json.dumps(
                {"data": {"items": [{"id": 1, "name": "a"}, {"id": 2, "name": "b"}]}}
            )
            base_path.write_text(json.dumps(fixture), encoding="utf-8")
            same_path.write_text(json.dumps(fixture), encoding="utf-8")
            same = capture_tools.diff_captures(base_path, same_path)
            self.assertFalse(same["changed"])
            self.assertFalse(same["breaking"])

            changed = json.loads(json.dumps(fixture))
            gql = changed["log"]["entries"][2]
            gql["response"]["content"]["text"] = json.dumps({"data": {"items": [{"id": 1}]}})
            changed_path.write_text(json.dumps(changed), encoding="utf-8")
            diff = capture_tools.diff_captures(base_path, changed_path)
            self.assertTrue(diff["changed"])
            self.assertTrue(diff["breaking"])
            self.assertIn("fields_removed", diff["breaking_reasons"])
            self.assertIn("counts_decreased", diff["breaking_reasons"])
            self.assertIn("name", diff["fields_removed"]["GetItems"])
            self.assertFalse(diff["ok"])

            removed = json.loads(json.dumps(fixture))
            removed["log"]["entries"] = [
                item for item in removed["log"]["entries"] if "postData" not in item["request"]
                or "GetItems" not in item["request"]["postData"].get("text", "")
            ]
            removed_path = Path(td) / "removed.har"
            removed_path.write_text(json.dumps(removed), encoding="utf-8")
            removed_diff = capture_tools.diff_captures(base_path, removed_path)
            self.assertIn("GetItems", removed_diff["operations_removed"])
            self.assertIn("operations_removed", removed_diff["breaking_reasons"])

        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "conformance.har"
            path.write_text(json.dumps(_conformance_fixture()), encoding="utf-8")
            result = capture_tools.replay_conformance(path, expect={"GetItems": 2})
            self.assertTrue(result["ok"], result)
            self.assertEqual(result["checked"], 3, result)
            self.assertEqual(result["failed"], 0, result)
            self.assertTrue(all(item["ok"] for item in result["results"]), result)

            bad_expect = capture_tools.replay_conformance(path, expect="GetItems=3")
            self.assertFalse(bad_expect["ok"])
            self.assertTrue(any("expectation" in item for item in bad_expect["failures"]), bad_expect)

            only_gql = capture_tools.replay_conformance(path, operation="GetItems")
            self.assertTrue(only_gql["ok"], only_gql)
            self.assertEqual(only_gql["checked"], 1, only_gql)

            # Negative: two GraphQL responses share an operationName; replay
            # returns the first for both, so the second must mismatch.
            duplicate = _conformance_fixture()
            first = duplicate["log"]["entries"][0]
            second = json.loads(json.dumps(first))
            second["response"]["content"]["text"] = json.dumps(
                {"data": {"items": [{"id": 9, "name": "other"}]}}
            )
            duplicate["log"]["entries"].insert(1, second)
            dup_path = Path(td) / "duplicate.har"
            dup_path.write_text(json.dumps(duplicate), encoding="utf-8")
            mismatch = capture_tools.replay_conformance(dup_path, operation="GetItems")
            self.assertFalse(mismatch["ok"], mismatch)
            self.assertGreaterEqual(mismatch["failed"], 1, mismatch)
            self.assertTrue(any("mismatch" in item for item in mismatch["failures"]), mismatch)

            with self.assertRaises(ValueError):
                capture_tools.replay_conformance(path, expect="GetItems=abc")
            self.assertEqual(capture_tools.parse_expectations({"GetItems": 2}), {"GetItems": 2})
            self.assertEqual(capture_tools.parse_expectations(["GetItems=2"]), {"GetItems": 2})
            with self.assertRaises(ValueError):
                capture_tools.parse_expectations(["GetItems"])

    def test_graphql_sdl_and_malformed(self) -> None:
        cap = extract_network.Capture(
            source="fixture",
            index=0,
            url="https://x.test/graphql",
            method="POST",
            status=200,
            request_body=b"",
            response_body=b"",
            request_json={
                "query": "query GetItems($input: ItemsInput!) { items(input: $input) { id name } }",
                "operationName": "GetItems",
            },
            response_json={"data": {"items": [{"id": 1, "name": "x"}]}},
        )
        sdl, summary = graphql_sdl.build_sdl([cap])
        self.assertTrue(summary["ok"], summary)
        self.assertIn("items(input: ItemsInput!): [Items]", sdl)
        self.assertIn("type Items", sdl)
        self.assertIn("name: String", sdl)

        bad = extract_network.Capture(
            source="fixture",
            index=1,
            url="https://x.test/graphql",
            method="POST",
            status=200,
            request_body=b"",
            response_body=b"",
            request_json={"query": "query { items { id }", "operationName": None},
            response_json={"data": {}},
        )
        _, bad_summary = graphql_sdl.build_sdl([bad])
        self.assertFalse(bad_summary["ok"])
        self.assertTrue(bad_summary["errors"])


if __name__ == "__main__":
    unittest.main()
