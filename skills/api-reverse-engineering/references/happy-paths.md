# Happy paths (shortest verified route per tool)

A **happy path** is the shortest route from a working prerequisite state to the
target artifact, assuming auth/setup is already done and no error occurs. It is
not a troubleshooting guide; traps stay in the per-tool references and in
`tool-matrix.md`.

Scope: the 15 top projects surveyed on Booking.com admin on 2026-12-19 — eight
integrated tools plus four static primitives dogfooded (12), plus three
source-verified top projects (reverseloom, AutomatiQ, breakinggood). "Verified"
means the step was run against that app (or its HAR replay) during the dogfood;
source-verified entries were checked against upstream source/README but not run
on Booking.com. Upstream source skills/control docs are vendored in
`../upstream/` (index: `../upstream/README.md`).

## Shared Chrome, start to finish

The default route from a sign-in page to a checked client. It needs only this
fork of chrome-devtools-mcp (`--sharedBrowser`, optionally `--onePassword`) and
`scripts/cdp_toolkit.py`.

1. **Open:** `new_page` with the site. If Chrome does not answer, ask the user to
   start it.
2. **Sign in:** `fill_from_1password` if the user asked you to sign in
   (`1password.md`), otherwise `hand_off_to_user` and `wait_for_user`. Stop after
   one rejected password.
3. **Protect the account:** `set_write_blocking` with `enabled: true`.
4. **Find the call:** go to the page, `wait_for` its content, then
   `list_network_requests` with `resourceTypes: ["xhr","fetch"]`.
5. **Save the body:** `get_network_request` with `responseFilePath` in the project
   or system temp folder (not `/tmp` on macOS).
6. **Extract and count:** `extract_network.py <file> --expect <N>`, where N is
   the total the site shows.
7. **Capture:** only if a client or evidence is wanted. This loads the page
   again in the signed-in Chrome. Write blocking does not cover it, so use a
   page that only shows data.

   ```sh
   python3 scripts/cdp_toolkit.py capture <url> <dir> --cdp http://127.0.0.1:9222 \
     --save-storage-state <private>/state.json --expect <Op>=<N> --strict
   ```

8. **Generate the client, signed in:**

   ```sh
   python3 scripts/cdp_toolkit.py export-client <dir>/capture.har <client> \
     --site <origin> --with-session <private>/state.json
   ```

9. **Check it live:** `python3 scripts/cdp_toolkit.py verify-client <client>`.
   It calls read-only endpoints only, and exits 1 if one fails or none could be
   checked. After `SessionError`, sign in again and repeat steps 7 to 9.
10. **Finish:** turn write blocking off and delete `state.json`. Delete
    `secrets.json` too unless the user will keep using the client. Share only
    `redacted/` files.

**End state:** records with a checked count, and a client whose `ok` endpoints
were called successfully on the live site.

## Quick table

