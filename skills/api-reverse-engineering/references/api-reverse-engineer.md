# api-reverse-engineer (Chrome MV3 extension)

Extension that injects `injected.js` into the page's MAIN world, wraps
`window.fetch` and `XMLHttpRequest` before page scripts run, filters/redacts in
the MAIN world, and streams entries to the service worker/OPFS. The
`preset: graphql` mode matches `/graphql` in the URL and drops static/document
noise.

## Method (from the upstream agent skill)

- Capture from `document_start`; page-load and SPA-navigation calls are the
  highest-value endpoints. If recording starts on click, bootstrap calls are
  lost.
- Use **Discover** (dedup, one entry per `METHOD:URL-without-query`) for the
  surface map; use **Full** per-event capture for variations of one endpoint.
- Map auth by mechanism (header, cookie, body token) and keep the mechanism
  separate from the concrete secret. Cookies (`li_at`, `JSESSIONID`) are
  forbidden headers and do not appear in `fetch` capture; read them from
  `chrome.cookies`.
- Map pagination (start/count, cursor, page number, response `next` links) and
  capture at least two pages.
- Record protocol/version constants (`x-restli-protocol-version`,
  clientVersion) as replay-required, not secrets.

## Redaction rules

- **Session vs replay:** redact what identifies the capturer; preserve what
  the endpoint needs to respond. Use partial redaction when one header mixes
  both (e.g. `x-li-track` clientVersion + trackingId).
- **Fail closed:** if the redaction config fails to load, do not capture; no
  permissive fallback.
- **Recurse:** redact nested bodies/arrays (`included[]`), not just top-level
  keys. Cover known keys plus `*_token` and `*_secret` families.
- **One source of truth:** presets and redaction lists live in
  `src/capture-config.js`; popup/content consume them.
- **Audit every shared capture:** no csrf-token, cookies, authorization,
  trackingId, or nested secrets.

## Install and capture

1. Load the unpacked extension (or install from the Chrome Web Store; dogfood
   used extension ID `ikfgekaeofdnobegpddcmnobhhcbdfpi`).
2. Open the target page and choose the GraphQL preset.
3. Perform the page interaction (filters, toggles, pagination).
4. Export or read `capture.jsonl`. Each row has:

   ```json
   {
     "ts": "2026-12-19T00:33:29.986Z",
     "tab": "...",
     "preset": "graphql",
     "request": {"method":"POST","url":"...","headers":{},"body":"...","bodyRaw":"..."},
     "response": {"status":200,"headers":{},"body":"...","bodyBytes":11938},
     "duration_ms": 600
   }
   ```

   Parse `response.body` as JSON (or `JSON.parse` a stringified body), then
   select `data.<operationName>`.

## Observed performance (Booking.com admin)

- 51 rows / 322,658 B over a 52.5 s passive window; all POST
  `/dml/graphql.json`; all status 200.
- 25 distinct operation names; `searchReservations` x2,
  `paymentOverviewPropertyDetailsPayoutQuery` x1, `PayoutHistoryByDateRange` x1.
- `duration_ms`: min 600, median 904, max 8,605, sum 61,030.
- `searchReservations` responses extracted separately: 39,124 B.
- No CDP log and no automation polling: hooking `fetch`/XHR sees app-level API
  calls directly, and the GraphQL preset makes the output compact.

## Critical redaction defect

The default redaction list matches any key containing `code`, so it corrupts
business data:

| Field / value | Redactions |
|---|---:|
| `currencyCode` | 32 |
| `countryCode` | 25 |
| `propertyCountryCode` | 1 |
| `x-booking-csrf-token` | 51 |
| `ses` in URL | **not redacted** (raw token remains) |

The separately stored `searchReservations-responses.jsonl` preserved
`currencyCode`/`countryCode`, but the default capture JSONL is lossy and leaks
`ses`. Before production use, edit the extension's redaction config to:

- match sensitive header names exactly (e.g. `x-booking-csrf-token`, `authorization`,
  `cookie`), not substrings like `code`;
- redact `ses=` query values in `request.url` (and referer if present);
- keep business fields (`currencyCode`, `countryCode`, `propertyCountryCode`).

## Upstream source

Vendored verbatim in `../upstream/api-reverse-engineer/`:
`api-reverse-engineer.md` (method), `chrome-mv3-extension-engineer.md` (MV3
engine seams: service-worker sleep, OPFS, message contracts), and
`levantamiento-2026-06-24.md` (the verified bug inventory both agents read).

## Limits

- Requires extension install and popup automation.
- The GraphQL preset captures only URLs containing `/graphql`; REST or other
  paths need another preset/config.
- No summary dashboard; compute stats from JSONL.
- Check that the extension version matches the config path you edit; reload the
  extension after changing redaction rules.
