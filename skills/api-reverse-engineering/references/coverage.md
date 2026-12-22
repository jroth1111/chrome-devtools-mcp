# Finding what you did not get

A capture can succeed and still miss most of a site. Checks such as `--expect`,
`verify` and a crawl's `ok` only cover what you already asked for. `coverage`
compares independent sources with each other and keeps every difference as an
open item. It works offline on captures you already have, and on plain data
files (JSON, JSON lines, CSV, TSV) from any tool.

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

   Add folders with exports or earlier downloads to the same command; see
   "Comparing IDs". Exit code 1 means that something is open.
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
   | list `over_total` | more rows than the site's own total: fetch it again in one go |
   | datasets `disagree`, `rule_broken` | look up a few of the missing IDs, find what dropped them, fetch or explain them |
   | datasets `partial_ids` | holds only some of the IDs: if it should have all, add a `must_exist` rule |
   | datasets `rule_unmet`, `more_than_explained` | the rule matches no data, or more IDs than it allows |
   | files `unreadable`, `empty` | get them again; nothing in them was compared |
   | `no_data_seen` | the capture itself failed |
   | `may_change_data` | see "Held back" |

4. **Decide about the rest in writing.** `--skip` takes a JSON file that maps a
   regex to a reason: `{"help-center": "Articles, no account data"}`. An entry
   without a reason is refused. Skipped items stay in the report.
5. **Look for a second source** outside the site for what matters most: a bank
   statement, an export, an email, the user's own count. Only that can reveal
   what the site never mentions.

## Comparing IDs

`coverage` finds the columns that hold the same IDs by their values, not by
their names, so it needs no setup for a new site. An order that is in the
payment export but not in the order list becomes an open item. The screen shows
counts. The IDs are in the `--out` file, which only its owner can read; keep it
out of shared places.

- `compared` says how many kinds of ID were found in how many datasets. Zero
  means that nothing was compared, not that nothing is missing.
- `id` in an item is one column that holds this kind of ID. `same_counts` names
  other IDs with exactly the same numbers, often a second ID of the same records.
- Files that are parts of one list (`page-1`, `page-2`, one folder per branch)
  are joined. Two versions of one list are compared.
- Plain counting numbers (order 1001, customer 1001) overlap by chance. They are
  compared only when the column names agree too. The rest is in `unsure_links`.
- A gap is not always an error: an unpaid order is in no payment file. Find the
  reason first, then write it down as a rule.

### Rules file

Optional, `--rules rules.json` (MCP: `rules`). Keep it with the data, not in
this repository: it describes the user's business.

```json
{
  "must_exist": [{"every": "payments:order", "in": ["^orders", "^archive"]}],
  "explained": [
    {"ids": ["100234", "100377"], "reason": "gift cards, not orders"},
    {"in": "orders", "not_in": "payments", "max": 10, "reason": "cancelled before payment"}
  ],
  "ignore": {"^logs/": "progress files, not data"}
}
```

- `must_exist`: every ID in the first column must be in at least one of the
  places in `in`. Use it for what matters most, and for links in
  `unsure_links` or `unmatched_columns` that you know are real.
- `explained`: a gap that is fine. It needs a reason, and the IDs or a `max`, so
  that new gaps still show.
- `ignore`: columns to leave out. The report says how many.

Names are regexes: for a dataset in `explained`, for `dataset:column` elsewhere,
as written in `id_families` of the `--out` file. Ask the user before you explain a gap away; do not guess a reason.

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
- In plain data files: totals and missing pages. Only the IDs are compared, and
  only when at least two datasets share them.
- Files that are not JSON or CSV, such as PDF, Excel and ZIP. The report counts
  them. Export them as CSV to include them.
- References inside text, such as bank lines, that no other dataset has.

The report repeats these as `blind_spots`. Tell the user about them.
