# Finding what you did not get

A capture can succeed and still miss most of a site. Checks such as `--expect`,
`verify` and a crawl's `ok` only cover what you already asked for. `coverage`
compares independent sources with each other and keeps every difference as an
open item. It works offline on captures you already have, and on plain data
files (JSON, JSON lines, CSV, TSV) from any tool.

## Rule

Run `coverage` before you say that data is complete, that an API is mapped, or
that something does not exist. Report its result with the open items and the
`checked` line. Never turn `no_known_gaps` into "complete", and do not give a
percentage of the site that was found: nobody knows the size of what is missing.

## Steps

1. **Write down what should exist, before you crawl.** Use sources outside the
   crawl: the user, menus, help pages, counters on the site, statements,
   earlier exports. See "Expected list".
2. **Crawl with discovery.** Start from the pages you know:

   ```sh
   python3 scripts/cdp_toolkit.py crawl <url>... /tmp/crawl --cdp http://127.0.0.1:9222 \
     --discover 3 --max-pages 40 --focus 'payout|invoice|booking' --expected expected.json
   ```

   Each round opens closed navigation menus, collects the pages named in links,
   scripts and HTML, and opens the ones not opened yet, with the query
   parameters of the first URL. It stops at `nothing_new`, `round_limit` or
   `page_limit`. The last two mean that known pages are still unopened.
3. **Judge all captures together.** Sweeps and single captures count too:

   ```sh
   python3 scripts/cdp_toolkit.py coverage /tmp/crawl /tmp/sweep --focus 'payout|invoice|booking' --out /tmp/coverage.json
   ```

   Add folders with exports or earlier downloads to the same command; see
   "Comparing IDs". Exit code 1 means that something is open or was not checked.
4. **Work through the open items**, then run step 3 again:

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
   | expected `expected_missing`, `expected_empty`, `expected_short`, `expected_more` | find the page or call that has it, or fix `found_by` if the pattern is wrong |
   | expected `blocked` | tell the user who must act and what for |
   | `lost`, `fewer_rows`, `emptier_fields` | an earlier run had more: get it again; see "Comparison with the previous run" |
   | `not_checked` | get a second source for this data, or say that nothing confirmed it; see "Removal test" |
   | files `unreadable`, `empty` | get them again; nothing in them was compared |
   | `no_data_seen` | the capture itself failed |
   | `may_change_data` | see "Held back" |

5. **Decide about the rest in writing.** `--skip` takes a JSON file that maps a
   regex to a reason: `{"help-center": "Articles, no account data"}`. An entry
   without a reason is refused. Skipped items stay in the report.
6. **Look for a second source** outside the site for what matters most: a bank
   statement, an export, an email, the user's own count. Only that can reveal
   what the site never mentions.

## Expected list

`--expected expected.json` for `crawl` and `coverage` (MCP: `expected`):

```json
{
  "expected": [
    {"name": "Orders", "source": "counter on the home page", "found_by": "orders|GetOrders", "rows": 1200},
    {"name": "Invoices", "source": "main menu", "found_by": "invoice", "min_rows": 1},
    {"name": "Tax forms", "source": "help page", "blocked": "needs the owner role", "ask": "account owner"}
  ]
}
```

- `source` says who or what told you that it exists. It must not be the crawl
  itself, because a crawl cannot reveal its own gaps.
- An item can have `"not_needed": "reason"` when the user decided against it.
- `found_by` is a regex for the name of a page, call or dataset. Without
  `rows` or `min_rows` an opened page is enough, so give a number if you can.
- Every item ends as found, wrong number of rows, blocked or not found, and all
  of them stay in the count: "4 expected: 1 found, 1 too few rows, 1 blocked, 1
  not found". `blocked_by` groups the blocked ones by who must act.
- A crawl saves the list as `crawl-expected.json` before it opens a page. The
  first version wins: later items are added, but an item cannot be dropped or
  made easier afterwards. The report says so when a later list differs.

## Removal test

For each dataset `coverage` removes some records from a copy in memory (5% at
random, then the last 20%, as in a list that was cut off), compares again, and
counts how many of them it notices. `checks` in the `--out` file has the
numbers for each dataset.

If it notices none in either of the two tests, the dataset is `not_checked`: rows
can be missing there and no other source would show it. Under half counts as
weakly checked and is listed in `blind_spots`. That is no error in the data, but do not
call it complete. A second source with the same IDs, a `must_exist` rule or an
expected number of rows fixes it. `--no-removal-test` skips this step on very
large data; then the report cannot say which datasets were checked.

## Comparison with the previous run

A crawl compares itself with the `coverage.json` already in its folder.
`coverage --out` does the same when the old report is about the same paths.
For any other run give the old report: `--previous old-coverage.json`.

- It reports data that is gone (`lost`), fewer rows and fields that are filled
  less often. The best earlier run counts, so a loss stays open in later runs.
- To accept a loss, add it to `--skip` with a reason.
- Use it to compare two routes as well: crawl again from another start page or
  with another role, and compare with the first report.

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
- When there is one file for each record, the IDs in the file names count too.
  Columns made from them are called `(file name, number 1)`, for example.
- A list that refers to its own rows, such as replies or parent commits, is not
  a second source for those rows.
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
- `not_checked`: no gap was found, but for some data there was nothing to compare
  with. Name that data in your report.
- `no_known_gaps`: the sources agree, and the removal test shows that missing rows
  can be noticed. This is the best result there is.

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
- Rows that are missing in every source. The removal test only takes rows from
  one dataset at a time.
- In plain data files: totals and missing pages. Only the IDs are compared, and
  only when at least two datasets share them. The rest is `not_checked`.
- Files that are not JSON or CSV, such as PDF, Excel and ZIP. The report counts
  them. Export them as CSV to include them.
- References inside text, such as bank lines, that no other dataset has.

The report repeats these as `blind_spots`. Tell the user about them.
