---
name: api-reverse-engineering
description: Reverse-engineer a live web app's API and extract exact records (GraphQL/REST JSON) from authenticated pages while discarding page noise. Use when asked to break through a page, harvest API responses, capture endpoints, generate a client, or export records from a browser app.
disable-model-invocation: true
user-invocable: true
metadata:
  intent: I want a live web app's API reverse-engineered and its exact records or a client exported from a signed-in page
  not-for: a kept, verified client or site skill for one workflow → /api-workflow; ordinary browsing → /browser
---

# API Reverse Engineering

**Goal:** obtain the exact wire payloads, normalize the records, and prove the
record count. Do not scrape rendered DOM when the app already fetches JSON.

**Before you say that data is complete,** run `coverage` on your captures and
report what is still open. A successful capture only proves what you asked for.
Give it exports and earlier downloads too (JSON, CSV): it finds IDs that one
dataset has and another lacks, on any site. Read `references/coverage.md`; use
`crawl --discover` to find pages that nobody told you about. Before the crawl,
write down what should exist according to other sources (`--expected`). Data
marked `not_checked` has nothing that confirms it: say so, do not call it complete.

**Ready to use:** chrome-devtools-mcp (default) and `scripts/cdp_toolkit.py`.
Together they cover sign-in, capture, export and a checked client; see
"Shared Chrome, start to finish" in `references/happy-paths.md`. Every other
tool below is a separate install. Check with `command -v <tool>` first, and do
not install one without asking the user.

This skill is the control layer distilled from 12 dogfooded projects (eight
integrated tools + four static primitives) and three source-verified top
projects (reverseloom, AutomatiQ, breakinggood). Switch from the default only
for the specific advantage listed below. Details for
each tool live in `references/`; verbatim copies of the upstream
skills/control docs are vendored under `upstream/` (index:
`upstream/README.md`), and the effective upstream source is vendored under
`upstream-code/` (index: `upstream-code/README.md`). Executable helpers that
turn the rules into checks live in `scripts/` (index: `scripts/README.md`).

## Shared signed-in Chrome

On a machine set up with the `agent-chrome` launcher, chrome-devtools-mcp and
`scripts/cdp_toolkit.py --cdp http://127.0.0.1:9222` use one dedicated Chrome
profile. If nothing answers on that port, ask the user to run `agent-chrome`.
Any program on the machine can control that Chrome while it runs.

With the server flag `--sharedBrowser`:

- **1Password:** read `references/1password.md` before any 1Password action. If
  the user asks you to sign in, use `fill_from_1password`.
- **Sign-in by the user:** call `hand_off_to_user` with a short reason, tell the user, then
  call `wait_for_user` until they give the page back. Never ask for or type a
  password or one-time code. Nothing on the page is recorded meanwhile. If the
  user presses "Stop agent", stop.
- **Rejected password:** stop after one. `fill_from_1password` refuses that
  password on that site for 30 minutes, for every agent, unless the item is
  edited. Ask the user; more attempts can lock the account.
- **Saving files:** only the project folder and the system temp folder are
  allowed (`python3 -c "import tempfile; print(tempfile.gettempdir())"`). On
  macOS that is not `/tmp`. A refusal lists the allowed folders. The toolkit
  can write anywhere.
- **Tabs:** open your own with `new_page`. A tab another agent used in the last
  15 minutes is refused, by the toolkit too. The toolkit does not claim tabs.
- **Exploring:** call `set_write_blocking` with `enabled: true` before clicking
  around a live account. Writes fail in the page but their request bodies stay
  readable, so you can learn a mutation's shape without sending it. List
  read-only POST endpoints in `allow`. It does not cover WebSocket messages,
  GET requests with side effects, popups or requests the toolkit makes.
  Sign in first: while it is on, `fill_from_1password` submits nothing. If the
  session ends, turn it off, sign in, and turn it on again.
- **Booking.com Partner Central:** pass
  `allow: ["https://booking.com/__challenge_*", "https://www.booking.com/__challenge_*"]`,
  so that the site's own browser check still works. A page opened without its
  `ses` parameter lands on sign-in. Data comes from `POST /dml/graphql.json` (queries pass);
  reservations are the `searchReservations` operation. Do not open inboxes
  while exploring: that can mark messages as read.

## Pick the tool

