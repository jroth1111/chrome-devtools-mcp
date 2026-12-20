# Vendored upstream source code

Selected source trees copied from the top projects surveyed on Booking.com
admin (2026-12-19). Licenses are ignored per instruction; provenance is
recorded so the originals can be re-synced. The English, BDC-verified control
layer lives in `../references/`; the verbatim upstream skills/control docs live
in `../upstream/`. This directory keeps the actual implementations for agents
that need to steal a mechanism (hook, redaction, capture loop, SDL analyzer,
extension runtime) rather than only read a summary.

| Project | Upstream revision | Files | What was copied / why |
|---|---|---:|---|
| **api-reverse-engineer** | `ctala/api-reverse-engineer` `2196640` | 15 | Full MV3 extension (`src/background.js`, `content.js`, `injected.js`, `capture-config.js`, `memory-buffer.js`, `opfs-buffer.js`, popup/locales/icons). Source of the MAIN-world fetch/XHR hook and the substring-`code` redaction bug. |
| **AutomatiQ** | `StoneSteel27/AutomatiQ` `af16de4` | 17 | CDP recorder (`browser_manager.py`, `core/recorder/cdp/*`, `compile/*`) and MCP runtime/server. Source of visible-Brave recording, timeline/network/video compilation, and non-blocking MCP polling. |
| **breakinggood** | `eklavya2201/breakinggood` `5bcc239` | 35 | `src/site` capture/rebuild, `src/repo` safety scan/plan/run, `src/ai` provider adapters, `src/mcp.ts`, CLI. Source of `--capture-only` and the repo-mode heuristic scan. |
| **Browser.RE Toolkit** | `Dvurechensky/Browser.Reverse.Engineering.Toolkit` `ecbe61a` | 51 | `SiteSnapshotter` core/modules/injector + `SiteReconstructor` capture/analysis/export/report writer. Source of the ~0.1 s 30-file page inventory and the `pwsh`-dependent SDK/mock exports. |
| **ghostwire** | `sofianeelhor/ghostwire` `c3377f8` | 24 | `ghostwire/` package (`cdp.py`, `engine.py`, `oracle.py`, `recovery.py`, `tracer.py`, `probes/*`, JS helpers). Source of invisible `Debugger.setBreakpointOnFunctionCall` hooks and the `gw_verify` oracle. |
| **mcp-chrome** | `hangwin/mcp-chrome` snapshot `1.0.0` (no `.git`) | 4 | `network-capture*.ts` implementations (debugger and webRequest backends). Source of `needResponseBody: true` capture semantics. |
| **rever-browser** | `greekr4/rever-browser` `0b90f81` | 14 | `rever-api-export` (client generation), `rever-analysis/src/har_build.rs`, `rever-core/src/har_import.rs`, GraphQL tools, traffic HAR. Source of HAR/body storage and `export_client`. |
| **reverseloom** | `KuiChi-x/reverseloom` `2ef5959` | 4 | `browser_snapshot.py`, `investigation.py`, `filesystem.py` (tool slices from the agent). Source of source-priority routing and disk-discipline rules. |
| **spectral** | `spectral-mcp/spectral` `4c0367a` | 64 | GraphQL analyze (`extraction.py`, `parser.py`, `types.py`, `assemble.py`, `enrich.py`), LLM helper/providers/tools/prompts, capture types, extension capture/background. Source of deterministic SDL and OpenAPI synthesis. |
| **Wirebrowser** | `fcavallarin/wirebrowser` `5e3088f` | 13 | `mcp-tools.js`, `mcp-server.js`, debugger/hook modules (`hook-script.js`, `hooks-manager.js`, `live-hooks-manager.js`, `hook-spec.generated.js`, `hook-event-buffer.js`), Node hook API. Source of source search and hook/step/follow-return. |
| **primitives/mitmproxy2swagger** | `alufers/mitmproxy2swagger` `f432aca` | 6 | HAR/mitmproxy capture readers and swagger builder. Source of the two-pass `x-path-templates` HAR-to-OpenAPI workflow. |
| **primitives/webcrack** | `j4k0xb/webcrack` `dd4ad74` | 200 | `packages/webcrack/src` + `package.json` + root `LICENSE`. Source of the bundle unpacking/decompilation CLI. |

Total: 447 source files (plus this README), ~3.6 MB.

Not vendored: Wakaru and jsluice were used as installed CLIs during dogfooding
(`~/.local/bin/wakaru`, `~/go/bin/jsluice`); their
commands are in `../references/primitives.md`.

Combined implementation: `../scripts/cdp_toolkit.py` distills the capture,
source-search, breakpoint-hook, snapshot, SDL, client-export, and redaction
mechanisms from these trees into one stdlib-only CLI/MCP server; it is not a
verbatim upstream copy.
