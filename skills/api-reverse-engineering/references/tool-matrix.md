# Tool matrix (dogfooded on Booking.com admin)

Baseline targets used for every run:

- **Bookings:** `searchReservations` -> 16 reservations, 9 properties,
  `totalRecords: 16`; response body 11,938 B.
- **Payments overview:** `paymentOverviewPropertyDetailsPayoutQuery` ->
  30 `payoutDetails`; response body 7,975 B.
- **Payout history:** `PayoutHistoryByDateRange` -> 12
  `payoutHistoryMonths`; response body 5,560 B.

| Tool | Mechanism | Observed on bookings | Observed on payments | Output size | Best for | Main trap |
|---|---|---|---|---|---|---|
| **cdp_toolkit.py** (unified) | Stdlib CDP capture + breakpoint hooks + source search + snapshot + deterministic SDL + client export with session and live check + boundary redaction + storage-state auth + WebSocket/SSE + sweep/crawl with discovery + coverage report with ID matching across JSON/CSV files + manifest verify/diff/conformance; CLI + MCP (16 tools) | 16/16 toolkit + 17/17 coverage + 27/27 ID matching + 7/7 helper tests; BDC HAR: 16 rows, 43 queries -> 9,816 B SDL | BDC HAR: 30 payoutDetails, 12 payout months | HAR + capture.json + SDL + records + sources + manifest/redacted + optional storage state + client | One dependency-free combined toolkit | HTTP/WebSocket/SSE via CDP; no auth refresh; requires Chrome/Chromium |
| **chrome-devtools-mcp** | CDP via official MCP server (38 tools) | 16 rows from req 47; 11,938 B; 3-page run 26.50 s | 30 payoutDetails; 12 months after `LAST_YEAR` toggle; full flow 36.80 s | Exact body files + parsed JSON | Default clean wire capture and scripted extraction | `responseFilePath` not named in main skill; pending requests; fixed sleeps |
| **rever-browser** (historical; use `cdp_toolkit.py export-client`) | Rust/Servo browser with built-in network store; 194 tools; `revb` CLI | 16 rows; 11,938 B body; 22,464 B wrapper; 19.09 s incl. 12 s sleep | 30 + 12; 7,975 B and 5,560 B; 33.45 s incl. 24 s sleeps | HAR 287,579 B; 3 Python clients | All-in-one capture, HAR, client export | Six `bp_*` tools broken; `revb skill` ENOENT; request-list limit |
| **api-reverse-engineer** | MV3 extension hooks `fetch`/XHR in page MAIN world; GraphQL preset | 51 rows; 322,658 B; `searchReservations` x2; all 200 | `paymentOverviewPropertyDetailsPayoutQuery` x1; `PayoutHistoryByDateRange` x1 | JSONL 322 KB; responses 39 KB | Passive compact GraphQL capture | Redacts any key containing `code`; leaks `ses` in URL |
| **mcp-chrome** | MV3 extension + native bridge; debugger network capture | 31 requests; 8 GraphQL; 11,938 B body; 13,114 ms window | 33 requests; 15 GraphQL; 7,975 B + 5,608 B; 4,035 ms window | 496,036 B / 501,301 B | One-window capture with bodies, no polling | Heavy native-host setup; URL-pattern validation; `needResponseBody:true` required |
| **Wirebrowser** | Electron + its own Chrome; CDP + request interceptor; 11 MCP tools | 21 rows; 4,214 B list; 19,667 B request incl. 11,938 B body | 30 payoutDetails; 20 `onPbb`; 20 payoutRelations; 24.1 s | ~20 KB per request | Live source search and runtime introspection | Interceptor blocks by default; navigate timed out 30 s; no MCP `continue_all` |
| **ghostwire** | Python CDP attach; `Debugger.setBreakpointOnFunctionCall` hooks | 67 network, 32 scripts, 9 GraphQL (8 bodies); 8.01 s | 72 network, 29 scripts, 15 GraphQL; 7.69 s | 14,363,792 B / 14,498,794 B | Forensic runtime + network in one pass | 14 MB noise; must filter; not a row extractor |
| **Browser.RE Toolkit** | In-page collector + reconstructor | 0.1 s snapshot; 30 files; 1,945,383 B; 8 endpoints collapsed | 0.0 s snapshot; 30 files; 1,861,761 B; 6 endpoints collapsed | Reports: 1.3-1.5 MB HTML; 17 data files; 45 exports | Fast broad page inventory | GraphQL collapsed to one endpoint; SDK/mock zip needs `pwsh` |
| **spectral** | Trace ingestion + deterministic SDL + LLM OpenAPI | 59/212 traces; 49 types; SDL 0.898 s | Included in 7 REST paths / 36 types | SDL 8,177 B; OpenAPI 232,405 B | Schema/docs, not rows | Needs API key and live model; LLM ~13.6 s; retired default model |
| **webcrack** | Static AST/VM bundle unpacker | 1,255 files / 15.4 MB across 6 bundles | `paymentOverview` 10 hits, `PayoutHistory` 4 | Decompiled JS | Finding operation names in bundles | No network/records |
| **Wakaru** | Static JS decompiler | 731 files / 6.4 MB | `paymentOverview` 9 hits, `PayoutHistory` 3 | Decompiled JS | Alternative to webcrack | No network/records |
| **jsluice** | Static JS URL/secret extractor | 618 URLs / 93 KB | 0 secrets | URL list | Endpoint hunting | No GraphQL semantics |
| **mitmproxy2swagger** | HAR -> OpenAPI converter | 7 paths; 44,170 B; OpenAPI 3.0.0 | Merged into same doc | YAML | Quick REST surface from HAR | Generic GraphQL POST model; no operation schema |