| Tool | Happy path in one line | End state | Evidence |
|---|---|---|---|
| **cdp_toolkit.py** (unified) | `capture` (auth state + expectations) -> `verify` -> read artifacts; live: `search-sources`, `get-source-window`, `snapshot`, `hook`; scale: `sweep`, `crawl`; export: `export-client` -> `verify-client`; change control: `diff`, `conformance`; MCP: `mcp` | HAR + bodies + SDL + records + sources + manifest/redacted + optional storage state; client | 16/16 end-to-end + 7/7 helper tests; BDC baseline 43 queries -> 9,816 B SDL, 16/30/12 rows, 10 endpoints |
| **chrome-devtools-mcp** | normal-mode MCP -> `navigate_page` -> `wait_for` -> `list_network_requests` -> `get_network_request(responseFilePath)` -> parse | exact response body + normalized rows | 16 reservations / 9 properties from 11,938 B; 30 payoutDetails; 12 payout months; 3 pages in 26.50 s |
| **api-reverse-engineer** | load MV3 extension -> GraphQL preset -> Start -> browse -> Stop -> Download JSONL -> parse `response.body` | compact GraphQL JSONL | 51 rows / 322,658 B; 25 operations; `searchReservations` x2; all 200 |
| **mcp-chrome** | extension + bridge -> `chrome_network_capture start {needResponseBody:true}` -> interact -> `stop` -> filter `requests` | one JSON capture with bodies | 31 reqs / 8 GraphQL; 33 reqs / 15 GraphQL; 11,938 B body; 496-501 KB output |
| **ghostwire** | `ghostwire.attach(url)` -> filter `network` by operation URL + status 200 -> parse `body` (CLI `--out` upstream) | unfiltered forensic dump + selected payloads | 67 / 72 network entries; 9 / 15 GraphQL; 8.01 s / 7.69 s; ~14 MB each |
| **Wirebrowser** | launch Electron + MCP -> open page -> click **Continue All** until blocked 0 -> `list_requests` -> `get_request`; source search via `search_sources` | request body + source hit | 21 rows; request 42 = 19,667 B incl. 11,938 B body; payments 50 reqs / 30 payoutDetails; source search 0.04-0.08 s |
| **Browser.RE Toolkit** | inject `SiteSnapshotter/injector.js` -> `watch()` -> scenario -> `run({mode:"intel"})` -> `exportChunks` -> `SiteReconstructor` | 30-file page inventory + report | 0.1 s / 0.0 s snapshots; 30 files each; reports 1.3-1.5 MB |
| **spectral** | build capture bundle -> `graphql analyze` -> `openapi analyze` | GraphQL SDL + OpenAPI | SDL 0.898 s / 49 types / 8,177 B; OpenAPI 13.555 s / 7 paths / 232 KB |
| **webcrack** | `npx webcrack bundle.js -o out/` -> `rg` operation names | decompiled JS tree | 1,255 files / 15.4 MB across 6 bundles; `searchReservations` x4 |
| **Wakaru** | `wakaru bundle.js -o out/` -> `rg` operation names | decompiled JS tree | 731 files / 6.4 MB; `searchReservations` x3 |
| **jsluice** | `jsluice urls bundle.js > urls.txt` | URL list | 618 URLs / 93,431 B; 0 secrets |
| **mitmproxy2swagger** | pass 1 HAR -> edit `x-path-templates` -> pass 2 | OpenAPI YAML | 7 paths / 44,170 B; OpenAPI 3.0.0 |
| **reverseloom** | `pip install -e .` -> `python -m reverseloom --web` -> configure model -> chat URL/task; agent loads `web-crawl` or `deep-reverse` | data file / crawler / verified client | source-verified only (`2ef5959`) |
| **AutomatiQ** | `pip install automatiq` -> MCP `start_recording(url)` -> browse -> close/`stop_recording` -> `wait_for_completion` -> read `readme_path` | session dump + agent script | source-verified only (`af16de4`) |
| **breakinggood** | `npx breakinggood <url> --capture-only` (data) or `npx breakinggood <url>` (rebuild); MCP `capture_site` | `.breakinggood/capture.json` + screenshots / React + mock | source-verified only (`5bcc239`) |

## 0. cdp_toolkit.py (unified best-of)

**Prerequisites:** Python 3.10+ and Chrome/Chromium; no third-party packages.
For a signed-in page, start Chrome with `--remote-debugging-port=9222` and
reuse that profile, or let `capture` launch headless Chrome.

1. `python3 scripts/cdp_toolkit.py capture <url> <out_dir> [--cdp http://127.0.0.1:9222]`
   — add `--storage-state state.json` to hand off Playwright cookies/localStorage,
   `--save-storage-state out.json` to save the session, `--header K:V` for extra
   headers, `--wait-for-operation <Op>` to wait for a delayed call, and
   `--expect <Op>=<N> --strict` to gate on record counts. Capture also records
   WebSocket frames, SSE events, and session-token rotation.
