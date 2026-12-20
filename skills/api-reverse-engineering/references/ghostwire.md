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

## CLI and MCP (upstream capability; not dogfooded)

```sh
python3 -m ghostwire https://target/ --seconds 5 --grep token --out trace.json
python3 -m ghostwire https://target/ --hook 'window.fn' --hook 'enc@@worker.js' --headful
```

`--hook` accepts a global path (`window.fn`) or `script-name@@worker.js` form.
`pip install mcp` then `python3 -m ghostwire.mcp_server` exposes 20 tools:
`gw_attach`, `gw_targets`, `gw_hook`, `gw_captures`, `gw_corpus`, `gw_verify`,
`gw_objects`, `gw_patch`, `gw_origin`, `gw_follow`, `gw_heapdiff`, `gw_crypto`,
`gw_strings`, `gw_vm`, `gw_scripts`, `gw_network`, `gw_eval`, `gw_navigate`,
`gw_save`, `gw_close`. Every capture/corpus/trace is savable to JSON and can be
reloaded and re-verified offline.

## Verify a reimplementation (the reason ghostwire exists)

Reading obfuscated JS is a hypothesis, not a fact. Capture ground-truth
input/output pairs, write a candidate reimplementation, then run it in an
isolated page that cannot see the real function against both the captured
corpus and fresh live inputs. `gw_verify` returns a structured diff with
concrete counterexamples; iterate until empty.

```python
import ghostwire
with ghostwire.attach("https://target/") as gw:
    gw.wait(1)
    gw.hook("window.sign", capture_returns=True, label="sign")
    gw.wait(3)
    gw.verify("window.sign", "(u,p)=>btoa(u+':'+(p*7+1))",
              label="sign", fresh_inputs=[["zoe", 0], ["", 1]])
    # -> {"verified": false, "mismatches": [{"input": ..., "expected": ..., "got": ...}], ...}
```

Mechanism: hooks are set with `Debugger.setBreakpointOnFunctionCall` on the
live function object; it is never replaced or wrapped, so `fn.toString()`
native-code checks, Proxy traps, and monkeypatch detection do not see it.
Chrome is driven over `--remote-debugging-pipe` (no open port to discover),
`evaluateOnCallFrame` reads the real closure, and flat-mode auto-attach follows
workers and out-of-process iframes. CDP presence is still detectable; this is
a semi-invisible tracer, not an invisibility guarantee.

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
- `gw_verify` and the CLI/MCP tools are upstream capabilities; dogfooding only
  exercised `ghostwire.attach` on the two replay pages.

## Upstream source

Vendored verbatim in `../upstream/ghostwire/`: `README.md` and
`obfuscated-recovery.md`. The README references
`skills/verify-reimplementation/`, which is absent from the repository at
commit `c3377f8`; the loop above is taken from the README.
