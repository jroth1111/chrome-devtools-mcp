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

## Gotchas

- `CLAUDE.md` is a development spec, not an agent guide.
- CLI help says "import bundles" but no `import` subcommand exists; build the
  capture directory/manifest directly or use the extension capture.
- Retired model errors happen fast; check config before a long run.
- Do not print or commit the API key.