2. Verify evidence and read artifacts: `verify <out_dir>` checks
   `manifest.json` SHA-256 hashes for raw + `redacted/` files and the
   verification block; then read `capture.har`, `capture.json`
   (mcp-chrome-compatible, loadable by `extract_network.py`),
   `schema.graphql`, `records-<operation>.jsonl`, and `sources/index.json` plus
   script sources. Redaction preserves `currencyCode` and removes `ses`/cookies.
3. For live reverse engineering: `search-sources`, `get-source-window`,
   `snapshot`, and `hook` (with `--trigger` and `--capture-return`).
4. For paginated/filtered views: `sweep <url> <out_dir> --step-js <js>
   --operation <Op> --id-field <id> --expected-total <N> --strict` — captures
   each page, dedupes rows, reconciles the total, and stops on
   `expected_total_reached`/`no_new_rows`/`max_pages`.
5. For multiple URLs: `crawl <urls...> <out_dir>` — writes `crawl-state.json`;
   reruns skip completed URLs and retry failures. Add `--discover 3 --max-pages 40`
   to open pages that the captured ones name. Then `coverage <dirs...>` lists
   what is still missing (`coverage.md`); do this before you call data complete.
   Give it exports in JSON or CSV as well: it lists IDs that one of them lacks.
   Pass `--expected expected.json`, written before the crawl, to both commands,
   and `--previous` to compare with an earlier run.
6. Generate a client from a HAR: `export-client <har> <out_dir> --site <origin>
   [--with-session state.json]`, then check it live: `verify-client <out_dir>`.
7. Regression/mock gates: `diff <baseline> <current> [--fail-on-change]` compares
   operations, endpoints, fields, schema, and counts; `conformance <har>
   [--operation <Op>] [--expect <Op>=<N>] --strict` replays captured JSON/GraphQL
   calls (including mutation POSTs) and compares response status/bodies.
8. Run the MCP stdio server: `python3 scripts/cdp_toolkit.py mcp --cdp <url>`
   (16 tools, including `coverage`, `verify_client`, `sweep_capture`, `crawl_urls`, `verify_capture`,
   `diff_captures`, `replay_conformance`).

**End state:** HAR + exact bodies + deterministic GraphQL SDL + normalized
records + script sources + manifest/redacted evidence + optional storage state
+ generated client; redaction preserves `currencyCode` and removes `ses`/cookie
values.

**Verified:** `python3 scripts/test_cdp_toolkit.py -v` -> 16/16 tests;
`python3 scripts/test_toolkit.py -v` -> 7/7 tests; CLI smoke ->
capture/verify/conformance/diff/sweep/crawl all pass, negative diff exits 2;
BDC baseline HARs -> 43 GraphQL queries / 9,816-byte SDL,
`searchReservations` 16, `paymentOverviewPropertyDetailsPayoutQuery` 30,
`PayoutHistoryByDateRange` 12, bookings HAR -> 10 endpoints with `ses`
redacted.

**Happy-path gaps closed in this toolkit:**

