# cdp_toolkit.py - combined best-of toolkit

`scripts/cdp_toolkit.py` is the single-file, stdlib-only implementation of the
mechanisms that made the dogfooded tools effective. It replaces the need to
install eight separate reverse-engineering tools for the common path: capture
from `document_start`, export HAR + exact bodies, infer GraphQL SDL, extract
records, search live sources, inspect page state, hook functions with
breakpoints, generate a client, redact credentials, hand off auth state,
capture WebSocket/SSE traffic, sweep paginated results, crawl with resume,
verify evidence manifests, diff captures, and replay-conform captured calls.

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
| Generated Python client + HAR replay | rever-browser | `export_client()` writes `api.json`, `client.py`, `secrets.template.json`, `.gitignore`, and `secrets.json` with a session; `verify_client()` tries it live |
| Boundary-aware redaction (fixes substring-`code` bug and URL `ses` leak) | api-reverse-engineer | `redact.py`; exported URLs, headers, query and body are redacted; `currencyCode` survives |
| Playwright storage-state auth handoff + session-rotation detection | dogfood auth churn; Playwright convention | `capture_page(storage_state=..., storage_state_out=...)`; inject cookies + localStorage before navigation, save state, report `distinct_tokens` / `rotated` |
| WebSocket + SSE capture | CDP `Network.webSocket*` / `Network.eventSourceMessageReceived` | `capture.json` `webSockets` / `eventSources`; manifest counts |
| Evidence manifest + redacted copies + count expectations | api-reverse-engineer redaction + spectral verification | `manifest.json` (SHA-256/size for raw + redacted files, verification checks), `redacted/`, `--expect NAME=N --strict`, `verify_capture()` |
| Paginated sweep, dedupe, total reconciliation | Wirebrowser pagination + reverseloom row discipline | `sweep_capture()`: per-page captures, `step_js`, dedupe by `id_field`, `expected_total` check |
| Resumable URL crawl with disk state | reverseloom `web-crawl` | `crawl_urls()`: `crawl-state.json`, skip completed URLs, retry failures |
| Page discovery + report of what is missing | Crawljax, ZAP, Katana (unvisited pages, menus, routes in scripts) | `crawl_urls(discover=N)`, `coverage`; see `coverage.md` |
| Capture regression diff + strict replay conformance | breakinggood capture/mock + HAR replay/spectral verification | `diff_captures()` (operations, endpoints, fields, schema, counts); `replay_conformance()` (JSON/GraphQL including mutations) |
| MCP stdio server | chrome-devtools-mcp, mcp-chrome | `cdp_toolkit.py mcp [--cdp URL]` exposes 16 tools |

## CLI quick start