| Situation | Use | Why |
|---|---|---|
| Find pages, calls and rows that a capture missed | **scripts/cdp_toolkit.py** `coverage`, `crawl --discover` | Compares the site's own links, code and totals with what you got, and the IDs in any JSON or CSV files with each other; also with an expected list and the previous run. |
| Combined capture + source search + hook + snapshot + client export + auth/sweep/crawl/verify/diff/conformance, stdlib only | **scripts/cdp_toolkit.py** | One CLI/MCP server; no extension or eight-tool install; steals the best mechanism from each tool. |
| Clean wire capture; exact response bodies; scriptable extraction | **chrome-devtools-mcp** (default) | Direct CDP, no redaction, `get_network_request` saves exact body. |
| Passive, compact GraphQL JSONL while you click the app | **api-reverse-engineer** | MAIN-world fetch/XHR hook; drops static noise; fix its redaction first. |
| One-window capture with response bodies | **mcp-chrome** | `chrome_network_capture` with `needResponseBody: true`. |
| Inspect source/live JS to find an operation or signing function | **Wirebrowser** | Sub-0.1 s source search; release its interceptor first. |
| Runtime + hooks + scripts + network in one dump | **ghostwire** | One attach, ~8 s, 14 MB unfiltered forensic JSON. |
| Infer GraphQL SDL or OpenAPI docs from traces | **spectral** | Deterministic SDL; LLM-assisted OpenAPI. Not a row extractor. |
| Fast page/site inventory (forms, storage, endpoints, modules) | **Browser.RE Toolkit** | ~0.1 s broad snapshot; collapses GraphQL to one endpoint. |
| Data extraction agent that also writes a browser-independent crawler | **reverseloom** (source-verified) | Built-in `web-crawl` (source priority, disk discipline) and `deep-reverse` (breakpoints, sandbox, 5/5 replay). |
| User-guided recording; session ground truth without writing capture code | **AutomatiQ** (source-verified) | Visible Brave + CDP recorder; MCP start/stop/poll; README + timeline + requests + video. |
| Fast no-AI site capture JSON or page-to-React rebuild | **breakinggood** (source-verified) | `--capture-only` writes `.breakinggood/capture.json`; full mode rebuilds site + mock API. |
| Static JS/HAR analysis | **webcrack**, **Wakaru**, **jsluice**, **mitmproxy2swagger** | Bundle unpacking, URL/secret grep, HAR-to-OpenAPI. |

Full comparison and observed timings: `references/tool-matrix.md`.
Shortest verified route for every tool: `references/happy-paths.md`.

## Unified toolkit (`scripts/cdp_toolkit.py`)

When you want the combined best-of without installing the individual tools,
use the stdlib-only CLI or its MCP stdio server. It implements CDP capture
from `document_start`, HAR + mcp-chrome-compatible bodies, deterministic
GraphQL SDL + record extraction, live source search/window, page snapshot,
invisible function-call breakpoint hooks (args + return), generated Python
client, boundary-aware redaction, Playwright storage-state auth handoff with
session-rotation detection, WebSocket/SSE capture, evidence manifests with
redacted copies and count expectations, paginated sweep/dedupe/reconciliation,
resumable URL crawl with page discovery, a coverage report of what is still
missing, capture diffing, and strict replay conformance (including
mutations):

```bash
python3 scripts/cdp_toolkit.py capture <url> /tmp/capture --cdp http://127.0.0.1:9222 \
  --storage-state /tmp/state.json --save-storage-state /tmp/state.out.json \
  --wait-for-operation searchReservations --expect searchReservations=16 --strict
python3 scripts/cdp_toolkit.py sweep <url> /tmp/sweep --cdp http://127.0.0.1:9222 \
  --step-js "window.__next()" --operation GetPage --id-field id --expected-total 5
python3 scripts/cdp_toolkit.py crawl <url1> <url2> /tmp/crawl --cdp http://127.0.0.1:9222
python3 scripts/cdp_toolkit.py crawl <url> /tmp/crawl --cdp http://127.0.0.1:9222 --discover 3 --max-pages 40 --expected expected.json
python3 scripts/cdp_toolkit.py coverage /tmp/crawl /tmp/sweep --focus 'payout|invoice'
python3 scripts/cdp_toolkit.py coverage /tmp/crawl ~/exports --rules ~/exports/rules.json --out /tmp/coverage.json
python3 scripts/cdp_toolkit.py verify /tmp/capture
python3 scripts/cdp_toolkit.py diff /tmp/baseline/capture.json /tmp/current/capture.json --fail-on-change
python3 scripts/cdp_toolkit.py conformance /tmp/capture/capture.har --strict
python3 scripts/cdp_toolkit.py search-sources --cdp http://127.0.0.1:9222 <query>
python3 scripts/cdp_toolkit.py snapshot --cdp http://127.0.0.1:9222
python3 scripts/cdp_toolkit.py hook --cdp http://127.0.0.1:9222 --capture-return --trigger "window.__fn(1)" "window.__fn"
python3 scripts/cdp_toolkit.py export-client /tmp/capture/capture.har /tmp/client --site https://admin.booking.com \
  --with-session /tmp/state.out.json
python3 scripts/cdp_toolkit.py verify-client /tmp/client
python3 scripts/cdp_toolkit.py mcp --cdp http://127.0.0.1:9222
```