| Traced gap | Closure | Test/evidence |
|---|---|---|
| Auth/session handoff; repeated BDC token rotation | Playwright storage-state inject/save, extra headers, session-token scan (`distinct_tokens`, `rotated`) | `test_storage_state_extra_headers_and_session_rotation` |
| No expectation/evidence integrity gate | `--expect`, `--strict`, `manifest.json` SHA-256 + `redacted/`, `verify_capture` | `test_evidence_manifest_redaction_expectations_and_negative` |
| No wait for delayed operation | `--wait-for-operation` / `wait_for_operation` with timeout | `test_wait_for_operation_and_negative` |
| Only XHR bodies; no push channels | CDP WebSocket frames + SSE events in `capture.json`/manifest | `test_websocket_and_sse_capture` |
| Single-page captures only | `sweep` with `step_js`, dedupe by id, `expected_total` reconciliation | `test_sweep_pagination_dedupe_and_negative` |
| No resumable multi-page crawl | `crawl` + `crawl-state.json`, skip completed, retry failed | `test_crawl_resume_and_failure` |
| Success on the pages you knew, silence about the rest | `crawl --discover`, `coverage`, sign-in landing check | `test_capture_coverage.py` |
| Datasets that each look complete but do not hold the same IDs | `coverage` on captures and data files, `--rules` | `test_id_links.py` |
| A clean report about data that nothing could check | `not_checked` result, removal test for each dataset | `test_id_links.py`, `test_capture_coverage.py` |
| Something the user knows about is never found, and nobody notices | `--expected` list, saved before the crawl | `test_capture_coverage.py` |
| A later run gets less than an earlier one | `--previous`, automatic for a repeated crawl | `test_capture_coverage.py` |
| No regression/mock conformance check | `diff_captures` + strict `replay_conformance` (JSON/GraphQL incl. mutations) | `test_manifest_verify_diff_and_conformance`, CLI smoke |
| Client had no sign-in and was never tried | `export-client --with-session`, `verify-client` | `test_signed_in_client_and_verify`, `test_read_only_rules` |
| Tokens in page scripts survived in `redacted/` | Literal redaction + removal of every known secret value | `test_redacted_copies_hold_no_credentials` |
| MCP parity | 16 MCP tools including coverage/capture/sweep/crawl/verify/diff/conformance | `test_mcp_server` |

## 1. chrome-devtools-mcp (default)

**Prerequisites:** normal-mode MCP server (not `--slim`), a persistent Chrome
profile signed in to the target, `pageId` from `list_pages`.

1. `navigate_page` to the target URL.
2. `wait_for` expected page text (or bounded polling until the operation fires).
3. `list_network_requests` with `resourceTypes:["xhr","fetch"]`,
   `pageSize:200`; find the request for the target operation.
4. `get_network_request` with `pageId`, `reqid`, and
   `responseFilePath:"<project>/capture/<operation>.network-response"`. Only the
   project and system temp folders are allowed; on macOS `/tmp` is refused.
5. Read the saved file, parse JSON, extract `data.<operation>`, compare record
   count with `totalRecords` / the UI count.

**End state:** exact response body on disk and normalized records. Do not print
the body through the model context; the body is in the saved file.

**Verified:** 3-page run 26.50 s; `get_network_request` 0.0 s; bookings
`searchReservations` 11,938 B -> 16 reservations / 9 properties. Full response
plus payout toggle 36.80 s. `navigate_page` 2.6 s.

## 2. rever-browser (historical)

Not part of the current route. The toolkit's `capture`, `export-client` and
`verify-client` replace it. Old notes and measurements: `rever-browser.md`.

## 3. api-reverse-engineer

**Prerequisites:** unpacked MV3 extension loaded; target tab open. Patch the
default redaction list first (do not match any key containing `code`; redact
`ses=` in URLs).

1. Open the extension popup on the target tab; choose the **GraphQL** preset.
2. Click **Start Recording**.
3. Use the page normally (filters, toggles, pagination) so the target
   operations fire.
4. Click **Stop -> Download JSONL**.
5. Parse each JSONL row's `response.body` (stringified JSON), select
   `data.<operation>`, and preserve business codes (`currencyCode`,
   `countryCode`, `propertyCountryCode`).

**End state:** compact GraphQL-only JSONL plus selected operation responses.

**Verified:** 51 rows / 322,658 B over a 52.5 s passive window; all POST
`/dml/graphql.json`, all 200; 25 distinct operations; `searchReservations` x2;
`paymentOverviewPropertyDetailsPayoutQuery` x1; `PayoutHistoryByDateRange` x1.
Popup flow is the documented equivalent of the dogfood's extension service
worker calls.

## 4. mcp-chrome