```bash
cd skills/api-reverse-engineering/scripts

# Launch headless Chrome automatically and capture a page into HAR + artifacts
python3 cdp_toolkit.py capture https://admin.booking.com/... /tmp/bdc-capture

# Attach to a signed-in Chrome started with --remote-debugging-port=9222
python3 cdp_toolkit.py capture https://admin.booking.com/... /tmp/bdc-capture \
  --cdp http://127.0.0.1:9222

# Auth handoff + expected count gate
python3 cdp_toolkit.py capture https://admin.booking.com/... /tmp/bdc-capture \
  --cdp http://127.0.0.1:9222 \
  --storage-state /tmp/state.json --save-storage-state /tmp/state.out.json \
  --wait-for-operation searchReservations --expect searchReservations=16 --strict

# Capture artifacts: capture.har, capture.json, schema.graphql,
# records-<operation>.jsonl, sources/index.json + scripts, manifest.json,
# redacted/ copies; optional storage-state.json

# Paginated sweep with dedupe + total reconciliation
python3 cdp_toolkit.py sweep https://admin.booking.com/... /tmp/bdc-sweep \
  --cdp http://127.0.0.1:9222 --step-js "window.__next()" \
  --operation searchReservations --id-field id --expected-total 16 --strict

# Resumable multi-URL crawl (rerun skips completed URLs)
python3 cdp_toolkit.py crawl https://admin.booking.com/.../bookings \
  https://admin.booking.com/.../payments /tmp/bdc-crawl --cdp http://127.0.0.1:9222

# Find pages nobody named, then list what is still missing (exit 1 if anything is)
python3 cdp_toolkit.py crawl https://admin.booking.com/... /tmp/bdc-crawl \
  --cdp http://127.0.0.1:9222 --discover 3 --max-pages 40
python3 cdp_toolkit.py coverage /tmp/bdc-crawl /tmp/bdc-sweep

# Verify manifest hashes/checks, diff captures, replay-conform API calls
python3 cdp_toolkit.py verify /tmp/bdc-capture
python3 cdp_toolkit.py diff /tmp/baseline/capture.json /tmp/current/capture.json --fail-on-change
python3 cdp_toolkit.py conformance /tmp/bdc-capture/capture.har --strict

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

# Generate a signed-in client from a capture, then try it on the live site
python3 cdp_toolkit.py export-client /tmp/bdc-capture/capture.har \
  /tmp/bdc-client --site https://admin.booking.com --with-session /tmp/state.out.json
python3 cdp_toolkit.py verify-client /tmp/bdc-client

# MCP stdio server
python3 cdp_toolkit.py mcp --cdp http://127.0.0.1:9222
```

`--target-url` selects a page by URL substring. Without it, the first page
target is used. Tabs that the user or another agent controls through
chrome-devtools-mcp `--sharedBrowser` are skipped, or refused if selected. `capture` without `--cdp` launches Chrome headless; pass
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
print(summary["session"])            # cookie_names, distinct_tokens, rotated
print(summary["web_sockets"])        # count, frame_count
print(summary["event_sources"])      # count, event_count
print(summary["ok"], summary["verification"])

verified = cdp_toolkit.verify_capture("/tmp/bdc-capture")
diff = cdp_toolkit.diff_captures("/tmp/baseline/capture.json", "/tmp/current/capture.json")
conformance = cdp_toolkit.replay_conformance("/tmp/bdc-capture/capture.har", strict=True)
sweep = cdp_toolkit.sweep_capture(
    "https://admin.booking.com/...", "/tmp/bdc-sweep",
    step_js="window.__next()", operation="searchReservations",
    id_field="id", expected_total=16,
)
crawl = cdp_toolkit.crawl_urls(["https://admin.booking.com/.../bookings"], "/tmp/bdc-crawl")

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
client = cdp_toolkit.export_client("/tmp/bookings.har", "/tmp/client", with_session="/tmp/state.json")
checked = cdp_toolkit.verify_client("/tmp/client")   # read-only calls
```

## MCP tools

`cdp_toolkit.py mcp` speaks newline-delimited JSON-RPC (`initialize`,
`tools/list`, `tools/call`, `shutdown`, `exit`). Tools:

- `capture_page(url, out_dir, cdp_url?, wait_ms?, headless?, save_sources?, storage_state?, save_storage_state?, extra_headers?, wait_for_operation?, wait_for_operation_timeout?, expected?, navigate?, action_js?)`
- `sweep_capture(url, out_dir, step_js, operation?, id_field?, max_pages?, expected_total?, cdp_url?, headless?, wait_ms?, storage_state?, wait_for_operation?)`
- `crawl_urls(urls, out_dir, cdp_url?, headless?, wait_ms?, storage_state?, resume?, wait_for_operation?, discover?, max_pages?, focus?, skip?, expected?)`
- `coverage(paths, focus?, skip?, rules?, expected?, previous?, removal_test?, out?, limit?)`
- `verify_capture(capture_dir)`
- `diff_captures(baseline_path, current_path)`
- `replay_conformance(har_path, site?, operation?, expected?)`
- `list_pages(cdp_url)`
- `search_sources(cdp_url, query, regex?, match_case?, include_vendor?, url_filter?, max_results?, target_url?)`
- `get_source_window(cdp_url, url, line, col?, before?, after?, max_line_chars?, target_url?)`
- `snapshot_page(cdp_url, target_url?)`
- `run_hook(cdp_url, expression, trigger?, capture_return?, timeout?, target_url?)`
- `export_client(har_path, out_dir, site?, with_session?)`
- `verify_client(client_dir, allow?, timeout?)`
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
  requestBody, responseBody, base64Encoded, durationMs, ...}],
  webSockets: [{requestId, url, frames: [{direction, timestamp, opcode,
  payloadData}], closed, errors}], eventSources: [{requestId, url,
  events: [{timestamp, eventName, eventId, data}]}], session: {cookie_names,
  distinct_tokens, rotated}}`; directly loadable by
  `extract_network.load_captures`.