## Source-verified only (not dogfooded)

| Tool | Mechanism | Best for | Happy path |
|---|---|---|---|
| **reverseloom** | Local LLM agent (graphloom + patchright/CDP); built-in `web-crawl`/`deep-reverse` skills | Data extraction + browser-independent crawler generation | `pip install -e .` -> `python -m reverseloom --web` -> chat URL/task |
| **AutomatiQ** | MCP stdio + visible Brave + CDP recorder + optional vision | Ground-truth session dump for writing scripts | `start_recording` -> browse -> `wait_for_completion` -> read `readme_path` |
| **breakinggood** | Node CLI/MCP + Playwright; no-AI capture or LLM rebuild | Fast capture JSON or page-to-React clone | `npx breakinggood <url> --capture-only` / `npx -y breakinggood mcp` `capture_site` |

## Selection heuristics

Only chrome-devtools-mcp and `cdp_toolkit.py` come ready. Check for any other
tool with `command -v`, and ask before installing one.

1. **Want one stdlib CLI/MCP combining capture, source search, hooks, snapshot, SDL, records, client export, auth handoff, sweep/crawl, and evidence/diff/conformance gates:** `cdp_toolkit.py`.
2. **Need exact response bodies and repeatable automation:** chrome-devtools-mcp.
3. **Need a HAR or a working client from a signed-in page:** `cdp_toolkit.py capture`, `export-client --with-session`, then `verify-client`.
4. **Already clicking through the app and want only GraphQL traffic:** api-reverse-engineer (fix redaction).
5. **Want one blocking call that returns the whole capture window:** mcp-chrome.
6. **Need to find the code that builds/signs a request:** Wirebrowser source search (or `cdp_toolkit.py search-sources`).
7. **Need everything at once for forensics, don't mind 14 MB:** ghostwire.
8. **Need schemas/types/docs:** spectral for GraphQL SDL; mitmproxy2swagger for quick HAR REST paths.
9. **Need a page map:** Browser.RE Toolkit (or `cdp_toolkit.py snapshot`); then switch to a wire tool for records.
10. **No live browser:** webcrack/Wakaru + jsluice, then replay HAR.

## Control-layer takeaway

The tools' own docs were least reliable exactly where it hurt:
chrome-devtools-mcp omitted `responseFilePath` from the main skill; mcp-chrome
omitted `needResponseBody`; Wirebrowser omitted that its interceptor blocks all
requests; spectral documented a retired model; Browser.RE Toolkit omitted the
`pwsh` dependency; ghostwire referenced a missing skill. This skill keeps the
working commands and traps in one place.
