# spectral

CLI + MCP server that ingests captured traces (HAR/proxy/extension) and
produces API artifacts. GraphQL SDL extraction is deterministic; OpenAPI
synthesis calls an Anthropic LLM to infer semantics and response schemas.

## Setup and config

- Config lives in `spectral-home/config.json` (or the app's configured home).
- Provider `anthropic`; set a live model such as `claude-sonnet-4-6`.
  The documented default `claude-sonnet-4-5-20250929` was retired and failed in
  1.76 s.
- Provide `ANTHROPIC_API_KEY` (or the configured key). Never commit it.

Capture bundle layout used in dogfood:

```
spectral-home/apps/<app>/captures/<capture-id>/
  manifest.json
  traces/...
```

The bundle contained 212 traces (HAR entries), 0 WebSocket connections, 0
contexts. Use the capture/import workflow to add traces; `CLAUDE.md`'s
"import bundles" wording has no `import` subcommand in the CLI.

## Capture bundle and analysis strategy (from upstream)

- Bundle is a zip or flat directory: `manifest.json`; `traces/t_NNNN.json`
  plus `t_NNNN_request.bin`/`t_NNNN_response.bin`; `ws/` metadata + `.bin`;
  `contexts/c_NNNN.json`; `timeline.json`. Headers are arrays to preserve
  duplicates; `body_file` points to binary-safe `.bin`; `context_refs` links
  UI actions.
- UI context records clicks, input field identity (not values), submit, and
  navigate; `page.content` carries headings, nav links, main text, forms,
  tables, alerts. The extension correlates context to traces with a 2-second
  lookback; the CLI refines it with LLM reasoning.
- **GraphQL capture:** the extension injects `__typename` into queries via
  `Fetch.requestPaused`. APQ rejection forces standard Apollo clients to retry
  with the full query; it does not work for hash-only clients (Spotify) or
  named-operation-only clients (Reddit). Without query text, types are
  inferred from response shapes only.
- **Pipeline:** LLM detects the business API base URL (filters CDN/analytics),
  mechanical filter keeps matching traces, then splits REST/GraphQL. REST: LLM
  groups URLs into endpoint patterns, mechanical extraction builds schemas,
  parallel LLM calls enrich each endpoint. GraphQL: mechanical parse via
  `graphql-core` + `__typename` walk into a TypeRegistry, parallel LLM calls
  add descriptions, render SDL. Both branches run concurrently.
- `--skip-enrich` skips LLM enrichment; `--debug` saves LLM prompts/responses.

## MCP tools and auth (upstream capability; not dogfooded)

- `spectral mcp analyze <app>` turns observed business capabilities into tool
  JSON: name, description, JSON Schema parameters, and a request template
  (method/path/headers/query/body). `{"$param": "name"}` substitutes a
  parameter anywhere; `{param}` in the path; `content_type` defaults to JSON
  and supports form-encoded bodies.
- `spectral auth analyze <app>` generates `auth_acquire.py` with
  `acquire_token()` and optional `refresh_token()`; both return
  `{headers, refresh_token, expires_in}` and use stdlib only. `token.json`
  caches headers/expiry; `spectral auth set` sets headers/cookies/body params
  manually.
- `spectral mcp stdio` serves all tools from managed storage. This path is
  protocol-agnostic (REST, REST.li, JSON:API, persisted GraphQL) and returns
  raw responses; it was not exercised on BDC during dogfood.

## Analyze

```sh
spectral graphql analyze bdc -o /tmp/spectral-out/bdc
# -> /tmp/spectral-out/bdc.graphql

spectral openapi analyze bdc -o /tmp/spectral-out/bdc
# -> /tmp/spectral-out/bdc.yaml
```

Useful flags: `--debug` (save LLM prompts/responses), `--skip-enrich` (skip
LLM enrichment).

## Observed performance (Booking.com admin)

- Capture bundle: 212 traces; 59/212 kept under `https://admin.booking.com`.
- `graphql analyze`: **0.898 s**, **49 types** (36 object + 13 input), 0 enums,
  11 root `Query` fields, 4 root arguments; `bdc.graphql` **8,177 B** / 362
  lines.
- `openapi analyze`: **13.555 s**, **7 paths / 7 operations** (4 GET, 3 POST),
  OpenAPI 3.1.0; `bdc.yaml` **232,405 B** / 5,072 lines.
- LLM token usage: **6,441 input / 873 output**.
- First run failed in 1.76 s on the retired model; changing to
  `claude-sonnet-4-6` fixed it.

## What it is and is not

- It tells you the shape of `searchReservations` / payment operations and the
  REST surface; it does **not** output the 16 reservation rows or 30 payout
  records.
- The OpenAPI doc models `/dml/graphql.json` as one POST with generic
  request/response schema; use the GraphQL SDL for operation semantics.
- Schema only covers operations present in the kept traces (59/212 here).
- Needs a live API key and current model name; budget for LLM latency/cost.

## Upstream source

Vendored verbatim in `../upstream/spectral/`: `CLAUDE.md` (project spec),
`rules-cli.md` (bundle format + analysis pipeline), `rules-extension.md`
(CDP capture + GraphQL injection), and `MCP.md` (tool/auth design).

## Gotchas

- `CLAUDE.md` is a development spec, not an agent guide.
- CLI help says "import bundles" but no `import` subcommand exists; build the
  capture directory/manifest directly or use the extension capture.
- Retired model errors happen fast; check config before a long run.
- Do not print or commit the API key.
