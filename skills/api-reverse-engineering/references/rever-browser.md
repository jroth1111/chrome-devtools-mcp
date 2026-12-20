# rever-browser

Rust/Servo desktop browser that records every request its tabs make. `revb` is
the CLI to drive tabs, inspect captured traffic, export HAR/clients, and search
scripts. The app version dogfooded exposed 194 tools.

## Install and inspect

```sh
revb install          # links CLI and writes the Rever skill into agent dirs
revb list             # one line per tool
revb describe get_request
revb skill --full     # guide + live tool catalog (may fail ENOENT in packaged app)
```

If `revb skill` fails, read `skills/rever/cli.md` in the
`greekr4/rever-browser` repo. `revb endpoint` prints socket path/version/pid.
The browser stores its own session; sign in by hand inside Rever. Outside
agents can drive tabs, read Markdown/snapshots, and import Chrome cookies
(`import_browser_cookies --domains ...`), but `evaluate`, cookie/storage tools,
and breakpoints may be gated behind `approval_required` (exit 3). Ask the user
or use the inside-Rever agent for those.

## Capture and export

```sh
# list captured requests; raise limit on busy pages (default can truncate)
revb call list_requests --host admin.booking.com --methodOrType Fetch --limit 100

# endpoint summary and full request/response
revb call list_endpoints --host admin.booking.com
revb call get_request --requestId <id>

# whole HAR (body-bearing entries only, not every static asset)
revb call export_har --path /tmp/rever/bookings.har

# generate a requests-based Python client (secrets masked by default)
revb call export_client --requestId <id> --lang python
```

`list_requests` also filters by `--since <epoch ms>` and `--tab <index>`. Use
the page feature first so the calls are captured. `get_request` may return raw
headers/cookies; do not print them. `export_client` and `scan_secrets` mask
secrets.

## Observed performance (Booking.com admin)

| Target | Result |
|---|---|
| Bookings | 19.09 s total incl. 12 s sleep; `searchReservations` 11,938 B -> 16 reservations / 9 properties; wrapper 22,464 B |
| HAR | 287,579 B, 13 entries (document, GraphQL, chunk metadata, tracking) |
| Payments overview | 7,975 B -> 30 `payoutDetails`; 33.45 s total incl. sleeps |
| Payouts | 5,560 B -> 12 `payoutHistoryMonths`; 43 POST `/dml/graphql.json` + 8 chunk metadata + 3 tracking |
| Client export | Python `requests` scripts generated for all three operations |

Network capture and body storage are inside the browser; `list_requests`,
`get_request`, `export_har`, and `export_client` serialize already-captured
data. Extraction calls were sub-second to ~0.6 s; wall time was mostly fixed
waits and page load.

## Gotchas

- `revb skill` returned ENOENT in the packaged build (`Contents/Resources/skills/...`);
  use the repo's `skills/rever/cli.md`.
- Six `bp_*` breakpoint tools are marked `[NOT FUNCTIONAL IN THIS BUILD]`.
- `list_requests` truncates at its limit; pass `limit: 100` or paginate.
- HAR export contains body-bearing requests only; it is not a full static
  asset archive.
- Cookie scoping must match the target host; seed/import cookies deliberately
  and re-check after session rotation.
- `get_request`/`cookie_list` can expose real session values outside Rever;
  redact `ses`, cookies, and CSRF headers before sharing.