**Prerequisites:** extension loaded, native bridge installed
(`mcp-chrome-bridge`), MCP HTTP server running on `127.0.0.1:12306`, and a real
target tab open (not `about:blank`).

1. Start capture with response bodies:

   ```json
   {"tool":"chrome_network_capture","arguments":{"action":"start","needResponseBody":true}}
   ```

2. Navigate or trigger the app interaction. Wait for the target operation.
3. Stop:

   ```json
   {"tool":"chrome_network_capture","arguments":{"action":"stop"}}
   ```

4. Filter `result.requests` by URL (e.g. `/dml/graphql.json`) and parse
   `r.responseBody`. Trust the `requests` array, not stale `tabUrl`/`tabTitle`
   summary fields.

**End state:** one JSON object containing the whole capture window with
response bodies.

**Verified:** bookings 31 requests / 8 GraphQL, 11,938 B body, 496,036 B output,
13,114 ms window; payments 33 requests / 15 GraphQL, 7,975 B + 5,608 B bodies,
501,301 B output, 4,035 ms window; start/stop ~0.02 s each.

## 5. ghostwire

**Prerequisites:** Chrome available to ghostwire; for an authenticated site,
point it at a replay URL or a session that does not need a fresh login (dogfood
used local HAR replay).

1. One-call Python capture:

   ```python
   import ghostwire
   dump = ghostwire.attach(url)
   # dump keys: targets, scripts, network, captures, corpus, string_traces
   ```

   Or CLI (documented): `python3 -m ghostwire <url> --seconds 8 --out trace.json`.

2. Filter `dump["network"]` for the operation URL and `status == 200`.
3. Parse `req["body"]` (may be a dict or JSON string) and select
   `data.<operation>`.

**End state:** unfiltered forensic dump plus selected operation payloads.

**Verified:** bookings 8.01 s, 14,363,792 B, 32 scripts, 67 network entries,
9 GraphQL (8 bodies), 6 captures, 1 corpus; payments 7.69 s, 14,498,794 B, 29
scripts, 72 network entries, 15 GraphQL. Payloads included 11,938 B
`searchReservations`, 7,975 B overview payout, 5,608 B pending-bank payout.

## 6. Wirebrowser

**Prerequisites:** Electron app built and running with its Chrome 143; MCP
server reachable at `127.0.0.1:17655/mcp` with the configured bearer token.

1. Open the target page in Wirebrowser.
2. Release its request interceptor: click **Continue All Blocked Requests** in
   the UI and repeat until the blocked count is 0. This is required before
   navigation/GraphQL completes.
3. Call MCP `list_requests`; find the target request id.
4. Call `get_request` with that id to get the full request/response.
5. For source/runtime investigation: `search_sources` -> `get_source_window`
   (optional `run_with_hooks` / `save_hooks_script`).

**End state:** full request/response plus source hits (or hooked runtime
values).

**Verified:** bookings `navigate` timed out at 30.0 s; 8 release rounds /
17.71 s; final DOM 21 rows; request 42 19,667 B incl. 11,938 B body. Payments
overview 50 requests / 15 GraphQL / 30 `payoutDetails`; 9 release rounds /
24.1 s. Source search 0.04-0.08 s.

## 7. Browser.RE Toolkit

**Prerequisites:** target page loaded; `SiteSnapshotter/injector.js` available;
optional `pwsh` for SDK/mock zip generation.

1. Inject `injector.js` in the page (DevTools Console or Playwright
   `page.evaluate`).
2. Run:

   ```js
   SiteSnapshotter.watch()
   const pack = await SiteSnapshotter.run({ mode: "intel", download: false })
   await SiteSnapshotter.exportChunks(pack)
   ```

3. Save the exported chunks as a capture folder.
4. Reconstruct:

   ```sh
   cd SiteReconstructor
   npm run reconstruct -- --input <capture-folder> --output <report-folder>
   ```

