#!/usr/bin/env python3
"""What was known before this run: a list of what should be there, and the last report.

A capture cannot show what it never saw, so its own output is no measure of what
is missing. Two things from outside it can be:

- an expected list, written before the crawl from another source (the user, the
  menus, help pages, export types, a statement). Every item stays in the count
  until it is found, blocked by something that someone can lift, or not needed;
- the report of an earlier run. What was there then and is gone now, has fewer
  rows or emptier fields is an open item, also in later runs.

Knows nothing about any site. Standard library only, no network.
"""
from __future__ import annotations

import json
import re
from collections import Counter
from pathlib import Path
from typing import Any, Iterable

FROZEN = "crawl-expected.json"  # The copy that a crawl keeps in its directory.
EMPTIER = 0.1  # Report a field when this much less of it is filled.
_ITEM_KEYS = {"name", "source", "found_by", "rows", "min_rows", "blocked", "ask", "not_needed"}
_OWN_OUTPUT = re.compile(r"\b(?:coverage|crawl-state|capture|manifest)\.json\b|\bcrawl(?:er)? (?:output|result|report)", re.I)

Item = dict[str, Any]
Seen = dict[str, dict[str, Any]]  # "operation:Orders" -> {"rows": 12, "fields": {"id": 1.0}}


def check_expected(given: Any) -> list[Item]:
    """Refuse an item that could not fail, or that nobody can check."""
    if isinstance(given, dict) and given.keys() == {"expected"}:
        given = given["expected"]
    if not isinstance(given, list) or not given:
        raise ValueError('an expected list looks like {"expected": [{"name": "Invoices", "source": "Finance menu", "found_by": "invoice"}]}')
    names: set[str] = set()
    for item in given:
        if not isinstance(item, dict) or not str(item.get("name") or "").strip():
            raise ValueError("every expected item needs a name")
        name = item["name"]
        if name in names:
            raise ValueError(f"expected item {name!r} is there twice")
        names.add(name)
        unknown = item.keys() - _ITEM_KEYS
        if unknown:
            raise ValueError(f"expected item {name!r} has unknown keys: {', '.join(sorted(unknown))}")
        for key in ("source", "found_by", "blocked", "ask", "not_needed"):
            if key in item and not (isinstance(item[key], str) and item[key].strip()):
                raise ValueError(f"expected item {name!r}: {key} must be a text")
        if "source" not in item:
            raise ValueError(f"expected item {name!r} needs a source: who or what says that it exists")
        if _OWN_OUTPUT.search(item["source"]):
            raise ValueError(f"expected item {name!r}: a crawl cannot be the source of the list that it is judged by")
        if "blocked" in item and "ask" not in item:
            raise ValueError(f"expected item {name!r} is blocked: ask must say who can lift that")
        if not item.keys() & {"found_by", "blocked", "not_needed"}:
            raise ValueError(f"expected item {name!r} needs found_by, blocked or not_needed")
        if "found_by" in item:
            try:
                pattern = re.compile(item["found_by"], re.I)
            except re.error as error:
                raise ValueError(f"expected item {name!r}: found_by is not a valid pattern: {error}") from error
            if pattern.search(""):
                raise ValueError(f"expected item {name!r}: found_by matches everything")
        for key in ("rows", "min_rows"):
            if key in item and (not isinstance(item[key], int) or isinstance(item[key], bool) or item[key] < 1):
                raise ValueError(f"expected item {name!r}: {key} must be a whole number above 0")
    return [dict(item) for item in given]


def load_expected(given: Any) -> list[Item]:
    return check_expected(json.loads(Path(given).read_text(encoding="utf-8")) if isinstance(given, (str, Path)) else given)


def join_expected(first: Iterable[Item], later: Iterable[Item]) -> tuple[list[Item], list[str]]:
    """The first list plus what a later one adds or changes, and what was changed. Nothing drops out."""
    items = {item["name"]: item for item in first}
    changes: list[str] = []
    for item in later:
        old = items.get(item["name"])
        if old is not None:
            # A lower number or another pattern can turn a miss into a pass, so it is shown.
            for key in ("found_by", "rows", "min_rows"):
                if old.get(key) != item.get(key):
                    changes.append(f"{item['name']}: {key} was {old.get(key, 'not set')}, now {item.get(key, 'not set')}")
        items[item["name"]] = item
    return list(items.values()), changes


def freeze(kept: Path, given: Any) -> str:
    """What the crawl directory should keep: the first list wins, later ones can only add items."""
    first = load_expected(kept) if kept.is_file() else []
    names = {item["name"] for item in first}
    return json.dumps({"expected": first + [item for item in load_expected(given) if item["name"] not in names]}, ensure_ascii=False, indent=2)


def frozen_expected(paths: Iterable[Path]) -> list[Item]:
    """The lists that crawls kept in these directories."""
    items: list[Item] = []
    for root in paths:
        for path in sorted(root.rglob(FROZEN)) if root.is_dir() else []:
            items = join_expected(items, load_expected(path))[0]
    return items