After every `export-client`, run `verify-client`. It calls the read-only
endpoints on the live site and skips anything that could change data. Report a
client as working only for endpoints marked `ok`; name the failed and skipped
ones. `--allow NAME` also calls a skipped endpoint: only with the user's yes.
`--with-session` puts that site's cookies and captured tokens in
`secrets.json`. Treat that file and the saved state like passwords: never print,
commit or share them, and delete them when they are no longer needed.

Full command, MCP tool, output-schema, and limitation details:
`references/cdp-toolkit.md`. End-to-end tests: `scripts/test_cdp_toolkit.py`
(16 tests) and `scripts/test_toolkit.py` (7 tests).

## Method rules worth stealing

- **Start capture at `document_start` / before navigation.** Page-load and
  SPA-navigation calls are the most valuable and are lost if recording starts
  after the click (api-reverse-engineer).
- **Discover, then Full.** Dedup to one entry per `METHOD:URL-without-query` to
  map the surface; use full per-event capture only for the endpoint being
  extracted.
- **Redact session, preserve replay.** Keep `content-type`, `accept`, protocol
  and client-version headers; redact `cookie`, `authorization`, `csrf-token`,
  tracking ids and `ses=` query values. Fail closed if redaction config is
  missing; recurse into nested bodies/arrays; cover `*_token`/`*_secret`.
- **Hook with breakpoints, not monkeypatches, when stealth matters.** Use
  `Debugger.setBreakpointOnFunctionCall` + `evaluateOnCallFrame` (ghostwire/
  Wirebrowser), and verify any reimplementation against a captured corpus plus
  fresh inputs (`gw_verify`).
- **Inject `__typename` at capture time for GraphQL** (spectral) so responses
  carry type information; reject persisted-query hashes only when the client
  can retry with the full query.
- **Separate auth acquisition from token state.** Generate an
  `acquire_token()`/`refresh_token()` script; persist headers/expiry in
  `token.json`; refresh only when needed.
- **Route by size and source (reverseloom `web-crawl`).** >30,000 chars or
  >500 rows -> write to disk; return only progress, counts, <=20-record sample,
  and paths. Prefer ready file > internal JSON/XHR (reuse session cookies) >
  embedded page state > rendered DOM.
- **Make capture evidence-grade.** Write raw + redacted files with a SHA-256
  manifest; assert expected counts and fail closed on mismatch (`verify`).
- **Reconcile pagination, don't eyeball it.** Dedupe rows by stable id, compare
  against `totalRecords`/expected total, and stop on empty/no-new pages.
- **Resume long crawls.** Persist per-URL state; skip completed pages and retry
  failures on rerun. Detect session-token rotation and keep storage state out
  of shared output unless redacted.

## Executable helpers (`scripts/`)

Stdlib-only Python 3.10+; no API keys or third-party packages. Details and
examples: `scripts/README.md`.

