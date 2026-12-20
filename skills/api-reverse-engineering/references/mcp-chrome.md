# mcp-chrome

Chrome MV3 extension (`chrome-mcp-server-1.0.0`) + native host bridge
(`mcp-chrome-bridge`) + MCP HTTP server at `127.0.0.1:12306`. 27 tools.
The relevant tool is `chrome_network_capture`, which uses Chrome's debugger
backend when response bodies are requested.

## Setup

1. Load the extension (or build/load `chrome-mcp-server-1.0.0.zip`).
2. Install the native bridge: `npm install -g mcp-chrome-bridge` (or repo
   instructions) and verify the native host manifest.
3. Start the MCP server and connect the extension. The server exposes tools
   including `chrome_navigate`, `chrome_get_web_content`, `chrome_javascript`,
   and `chrome_network_capture`.

**Docs vs live schema:** the upstream `TOOLS.md` documents separate
`chrome_network_capture_start`/`chrome_network_capture_stop` (webRequest API,
no bodies) and `chrome_network_debugger_start`/`chrome_network_debugger_stop`
(Debugger API, with bodies). The live 1.0.0 schema dogfooded here exposes one
unified `chrome_network_capture` tool with `action: "start" | "stop"` and
`needResponseBody`. Trust the live tool schema; use `chrome_network_request`
for a custom HTTP request.

## Capture with response bodies

```json
{"tool":"chrome_network_capture","arguments":{"action":"start","needResponseBody":true}}
```

Navigate or trigger the app interaction, then:

```json
{"tool":"chrome_network_capture","arguments":{"action":"stop"}}
```

The stop result is a JSON object with `requests`, `requestCount`,
`totalDurationMs`, `settingsUsed`, `backend: "debugger"`, and
`needResponseBody: true`. Each request has URL, method, status, request body,
headers, and (when captured) `responseBody`.

Parameters:

- `needResponseBody` (boolean): capture response bodies via the Debugger API.
  **Required** for GraphQL records; the schema default is `false`.
- `url` (string, optional): capture only a matching URL/tab target.
- `maxCaptureTime` (default 180000 ms), `inactivityTimeout` (default 60000 ms),
  `includeStatic` (default false).

`needResponseBody: true` is what makes the server record `backend: "debugger"`;
there is no `backend` input parameter in the current tool schema.

## Observed performance (Booking.com admin)

| Target | Result |
|---|---|
| Bookings | 31 requests, 8 GraphQL; `searchReservations` 11,938 B; output 496,036 B; 13,114 ms window (left running across calls) |
| Payments overview | 33 requests, 15 GraphQL; overview 7,975 B, pending-bank 5,608 B; output 501,301 B; 4,035 ms window |
| Tool call overhead | start/stop ~0.02 s each; one stop call returns the whole window |

Once the bridge is running, the capture call returns all requests and bodies in
one window; no polling or page-script hook is needed. The 4.0 s payments run is
essentially the page load + GraphQL responses + deliberate wait.

## Gotchas

- **URL pattern:** `http://www.127.0.0.1:8765/*` was rejected as invalid; use
  `http://localhost:8765/...` (or a valid scheme/host pattern).
- **about:blank:** content-script injection failed on `about:blank`; open a real
  URL before capturing.
- **Metadata staleness:** the stop result's `tabUrl`/`tabTitle` can reflect a
  previous tab; trust the `requests` array, not the summary fields.
- **Noise:** the JSON includes non-GraphQL requests. Filter
  `r.url.includes('/dml/graphql.json')` and parse `r.responseBody`.
- **Setup weight:** extension + native host + Node bridge is the heaviest of the
  extension tools; budget time for native-host debugging.
- **Redaction:** `responseBody` is raw; strip session tokens/cookies before
  sharing.
- **Tool-name drift:** if `chrome_network_capture` is missing, check for the
  split `chrome_network_capture_start/stop` and
  `chrome_network_debugger_start/stop` tools in the live tool list.

## Upstream source

Vendored verbatim in `../upstream/mcp-chrome/TOOLS.md` (snapshot 1.0.0; no
`.git` metadata). The live schema above takes precedence where they differ.
