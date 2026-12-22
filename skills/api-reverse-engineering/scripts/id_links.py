#!/usr/bin/env python3
"""Find IDs that one dataset has and a matching dataset lacks.

Knows nothing about any site, field name or file layout. It reads JSON, JSON
lines and CSV/TSV files plus captured responses, collects the values of every
column that look like IDs, and compares the values: two columns that share most
of their values are about the same things, whatever they are called. Then it
lists the IDs that are in one and not in the other.

Plain counting numbers (order 1001, customer 1001) overlap by chance, so for
those the column names must agree too. What it could not decide is reported, not
dropped. A row that another row only refers to (a parent, a previous order) does
not count as present. removal_test takes records out on purpose, to see whether
this comparison would notice. Relations it cannot infer, and gaps that are fine,
go in a rules file that stays with the data. Standard library only, no network.
"""
from __future__ import annotations

import csv
import io
import json
import random
import re
from bisect import bisect_left, bisect_right
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any, Callable, Iterable

MOST = 0.6  # Two columns are the same thing when this share of one is in the other.
FEW_NAMED, FEW_OTHER = 5, 20  # Shared IDs needed, for columns named like an ID and for others.

_UUID = r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}"
_VALUE = re.compile(r"(?=.*\d)[A-Za-z0-9][A-Za-z0-9_/:=-]{3,63}")
_NO_DIGIT = re.compile(r"(?!undefined$)[A-Za-z][A-Za-z_/:=-]{5,63}", re.I)  # Slugs and random letters, in ID columns only.
_PART = re.compile(r"(?<![A-Za-z0-9])(?=[A-Za-z_/-]*\d)[A-Za-z0-9][A-Za-z0-9_/-]{6,62}[A-Za-z0-9]")
_DATE = re.compile(
    r"(?:19|20)\d\d([-/]?)(?:0?[1-9]|1[0-2])\1(?:0?[1-9]|[12]\d|3[01])(?:$|[Tt ])|(?:19|20)\d\d-\d\d$|"
    r"\d{1,2}[/-]\d{1,2}[/-](?:\d\d){1,2}$|\d{1,2}[ -]?[A-Za-z]{3}[ -]?(?:\d\d){1,2}$|\d{1,2}:\d\d"
)
_FILE_NAME = "(file name"  # Start of the columns made from file names, one for each ID in the name.
_KEYED = re.compile(rf"[A-Za-z]{{0,6}}[-_#]?\d{{4,}}|\d{{4}}-\d\d(?:-\d\d)?|{_UUID}")
_VARIES = re.compile(rf"{_UUID}|[0-9a-fA-F]{{16,}}|\d+")
_WORD = re.compile(r"[A-Z]+(?![a-z])|[A-Z]?[a-z]+")
_STRONG = frozenset("id ids uuid guid".split())
_WEAK = frozenset("number numbers no nr num ref refs reference references key pk identifier".split())
_NEVER = frozenset(
    "session sessions token tokens csrf xsrf nonce trace span secret password passwd cookie signature card iban cvv otp correlation".split()
)
_NOT_ID = frozenset(
    "at ts amount price total subtotal sum fee fees tax vat cost balance gross net debit credit qty quantity count date time timestamp "
    "created updated modified year month day week phone mobile tel telephone fax email name address street zip postcode postal url "
    "uri href link image img photo latitude longitude lat lng lon duration latency size width height version page".split()
)
_WRAPPERS = frozenset(
    "data item items result results row rows node nodes edge edges record records list response content value values entry entries hit "
    "hits doc docs payload body object objects collection page".split()
)
_ENDS_IN_ID = frozenset("paid unpaid prepaid valid invalid void grid bid hybrid solid android".split())
# Written by this toolkit, or likely to hold a sign-in.
_OWN_FILE = re.compile(
    r"(?:manifest|crawl-state|crawl-expected|coverage|package(?:-lock)?|api)\.json|(?:storage-?state|secrets?|credentials?|cookies?)\b.*", re.I
)
_RULE_KEYS = {"must_exist", "explained", "ignore"}


def _words(key: str) -> list[str]:
    words = [word.lower() for word in _WORD.findall(key.replace("IDs", "Ids"))]
    if len(words) == 1 and len(words[0]) > 4 and words[0].endswith("id") and words[0] not in _ENDS_IN_ID:
        words = [words[0][:-2], "id"]
    return words


def _singular(word: str) -> str:
    if word.endswith("ies") and len(word) > 4:
        return word[:-3] + "y"
    return word[:-1] if word.endswith("s") and not word.endswith("ss") and len(word) > 3 else word


def _keys(path: str) -> list[str]:
    return [key for key in re.split(r"\.|\[\]", path.replace("{}", ".{}")) if key]


def _named(path: str) -> bool | None:
    """True: named like an ID. False: unknown. None: something else, or private."""
    keys = _keys(path)
    if not keys or keys[-1] == "{}":
        return bool(keys)
    words = _words(keys[-1])
    if _NEVER & set(words):
        return None
    if words and words[-1] in _STRONG:
        return True
    if _NOT_ID & set(words):
        return None
    return bool(words) and words[-1] in _WEAK


def _thing(source: str, path: str) -> str:
    """What a column's name says it identifies: order_id, orders[].id and orders.csv:id are all "order"."""
    for key in reversed(re.split(r"/", source) + _keys(path)):
        words = [_singular(word) for word in _words(key) if word not in _STRONG | _WEAK]
        if words and not set(words) <= _WRAPPERS:
            return " ".join(words)
    return ""


