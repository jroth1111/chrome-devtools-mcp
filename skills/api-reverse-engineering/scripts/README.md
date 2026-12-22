# Executable helpers

Stdlib-only Python 3.10+ scripts distilled from the 15 dogfooded/surveyed
projects. They turn the control-layer rules into repeatable checks:

| Script | Job | Stolen from |
|---|---|---|
| `redact.py` | Boundary-aware credential redaction that preserves `currencyCode`, `countryCode`, `propertyCountryCode`, `statusCode`; also removes tokens inside page scripts and HTML. | api-reverse-engineer's fail-closed recursive redaction, fixing its substring-`code` bug. |
| `extract_network.py` | Universal record extractor for HAR, ghostwire JSON, mcp-chrome JSON, api-reverse-engineer JSONL, and raw bodies; counts and verifies arrays. | rever-browser HAR/body store, mcp-chrome capture schema, ghostwire network schema, spectral operation pairing. |
| `har_replay.py` | Replays a HAR on localhost with origin rewriting and GraphQL `operationName` routing so tools can be compared on identical responses after auth expires. | rever-browser HAR import, Wirebrowser local replay workflow. |
| `graphql_sdl.py` | Deterministic GraphQL SDL inference from captured query documents + response values; no LLM key. | spectral's deterministic GraphQL analyzer (TypeRegistry -> SDL), stdlib reimplementation. |
| `capture_tools.py` | Evidence manifest verification (SHA-256/size/checks), capture diffing (operations/endpoints/fields/schema/counts), strict replay conformance (JSON/GraphQL incl. mutation POSTs). | breakinggood capture/mock, spectral verification, HAR replay. |
| `cdp_toolkit.py` | Combined CLI + MCP server: CDP capture -> HAR + bodies + SDL + records + sources + manifest/redacted, live source search/window, page snapshot, breakpoint hooks (args + return), client export with session and live check, redaction, storage-state auth handoff + session rotation, WebSocket/SSE, paginated sweep, resumable crawl, verify/diff/conformance. | chrome-devtools-mcp/rever/mcp-chrome capture, ghostwire breakpoint hooks, Wirebrowser source search, Browser.RE snapshot, spectral SDL, rever client export, ARE redaction fix, Playwright storage state, reverseloom resumable crawl. |
| `capture_coverage.py` | Lists what captures did not get: pages, calls, rows, IDs. Used by `cdp_toolkit.py coverage`. | see `../references/coverage.md`. |
| `id_links.py` | Finds IDs that one dataset has and a matching one lacks, in captures and in JSON/CSV files. Matches by value; knows no site. Removes rows from a copy to test whether that would be noticed. | see `../references/coverage.md`. |
| `known_before.py` | Compares a run with a list of what should exist and with the previous run. | see `../references/coverage.md`. |
| `test_toolkit.py` | Self-contained unittest suite: redaction preservation, all capture adapters, count-mismatch and malformed-query negatives, HAR replay routing/404s, manifest verify/diff/conformance negatives. | distilled from the dogfood assertions for the helpers above. |
| `test_cdp_toolkit.py` | End-to-end headless-Chrome suite for `cdp_toolkit.py`: capture/SDL/records/sources, source search/window, snapshot, hook args+return, generated client, MCP server, storage-state auth, WebSocket/SSE, expectations/manifest, sweep, crawl, plus negatives. | distilled from the combined toolkit behavior. |

 Run them from this directory (or add it to `PYTHONPATH`). No third-party
 packages are required.

```bash
python3 test_toolkit.py -v       # 7 helper tests, stdlib only
python3 test_cdp_toolkit.py -v   # 16 end-to-end tests, needs Chrome/Chromium
python3 test_capture_coverage.py # 17 tests, stdlib only
python3 test_id_links.py         # 27 tests, stdlib only
```

Chrome 159 on macOS was seen to close itself about 30 seconds after a headless
start. If `test_cdp_toolkit.py` then fails with "connection refused", run its
tests one at a time: `python3 test_cdp_toolkit.py CDPToolkitTests.test_snapshot_page`.

## redact.py

```bash
# URL: redact ses/token/code query values, keep currencyCode
python3 redact.py --url 'https://admin.booking.com/x?ses=deadbeef&currencyCode=AUD&code=secret'

# JSON / JSONL: recursive, boundary-aware key matching; does not mutate input
python3 redact.py capture.json
python3 redact.py capture.jsonl

# API
python3 -c 'import redact; print(redact.redact_obj({"currencyCode":"AUD","code":"x"}))'
```