| Script | Use |
|---|---|
| `redact.py` | Boundary-aware redaction: redacts `ses`, tokens, cookies, `code`; preserves `currencyCode`/`countryCode`/`propertyCountryCode`/`statusCode`. Also covers tokens inside page scripts and HTML, JWTs and `Bearer` values. |
| `extract_network.py` | Extract records from HAR, ghostwire JSON, mcp-chrome JSON, api-reverse-engineer JSONL, or raw body; reports `array_path`, counts, unique count, `totalRecords`; `--expect` fails on mismatch. |
| `har_replay.py` | Replay a HAR on localhost with origin rewriting and GraphQL `operationName` routing; makes tools comparable after auth expires. |
| `graphql_sdl.py` | Deterministic GraphQL SDL inference from captured queries + responses; no LLM key. |
| `capture_tools.py` | Manifest hashing/verification, capture diffing, and strict replay conformance (JSON/GraphQL, including mutations); used by `cdp_toolkit.py`. |
| `cdp_toolkit.py` | Combined CDP capture, live source search/window, snapshot, breakpoint hook, GraphQL SDL/records, client export and live check, redaction, storage-state auth, WebSocket/SSE, sweep, resumable crawl with discovery, coverage, verify/diff/conformance; CLI + MCP server (16 tools). |
| `capture_coverage.py` | Lists what captures did not get: pages, calls, rows and IDs, and which data nothing confirms; used by `cdp_toolkit.py`. See `references/coverage.md`. |
| `id_links.py` | Matches IDs between datasets by value, for any site, and tests whether missing rows would be noticed; used by `capture_coverage.py`. |
| `known_before.py` | Compares with an expected list and with the previous run; used by `capture_coverage.py`. |
| `test_capture_coverage.py`, `test_id_links.py` | Tests for the three files above, on made-up data. |
| `test_cdp_toolkit.py` | End-to-end headless-Chrome tests for `cdp_toolkit.py`, including negative cases. |

Quick BDC baseline:

```bash
python3 scripts/extract_network.py baseline/bookings.har \
  --operation searchReservations --expect 16 --redact --out /tmp/bookings.jsonl
python3 scripts/extract_network.py baseline/payments_overview.har \
  --operation paymentOverviewPropertyDetailsPayoutQuery --expect 30
python3 scripts/extract_network.py baseline/payouts.har \
  --operation PayoutHistoryByDateRange --expect 12
python3 scripts/har_replay.py --har baseline/bookings.har --port 8765
python3 scripts/graphql_sdl.py baseline/bookings.har --out /tmp/bookings.graphql
```

## The extraction loop

### 1. Scope before capture

- Identify the operation(s) that carry the records: open DevTools Network,
  filter Fetch/XHR, click through the page, note `operationName`, URL, status,
  response size, and the UI count the user expects.
- Record the filters: date range, property, pagination, toggles. Some queries
  fire only after a control changes (Booking.com payouts needed the date
  selector changed from `THIS_YEAR` to `LAST_YEAR`).
- Save a baseline HAR or response JSON. Never use the UI count as the only
  evidence; compare raw payload counts to it.
- Know where auth lives (cookies, `ses` query token, CSRF header). Do not print
  session tokens in the final output.

### 2. Capture

- Prefer CDP/extension capture that stores exact response bodies. Do not rely
  on DOM scraping for records that are already JSON.
- Filter to `xhr`/`fetch` and the operation URL. Pending requests appear in
  lists; filter by `status` or wait for completion.
- Wait for the page to finish rendering **and** for the operation to fire.
  Fixed sleeps are a last resort; poll the network list with a bounded timeout.
- Save each body to its own file; keep raw and normalized copies.

### 3. Extract

- Parse `data.<operation>` (GraphQL) or the documented JSON path. Do not
  regex a pretty-printed body.
- Normalize records into JSONL/CSV with stable field names and a dedupe key
  (reservation id, payout id, property id + period).
- Keep provenance per record: operation name, source request id, captured
  URL (with token redacted), capture timestamp.
- Preserve business codes (`currencyCode`, `countryCode`) verbatim. Redact only
  credentials.

### 4. Verify

- Count raw records, unique records, and expected UI records. Explain any gap.
- Re-run the authoritative read after extraction and compare against the spec.
- Check a negative case: missing fields, empty page, wrong date range, or a
  redacted `currencyCode` must be visible in the output.
- For paginated endpoints, verify `totalRecords`/page cursors and that all
  pages were fetched.

### 5. Package

- Deliver: raw response files, normalized JSONL/CSV, extraction script, and a
  short evidence note (operation, bytes, record count, filter, timestamp).
- Strip `ses=...`, cookie values, and CSRF tokens from shared output.

## Hard-won gotchas

- **chrome-devtools-mcp:** the main skill says use `filePath` for large output,
  but the body export parameter is `get_network_request`'s
  `responseFilePath` (named in the CLI reference, not the main MCP skill).
  Use `resourceTypes: ['xhr', 'fetch']`, `pageSize: 200`, and `pageIdx` for
  pagination. `get_network_request` with `reqid` is effectively instant.
