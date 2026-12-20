# Browser.RE Toolkit

Three components from `Dvurechensky/Browser.Reverse.Engineering.Toolkit`:

- **SiteSnapshotter** - in-page collector for DOM, forms, CSS, JS env,
  storage, network, assets, routes, auth, framework, security, entities,
  performance, timeline, telemetry, schemas, runtime state, feature flags,
  module graph, scenario, source maps, intelligence, analysis, endpoints,
  state map, tech tree, evidence, confidence.
- **SiteCrawlerSnapshotter** - multi-page crawler wrapper.
- **SiteReconstructor** - builds an HTML report, data exports, SDK/mock server.

## Quick capture

Open the target page, open DevTools, paste `SiteSnapshotter/injector.js` into
the Console, then:

```js
SiteSnapshotter.watch()
const pack = await SiteSnapshotter.run({ mode: "intel", download: false })
await SiteSnapshotter.exportChunks(pack)
```

`watch()` must run before the scenario so route changes, clicks, forms,
input/change, modal events, storage changes, and DOM mutation bursts are
recorded. Modes: `quick` (fast scan), `deep` (active network hooks + more
DOM/CSS detail), `session` (scenario recording), `intel` (deepest; intelligence
modules, endpoints, schemas, scenario graph, state map, evidence). `download:
false` returns the pack for programmatic export; `SiteSnapshotter.export()` is
the interactive download path, `exportChunks(pack)` downloads files
sequentially with a delay, and `exportZip(pack)` is the fallback when the
browser blocks many downloads. `SiteSnapshotter.report()` and `inspect(...)`
print fields (`intelligence`, `endpoints`, `scenario`, `schemas`, `module_graph`,
`state_map`, `tech_tree`, `evidence`, `confidence`, etc.); `stop()` ends
recording.

For a scripted run, evaluate `injector.js` and the same calls via Playwright;
save the returned chunks. The capture is ~30 JSON files (`page.json`, `dom.json`,
`forms.json`, `css.json`, `jsenv.json`, `storage.json`, `network.json`,
`assets.json`, `routes.json`, `auth.json`, `framework.json`, `security.json`,
`entities.json`, `performance.json`, `timeline.json`, `telemetry.json`,
`schemas.json`, `runtime_state.json`, `feature_flags.json`, `module_graph.json`,
`scenario.json`, `source_maps.json`, `intelligence.json`, `analysis.json`,
`endpoints.json`, `state_map.json`, `tech_tree.json`, `evidence.json`,
`confidence.json`, `_pack_meta.json`).

For multi-page sites, `SiteCrawlerSnapshotter` is a Playwright session
orchestrator: persistent Chromium profile, injects `SiteSnapshotter`, survives
redirects, walks discovered internal URLs, writes one final session capture.

```sh
cd SiteCrawlerSnapshotter
npm install
npx playwright install chromium
node src/index.js --url https://example.com --auth none --max-pages 30
```

`--auth` supports `none|manual|auto|profile`. URL discovery covers DOM, routes,
network, forms, manifests, sitemap, cache, service worker, JS, and IndexedDB
hints.

## Reconstruct

```sh
cd SiteReconstructor
npm run reconstruct -- --input <capture-folder> --output <report-folder>
```

Output: `index.html` report, `data/` (17 files including `api_map.json`,
`api_topology.json`, `architecture.json`, `entity_map.json`,
`mock_server_export.json`, `typescript_sdk_export.json`, `normalized.json`,
`quality_scores.json`, `security_report.json`, `storage_analysis.json`,
`telemetry_report.json`, `vulnerability_hints.json`) and `exports/` (45 files).

## Observed performance (Booking.com admin)

- Snapshot execution after page load: **0.1 s** bookings, **0.0 s** payments;
  whole Playwright script incl. startup/navigation: **21.89 s**.
- Capture payload: **30 files** each; bookings **1,945,383 B**, payments
  **1,861,761 B**.
- `endpoints.json`: bookings 8 endpoints (config 1, other 4, telemetry 1,
  graphql 1, api 1); payments 6 endpoints (config 1, graphql 1, other 3,
  api 1). Every GraphQL operation collapses to `/dml/graphql.json`.
- Reports: bookings `index.html` 1,482,905 B; `data/` 1,990,286 B; `exports/`
  2,719,625 B. Payments `index.html` 1,308,776 B; `data/` 1,798,883 B;
  `exports/` 2,401,999 B.
- Export quality: `typescript_sdk_export.json` status **`bundle_failed`**;
  `mock_server_export.json` status **`generation_failed`**; both warn
  `spawnSync pwsh ENOENT`.

## When to use

Use SiteSnapshotter for a fast, broad page/site inventory (routes, storage,
forms, modules, security hints). It is not a record extractor: `endpoints.json`
collapses GraphQL, and the report/exports are high-volume but low-value for
booking/payment rows. Follow with chrome-devtools-mcp for exact bodies.

## Gotchas

- Requires PowerShell (`pwsh`) for TypeScript SDK and mock-server zip
  generation; without it both report `bundle_failed` / `generation_failed`.
- 25 of 51 docs are Russian; quickstart has an English version.
- No agent skill/subagent; docs are reference material.
- Only bookings and payments overview were captured; no payout-history page.
- The 30-file pack is large; archive only what you need.
- Best set to feed `SiteReconstructor`: `intelligence.json`, `endpoints.json`,
  `schemas.json`, `scenario.json`, `module_graph.json`, `state_map.json`,
  `tech_tree.json`, `evidence.json`, `confidence.json` plus the base
  `page.json`/`dom.json`/`forms.json`/`routes.json`/`network.json`/
  `entities.json`.
- Upstream docs are vendored in `../upstream/browser-re-toolkit/`
  (`snapshotter-quick-start.md`, `snapshotter-usage.md`,
  `snapshotter-workflows.md`, `reconstructor-quick-start.md`).