Key matching is normalized (`-`/`_`/case-insensitive) and exact or
suffix-boundary: `code`, `csrf-token`, `authorization`, `cookie`, `ses`,
`token`, `secret`, `password`, `api-key` are redacted; `currencyCode`,
`countryCode`, `propertyCountryCode`, and `statusCode` survive. Header values
are redacted wholesale.

## extract_network.py

```bash
# BDC baseline: exact counts, redacted summary + JSONL output
python3 extract_network.py baseline/bookings.har \
  --operation searchReservations --expect 16 --redact \
  --out /tmp/bookings.jsonl

python3 extract_network.py baseline/payments_overview.har \
  --operation paymentOverviewPropertyDetailsPayoutQuery --expect 30

python3 extract_network.py baseline/payouts.har \
  --operation PayoutHistoryByDateRange --expect 12

# Inspect every array path before choosing one
python3 extract_network.py baseline/bookings.har --list-arrays
```

Adapters:

- HAR: `log.entries[].request` / `.response.content.text` (base64 decoded).
- ghostwire: `network[]` with `url`, `method`, `status`, `post`, `body`,
  `body_b64`.
- mcp-chrome: `requests[]` with `url`, `method`, `statusCode`, `requestBody`,
  `responseBody`, `base64Encoded`.
- api-reverse-engineer JSONL: `request.bodyRaw`/`request.body` and
  `response.body`.
- Raw response body: one capture, response JSON auto-parsed.

Selection:

- `--operation NAME` matches GraphQL `operationName` in the request or a
  top-level key in `data`.
- `--array-path PATH` selects an explicit path (e.g.
  `$.searchReservations.reservations`).
- Without either, it picks the largest dict array in the response.
- Summary reports `matched_requests`, `array_path`, `record_count`,
  `unique_count`, `id_field`, `total_records_fields` (e.g. `totalRecords`),
  source/status, sample keys and sample rows.
- `--expect N` makes a count mismatch exit 1; missing operation/array exits 1.
  A non-empty array with no `--expect` exits 0.

## har_replay.py

```bash
python3 har_replay.py --har baseline/bookings.har --port 8765
# in another shell:
curl 'http://127.0.0.1:8765/hotel/hoteladmin/groups/reservations/index.html'
```

- Serves every HAR response at its original path.
- Rewrites original origins in HTML/JS/JSON bodies and `Location` headers to
  the local replay origin, so page assets and XHR calls stay local.
- POSTs to GraphQL endpoints are routed by `operationName` to the matching
  captured request/response pair.
- Unknown GraphQL operations return `{"data":{}}` (HTTP 200) by default so a
  page can keep rendering; `--strict` returns 404 instead.
- Unknown GETs return 404; unknown non-GraphQL POSTs return `{}` by default.
- `--origin https://admin.booking.com` filters to one captured origin.
- `HARReplay.from_files([...]).start("127.0.0.1", 0)` is the test-friendly
  API; `server.server_address[1]` gives the ephemeral port.

## graphql_sdl.py

```bash
# Deterministic SDL from captured operations (no API key)
python3 graphql_sdl.py baseline/bookings.har \
  --operation searchReservations --out /tmp/searchReservations.graphql

# All operations in the HAR; prints summary JSON when --out is used
python3 graphql_sdl.py baseline/bookings.har --out /tmp/bookings.graphql
```

- Parses GraphQL query documents (operations, variables, aliases, fragments,
  inline fragments, directives, lists/objects) from HAR/JSONL/ghostwire/
  mcp-chrome/ARE captures or raw `.graphql` files.
- Pairs each operation with its response `data`, follows nested selections and
  first list elements, and infers scalar/object/list types (`String`, `Int`,
  `Float`, `Boolean`, `JSON`).
- Names object types from `__typename` when present, otherwise from field paths
  (`SearchReservationsOutput`, `Properties`, `Reservations`); merges repeated
  operations and fragments.
- Argument types come from variable definitions (`SearchReservationInput!`) or
  literal values.
- Malformed queries are reported in `errors`; if no query parses, `ok` is false
  and the CLI exits 1.

## capture_tools.py

Library helpers used by `cdp_toolkit.py` (no CLI; import from this directory):