- `schema.graphql` - inferred SDL when at least one GraphQL query parsed.
- `records-<operation>.jsonl` - extracted rows per operation, when found.
- `sources/index.json` + `sources/*` - every page script fetched via
  `Debugger.getScriptSource`, with URL, script id, bytes, line range and
  source map URL.
- `manifest.json` - schema `cdp-toolkit-manifest/1`, `kind` (`capture` /
  `sweep` / `crawl`), `rawFiles` and `redactedFiles` (`path`, `bytes`,
  `sha256`), `operations`, `records`, `verification` (`ok`, expected/actual
  counts, per-check results), `session`, WebSocket/SSE counts, storage-state
  metadata and `actionResult`. `verify` checks hashes, sizes, path traversal,
  and the verification block.
- `redacted/` - redacted `capture.json`, `capture.har`, `schema.graphql`,
  `records-*.jsonl`, and `storage-state.json` when saved. Raw `ses` values
  and cookie/localStorage secrets are replaced, also inside page scripts and
  HTML. Every secret value the capture knows is removed wherever it occurs, and
  the `redacted_copies` check fails if one is left; business codes such as
  `currencyCode` survive.
- `storage-state.json` - Playwright-compatible `{cookies, origins}` when
  `--save-storage-state` is used; raw file stays in the capture directory,
  redacted copy is under `redacted/`.
- `summary` JSON printed to stdout: request count, GraphQL query/operation
  counts, SDL bytes, per-operation record counts/paths, source count, runtime
  exceptions, session/WebSocket/SSE summaries, verification result and
  manifest path.

## Generated client

`export-client` writes one function per API call. Pages, scripts and images are
left out and counted in `skipped_requests`.

- **Sign-in:** `--with-session` takes a file from `--save-storage-state` and
  writes `secrets.json` (owner-only, listed in `.gitignore`) with only that
  site's cookies and the captured tokens. Without it, fill in a copy of
  `secrets.template.json`.
- **Session ended:** a 401 or 403 raises `SessionError`. Sign in, capture and
  export again.
- **Safety:** redirects to another site are blocked. A redacted placeholder is
  never sent; a call whose recorded body had a private value removed raises
  `ValueError` until you pass the body.

`verify-client` calls each read-only endpoint once and reports `ok`, `failed` or
`skipped` without response data. GET/HEAD and GraphQL queries count as
read-only, except GETs whose address suggests a change (such as `delete` or
`logout`). It stops calling after the session is refused. Exit code 1 means a
call failed or nothing could be checked. `--allow NAME` calls a skipped endpoint
too, so use it only if the user agreed. The read-only check is a careful guess: a
site can still change something on a GET.

## Verification (run after last edit)

