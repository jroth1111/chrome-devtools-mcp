# Executable helpers

Stdlib-only Python 3.10+ scripts distilled from the 15 dogfooded/surveyed
projects. They turn the control-layer rules into repeatable checks:

| Script | Job | Stolen from |
|---|---|---|
| `redact.py` | Boundary-aware credential redaction that preserves `currencyCode`, `countryCode`, `propertyCountryCode`, `statusCode`. | api-reverse-engineer's fail-closed recursive redaction, fixing its substring-`code` bug. |
| `extract_network.py` | Universal record extractor for HAR, ghostwire JSON, mcp-chrome JSON, api-reverse-engineer JSONL, and raw bodies; counts and verifies arrays. | rever-browser HAR/body store, mcp-chrome capture schema, ghostwire network schema, spectral operation pairing. |
| `har_replay.py` | Replays a HAR on localhost with origin rewriting and GraphQL `operationName` routing so tools can be compared on identical responses after auth expires. | rever-browser HAR import, Wirebrowser local replay workflow. |
| `graphql_sdl.py` | Deterministic GraphQL SDL inference from captured query documents + response values; no LLM key. | spectral's deterministic GraphQL analyzer (TypeRegistry -> SDL), stdlib reimplementation. |
| `test_toolkit.py` | Self-contained unittest suite: redaction preservation, all capture adapters, count-mismatch and malformed-query negatives, HAR replay routing/404s. | distilled from the dogfood assertions for the helpers above. |

 Run them from this directory (or add it to `PYTHONPATH`). No third-party
 packages are required.

```bash
python3 test_toolkit.py -v   # 5 tests, stdlib only
```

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
- `test_toolkit.py`: 5/5 tests pass (`test_extract_adapters`,
  `test_extract_har_and_negative_expect`, `test_graphql_sdl_and_malformed`,
  `test_har_replay_routing_and_negatives`,
  `test_redact_preserves_business_codes`), including red negatives.