5. Use `endpoints.json`, `network.json`, and the report for page/site
   inventory; switch to chrome-devtools-mcp for exact record bodies.

**End state:** 30-file capture plus HTML report, `data/` (17 files), and
`exports/` (45 files).

**Verified:** snapshot 0.1 s bookings / 0.0 s payments; 30 files each; capture
1,945,383 B / 1,861,761 B; reports 1,482,905 B / 1,308,776 B. Without `pwsh`,
`typescript_sdk_export.json` reports `bundle_failed` and
`mock_server_export.json` reports `generation_failed`.

## 8. spectral

**Prerequisites:** capture bundle under
`spectral-home/apps/<app>/captures/<capture-id>/` with `manifest.json` and
`traces/`; config with a live Anthropic model (e.g. `claude-sonnet-4-6`) and
`ANTHROPIC_API_KEY`.

1. Extract GraphQL SDL (deterministic, no LLM):

   ```sh
   spectral graphql analyze <app> -o /tmp/spectral-out/<app>
   ```

2. Synthesize OpenAPI (LLM):

   ```sh
   spectral openapi analyze <app> -o /tmp/spectral-out/<app>
   ```

3. Use the SDL for operation types and the OpenAPI for REST paths; get records
   from a capture tool.

**End state:** `<app>.graphql` and `<app>.yaml`.

**Verified:** 212 traces, 59 kept under `admin.booking.com`; SDL 0.898 s, 49
types, 11 root Query fields, 8,177 B; OpenAPI 13.555 s, 7 paths / 7 operations,
232,405 B, 6,441 input / 873 output tokens. The documented default
`claude-sonnet-4-5-20250929` failed in 1.76 s; `claude-sonnet-4-6` worked.

## 9. webcrack

**Prerequisites:** target JS bundle saved locally.

1. `npx webcrack bundle.js -o out/`
2. Search the output: `rg -n 'searchReservations|paymentOverview|PayoutHistory' out/`
3. Use hits to find operation names/endpoints, then capture the live response
   with a wire tool.

**End state:** decompiled bundle tree.

**Verified:** 6 bundles -> 1,255 files / 15,399,550 B; 78-275 files per bundle;
50/50 sampled syntax checks OK; `searchReservations` 4 hits,
`paymentOverview` 10, `PayoutHistory` 4, `hotel_account_id` 9,
`dml/graphql` 6.

## 10. Wakaru

1. `wakaru bundle.js -o out/`
2. Search the output with `rg`.

**End state:** decompiled JS tree.

**Verified:** 731 files / 6,412,421 B; 50/50 sampled syntax OK;
`searchReservations` 3 hits, `paymentOverview` 9, `PayoutHistory` 3,
`hotel_account_id` 5, `dml/graphql` 2.

## 11. jsluice

1. `jsluice urls bundle.js > urls.txt`
2. Optional: `jsluice secrets bundle.js > secrets.txt`
3. Filter the URL list for API paths/operations.

**End state:** URL (and optionally secret) list.

**Verified:** 618 URLs / 93,431 B; 0 secrets. It does not give GraphQL
semantics or response shapes.

## 12. mitmproxy2swagger

**Prerequisites:** one or more HAR files covering the target traffic.

1. Pass 1:

   ```sh
   uvx --from . mitmproxy2swagger -i capture.har -o openapi.yaml \
     -p https://admin.example.com
   ```

2. Edit `x-path-templates` in `openapi.yaml` to un-ignore the paths you want.
3. Pass 2: rerun the same command.
4. Use the resulting REST paths/schemas; for GraphQL, use spectral's SDL.

**End state:** OpenAPI YAML.

**Verified:** merged bookings + payments + payouts HARs -> 7 paths, OpenAPI
3.0.0, 44,170 B. `/dml/graphql.json` is modeled as one POST with generic
`operationName` / `variables` / `query` objects; no per-operation schema.