```python
import capture_tools

capture_tools.verify_capture("/tmp/capture")
capture_tools.diff_captures("/tmp/baseline/capture.json", "/tmp/current/capture.json")
capture_tools.replay_conformance("/tmp/capture/capture.har", strict=True)
capture_tools.parse_expectations(["searchReservations=16", "PayoutHistoryByDateRange=12"])
```

- `verify_capture(dir)` checks `manifest.json` schema, path traversal, raw and
  `redacted/` file sizes/SHA-256, and `verification.ok`.
- `diff_captures(base, current)` compares GraphQL operations, request endpoint
  signatures, extracted field paths, inferred SDL lines, and record/unique
  counts; removed operations/endpoints/fields/schema lines and count decreases
  are breaking.
- `replay_conformance(har, site?, operation?, expect?, strict=True)` starts an
  ephemeral strict `HARReplay`, replays captured JSON/GraphQL requests
  (including mutation POSTs), normalizes the local origin, and compares status
  and response JSON; `expect` verifies extracted counts. Returns
  `{ok, checked, passed, failed, failures, results, expect}`.

## cdp_toolkit.py

The combined best-of implementation. Stdlib-only Python; requires Chrome or
Chromium for the CDP commands. Full details:
`../references/cdp-toolkit.md`.

```bash
# Launch headless Chrome and capture page -> HAR, bodies, SDL, records, sources
python3 cdp_toolkit.py capture https://example.test/app /tmp/capture

# Or attach to a signed-in Chrome (--remote-debugging-port=9222)
python3 cdp_toolkit.py capture https://example.test/app /tmp/capture \
  --cdp http://127.0.0.1:9222

# Live source search + numbered window (Wirebrowser mechanism)
python3 cdp_toolkit.py search-sources --cdp http://127.0.0.1:9222 \
  --target-url example.test searchReservations
python3 cdp_toolkit.py get-source-window --cdp http://127.0.0.1:9222 \
  --url https://example.test/app.js --line 120

# Page inventory (Browser.RE Toolkit mechanism)
python3 cdp_toolkit.py snapshot --cdp http://127.0.0.1:9222

# Invisible breakpoint hook (ghostwire mechanism)
python3 cdp_toolkit.py hook --cdp http://127.0.0.1:9222 \
  --trigger "window.__fn(1, 2)" "window.__fn" --capture-return

# Auth handoff, wait-for-operation, expectation gate, manifest + redacted/
python3 cdp_toolkit.py capture https://example.test/app /tmp/capture \
  --cdp http://127.0.0.1:9222 --storage-state state.json \
  --save-storage-state state.out.json --header "X-Tenant: acme" \
  --wait-for-operation GetItems --expect GetItems=2 --strict

# Paginated sweep with dedupe + total reconciliation
python3 cdp_toolkit.py sweep https://example.test/list /tmp/sweep \
  --cdp http://127.0.0.1:9222 --step-js "window.__next()" \
  --operation GetPage --id-field id --expected-total 5 --strict

# Resumable multi-URL crawl
python3 cdp_toolkit.py crawl https://example.test/a https://example.test/b \
  /tmp/crawl --cdp http://127.0.0.1:9222

# Find pages nobody named; then list what is still missing (exit 1 if anything is)
python3 cdp_toolkit.py crawl https://example.test/a /tmp/crawl \
  --cdp http://127.0.0.1:9222 --discover 3 --max-pages 40
python3 cdp_toolkit.py coverage /tmp/crawl /tmp/sweep --out /tmp/coverage.json
# The same for any folder of JSON or CSV files; the rules file is optional
python3 cdp_toolkit.py coverage ~/exports --rules ~/exports/rules.json --out /tmp/coverage.json
# With a list of what should exist, and compared with an earlier report
python3 cdp_toolkit.py coverage /tmp/crawl --expected expected.json --previous /tmp/old-coverage.json

# Verify evidence; diff captures; replay-conform captured API calls
python3 cdp_toolkit.py verify /tmp/capture
python3 cdp_toolkit.py diff /tmp/baseline/capture.json /tmp/current/capture.json --fail-on-change
python3 cdp_toolkit.py conformance /tmp/capture/capture.har --strict

# Client generation, signed in, then a live check with read-only calls
python3 cdp_toolkit.py export-client /tmp/capture/capture.har /tmp/client \
  --site https://admin.booking.com --with-session /tmp/state.json
python3 cdp_toolkit.py verify-client /tmp/client

# MCP stdio server (16 tools: capture, sweep, crawl, coverage, verify, diff, conformance,
# sources, snapshot, hook, export, verify-client, extract, sdl, ...)
python3 cdp_toolkit.py mcp --cdp http://127.0.0.1:9222
```

