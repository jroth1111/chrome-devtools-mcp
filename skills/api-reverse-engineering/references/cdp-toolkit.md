# cdp_toolkit.py - combined best-of toolkit

`scripts/cdp_toolkit.py` is the single-file, stdlib-only implementation of the
mechanisms that made the dogfooded tools effective. It replaces the need to
install eight separate reverse-engineering tools for the common path: capture
from `document_start`, export HAR + exact bodies, infer GraphQL SDL, extract
records, search live sources, inspect page state, hook functions with
breakpoints, generate a client, and redact credentials.

Only Chrome/Chromium is required at runtime. No npm packages, extension, API
key, or third-party Python package.

## Mechanisms stolen

| Mechanism | Source project | In toolkit |
|---|---|---|
| CDP WebSocket client, `document_start` network capture, exact response bodies | chrome-devtools-mcp, rever-browser, mcp-chrome | `capture_page()`; `Page.enable` + `Network.enable` before `Page.navigate`; `Network.getResponseBody` |
| HAR 1.2 + mcp-chrome-compatible capture JSON | rever-browser, mcp-chrome | `capture.har`, `capture.json` (accepted by `extract_network.py`) |
| Invisible function-call breakpoint hooks | ghostwire | `run_hook()`: `Debugger.setBreakpointOnFunctionCall` + `evaluateOnCallFrame`; optional return-value breakpoint |
| Live script-source search + numbered window | Wirebrowser | `search_sources()`, `get_source_window()` via `Debugger.scriptParsed` + `Debugger.getScriptSource` |
| One-shot page inventory (forms, links, storage, scripts, resources) | Browser.RE Toolkit | `snapshot_page()` via one `Runtime.evaluate` |
| Deterministic GraphQL SDL inference | spectral's deterministic analyzer | `graphql_sdl.py`, wired into `capture` |
| Generated Python client + HAR replay | rever-browser | `export_client()` writes `api.json`, `client.py`, `secrets.template.json` |
| Boundary-aware redaction (fixes substring-`code` bug and URL `ses` leak) | api-reverse-engineer | `redact.py`; exported URLs, headers, query and body are redacted; `currencyCode` survives |
| MCP stdio server | chrome-devtools-mcp, mcp-chrome | `cdp_toolkit.py mcp [--cdp URL]` exposes 9 tools |

## CLI quick start

```bash
cd skills/api-reverse-engineering/scripts

# Launch headless Chrome automatically and capture a page into HAR + artifacts
python3 cdp_toolkit.py capture https://admin.booking.com/... /tmp/bdc-capture

# Attach to a signed-in Chrome started with --remote-debugging-port=9222
python3 cdp_toolkit.py capture https://admin.booking.com/... /tmp/bdc-capture \
  --cdp http://127.0.0.1:9222

# Capture artifacts: capture.har, capture.json, schema.graphql,
# records-<operation>.jsonl, sources/index.json + scripts

# Search live page scripts and show a numbered source window
python3 cdp_toolkit.py search-sources --cdp http://127.0.0.1:9222 \
  --target-url https://admin.booking.com searchReservations
python3 cdp_toolkit.py get-source-window --cdp http://127.0.0.1:9222 \
  --url https://admin.booking.com/.../bundle.js --line 12345

# Inventory forms, links, scripts, storage and loaded resources
python3 cdp_toolkit.py snapshot --cdp http://127.0.0.1:9222 \
  --target-url https://admin.booking.com

# Breakpoint-hook a function and capture args + return value
python3 cdp_toolkit.py hook --cdp http://127.0.0.1:9222 \
  --target-url https://admin.booking.com \
  --trigger "window.__myFn('probe')" "window.__myFn" --capture-return

# Generate a client from an existing HAR/capture
python3 cdp_toolkit.py export-client /tmp/bdc-dogfood/baseline/bookings.har \
  /tmp/bdc-client --site https://admin.booking.com

# MCP stdio server
python3 cdp_toolkit.py mcp --cdp http://127.0.0.1:9222
```

`--target-url` selects a page by URL substring. Without it, the first page
target is used. `capture` without `--cdp` launches Chrome headless; pass
`--cdp` to reuse a signed-in browser (cookies stay in that profile).

## Python API

```python
import cdp_toolkit

summary = cdp_toolkit.capture_page(
    "https://admin.booking.com/hotel/hoteladmin/groups/reservations/index.html",
    "/tmp/bdc-capture",
    cdp_url="http://127.0.0.1:9222",
    wait_ms=2000,
)
print(summary["request_count"], summary["graphql"]["query_count"])
print(summary["records"]["searchReservations"]["record_count"])

hits = cdp_toolkit.search_sources(
    "http://127.0.0.1:9222", "searchReservations", target_url="admin.booking.com"
)
window = cdp_toolkit.get_source_window(
    "http://127.0.0.1:9222", hits["matches"][0]["url"], hits["matches"][0]["line"]
)
snap = cdp_toolkit.snapshot_page("http://127.0.0.1:9222")
hook = cdp_toolkit.run_hook(
    "http://127.0.0.1:9222", "window.__myFn", trigger="window.__myFn(1, 2)",
    capture_return=True,
)
client = cdp_toolkit.export_client("/tmp/bookings.har", "/tmp/client")
```