def judge(items: Iterable[Item], seen: Seen) -> list[dict[str, Any]]:
    """What became of every expected item. Not found is the default."""
    out: list[dict[str, Any]] = []
    for item in items:
        pattern = item.get("found_by")
        hits = [key for key in seen if pattern and re.search(pattern, key, re.I)]
        # A page that opened says little when its data was seen as well, or came back empty.
        hits = [key for key in hits if not key.startswith("page:")] or hits
        full = [key for key in hits if seen[key].get("rows") != 0]
        most = max(full, key=lambda key: (seen[key].get("rows") or 0, key), default=None)
        rows = seen[most].get("rows") or 0 if most else 0
        result: dict[str, Any] = {"name": item["name"], "source": item["source"]}
        if most:
            result["found_in"] = most
        wanted, least = item.get("rows"), item.get("min_rows")
        if "not_needed" in item:
            result.update(status="not_needed", reason=item["not_needed"])
        elif not full and "blocked" in item:
            result.update(status="blocked", why=item["blocked"], ask=item["ask"], next=f"ask {item['ask']}")
        elif not hits:
            result.update(status="expected_missing", why=f"nothing matches {pattern!r}; it should exist according to: {item['source']}", next="find where the site shows it, or write down who can give access")
        elif not full:
            result.update(status="expected_empty", why=f"{hits[0]} was found, but without any row", next="widen the dates or filters, or check the role")
        elif rows < (wanted or least or 0):
            result.update(status="expected_short", why=f"{rows} rows in {most}, expected {'' if wanted else 'at least '}{wanted or least} according to: {item['source']}", next="fetch the rest, then compare IDs")
        elif wanted and rows > wanted:
            result.update(status="expected_more", why=f"{rows} rows in {most}, but {wanted} expected according to: {item['source']}", next="find out which of the two is wrong")
        else:
            result.update(status="found", counted=bool(wanted))
        out.append(result)
    return out


def count_line(results: list[dict[str, Any]]) -> str:
    """"12 expected: 8 found, 1 short, 2 blocked, 1 not found": every item is in exactly one of the numbers."""
    names = {
        "found": "found", "expected_short": "too few rows", "expected_more": "too many rows", "expected_empty": "empty",
        "blocked": "blocked", "expected_missing": "not found", "not_needed": "not needed",
    }
    counts = Counter(result["status"] for result in results)
    return f"{len(results)} expected: " + ", ".join(f"{counts[status]} {text}" for status, text in names.items() if counts[status])


def blockers(results: list[dict[str, Any]]) -> dict[str, int]:
    """Who can lift how many blocked items, most first."""
    return dict(Counter(f"{result['ask']}: {result['why']}" for result in results if result["status"] == "blocked").most_common())


def load_previous(given: Any) -> Seen:
    report = json.loads(Path(given).read_text(encoding="utf-8")) if isinstance(given, (str, Path)) else given
    seen = report.get("seen") if isinstance(report, dict) else None
    if not isinstance(seen, dict):
        raise ValueError("the previous report must be a file that coverage wrote with --out; reports from older versions have no row counts")
    return seen


def earlier_report(path: Path, paths: Iterable[Path]) -> tuple[dict[str, Any] | None, str]:
    """The report that is about to be replaced, if it is about the same directories; else why not."""
    if not path.is_file():
        return None, ""
    try:
        report = json.loads(path.read_text(encoding="utf-8"))
        load_previous(report)
    except ValueError as error:  # Also what json raises.
        return None, f"The old report in {path.name} could not be compared: {error}."
    if report.get("paths") != place(paths):
        return None, f"The old report in {path.name} is about other directories and was not compared."
    return report, ""


def place(paths: Iterable[Path]) -> list[str]:
    return sorted(str(Path(path).resolve()) for path in paths)


def losses(before: Seen, now: Seen) -> list[tuple[str, str, str, str]]:
    """(key, status, why, next step) for what the earlier run had and this one lacks."""
    out: list[tuple[str, str, str, str]] = []
    for key, old in sorted(before.items()):
        new = now.get(key)
        rows = old.get("rows")
        if new is None:
            out.append((key, "lost", "an earlier run had it" + (f", with {rows} rows" if rows else ""), "find out whether the site or the capture changed"))
            continue
        if rows and (new.get("rows") or 0) < rows:
            out.append((key, "fewer_rows", f"{new.get('rows') or 0} rows, but an earlier run had {rows}", "check the filters and the dates, then compare IDs"))
        if not new.get("rows") and rows:
            continue
        fields = new.get("fields") or {}
        emptier = [
            f"{name} {share:.0%} to {fields.get(name, 0):.0%}"
            for name, share in (old.get("fields") or {}).items() if share - fields.get(name, 0) >= EMPTIER
        ]
        if emptier:
            shown = ", ".join(emptier[:5]) + (f" and {len(emptier) - 5} more" if len(emptier) > 5 else "")
            out.append((key, "emptier_fields", f"filled less often than in an earlier run: {shown}", "look at a few of these rows: did the site change, or the request?"))
    return out


def best_of(before: Seen, now: Seen, accepted: Iterable[str]) -> Seen:
    """What the next run has to match: the most that any run had, so that a loss stays open until it is accepted."""
    out = {key: dict(value) for key, value in now.items()}
    for key in before.keys() - set(accepted):
        old, new = before[key], out.setdefault(key, dict(before[key]))
        if old.get("rows") is not None:
            new["rows"] = max(old["rows"], new.get("rows") or 0)
        if old.get("fields"):
            fields = new.get("fields") or {}
            new["fields"] = {name: max(old["fields"].get(name, 0), fields.get(name, 0)) for name in old["fields"].keys() | fields.keys()}
    return out
