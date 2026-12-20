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

import extract_network
import graphql_sdl
import har_replay
import redact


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
