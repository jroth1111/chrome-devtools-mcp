# api-reverse-engineer (Chrome MV3 extension)

Extension that injects `injected.js` into the page's MAIN world, wraps
`window.fetch` and `XMLHttpRequest` before page scripts run, filters/redacts in
the MAIN world, and streams entries to the service worker/OPFS. The
`preset: graphql` mode matches `/graphql` in the URL and drops static/document
noise.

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

## Limits

- Requires extension install and popup automation.
- The GraphQL preset captures only URLs containing `/graphql`; REST or other
  paths need another preset/config.
- No summary dashboard; compute stats from JSONL.
- Check that the extension version matches the config path you edit; reload the
  extension after changing redaction rules.