class _Column:
    """The values of one field, and the rows each value is in."""

    __slots__ = ("at", "filled", "named", "part", "repeats", "seen", "several", "strong", "values")

    def __init__(self, path: str, part: bool = False) -> None:
        self.named = _named(path)
        self.strong = bool(self.named) and (_words((_keys(path) or [""])[-1]) or [""])[-1] in _STRONG
        self.part = part
        self.seen = self.filled = 0
        self.repeats = 0  # Values that came again within one file or response.
        self.several = False  # Was there more than one in a file or response?
        self.values: dict[str, str] = {}
        self.at: dict[str, list[int]] = defaultdict(list)

    @property
    def unique(self) -> bool:
        """Does it look like the ID of the rows themselves? The same row may be on two pages, but rarely twice on one."""
        return 50 * self.repeats <= self.seen and (self.several or len(self.values) == self.seen)

    def add(self, text: str, row: int) -> None:
        self.values.setdefault(text.lower(), text)
        self.at[text.lower()].append(row)

    def without(self, rows: set[int]) -> "_Column":
        left = _Column("", self.part)
        left.named, left.strong, left.repeats, left.several = self.named, self.strong, self.repeats, self.several
        left.at = {norm: at for norm, at in self.at.items() if not rows.issuperset(at)}
        left.values = {norm: self.values[norm] for norm in left.at}
        left.seen = self.seen - sum(row in rows for at in self.at.values() for row in at)
        return left


def _clean(value: Any) -> str:
    text = str(value).strip()
    if text[:1] not in ("=", '"', "'", "#") and text[-2:] != ".0":
        return text
    wrapped = re.fullmatch(r"=?\"([^\"]*)\"|'(\w+)", text)  # How exports stop Excel from changing an ID.
    if wrapped:
        text = wrapped.group(1) or wrapped.group(2) or ""
    text = text.lstrip("#").strip()
    return text[:-2] if re.fullmatch(r"\d{4,}\.0", text) else text


def _references_in(text: str) -> list[str]:
    """What may be an ID inside a sentence."""
    found: list[str] = []
    for match in _PART.findall(text):
        pieces = [piece for piece in re.split(r"[/_-]", match) if len(piece) >= 6 and re.search(r"\d", piece)]
        found += [item for item in {match, *re.findall(_UUID, match), *pieces} if not _DATE.match(item)]
    return found


def _ids_in_name(stem: str) -> dict[str, str]:
    """The IDs in a file name, each in a column of its own: a shop and an order must not become one kind of ID."""
    found: dict[str, str] = {}
    count: Counter[str] = Counter()
    for piece in re.findall(rf"{_UUID}|[A-Za-z0-9]+", re.sub(r"(?<!\d)(?:19|20)\d\d([-_]?)[01]\d\1[0-3]\d(?!\d)", " ", stem)):
        if len(piece) >= 6 and re.search(r"\d", piece) and not _DATE.match(piece):
            kind = "UUID" if re.fullmatch(_UUID, piece) else "number" if piece.isdigit() else "code"
            count[kind] += 1
            found[f"{_FILE_NAME}, {kind} {count[kind]})"] = piece
    whole = _PART.search(stem)
    if whole and whole[0] not in found.values():
        found[f"{_FILE_NAME}, whole)"] = whole[0]
    return found


def _put(columns: dict[str, _Column], path: str, value: Any, row: int) -> None:
    column = columns.get(path)
    if column is None:
        column = columns[path] = _Column(path)  # Also without a value: the columns tell which files belong together.
    column.filled += value is not None and value != ""
    if column.named is None or value is None or isinstance(value, bool) or (isinstance(value, float) and not value.is_integer()):
        return
    text = _clean(int(value) if isinstance(value, float) else value)
    if not text:
        return
    column.seen += 1
    if _VALUE.fullmatch(text) or (column.strong and _NO_DIGIT.fullmatch(text)):
        column.add(text, row)
    elif " " in text and len(text) <= 300:
        # Bank lines and notes carry the reference inside a sentence.
        for found in _references_in(text):
            inside = columns.setdefault(f"{path} (text)", _Column(path, part=True))
            inside.seen += 1
            inside.add(found, row)


def _collect(columns: dict[str, _Column], value: Any, path: str, row: int, new_row: Callable[[str], int] | None = None) -> None:
    """Every entry of the outermost lists is a row; new_row is None inside one."""
    if isinstance(value, dict):
        for key, inner in value.items():
            key = str(key)
            if not _KEYED.fullmatch(key):
                _collect(columns, inner, f"{path}.{key}" if path else key, row, new_row)
            elif new_row and isinstance(inner, dict):
                at = new_row(path + "{}")
                _put(columns, path + "{}", key, at)
                _collect(columns, inner, path + "{}", at)
            else:
                _put(columns, path + "{}", key, row)
                _collect(columns, inner, path + "{}", row, new_row)
    elif isinstance(value, list):
        for inner in value:
            _collect(columns, inner, path + "[]", new_row(path + "[]") if new_row else row)
    else:
        _put(columns, path, value, row)


def _merge(into: dict[str, _Column], columns: dict[str, _Column]) -> None:
    """Add the columns of one more file or response."""
    for path, column in columns.items():
        column.repeats, column.several = column.seen - len(column.values), column.seen > 1
        known = into.get(path)
        if known is None:
            into[path] = column
        else:
            known.seen += column.seen
            known.filled += column.filled
            known.repeats += column.repeats
            known.several |= column.several
            for norm, text in column.values.items():
                known.values.setdefault(norm, text)
                known.at[norm] += column.at[norm]


