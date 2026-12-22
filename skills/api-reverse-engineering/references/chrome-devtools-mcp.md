# chrome-devtools-mcp

Chrome DevTools MCP server driving Chrome over CDP. The timings below come from
the official v1.17.0 (38 tools). This fork adds the shared-Chrome, hand-off,
write-blocking and 1Password tools.
No extension, no injected page script, no LLM. This is the default wire
extraction tool.

## Setup

**Shared signed-in Chrome (recommended).** Start Chrome with a dedicated profile
and `--remote-debugging-port=9222`, then run this fork's server with:

```sh
chrome-devtools-mcp --browserUrl=http://127.0.0.1:9222 --sharedBrowser --onePassword
```

`--onePassword` is optional and needs the `op` CLI. Sign-in, tabs and write
blocking: "Shared signed-in Chrome" in `../SKILL.md`. If the tools
`hand_off_to_user` and `set_write_blocking` are missing, the official server is
running, not this fork.

**Official server with its own profile:**

```sh
# normal mode; --slim omits network tools
npx chrome-devtools-mcp@latest \
  --userDataDir=/path/to/profile \
  --headless
```

Without shared Chrome, use a persistent `--userDataDir` already signed in to the target site, or seed
the profile's cookies. The server exposes `list_pages`, `navigate_page`,
`wait_for`, `list_network_requests`, `get_network_request`, `evaluate_script`,
`take_snapshot`, and more.

## Capture sequence

1. **Open/select the page.**

   ```json
   {"tool":"list_pages","arguments":{}}
   {"tool":"navigate_page","arguments":{"pageId":1,"type":"url","url":"https://admin.example.com/..."}}
   ```

2. **Wait for real content** (not just `load`).

   ```json
   {"tool":"wait_for","arguments":{"pageId":1,"text":["Reservations"]}}
   ```

3. **List XHR/fetch requests.**

   ```json
   {"tool":"list_network_requests","arguments":{
     "pageId":1,
     "resourceTypes":["xhr","fetch"],
     "pageSize":200
   }}
   ```

   The result includes `reqid`, URL, method, status, and timing. Filter the
   output for the operation URL (e.g. `/dml/graphql.json`). Pending requests
   have no final status; poll again with a bounded timeout rather than assuming
   the first list is complete.

4. **Export the exact body to a file.**

   ```json
   {"tool":"get_network_request","arguments":{
     "pageId":1,
     "reqid":47,
     "responseFilePath":"/path/to/project/capture/searchReservations.network-response"
   }}
   ```

   Save to the project folder or the system temp folder
   (`python3 -c "import tempfile; print(tempfile.gettempdir())"`). Other
   folders are refused, and on macOS that includes `/tmp`; the error lists the
   allowed ones. Bodies can hold private data, so keep them out of git.

   The parameter is **`responseFilePath`** (the main skill's `filePath` advice
   is about large tool outputs, not this call). `get_network_request` returns
   headers and metadata; the body is saved at the path. Read that file and
   parse JSON. On the bookings run this call took 0.0 s and saved 11,938 B.

5. **Trigger filters/date ranges via the UI or `evaluate_script`.**

   ```json
   {"tool":"evaluate_script","arguments":{
     "pageId":1,
     "function":"() => { const el=[...document.querySelectorAll('button,select,[role=combobox]')].find(e=>/this year|last year/i.test(e.textContent)); el?.click(); return el?.textContent; }"
   }}
   ```

   Payout history on Booking.com only fired `PayoutHistoryByDateRange` after
   switching `THIS_YEAR` to `LAST_YEAR`. Re-list requests after the toggle.

6. **Verify the UI count** with `take_snapshot` or `evaluate_script`; compare
   to the parsed payload (`searchReservations.totalRecords`).

## Observed performance

| Run | Time | Notes |
|---|---:|---|
| 3 pages (bookings, finance, payouts) | 26.50 s | Included launch/init and 2 s polling loops |
| Full response + payout toggle | 36.80 s | Includes scripted waits for SPA render |
| `navigate_page` | 2.6 s | |
| `get_network_request` | 0.0 s | Exact body from CDP |
| `evaluate_script` | 0.2-0.4 s | |

The wall time is dominated by waiting for SPA rendering and fixed sleeps, not
by CDP. Use event/poll loops with a cap instead of long unconditional sleeps.

## Gotchas

- **`--slim`:** the shipped skill explicitly says its workflow does not apply
  to `--slim`; network tools are omitted there.
- **Pending requests:** `list_network_requests` can show in-flight calls. Check
  status and request count; wait for the operation to finish.
- **Request IDs are per page:** always pass `pageId` to page-scoped tools.
- **Large responses:** write bodies with `responseFilePath`; do not try to
  print a full GraphQL body through the model context.
- **Auth rotation:** Booking.com rotates `ses` tokens and can throw an MFA
  challenge on reload. Confirm the profile is still signed in before a run.
- **No built-in GraphQL schema:** you get exact bodies, not SDL. Use spectral
  if you need schema/types.