- **api-reverse-engineer:** its default redaction list matches any key
  containing `code`, corrupting `currencyCode` (32×), `countryCode` (25×), and
  `propertyCountryCode` (1×) on Booking.com, while leaving the `ses` query token
  unredacted. Fix the config before production use, or use `scripts/redact.py`.
- **mcp-chrome:** pass `needResponseBody: true`; the server records
  `backend: "debugger"` automatically. The URL pattern must be valid
  (`http://localhost:...`, not `http://www.127.0.0.1:...`). Filter the returned
  `requests` to `/dml/graphql.json`.
- **Wirebrowser:** the request interceptor blocks outgoing requests by default;
  `navigate` can time out after 30 s until blocked requests are released. The
  11 MCP tools do not expose `continue_all`; click **Continue All** in the UI
  (our bookings release took 17.71 s over 8 rounds). `search_live_objects`
  failed on Booking.com; `search_sources` is fast.
- **ghostwire:** output is a 14 MB forensic dump. `captures` are runtime hook
  captures, not clean records; filter `network` to GraphQL and parse `body`.
- **spectral:** GraphQL SDL is deterministic (~0.9 s); OpenAPI uses an LLM
  (~13.6 s). It produces schema, not rows. The default
  `claude-sonnet-4-5-20250929` was retired; set a current model. For a
  no-key stdlib fallback use `scripts/graphql_sdl.py`.
- **Browser.RE Toolkit:** `SiteSnapshotter` is ~0.1 s, but `endpoints.json`
  collapses every GraphQL operation to `/dml/graphql.json`. TypeScript SDK and
  mock-server zip generation require `pwsh`; both failed without it.
- **API reverse engineering extension:** `api-reverse-engineer` is a Chrome MV3
  extension. Its `preset: graphql` filters to `/graphql` in the URL. Capture
  rows are JSONL with `request`, `response`, `duration_ms`.
- **reverseloom (source-verified):** no one-shot CLI; it is an LLM agent UI.
  Model must support image input + streaming; `run_shell` executes arbitrary
  commands; stock Chrome emits no native binding trace (needs kc-browser).
- **AutomatiQ (source-verified):** recordings are unredacted — cookies,
  credentials, and typed passwords stored verbatim; never commit/share session
  folders. First run may wait ~1 min for Brave download; vision key lives in
  `~/.automatiq/config.toml`; `include_video=false` speeds capture.
- **breakinggood (source-verified):** `--capture-only` needs no AI key;
  `capture.json` request bodies truncate at 6,000 chars (MCP `capture_site` HTML
  at 20,000); 403/503/Cloudflare challenges abort; repo mode executes untrusted
  code after a heuristic scan.
- **Auth/redaction:** never leak `ses` or cookie values. Share only
  `redacted/` copies, and check them first: redaction works from known values
  and patterns, so an unusual token can still get through. Raw captures hold
  tokens.

## References

- `references/happy-paths.md` - start-to-finish path, then the shortest path per tool.
- `references/1password.md` - rules and steps for every 1Password action.
- `references/tool-matrix.md` - ranked comparison, timings, output sizes.
- `references/chrome-devtools-mcp.md` - default CDP workflow and tool params.
- `references/rever-browser.md` - historical; replaced by the toolkit's
  `export-client`.
- `references/api-reverse-engineer.md` - extension capture, JSONL schema,
  redaction fix.
- `references/mcp-chrome.md` - debugger capture and URL-pattern gotchas.
- `references/wirebrowser.md` - source search and interceptor release.
- `references/ghostwire.md` - attach, network filtering, hook captures.
- `references/spectral.md` - SDL/OpenAPI generation and model setup.
- `references/browser-re-toolkit.md` - snapshot, report, export failures.
- `references/reverseloom.md` - agent UI, built-in skills, 5/5 replay contract.
- `references/automatiq.md` - MCP recorder, session artifacts, vision config.
- `references/breakinggood.md` - capture-only JSON, rebuild, repo scan, MCP.
- `references/primitives.md` - webcrack, Wakaru, jsluice, mitmproxy2swagger.
- `references/cdp-toolkit.md` - unified stdlib toolkit: mechanisms, CLI, MCP tools, schemas, limitations.
- `scripts/README.md` - executable helpers: redaction, extraction, HAR replay, GraphQL SDL.
- `upstream/README.md` - vendored upstream skills/control docs + provenance.
- `upstream-code/README.md` - vendored upstream source trees + provenance.
