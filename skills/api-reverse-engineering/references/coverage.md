# Finding what you did not get

A capture can succeed and still miss most of a site. Checks such as `--expect`,
`verify` and a crawl's `ok` only cover what you already asked for. `coverage`
compares independent sources with each other and keeps every difference as an
open item. It works offline on captures you already have.

## Rule

Run `coverage` before you say that data is complete, that an API is mapped, or
that something does not exist. Report its result with the open items. Never turn
`no_known_gaps` into "complete".

## Steps

1. **Crawl with discovery.** Start from the pages you know:

   ```sh
   python3 scripts/cdp_toolkit.py crawl <url>... /tmp/crawl --cdp http://127.0.0.1:9222 \
     --discover 3 --max-pages 40 --focus 'payout|invoice|booking'
   ```

   Each round opens closed navigation menus, collects the pages named in links,
   scripts and HTML, and opens the ones not opened yet, with the query
   parameters of the first URL. It stops at `nothing_new`, `round_limit` or
   `page_limit`. The last two mean that known pages are still unopened.
2. **Judge all captures together.** Sweeps and single captures count too:

   ```sh
   python3 scripts/cdp_toolkit.py coverage /tmp/crawl /tmp/sweep --focus 'payout|invoice|booking' --out /tmp/coverage.json
   ```

   Exit code 1 means that something is open.
3. **Work through the open items**, then run step 2 again:

   | Item | Usual next step |
   |---|---|
   | page `never_opened` | another discovery round, or `capture` |
   | page `sign_in` | the session has ended: sign in, capture again |
   | operation or endpoint `never_called` | open the page, tab or filter that uses it |
   | `default_view_only` | only called with the page's own defaults: change dates, filters, tabs |
   | `empty`, `failed`, `unfinished` | widen the filter or wait longer (`--wait-for-operation`) |
   | list `short`, `more_pages`, `full_page` | `sweep` with `--expected-total` |
   | `partial_scope` | repeat for the accounts or properties not asked for |
   | datasets `disagree` | fetch the IDs that one list lacks; find out why they differ |
   | `no_data_seen` | the capture itself failed |
   | `may_change_data` | see "Held back" |

4. **Decide about the rest in writing.** `--skip` takes a JSON file that maps a
   regex to a reason: `{"help-center": "Articles, no account data"}`. An entry
   without a reason is refused. Skipped items stay in the report.
5. **Look for a second source** outside the site for what matters most: a bank
   statement, an export, an email, the user's own count. Only that can reveal
   what the site never mentions.

## Results

- `open_items`: something is known to be missing.
- `held_back_items`: only items that may change data are left.
- `no_known_gaps`: the sources agree. This is the best result there is.

A crawl's `ok` only means that every page was captured. Read `result`.

## Held back

Pages, calls and mutations whose name suggests an action (delete, request,
download, ...) are listed and never opened. The name is a guess: a harmless page
can be held back, and a harmful one can have a harmless name. Read the source
with `search-sources` first, and ask the user before running anything that
changes data.

A crawl does not use `set_write_blocking`. Pages may send small requests of
their own when they load, such as tracking or dismissing a notice, and opening a
message can mark it as read. Give only pages that are safe to open.

## What it cannot see

- Pages and calls that exist only on the server and are never named in anything
  that was captured, or that only another role, plan or country gets.
- Pages that differ only in their query string: links are stored without it,
  because it can hold tokens.
- Tabs, dialogs, filters and buttons inside a page. Only navigation menus are
  opened; other closed controls are counted.
- Route names that a script builds while it runs, and scripts that never loaded.
- Rows that the server leaves out of its own total.

The report repeats these as `blind_spots`. Tell the user about them.