## 13. reverseloom (source-verified)

**Prerequisites:** Chromium-based browser installed; Python >=3.10; model with
image input + streaming; `.env` or Settings -> Model.

1. `pip install -e .`; `python -m reverseloom --web` (or desktop) ->
   `http://127.0.0.1:8973`.
2. Configure `MODEL_PROTOCOL` (`openai/chat` | `anthropic` | `openai/responses`),
   `BASE_URL`, `OPENAI_API_KEY`, `MODEL`.
3. Ask for the data/protocol task. `web-crawl` picks ready file > internal
   JSON/XHR > embedded state > DOM; >30k chars or >500 rows goes to disk and
   returns progress, counts, <=20-row sample, paths. `deep-reverse` uses
   `search_in_network_payloads` -> `inspect_network_request` ->
   `set_line_breakpoint`/`evaluate_in_call_frame` -> static rewrite or sandbox
   -> 5/5 cold-start replays -> `deliver_artifact`.

**End state:** data file, resumable crawler, or browser-independent client.

**Verified:** source only (`KuiChi-x/reverseloom` `2ef5959`); not run on BDC.

## 14. AutomatiQ (source-verified)

**Prerequisites:** Python 3.11+, `pip install automatiq`, MCP client with
`{"mcpServers":{"automatiq":{"command":"automatiq"}}}`; optional vision key in
`~/.automatiq/config.toml`.

1. `start_recording(url, session_name?, proxy?, include_video?)` -> immediate
   `session_id`; visible Brave opens.
2. Browse the target manually; close the last window or `stop_recording(id)`.
3. Poll `wait_for_completion(id)` until terminal.
4. Read `readme_path` first; consume `SUMMARY.json`, `timeline.json`,
   `requests/`, `websockets/`, clips under `./automatiq_sessions/<session>/`.
5. Write the script from that ground truth. `annotate_user_interactions` adds
   vision annotations later; `get_status` checks state.

**End state:** compiled session dump + automation script.

**Verified:** source only (`StoneSteel27/AutomatiQ` `af16de4`); recordings are
unredacted (cookies/credentials/passwords) — never commit them.

## 15. breakinggood (source-verified)

**Prerequisites:** Node >=20; installed Chrome/Edge (or `npx playwright install
chromium` / `BREAKINGGOOD_BROWSER`); model key only for full rebuild.

1. **Capture only (no AI):** `npx breakinggood <url> --capture-only` ->
   `.breakinggood/capture.json` + desktop/mobile JPGs. Parse `requests[]`
   (`method, url, path, status, contentType, body?`; JSON body truncated 6k).
2. **Full rebuild:** `npx breakinggood <url> -d ./clone --no-open` -> generated
   React/Vite project + mock server; `npm install` and dev servers (app 5173,
   mock API 8787).
3. **Repo mode:** `npx breakinggood <repo-url> --scan-only` (or full run;
   `--no-ai`, `--no-services`).
4. **MCP:** `npx -y breakinggood mcp` -> `capture_site`, `scan_repo`,
   `clone_and_prepare`.

**End state:** capture JSON + screenshots, rebuilt site, or prepared repo.

**Verified:** source only (`eklavya2201/breakinggood` `5bcc239`); bot challenges
(403/503/Cloudflare) abort capture; repo mode runs untrusted code after scan.

## Common happy-path rules

1. Know the expected record count before capturing (UI count + `totalRecords`).
2. Wait for the target operation to complete, not merely for `load`; use a
   bounded poll/event wait, not a long unconditional sleep.
3. Save the raw response body to a file; parse the documented JSON path.
4. Verify raw count, unique count, and UI count; record the gap.
5. Preserve business codes; redact `ses`, cookies, CSRF tokens, and API keys
   before sharing.
6. Route by size: >30,000 chars or >500 rows -> write to disk; return only
   progress, counts, <=20-record sample, and paths (reverseloom `web-crawl`).