def _answer(doc: Any) -> Any:
    """Only the response of a saved call: IDs that were asked for are not IDs that were received."""
    if isinstance(doc, dict):
        for key in ("response", "responseBody"):
            if key in doc and doc.keys() & {"request", "requestBody", "variables", "params", "url"}:
                inner = doc[key]
                if isinstance(inner, str) and inner.lstrip()[:1] in ("{", "["):
                    return json.loads(inner)
                return inner
    return doc


def _table(text: str) -> tuple[list[str], list[list[str]]]:
    """Header and rows, also when there is a title above the header or no header at all."""
    def parse(delimiter: str, lines: int | None = None) -> list[list[str]]:
        found = []
        for row in csv.reader(io.StringIO(text, newline=""), delimiter=delimiter):
            if any(cell.strip() for cell in row):
                found.append(row)
            if lines and len(found) >= lines:
                break
        return found

    def width(rows: list[list[str]]) -> int:
        sizes = sorted(len(row) for row in rows)
        return sizes[len(sizes) // 2] if sizes else 0

    rows = parse(max(",;\t|", key=lambda mark: width(parse(mark, 40))))
    if not rows:
        return [], []
    usual = width(rows[:40])
    first = next((n for n, row in enumerate(rows) if sum(bool(cell.strip()) for cell in row) >= usual * 0.6), 0)
    header = [cell.strip() for cell in rows[first]]
    if any(re.fullmatch(r"-?\d[\d.,]{2,}", _clean(cell)) or _DATE.match(cell) for cell in header):
        return [f"column {n + 1}" for n in range(max(map(len, rows)))], rows
    names: list[str] = []
    for n, name in enumerate(header):
        name = name.replace(".", "").replace("[]", "") or f"column {n + 1}"
        names.append(f"{name} {n + 1}" if name in names else name)
    return names, rows[first + 1:]


def _read(path: Path, new_row: Callable[..., int]) -> list[tuple[str, dict[str, _Column], range]]:
    """(name of the list inside the file, its columns, its rows); ValueError when the file cannot be read in full.

    The first number of the rows stands for the file itself, for what is outside every list.
    """
    raw = path.read_bytes()
    if not raw.strip(b"\0 \r\n\t"):
        raise ValueError("empty file")
    if raw[:2] in (b"\xff\xfe", b"\xfe\xff"):
        text = raw.decode("utf-16")
    else:
        try:
            text = raw.decode("utf-8-sig")
        except UnicodeDecodeError:
            text = raw.decode("cp1252", "replace")
    base: dict[str, _Column] = {}
    start = new_row()
    kind = path.suffix.lower()
    if kind in (".csv", ".tsv"):
        names, rows = _table(text)
        for row in rows:
            at = new_row("[]")
            for name, cell in zip(names, row):
                _put(base, name, cell, at)
        return [("", base, range(start, new_row()))]
    if kind != ".json":
        for line in text.splitlines():
            if line.strip():
                _collect(base, _answer(json.loads(line)), "[]", new_row("[]"))
        return [("", base, range(start, new_row()))]
    doc = json.loads(text)
    if isinstance(doc, dict) and (str(doc.get("schema", "")).startswith("cdp-toolkit") or doc and doc.keys() <= _RULE_KEYS):
        return []  # An earlier report or a rules file: the IDs in it are not data.
    doc = _answer(doc)
    lists = {k: v for k, v in doc.items() if isinstance(v, list) and v and isinstance(v[0], dict)} if isinstance(doc, dict) else {}
    if len(lists) < 2:
        _collect(base, doc, "", start, new_row)
        return [("", base, range(start, new_row()))]
    # A whole database in one file: every list is a dataset of its own.
    out: list[tuple[str, dict[str, _Column], range]] = []
    for key, value in lists.items():
        columns: dict[str, _Column] = {}
        first = new_row()
        _collect(columns, value, key, first, new_row)
        out.append((key, columns, range(first, new_row())))
    start = new_row()
    _collect(base, {k: v for k, v in doc.items() if k not in lists}, "", start, new_row)
    return out + [("", base, range(start, new_row()))]


def _stem(name: str) -> str:
    return re.sub(r"[-_. ]*\*[-_. *]*", "-", _VARIES.sub("*", name)).strip("-")


class _Group:
    """Files that are parts of one dataset."""

    def __init__(self, folder: str, stem: str) -> None:
        self.places = {(folder, stem)}
        self.columns: dict[str, _Column] = {}
        self.names: dict[str, _Column] = {}
        self.parts: list[range] = []

    def takes(self, folder: str, stem: str, columns: dict[str, _Column]) -> bool:
        mine, theirs = self.columns.keys(), columns.keys()
        shared = len(mine & theirs)
        if not shared:
            return False
        if (folder, stem) in self.places:
            return shared / min(len(mine), len(theirs)) >= 0.5
        if not any(folder == place[0] or stem == place[1] for place in self.places) or shared / len(mine | theirs) < 0.8:
            return False
        # The same columns under another name: parts (January, February) have other rows,
        # two versions of one list have mostly the same rows and must be compared.
        path = max(mine & theirs, key=lambda item: (len(columns[item].values), item))
        ids = columns[path].values.keys()
        return bool(ids) and len(ids & self.columns[path].values.keys()) < MOST * len(ids)


class IdLinks:
    def __init__(self) -> None:
        self.sources: dict[str, dict[str, _Column]] = {}
        self.parts: dict[str, list[range]] = defaultdict(list)  # The rows of each file or response.
        self.from_files: set[str] = set()
        self.without_ids: dict[str, int] = {}  # Data that cannot be compared, with its number of rows.
        self.home: dict[_Key, _Key] = {}
        self.refs: dict[_Key, _Key] = {}
        self._of: tuple[IdLinks, str] | None = None  # A copy with one changed dataset: the rest was compared before.
        self._usable: Iterable[_Key] = ()
        self._shared: Counter[tuple[_Key, _Key]] = Counter()
        self._inside: Counter[tuple[_Key, _Key]] = Counter()
        self._numbers: dict[_Key, list[int]] = {}
        self._list_of: list[str] = []  # For every row the path of its list; "" for a file or response itself.
        self.files = 0
        self.filled = 0  # Files that held any value.
        self.unreadable: dict[str, dict[str, str]] = defaultdict(dict)
        self.empty: list[str] = []
        self.unread_types: Counter[str] = Counter()
        self.left_out: Counter[str] = Counter()
        self.unsure: list[str] = []
        self.unmatched: list[str] = []
        self.families: list[dict[str, Any]] = []
        self.ignored = 0

    def _new_row(self, path: str = "") -> int:
        self._list_of.append(path)
        return len(self._list_of) - 1

    def add_response(self, source: str, value: Any) -> str:
        while source in self.from_files:  # An export with the same name is another source, not more of this one.
            source += " (calls)"
        columns: dict[str, _Column] = {}
        start = self._new_row()
        _collect(columns, value, "", start, self._new_row)
        _merge(self.sources.setdefault(source, {}), columns)
        self.parts[source].append(range(start, self._new_row()))
        return source

    def add_files(self, root: Path, leave_out: Iterable[Path] = ()) -> None:
        """Read the data files under root, except captures and this toolkit's own files."""
        single = root.is_file()
        captures = set() if single else {path.parent for path in root.rglob("capture.json")}
        leave = {path.resolve() for path in leave_out}
        groups: list[_Group] = []
        seen_folders: Counter[str] = Counter()
        for path in [root] if single else sorted(root.rglob("*")):
            inside = path.relative_to(root.parent if single else root)
            if (
                not path.is_file() or path.resolve() in leave or "redacted" in inside.parts
                or any(part.startswith(".") for part in inside.parts) or captures & set(path.parents)
                or (captures and re.match(r"(?:combined|records)-.*\.jsonl$", path.name))
            ):
                continue
            if _OWN_FILE.fullmatch(path.name):
                self.left_out[path.name] += 1
                continue
            if path.suffix.lower() not in (".json", ".jsonl", ".ndjson", ".csv", ".tsv"):
                self.unread_types[path.suffix.lower() or "no extension"] += 1
                continue
            folder = "/".join(_stem(part) or "*" for part in inside.parts[:-1])
            place = folder or root.name
            self.files += 1
            try:
                parts = _read(path, self._new_row)
            except (ValueError, OSError, RecursionError, csv.Error) as error:
                self.unreadable[place][str(inside)] = str(error)[:120] or type(error).__name__
                continue
            filled = any(part[1] for part in parts)
            self.filled += filled
            seen_folders[place] += filled or not parts
            for name, columns, rows in parts:
                stem = "/".join(item for item in (_stem(path.stem), name) if item)
                group = next((item for item in groups if item.takes(folder, stem, columns)), None)
                if group is None and columns:
                    group = _Group(folder, stem)
                    groups.append(group)
                if group is not None and columns:
                    group.places.add((folder, stem))
                    group.parts.append(rows)
                    if not name:
                        for label, found in _ids_in_name(path.stem).items():
                            column = group.names.setdefault(label, _Column(_FILE_NAME, part=True))
                            column.add(found, rows.start)
                            column.seen += 1
                    _merge(group.columns, columns)
        for group in groups:
            # One file per record often has the record's ID only in its name.
            if len(group.parts) >= FEW_NAMED:
                group.columns.update(group.names)
        self.empty += [place for place, filled in seen_folders.items() if not filled]
        useful = [group for group in groups if any(_usable(column) for column in group.columns.values())]
        alone = Counter(folder for group in useful for folder in {place[0] for place in group.places})
        for group in useful:
            folders, stems = ({place[n] for place in group.places} for n in (0, 1))
            folder, stem = min(folders), min(stems)
            if len(folders) > 1:
                name = stem or root.name
            elif alone[folder] == 1 and (folder or len(stems) > 1 or not stem):
                name = folder or root.name
            else:
                name = "/".join(item for item in (folder, stem) if item) or root.name
            while name in self.sources:
                name = f"{root.name}/{name}"
            self.sources[name] = group.columns
            self.parts[name] = group.parts
            self.from_files.add(name)
        for group in groups:
            if group not in useful:
                name = "/".join(item for item in min(group.places) if item) or root.name
                self.without_ids[name] = self.without_ids.get(name, 0) + (sum(len(rows) - 1 for rows in group.parts) or len(group.parts))

    def compare(self, rules: dict[str, Any] | None = None) -> list[dict[str, Any]]:
        """Gaps between datasets, as {status, name, why, ids, ...}."""
        rules = check_rules(rules)
        ignore = [re.compile(pattern, re.I) for pattern in rules["ignore"]]
        columns = {
            (source, path): column
            for source, by_path in sorted(self.sources.items())
            for path, column in by_path.items()
            if column.values
        }
        dropped = {key for key in columns if any(pattern.search(_label(key)) for pattern in ignore)}
        self.ignored = len(dropped)
        columns = {key: column for key, column in columns.items() if key not in dropped}
        old, changed = self._of or (None, "")
        usable = {key: column for key, column in columns.items() if (key in old._usable if old and key[0] != changed else _usable(column))}
        self._usable = usable.keys()
        edges, partial, home = self._link(usable)
        refs, self.home = self.refs, home
        self.unmatched = [_label(key) for key, column in usable.items() if column.named and not column.part and key not in home]

        gaps: dict[_Gap, dict[str, str]] = defaultdict(dict)
        found: list[dict[str, Any]] = []
        members: dict[_Key, list[_Key]] = defaultdict(list)
        for key in home:
            members[home[key]].append(key)
        ruled: dict[str, set[str]] = defaultdict(set)
        targets_of_rules: set[str] = set()

        for rule in rules["must_exist"]:
            every = [key for key in columns if re.search(rule["every"], _label(key), re.I)]
            related = {home[key] for key in every if key in home}
            targets: list[_Key] = []
            for pattern in [rule["every"]] if not every else []:
                found.append(_unmet(pattern))
            for pattern in rule["in"]:
                hits = [key for key in columns if re.search(pattern, _label(key), re.I) and key not in every]
                by_name = [key for key in hits if re.search(pattern, key[0], re.I)]
                # A dataset's name means its columns with this kind of ID, when those are known.
                hits = [key for key in by_name if home.get(key) in related and key not in refs] or hits
                targets += hits
                if not hits:
                    found.append(_unmet(pattern))
            if not every or not targets:
                continue
            there = set().union(*(columns[key].values.keys() for key in targets))
            targets_of_rules |= {key[0] for key in targets}
            missing = (" or ".join(sorted({key[0] for key in targets})),)
            around = {key for root in related for key in members[root]} | set(every)
            kind = _typical(every, columns)
            for key in every:
                for norm, text in columns[key].values.items():
                    ruled[norm] |= {target[0] for target in targets}
                    if norm not in there:
                        gaps[(True, _present(norm, around, columns, refs), missing, kind)][norm] = text

        same: dict[str, list[str]] = {}
        shapes: dict[Any, str] = {}
        for root, keys in members.items():
            kind = _typical(keys, columns)
            holds: dict[str, set[str]] = defaultdict(set)
            for key in keys:
                if key not in refs:
                    holds[key[0]] |= columns[key].values.keys()
            lacks: dict[str, set[str]] = defaultdict(set)
            texts: dict[str, str] = {}
            for key in keys:
                for source in edges.get(key, set()) | ({key[0]} if key in refs else set()):
                    for norm in columns[key].values.keys() - holds[source]:
                        if source not in ruled.get(norm, ()):
                            lacks[norm].add(source)
                            texts.setdefault(norm, columns[key].values[norm])
            by_pattern: dict[tuple[tuple[str, ...], tuple[str, ...]], dict[str, str]] = defaultdict(dict)
            for norm, sources in lacks.items():
                by_pattern[(_present(norm, keys, columns, refs), tuple(sorted(sources)))][norm] = texts[norm]
            # Text columns also hold numbers of other kinds; count only those that a real column knows.
            known = set().union(*(columns[key].values.keys() for key in keys if not columns[key].part))
            holds = defaultdict(set, {source: ids & known for source, ids in holds.items()})
            size = len(known)
            biggest = max(holds, key=lambda source: (len(holds[source]), source))
            few = sorted(s for s in holds if s in partial[root] and s != biggest and s not in targets_of_rules and len(holds[s]) < size)
            family = {"id": kind, "ids": size, "datasets": {s: len(v) for s, v in sorted(holds.items())}, "columns": sorted(map(_label, keys))}
            self.families.append(family)
            # One record often has two IDs (a number and a UUID). The same numbers everywhere: say it once.
            shape = (size, tuple(family["datasets"].items()), frozenset((pattern, len(ids)) for pattern, ids in by_pattern.items()))
            first = shapes.setdefault(shape, kind)
            if first != kind:
                family["same_counts_as"] = first
                same.setdefault(first, []).append(kind)
                continue
            for (present, missing), ids in by_pattern.items():
                gaps[(False, present, missing, kind)].update(ids)
            if few:
                found.append(
                    {
                        "status": "partial_ids", "id": kind, "name": f"{_few(few)} against {biggest}",
                        "why": f"hold only some of the {size} IDs of this kind: " + _few([f"{s} {len(holds[s])}" for s in few], 8),
                        "not_in": few,
                        "next": "if one of them should have them all, add a must_exist rule: the next run lists the missing IDs",
                    }
                )
        found += self._explain(gaps, rules["explained"])
        for item in found:
            if item.get("id") in same and item["status"] != "rule_broken":
                item["same_counts"] = same[item["id"]]
        return found

    def _count_shared(self, columns: dict["_Key", _Column]) -> tuple[Counter[tuple["_Key", "_Key"]], Counter[tuple["_Key", "_Key"]]]:
        """How many IDs each two columns have in common, for columns of different datasets and of the same one."""
        shared: Counter[tuple[_Key, _Key]] = Counter()
        inside: Counter[tuple[_Key, _Key]] = Counter()
        if self._of:
            old, changed = self._of
            for before, now in ((old._shared, shared), (old._inside, inside)):
                now.update({pair: n for pair, n in before.items() if all(key[0] != changed and key in columns for key in pair)})
            order = list(columns)
            for n, a in enumerate(order):
                for b in order[n + 1:]:
                    if changed in (a[0], b[0]) and (a[0] != b[0] or not (columns[a].part or columns[b].part)):
                        count = len(columns[a].values.keys() & columns[b].values.keys())
                        if count:
                            (shared if a[0] != b[0] else inside)[(a, b)] = count
        else:
            index: dict[str, list[_Key]] = defaultdict(list)
            for key, column in columns.items():
                for norm in column.values:
                    index[norm].append(key)
            for keys in index.values():
                for n, a in enumerate(keys):
                    for b in keys[n + 1:]:
                        if a[0] != b[0]:
                            shared[(a, b)] += 1
                        elif not (columns[a].part or columns[b].part):
                            inside[(a, b)] += 1
        self._shared, self._inside = shared, inside
        return shared, inside

    def _link(self, columns: dict["_Key", _Column]) -> tuple[dict["_Key", set[str]], dict["_Key", set[str]], dict["_Key", "_Key"]]:
        """Columns about the same things: where each one's IDs are expected, datasets with only a few, families."""
        shared, inside = self._count_shared(columns)
        parent = {key: key for key in columns}

        def top(key: _Key) -> _Key:
            while parent[key] != key:
                parent[key] = parent[parent[key]]
                key = parent[key]
            return key

        edges: dict[_Key, set[str]] = defaultdict(set)
        links: list[tuple[_Key, _Key]] = []
        numbers = self._numbers
        for (a, b), count in sorted(shared.items()):
            first, second = columns[a], columns[b]
            if (first.part and second.part) or count < (FEW_NAMED if first.named and second.named else FEW_OTHER):
                continue
            # Text next to the reference holds other numbers too, so only its partner can be "mostly found".
            there = 0.0 if first.part else count / len(first.values)
            back = 0.0 if second.part else count / len(second.values)
            if max(there, back) < MOST:
                continue
            if self._by_chance(*((a, b) if there >= back else (b, a)), columns, numbers) and not (
                first.named and second.named and _thing(*a) == _thing(*b) != ""
            ):
                self.unsure.append(f"{_label(a)} and {_label(b)}")
                continue
            links.append((a, b))
            parent[top(a)] = top(b)
            if there >= MOST:
                edges[a].add(b[0])
            if back >= MOST:
                edges[b].add(a[0])
        self.refs = self._references(inside, columns, numbers)
        for link in self.refs.items():
            links.append(link)
            parent[top(link[0])] = top(link[1])
        home = {key: top(key) for link in links for key in link}
        expected: dict[_Key, set[str]] = defaultdict(set)
        for key, sources in edges.items():
            expected[home[key]] |= sources
        partial: dict[_Key, set[str]] = defaultdict(set)
        for key in home:
            if key[0] not in expected[home[key]] and not columns[key].part:
                partial[home[key]].add(key[0])
        return edges, partial, home

    def _references(
        self, inside: Counter[tuple["_Key", "_Key"]], columns: dict["_Key", _Column], numbers: dict["_Key", list[int]]
    ) -> dict["_Key", "_Key"]:
        """Columns that point at other rows of their own dataset, with the column that identifies those rows.

        A commit names its parents. If the parent's own row is missing, the mention must not count as the row.
        """
        refs: dict[_Key, _Key] = {}
        for (a, b), count in sorted(inside.items()):
            ways = [(own, ref) for own, ref in ((a, b), (b, a)) if columns[own].unique and count >= MOST * len(columns[ref].values)]
            if not ways or count < (FEW_NAMED if columns[a].named and columns[b].named else FEW_OTHER):
                continue
            own, ref = min(ways, key=lambda way: (_depth(way[0][1]), len(" ".join(_words(way[0][1]))), way[0]))
            if self._by_chance(ref, own, columns, numbers):
                continue  # Counting numbers: not enough to say that they are the same thing.
            while own in refs:
                own = refs[own]
            if own != ref:
                refs[ref] = own
        return refs

    def _own_ids(self, source: str) -> list[_Column]:
        """Columns that identify the records and that other datasets have too. A comment's author does not."""
        mine = {path: column for path, column in self.sources[source].items() if (source, path) in self.home and (source, path) not in self.refs}
        linked = [column for column in mine.values() if not column.part]
        own = [column for column in linked if column.unique] or [column for column in linked if 2 * len(column.values) >= column.seen]
        names = [column for path, column in mine.items() if path.startswith(_FILE_NAME)]
        return own or [column for column in names if column.unique] or names

    def _named_by_file(self, source: str) -> bool:
        names = [column for path, column in self.sources[source].items() if path.startswith(_FILE_NAME)]
        own = self._own_ids(source)
        return bool(own) and all(column in names for column in own)

    def _main_list(self, source: str) -> str:
        """The list with the most entries; a file can also hold a short one, such as the shops to filter by."""
        lists = Counter(path for part in self.parts[source] for path in self._list_of[part.start + 1:part.stop])
        return max(lists, key=lambda path: (lists[path], path), default="")

    def ignored_source(self, source: str, rules: dict[str, Any]) -> bool:
        """Did the rules say, with a reason, that none of this dataset matters?"""
        labels = [_label((source, path)) for path in self.sources.get(source, {})] or [_label((source, ""))]
        return bool(rules["ignore"]) and all(any(re.search(pattern, label, re.I) for pattern in rules["ignore"]) for label in labels)

    def records(self, source: str) -> list[range]:
        """The rows of each record: an entry of the main list, or a whole file when every file is about one thing."""
        parts, main = self.parts[source], self._main_list(source)
        entries = [range(row, row + 1) for part in parts for row in range(part.start + 1, part.stop) if self._list_of[row] == main]
        if not entries or self._named_by_file(source):
            return parts
        files = {part.start for part in parts}
        if len(parts) >= FEW_NAMED:
            for path, column in self.sources[source].items():
                if column.named and not column.part and ((source, path) in self.home or len(entries) < 5 * len(parts)):
                    if sum(not files.isdisjoint(at) for at in column.at.values()) >= MOST * len(parts):
                        return parts
        return entries

    def size(self, source: str) -> int:
        """Different records: the same row on two pages counts once when it has an ID."""
        records = len(self.records(source))
        if self._named_by_file(source):
            return records
        ids = [column for column in self.sources[source].values() if column.named and column.unique and 0.9 * records <= column.seen <= records]
        return max((len(column.values) for column in ids), default=records)

    def fields(self, source: str) -> dict[str, float]:
        """How many of the records have a value in each field."""
        records = self.records(source)
        main = self._main_list(source) if records != self.parts[source] else ""
        return {
            path: round(min(1.0, column.filled / len(records)), 2)
            for path, column in self.sources[source].items() if not column.part and (main in ("", "[]") or path.startswith(main))
        } if records else {}

    def removal_test(self, source: str, gaps: list[dict[str, Any]], rules: dict[str, Any] | None = None) -> dict[str, tuple[int, int]] | None:
        """Remove records from this dataset, compare again: (records noticed, records removed).

        Once for records picked at random and once for the last ones, as in a list that was cut off.
        The pick is always the same for the same data. None: no other dataset has the IDs of its records.
        """
        rules = check_rules(rules)
        named = [text for rule in rules["must_exist"] for text in [rule["every"], *rule["in"]]]
        families = {root for key, root in self.home.items() if key[0] == source}
        keep = {key for key, root in self.home.items() if root in families}
        keep |= {
            (name, path) for name, by_path in self.sources.items() for path in by_path
            if any(re.search(pattern, _label((name, path)), re.I) for pattern in named)
        }
        mine = {key: self.sources[source][key[1]] for key in keep if key[0] == source}
        if not mine:
            return None
        around: dict[str, dict[str, _Column]] = defaultdict(dict)
        for name, path in sorted(keep):
            around[name][path] = self.sources[name][path]
        ruled = [column for key, column in mine.items() if key not in self.home and column.unique and not column.part]
        own = self._own_ids(source) or ruled
        if not own:
            return None

        def reported(items: list[dict[str, Any]]) -> set[str]:
            return {text.lower() for item in items if source in item.get("not_in", ()) and "reason" not in item for text in item.get("ids", ())}

        def partly(links: IdLinks, items: list[dict[str, Any]]) -> set[str]:
            """Columns of the kinds of ID of which this dataset is reported to have only some."""
            kinds = {item["id"] for item in items if item["status"] == "partial_ids" and source in item["not_in"]}
            return {label for family in links.families if family["id"] in kinds for label in family["columns"]}

        records = self.records(source)
        few, tail = (min(max(FEW_NAMED, len(records) // part), len(records) // 2) for part in (20, 5))
        if not few:
            return None
        before, partly_before = reported(gaps), partly(self, gaps)
        out: dict[str, tuple[int, int]] = {}
        for how, removed in (("at random", random.Random(source).sample(records, min(few, 200))), ("from the end", records[-tail:])):
            rows = {row for record in removed for row in record}
            # The same record can be on two pages or in two lists. It is only missing when all of them are gone.
            whose = [column for column in own if column.unique]
            ids = {norm for column in whose for norm, at in column.at.items() if not rows.isdisjoint(at)}
            rows |= {row for column in whose for norm in ids & column.at.keys() for row in column.at[norm]}
            trial = IdLinks()
            trial._of = (self, source)
            trial._numbers = {key: value for key, value in self._numbers.items() if key[0] != source}
            trial.sources = {**around, source: {key[1]: column.without(rows) for key, column in mine.items()}}
            items = trial.compare(rules)
            new = reported(items) - before
            # After a big loss the report says "holds only some of the IDs" instead of listing them.
            labels = partly(trial, items) - partly_before
            new |= {norm for key in keep if key[0] != source and _label(key) in labels for norm in self.sources[key[0]][key[1]].values}
            seen = {row for column in own for norm in new & column.at.keys() for row in column.at[norm]}
            out[how] = (sum(any(row in seen for row in record) for record in removed), len(removed))
        return out

    @staticmethod
    def _by_chance(a: "_Key", b: "_Key", columns: dict["_Key", _Column], numbers: dict["_Key", list[int]]) -> bool:
        """Would numbers picked at random from a's range be in b as well?"""
        for key in (a, b):
            if key not in numbers:
                numbers[key] = sorted(int(v) for v in columns[key].values if v.isascii() and v.isdigit())
        mine, other = numbers[a], numbers[b]
        if len(mine) < len(columns[a].values) / 2:
            return False
        low, high = mine[len(mine) // 20], mine[-1 - len(mine) // 20]
        return (bisect_right(other, high) - bisect_left(other, low)) / (high - low + 1) > 0.2

    @staticmethod
    def _explain(gaps: dict["_Gap", dict[str, str]], explained: list[dict[str, Any]]) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []

        def item(by_rule: bool, missing: tuple[str, ...], kind: str, ids: dict[str, str], holders: Counter[str], **extra: Any) -> None:
            ranked = sorted(holders, key=lambda name: (-holders[name], name))
            everywhere = [name for name in ranked if holders[name] == len(ids)]
            some = [f"{name} ({holders[name]})" for name in ranked if name not in everywhere]
            # What only some of them have in common is often the explanation.
            also = f"; some are also in {_few(some)}" if everywhere and some else ""
            out.append(
                {
                    "status": "rule_broken" if by_rule else "disagree", "id": kind,
                    "name": f"{_few(missing)} lacks IDs from {_few(ranked)}",
                    "why": f"{len(ids)} ID{' is' if len(ids) == 1 else 's are'} in {_few(everywhere or some)}, but not in {_few(missing, 6)}{also}",
                    "next": "look up a few of them, find out which filter, page or date range dropped them, then fetch or explain them",
                    "count": len(ids), "ids": sorted(ids.values()), "in": dict(holders), "not_in": list(missing), **extra,
                }
            )

        for rule in explained:
            matching = [
                pattern for pattern in gaps
                if all(any(re.search(rule.get(key) or "", name, re.I) for name in names) for key, names in (("in", pattern[1]), ("not_in", pattern[2])))
            ]
            listed = {_clean(value).lower() for value in rule["ids"]} if "ids" in rule else None
            total = sum(len(gaps[pattern]) for pattern in matching)
            if listed is None and total > rule["max"]:
                out.append(
                    {
                        "status": "more_than_explained", "name": f"{rule.get('not_in', 'any')} lacks IDs from {rule.get('in', 'any')}",
                        "why": f"{total} IDs match this explanation, but it allows {rule['max']}: {rule['reason']}",
                        "next": "check the new ones, then raise max or fetch them",
                    }
                )
                continue
            for pattern in matching:
                ids = {norm: text for norm, text in gaps[pattern].items() if listed is None or norm in listed}
                if ids:
                    item(pattern[0], pattern[2], pattern[3], ids, Counter({name: len(ids) for name in pattern[1]}), reason=rule["reason"].strip())
                    gaps[pattern] = {norm: text for norm, text in gaps[pattern].items() if norm not in ids}
        # One item per kind of ID and place that lacks them, however the IDs are spread over the other datasets.
        merged: dict[tuple[bool, tuple[str, ...], str], tuple[dict[str, str], Counter[str]]] = defaultdict(lambda: ({}, Counter()))
        for (by_rule, present, missing, kind), ids in gaps.items():
            everything, holders = merged[(by_rule, missing, kind)]
            everything.update(ids)
            holders.update({name: len(ids) for name in present if ids})
        # IDs that many datasets know are the most likely to be missing by mistake.
        for (by_rule, missing, kind), (ids, holders) in sorted(
            merged.items(), key=lambda entry: (not entry[0][0], -sum(entry[1][1].values()) / max(1, len(entry[1][0])), entry[0][1:])
        ):
            if ids:
                item(by_rule, missing, kind, ids, holders)
        return out


_Key = tuple[str, str]
_Gap = tuple[bool, tuple[str, ...], tuple[str, ...], str]  # From a rule, datasets that have the IDs, datasets that lack them, kind of ID.


def _label(key: _Key) -> str:
    return f"{key[0]}:{key[1]}"


def _typical(keys: Iterable[_Key], columns: dict[_Key, _Column]) -> str:
    """The column to name when speaking of all of these."""
    return _label(max(keys, key=lambda key: (not columns[key].part, bool(columns[key].named), len(columns[key].values), key)))


def _few(names: Iterable[str], most: int = 3) -> str:
    names = list(names)
    return ", ".join(names[:most]) + (f" and {len(names) - most} more" if len(names) > most else "")


def _present(norm: str, keys: Iterable[_Key], columns: dict[_Key, _Column], refs: dict[_Key, _Key]) -> tuple[str, ...]:
    """The datasets that have this ID, and the columns that only mention it."""
    having = [key for key in keys if norm in columns[key].values]
    rows = {key[0] for key in having if key not in refs}
    return tuple(sorted(rows | {_label(key) for key in having if key[0] not in rows}))


def _depth(path: str) -> int:
    return path.count("[]") + path.count("{}")


def _unmet(pattern: str) -> dict[str, Any]:
    return {
        "status": "rule_unmet", "name": pattern, "why": "a must_exist rule names this, but no data matches it",
        "next": "add the missing data, or correct the rule",
    }


def _usable(column: _Column) -> bool:
    """Enough different values to compare, and they are not dates or a short list of codes."""
    size = len(column.values)
    if size < (FEW_NAMED if column.named else FEW_OTHER) or (not column.named and size < 0.02 * column.seen):
        return False
    return sum(bool(_DATE.match(value)) for value in column.values) * 2 <= size


def check_rules(rules: Any) -> dict[str, Any]:
    """Refuse a rule that would hide something without saying so."""
    rules = rules or {}
    if not isinstance(rules, dict) or not rules.keys() <= _RULE_KEYS:
        raise ValueError(f"rules may only have {', '.join(sorted(_RULE_KEYS))}")
    out: dict[str, Any] = {"must_exist": rules.get("must_exist") or [], "explained": rules.get("explained") or [], "ignore": rules.get("ignore") or {}}
    for pattern, reason in out["ignore"].items():
        if not isinstance(reason, str) or not reason.strip():
            raise ValueError(f"ignore entry {pattern!r} needs a reason")
    for rule in out["must_exist"]:
        if not (isinstance(rule, dict) and isinstance(rule.get("every"), str) and isinstance(rule.get("in"), list) and rule["in"]):
            raise ValueError('a must_exist rule looks like {"every": "payments:order", "in": ["orders"]}')
    patterns = [*out["ignore"], *(text for rule in out["must_exist"] for text in [rule["every"], *rule["in"]])]
    for rule in out["explained"]:
        if not isinstance(rule, dict) or not str(rule.get("reason") or "").strip():
            raise ValueError("an explained entry needs a reason")
        if not isinstance(rule.get("ids"), list) and not (isinstance(rule.get("max"), int) and (rule.get("in") or rule.get("not_in"))):
            raise ValueError("an explained entry needs ids, or max with in or not_in, so that new gaps still show")
        patterns += [rule.get("in") or "", rule.get("not_in") or ""]
    for pattern in patterns:
        try:
            re.compile(pattern)
        except (re.error, TypeError) as error:
            raise ValueError(f"{pattern!r} is not a valid pattern: {error}") from error
    return out