## MCP tools

`cdp_toolkit.py mcp` speaks newline-delimited JSON-RPC (`initialize`,
`tools/list`, `tools/call`, `shutdown`, `exit`). Tools:

- `capture_page(url, out_dir, cdp_url?, wait_ms?, headless?, save_sources?)`
- `list_pages(cdp_url)`
- `search_sources(cdp_url, query, regex?, match_case?, include_vendor?, url_filter?, max_results?, target_url?)`
- `get_source_window(cdp_url, url, line, col?, before?, after?, max_line_chars?, target_url?)`
- `snapshot_page(cdp_url, target_url?)`
- `run_hook(cdp_url, expression, trigger?, capture_return?, timeout?, target_url?)`
- `export_client(har_path, out_dir, site?)`
- `extract_records(path, operation?, array_path?, id_field?, expect?)`
- `graphql_sdl(paths, operation?)`

A tool error is returned as an MCP result with `isError: true`; unknown tools
also fail closed.

## Capture output schema

- `capture.har` - HAR 1.2 entries with request/response headers, query string,
  post data, exact response body (`content.encoding = "base64"` when binary),
  timings, status and resource type.
- `capture.json` - `{url, title, capturedAt, requestCount, totalDurationMs,
  backend: "cdp", requests: [{requestId, url, method, statusCode, mimeType,
  requestBody, responseBody, base64Encoded, durationMs, ...}]}`; directly
  loadable by `extract_network.load_captures`.
- `schema.graphql` - inferred SDL when at least one GraphQL query parsed.
- `records-<operation>.jsonl` - extracted rows per operation, when found.
- `sources/index.json` + `sources/*` - every page script fetched via
  `Debugger.getScriptSource`, with URL, script id, bytes, line range and
  source map URL.
- `summary` JSON printed to stdout: request count, GraphQL query/operation
  counts, SDL bytes, per-operation record counts/paths, source count, runtime
  exceptions.

## Verification (run after last edit)

```bash
python3 test_toolkit.py -v       # 5 helper tests
python3 test_cdp_toolkit.py -v   # 7 end-to-end tests, headless Chrome
```

`test_cdp_toolkit.py` starts a local HTTP fixture and headless Chrome, then
proves:

- capture gets exact bodies, writes HAR + capture.json, infers SDL, extracts
  2 records and saves sources; an unreachable URL raises `CDPError`
- live source search finds `__testAdd` in `/app.js`, returns zero for a missing
  string, and returns a numbered window; missing script/line fail
- snapshot returns form action/fields, links, scripts, localStorage, resources
- hook captures args `[2, 3]`, and with `capture_return` captures
  `{args: [10, 5], returnValue: 15}`; non-function and no-call negatives
- `export_client` produces an importable client that calls the live server,
  preserves `currencyCode`, redacts `ses` in query, URL and `:path` header, and
  rejects a site with no captures
- MCP `initialize` / `tools/list` / `tools/call` (list pages, search sources)
  and unknown-tool error

BDC baseline check (offline HARs, no live auth needed):

- 3 HARs -> 43 GraphQL queries -> 9,816-byte SDL; `searchReservations` 16 rows
  (`$.searchReservations.reservations`), `paymentOverviewPropertyDetailsPayoutQuery`
  30 (`$.payoutDetails`), `PayoutHistoryByDateRange` 12 (`$.payoutHistoryMonths`)
- `bookings.har` -> 10 generated endpoints; `ses` redacted, `currencyCode`
  preserved (boundary test), no token in `api.json`.

## Limitations

- Requires Chrome/Chromium. CDP captures network bodies for requests the page
  makes; it does not decrypt TLS or read WebSocket frames.
- `hook` expression must evaluate to a function; `capture_return` uses
  `Debugger.getPossibleBreakpoints(..., restrictToFunction: true)` and captures
  the first return after the trigger. Recursive/multi-return calls need one
  trigger per call or a custom script.
- `search_sources` reads scripts the page loaded; vendor scripts are skipped
  unless `--include-vendor` (or `include_vendor: true`).
- `capture_page` waits for `Page.loadEventFired` plus a short network-idle
  window (bounded 3 s); long-polling/streaming pages need a larger `wait_ms` or
  a custom wait.
- `export_client` generates stdlib `urllib` code and a `secrets.json` template;
  it does not implement auth refresh. Fill secrets from the signed-in profile
  or cookies, never commit them.
- MCP `capture_page` launches its own headless Chrome unless `cdp_url` is
  supplied; pass the signed-in endpoint to reuse cookies.