`capture` writes `capture.har`, `capture.json` (mcp-chrome-compatible, loadable
by `extract_network.py`; includes WebSocket frames, SSE events, session-token
summary), `schema.graphql` when GraphQL operations exist,
`records-<operation>.jsonl` per extracted operation, `sources/` with
`index.json` plus each script source, `manifest.json` (SHA-256/size for raw +
redacted files and verification checks), and `redacted/` copies. Optional
`--save-storage-state` writes Playwright-compatible `storage-state.json`
(cookies + localStorage). `sweep` writes per-page captures plus
`combined-<operation>.jsonl` and `manifest.json`; `crawl` writes per-URL
captures plus `crawl-state.json`, `coverage.json` and, with `--expected`,
`crawl-expected.json`.
`export-client` writes `api.json`, `client.py`, `secrets.template.json` and
`.gitignore`, plus `secrets.json` (owner-only) with `--with-session`;
URLs, headers, query values and bodies are redacted with `redact.py`
(`currencyCode` preserved).

## Verification evidence (2026-12-19 dogfood baseline)

- `extract_network.py`: bookings 16 / 9 properties / `totalRecords: 16`,
  payments 30 `payoutDetails`, payouts 12 `payoutHistoryMonths`; `--expect`
  mismatch exits 1; missing operation exits 1.
- `graphql_sdl.py`: all `baseline/bookings.har` operations -> 8 queries,
  2,491-byte SDL; malformed `query {` -> `ok: false`, exit 1.
- `har_replay.py`: synthetic HAR origin rewrite, operation routing, unknown
  operation `{"data":{}}`, unknown GET 404.
- `redact.py`: `currencyCode`/`countryCode`/`propertyCountryCode` preserved;
   `code`, headers, and `ses=` redacted; input not mutated.
- `test_toolkit.py`: 7/7 tests pass (`test_extract_adapters`,
  `test_extract_har_and_negative_expect`, `test_graphql_sdl_and_malformed`,
  `test_har_replay_routing_and_negatives`,
  `test_manifest_verify_diff_and_conformance`,
  `test_redact_preserves_business_codes`,
  `test_redact_literals_and_known_values`), including red negatives
  (tampered manifest file, duplicate-operation replay mismatch, count diff).
- `test_cdp_toolkit.py`: 16/16 tests pass (`test_list_pages_and_negative`,
  `test_capture_har_sdl_records_and_sources`,
  `test_storage_state_extra_headers_and_session_rotation`,
  `test_evidence_manifest_redaction_expectations_and_negative`,
  `test_websocket_and_sse_capture`,
  `test_wait_for_operation_and_negative`,
  `test_sweep_pagination_dedupe_and_negative`,
  `test_crawl_resume_and_failure`,
  `test_live_source_search_and_window`, `test_snapshot_page`,
  `test_hook_captures_args_and_return`, `test_export_client`,
  `test_signed_in_client_and_verify`, `test_read_only_rules`,
  `test_redacted_copies_hold_no_credentials`, `test_mcp_server`), including unreachable URL, missing script/line,
  non-function hook, no-call hook, no-capture site, unknown MCP tool,
  bad storage state, missing operation timeout, sweep total mismatch,
  and unreachable crawl URL negatives.
- CLI smoke (`capture`, `sweep`, `crawl`, `verify`, `diff`, `conformance`):
  capture 4 requests/verify ok/conformance 1 call ok/diff unchanged/sweep 3 rows
  over 2 pages (`expected_total_reached`)/crawl 2 completed then rerun skipped
  2/negative diff exit 2.
- `cdp_toolkit.py` on BDC baseline HARs: 43 GraphQL queries -> 9,816-byte SDL;
  `searchReservations` 16, `paymentOverviewPropertyDetailsPayoutQuery` 30,
  `PayoutHistoryByDateRange` 12; `bookings.har` -> 10 endpoints, `ses`
  redacted, no token in `api.json`.
- Both test files together take under a minute.
