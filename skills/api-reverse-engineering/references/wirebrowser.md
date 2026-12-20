# Wirebrowser

Electron app using CDP with a local MCP HTTP server
(`http://127.0.0.1:17655/mcp`, bearer token) and its own downloaded Chrome 143.
Exposes 11 tools: `list_pages`, `navigate`, `evaluate`, `search_sources`,
`get_source_window`, `run_with_hooks`, `save_hooks_script`, `list_requests`,
`get_request`, `search_live_objects`, `origin_trace`.

## Setup

```sh
cd wirebrowser
npm ci
npm run build
# download/extract its Chrome 143 into chrome/
ELECTRON_ENABLE_LOGGING=1 node_modules/.bin/electron \
  --remote-debugging-port=9333 ./src/electron/main.js
```

Configure the MCP bearer token in `appsettings.json` (the dogfood token was
local; upstream default is `127.0.0.1:7655`, dogfood used `17655`). Call tools
through JSON-RPC at `http://127.0.0.1:17655/mcp`.

Upstream enable path: **Settings -> Application -> MCP server**, enable (token
generated), copy the `claude mcp add --transport http wirebrowser ...` command,
then Save. The server is disabled by default, binds `127.0.0.1` only, requires
the bearer token, and rejects foreign `Host`/`Origin` headers (DNS rebinding /
web-page requests). Keep it disabled when unused and rotate the token if it
leaks.

Locations (`line`, `col`) are 1-based and document-relative everywhere, so
`search_sources` output can be passed as-is to `run_with_hooks`.

## Capture and source search

```json
{"tool":"list_pages","arguments":{}}
{"tool":"navigate","arguments":{"pageId":1,"url":"https://..."}}
{"tool":"list_requests","arguments":{}}
{"tool":"get_request","arguments":{"id":42}}
{"tool":"search_sources","arguments":{"query":"paymentOverview"}}
{"tool":"get_source_window","arguments":{"sourceId":"5264ddc3.aad21687.chunk.js","line":...,"column":96803}}
```

`get_request` returns the full request/response; the bookings request 42
returned 19,667 B including the 11,938 B `searchReservations` response and
3,059 B request body.

## Interceptor: release blocked requests

Wirebrowser's request interceptor blocks outgoing requests by default. Its
`navigate` waits for the load event, so it can time out (30 s observed) until
blocked requests are released. The 11 MCP tools do not expose a `continue_all`
tool; click **Continue All Blocked Requests** in the UI (via Playwright/CDP)
and repeat until the blocked count reaches zero.

Observed bookings release: 8 rounds, **17.71 s**, final DOM 21 rows. Observed
payments release: 9 rounds, blocked counts 12 -> 8 -> 7 -> 16 -> 8 -> 2 -> 2
-> 1 -> 0, block total 24.1 s.

If you are scripting it, loop:

1. Inspect blocked requests (`list_requests` or the UI).
2. Click Continue All in the Wirebrowser window.
3. Repeat until the count is 0 and the DOM shows the expected rows.

## Hook API (the unique Wirebrowser advantage)

`run_with_hooks` hooks functions, runs a trigger (click or JS expression),
collects arguments, locals, and return values; handlers can override return
values and variables, follow a return into the caller (`ctx.followReturn()`),
and step through code. `save_hooks_script` persists verified hooks as a Node
Script (Automation -> Node Scripts). The full hook API (handlers, `ctx` members
per phase, `previousStep`) is vendored verbatim at
`../upstream/wirebrowser/hook-api.d.ts`.

Key points from the upstream writeup:

- Hooks use CDP breakpoints on live functions, not monkeypatches, so they work
  inside closures not reachable from `window`.
- **Async caveat:** `Debugger.setReturnValue` does not propagate across an
  `await`. When `onLeave` calls `ctx.followReturn()`, a returned promise is
  followed asynchronously and `onFollow` runs in the caller right after the
  return.
- `origin_trace` (BDHS) uses step-out pauses + heap snapshots to find the
  user-land function that created or mutated a value.
- `search_live_objects` searches live objects by property, value, or class and
  can patch them; heap snapshot search covers unreachable V8 values.

## Observed performance

- Bookings: `navigate` timed out after 30.0 s; total block 34.09 s; after
  release, 21 rows; `list_requests` 4,214 B; `get_request` id 42 19,667 B.
- Payments overview: 50 requests total, 15 GraphQL; 30 `payoutDetails`,
  20 `onPbb`, 20 `payoutRelations`.
- Source search: 0.04-0.08 s for `paymentOverview`/`payoutDetails`/`graphql`;
  `get_source_window` ~0.05 s. Hits were in `5264ddc3.aad21687.chunk.js` and
  `client.bfc8b826.js`.
- Live object search (`search_live_objects`) failed with
  `Cannot convert object to primitive value` on `payoutDetails`, `onPbb`, and
  `Finance Overview` (0.35-0.42 s).

## When to use

Use Wirebrowser when you need to find **which live source or runtime object**
builds a request (e.g. a signing function, operation name, or hook point), not
for bulk record extraction. For extraction, chrome-devtools-mcp is cleaner.

## Gotchas

- Release the interceptor before expecting navigation/GraphQL to complete.
- `run_with_hooks` / `save_hooks_script` can instrument runtime calls; use
  `search_sources` first to find the hook point.
- `search_live_objects` is unreliable on complex SPA objects.
- No payout-history page was run in dogfood; verify that path separately.
- `run_with_hooks`, `save_hooks_script`, `origin_trace`, and
  `search_live_objects` success paths were not exercised end-to-end in dogfood;
  only source search, request capture, and the failing live-object search were.

## Upstream source

Vendored verbatim in `../upstream/wirebrowser/`: `README.md`,
`CDP-as-a-Runtime-Instrumentation-Engine.md`, `BDHS-Origin-Trace.md`, and
`hook-api.d.ts`.
