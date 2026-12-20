# ghostwire

Python CDP client that attaches to Chrome, hooks JavaScript functions via
`Debugger.setBreakpointOnFunctionCall` (invisible to the page), and records
targets, scripts, network entries, hook captures, corpus, and string traces.

## Run

```python
import ghostwire

dump = ghostwire.attach("https://admin.example.com/...")
# dump has keys: targets, scripts, network, captures, corpus, string_traces
```

`attach(url)` launches/attaches to Chrome, loads the page, waits ~8 s, and
returns a JSON-serializable dict. Needs a Chrome process with remote debugging
(Playwright Chromium worked in dogfood). Save the dump with `json.dump`.

## Extract records

The network list is the useful part:

```python
import json
dump = json.load(open("ghostwire-bookings.json"))
for req in dump["network"]:
    if "/dml/graphql.json" in req.get("url", "") and req.get("status") == 200:
        body = req.get("body")  # dict or JSON string
        data = json.loads(body) if isinstance(body, str) else body
        payload = data.get("data", {})
        # payload["partnerReservation"]["searchReservations"] ...
```

Network entries carry `session`, `target`, `method`, `url`, `req_headers`,
`post`, `initiator`, `initiator_frames`, `status`, and `body`.

## Observed performance (Booking.com admin)

| Target | Result |
|---|---|
| Bookings | 8.01 s; 14,363,792 B; 32 scripts; 67 network entries; 9 GraphQL (8 with bodies); 6 captures; 1 corpus; 0 string traces |
| Payments overview | 7.69 s; 14,498,794 B; 29 scripts; 72 network entries; 15 GraphQL; 0 captures/corpus/string traces |
| Booking payload | `searchReservations` 11,938 B; `propertyListv2` 8,883 B; `accountMenuV2` 1,800 B |
| Payments payloads | `paymentOverviewPropertyDetailsPayoutQuery` 7,975 B; `paymentOverviewPayoutRelationPendingBankQuery` 5,608 B |

One attach + ~8 s wait captures runtime and wire data in one pass. The artifact
is 14 MB because it saves every script source, every request/response body, and
hook captures, not just GraphQL. Extraction is fast; post-filtering is required.

## Gotchas

- `captures` are runtime hook captures, not clean records. On bookings there
  were 6; on payments 0. Do not treat them as the API response list.
- `string_traces` may be empty; `corpus` is not guaranteed.
- Filter `network` to the operation URL and status 200; skip empty
  `isDismissibleItemActive` responses.
- Only the finance overview page was run for payments, not payout history.
- Body may be a JSON string or a dict; handle both.
- Output is unfiltered and contains scripts/headers; redact `ses`/cookies.
