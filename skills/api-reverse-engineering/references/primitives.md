# Static primitives

These do not need a live authenticated browser. They complement wire capture:
unpack bundles to find operation names, then capture the exact responses with
chrome-devtools-mcp/rever.

## webcrack

Static AST/VM bundle unpacker.

```sh
npx webcrack bundle.js -o out/
```

Dogfood: 6 bundles decompiled; **1,255 files / 15,399,550 B**; 78-275 files per
bundle; 50/50 sampled syntax checks OK. Search hits: `searchReservations` 4,
`paymentOverview` 10, `PayoutHistory` 4, `hotel_account_id` 9,
`dml/graphql` 6.

Upstream requires Node 22 or 24 (webcrack depends on `isolated-vm`, which warns
against odd-numbered Node releases). CLI supports `webcrack input.js` to stdout
or `webcrack bundle.js -o output-dir`; API is
`const result = await webcrack(input); await result.save('output-dir')`.
README vendored at `../upstream/primitives/webcrack-README.md`.

Use when you need readable source from minified/webpack chunks. It does not
give you network records.

## Wakaru

Alternative static JS decompiler.

```sh
wakaru bundle.js -o out/
```

Dogfood: **731 files / 6,412,421 B**; 50/50 sampled syntax OK; hits:
`searchReservations` 3, `paymentOverview` 9, `PayoutHistory` 3,
`hotel_account_id` 5, `dml/graphql` 2.

## jsluice

Fast static URL/secret extractor over JS.

```sh
jsluice urls bundle.js > urls.txt
jsluice secrets bundle.js > secrets.txt
```

Dogfood: 618 URLs / 93,431 B; **0 secrets**. Useful for endpoint/path
inventory; no GraphQL semantics or response shapes.

## mitmproxy2swagger

Converts HAR traffic to OpenAPI. It uses a two-pass `x-path-templates` workflow:
first run creates templates marked `ignore:`; edit the YAML to un-ignore the
paths you want, then run pass 2.

```sh
uvx --from . mitmproxy2swagger -i bookings.har -o openapi.yaml \
  -p https://admin.booking.com
# edit x-path-templates, then rerun
```
`--examples` adds request/response examples and `--headers` adds headers; both
can leak tokens/passwords/PII into the schema. Pass 2 does not overwrite
existing endpoint descriptions; delete them first if you want regeneration.
README vendored at `../upstream/primitives/mitmproxy2swagger-README.md`.

Dogfood: merged bookings + payments + payouts HARs; **7 paths**, OpenAPI
3.0.0, **44,170 B** YAML. GraphQL is modeled as POST `/dml/graphql.json` with
`operationName`/`variables`/`query` as generic object; it has response schemas
but no GraphQL semantic schema. Use spectral's GraphQL SDL if you need types.

## No-browser workflow

1. Capture a HAR once (chrome-devtools-mcp, rever, or Playwright).
2. Replay it locally if the session expires (e.g. a small localhost HAR replay
   server with `ses=000`).
3. Unpack JS with webcrack/Wakaru; grep operation names with `jsluice`/`rg`.
4. Convert the HAR with mitmproxy2swagger for REST paths.
5. Run spectral on the HAR/traces for GraphQL SDL.
6. Extract records from the original response bodies, not from the OpenAPI
   skeleton.
