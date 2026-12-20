# Vendored upstream skills and control docs

Verbatim copies of the effective agent/control files from the other projects
dogfooded on Booking.com admin (2026-12-19). Licenses ignored per instruction;
provenance is recorded here so the originals can be re-synced.

The distilled, English, BDC-verified versions live one level up in
`references/`; these files are the upstream source material for agents that
need exact commands, schemas, or the original methodology.

| Project | Source commit / snapshot | Copied files | Why effective |
|---|---|---|---|
| **rever-browser** | `greekr4/rever-browser` `0b90f81` | `rever/SKILL.md`, `rever/cli.md` | The actual `revb` agent skill: DOM-first workflow, never sign in, side-effect confirmation, secret masking, `revb run` stop-on-failure, result pagination. |
| **api-reverse-engineer** | `ctala/api-reverse-engineer` `2196640` | `api-reverse-engineer/api-reverse-engineer.md`, `chrome-mv3-extension-engineer.md`, `levantamiento-2026-06-24.md` | API method skill: capture at `document_start`, Discover vs Full, replay-vs-session header classification, fail-closed recursive redaction, `*_token`/`*_secret`, single-source presets. Extension-engineer skill: MV3 service-worker/OPFS/message-seam traps. |
| **spectral** | `spectral-mcp/spectral` `4c0367a` | `spectral/CLAUDE.md`, `rules-cli.md`, `rules-extension.md`, `MCP.md` | Capture-bundle format, GraphQL `__typename` injection and APQ rejection, UI-action/trace correlation, LLM-first base-URL and endpoint grouping, TypeRegistry-to-SDL, `$param` MCP tool templates, auth-script separation. |
| **ghostwire** | `sofianeelhor/ghostwire` `c3377f8` | `ghostwire/README.md`, `obfuscated-recovery.md` | Invisible `Debugger.setBreakpointOnFunctionCall` hooks over `--remote-debugging-pipe`, whole-target graph, `evaluateOnCallFrame`, `gw_verify` oracle with counterexamples. |
| **Wirebrowser** | `fcavallarin/wirebrowser` `5e3088f` | `wirebrowser/README.md`, `CDP-as-a-Runtime-Instrumentation-Engine.md`, `BDHS-Origin-Trace.md`, `hook-api.d.ts` | The 11-tool MCP surface, hook/step/follow-return model, BDHS origin tracing, and the complete Node Script hook API typings (`run_with_hooks`). |
| **mcp-chrome** | `hangwin/mcp-chrome` snapshot `1.0.0` (no `.git`) | `mcp-chrome/TOOLS.md` | Full tool reference for network capture, content analysis, and interaction. Note: `TOOLS.md` documents `chrome_network_capture_start/stop`; the live 1.0.0 schema exposes one `chrome_network_capture` tool with `action: "start" \| "stop"` (see `references/mcp-chrome.md`). |
| **Browser.RE Toolkit** | `Dvurechensky/Browser.Reverse.Engineering.Toolkit` `ecbe61a` | `browser-re-toolkit/snapshotter-quick-start.md`, `snapshotter-usage.md`, `snapshotter-workflows.md`, `reconstructor-quick-start.md` | `SiteSnapshotter.watch()` scenario capture, `intel` mode, `inspect(...)` fields, `exportChunks`/`exportZip` fallback, and `SiteReconstructor` input set. |
| **webcrack** | `j4k0xb/webcrack` `dd4ad74` | `primitives/webcrack-README.md` | Bundle unpacking CLI and options. |
| **mitmproxy2swagger** | `alufers/mitmproxy2swagger` `f432aca` | `primitives/mitmproxy2swagger-README.md` | Two-pass HAR-to-OpenAPI `x-path-templates` workflow. |

Notes:

- `ghostwire/README.md` mentions `skills/verify-reimplementation/`, but that
  directory is absent from the repository at `c3377f8`; the README and
  `docs/obfuscated-recovery.md` are the available source. The verify loop is
  summarized in `references/ghostwire.md`.
- `spectral/MCP.md` contains a design example with a placeholder token; it is
  documentation, not a live credential.
- Wakaru and jsluice were run as installed CLIs during dogfooding; their
  command paths are in `references/primitives.md`.
- `references/*.md` remain the source of truth for observed BDC timings,
  output sizes, and tool traps; these upstream copies preserve the original
  methods and schemas.