```bash
python3 test_toolkit.py -v       # 7 helper tests
python3 test_cdp_toolkit.py -v   # 16 end-to-end tests, headless Chrome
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
- signed-in client: works with `--with-session`, raises `SessionError` when the
  session ends; `verify_client` calls reads and skips writes
- redacted copies hold no known credential, including tokens in page scripts
- evidence manifest: expected count 2 passes; tampering a record file or
  expecting 3 fails; redacted copies hide `ses` while preserving
  `currencyCode`; `--strict` raises on mismatch
- storage-state auth: injected cookie + localStorage and extra header reach
  the page request; saved state captures cookie/localStorage; two `ses` tokens
  report `rotated: true`; invalid storage state raises `ValueError`
- WebSocket + SSE: sent/received frame `pong` and SSE event `hello` are
  captured and counted in the manifest
- `wait_for_operation`: delayed GraphQL request is awaited; a missing
  operation times out with `CDPError`
- sweep: two pages collect 3 unique rows, count 1 duplicate, stop on
  `expected_total_reached`; `max_pages=1` with `expected_total=5` fails
- crawl: two URLs complete; rerun skips both; unreachable URL records an
  error and fails the run
- sign-in landing: a page that ends on a sign-in form fails the capture
- discovery and coverage: `test_capture_coverage.py`, 17/17; comparing IDs:
  `test_id_links.py`, 27/27
- MCP `initialize` / `tools/list` / `tools/call` including `capture_page`,
  `sweep_capture`, `crawl_urls`, `verify_capture`, `diff_captures`,
  `replay_conformance`, and unknown-tool error

BDC baseline check (offline HARs, no live auth needed):

- 3 HARs -> 43 GraphQL queries -> 9,816-byte SDL; `searchReservations` 16 rows
  (`$.searchReservations.reservations`), `paymentOverviewPropertyDetailsPayoutQuery`
  30 (`$.payoutDetails`), `PayoutHistoryByDateRange` 12 (`$.payoutHistoryMonths`)
- `bookings.har` -> 10 generated endpoints; `ses` redacted, `currencyCode`
  preserved (boundary test), no token in `api.json`.

## Limitations

- Chrome 159 on macOS was seen to close itself about 30 seconds after a headless
  start. For longer work, start a normal Chrome and pass `--cdp`.
- Requires Chrome/Chromium. CDP captures network bodies for requests the page
  makes; WebSocket frames and SSE events are captured when `Network` emits
  them, but TLS internals and non-CDP browser channels are not.
- `hook` expression must evaluate to a function; `capture_return` uses
  `Debugger.getPossibleBreakpoints(..., restrictToFunction: true)` and captures
  the first return after the trigger. Recursive/multi-return calls need one
  trigger per call or a custom script.
- `search_sources` reads scripts the page loaded; vendor scripts are skipped
  unless `--include-vendor` (or `include_vendor: true`).
- `capture_page` waits for `Page.loadEventFired` plus a short network-idle
  window (bounded 3 s); long-polling/streaming pages need a larger `wait_ms` or
  a custom wait.
- `export_client` generates stdlib `urllib` code. It does not renew an ended
  session or compute request signatures. Never commit `secrets.json`. Use `--storage-state` to inject a saved
  Playwright state, or `--save-storage-state` to hand cookies/localStorage to
  another tool; raw state files contain credentials.
- `crawl --discover` and `coverage` have blind spots of their own, listed in
  `coverage.md`.
- `sweep` and `crawl` rely on the supplied `step_js`/`wait_ms` and stop rules;
  they do not synthesize pagination controls or cursor tokens. `sweep` reads
  records from the chosen operation's extracted JSONL.
- `replay_conformance` replays captured JSON/GraphQL requests (including
  mutation POSTs) against a strict local HAR replay and compares response
  bodies/status; it proves mock parity, not live mutation side effects.
  `diff` compares operation/endpoint/field/schema/count signals and treats
  removed operations/endpoints/fields/schema lines and count decreases as
  breaking.
- MCP `capture_page` launches its own headless Chrome unless `cdp_url` is
  supplied; pass the signed-in endpoint to reuse cookies.
