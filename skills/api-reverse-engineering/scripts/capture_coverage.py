#!/usr/bin/env python3
"""List what a set of captures did NOT get.

A crawl that opens every URL it was given proves nothing about URLs, calls and
rows it was never told about. This module compares independent sources with each
other and keeps every difference as an open item:

- pages: links and route names in HTML, scripts and responses vs pages opened;
- operations and endpoints: names written in the code vs calls observed;
- lists: the server's own totals and "more" flags vs rows received;
- scope: accounts/properties/... listed by the site vs the ones queried;
- datasets: IDs that one response, export or statement has and a matching one
  lacks (id_links.py), also in plain JSON and CSV files;
- what was known before: an expected list and the last report (known_before.py);
- pages that landed on a sign-in page, requests that never finished, answers
  that were empty, controls nobody opened, scripts that never loaded.

Things whose name suggests an action are held back: listed, never opened, and
they keep the result from being clean until someone decides about them.

Then it asks of every dataset: would a missing row have shown? If nothing vouches
for the rows, or rows removed as a test go unnoticed, the result is "not_checked".

It never reports "complete": the best result is "no_known_gaps", next to the
blind spots that captures cannot show. Standard library only, no network.
"""
from __future__ import annotations

import hashlib
import json
import re
import urllib.parse
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any, Iterable

import id_links
import known_before

SCHEMA = "cdp-toolkit-coverage/1"
_ASSET = re.compile(r"\.(?:js|mjs|css|map|png|jpe?g|gif|svg|ico|webp|avif|woff2?|ttf|eot|mp4|webm|wasm)$", re.I)
_PAGE_EXT = re.compile(r"\.(?:html?|php|aspx?|jsp|do)$", re.I)
_SIGN_IN = re.compile(r"(?:^|[/._-])(?:sign-?in|log-?in|logon|sso|auth(?:enticate|orize)?|session-expired)(?:[/._-]|$)", re.I)
# Opening one of these may do something, so they are listed and never opened.
_MAY_CHANGE = re.compile(
    r"(?:log-?out|sign-?out|delete|remove|cancel|create|edit|update|save|submit|confirm|accept|reject|approve|send|"
    r"activate|deactivate|enable|disable|switch|join|onboarding|offboarding|opt[-_]?(?:in|out)|unsubscribe|checkout|"
    r"pay_|refund|dismiss|upload|import|request|generate|download|export|register|reset|authori[sz])",
    re.I,
)
_TOTAL = re.compile(
    r"^(?:total|count|numFound|total_?(?:count|records|results|items|elements|rows)|records_?(?:filtered|total))$", re.I
)
_MORE = re.compile(r"^(?:has_?(?:more|next|next_?page|more_?(?:results|items|pages)))$", re.I)
_CURSOR = re.compile(r"^(?:next_?(?:cursor|page|page_?token|token)|continuation_?token)$", re.I)
_PAGE_SIZE = re.compile(r"^(?:rows_?per_?page|per_?page|page_?size|limit|first|size|max_?results)$", re.I)
_PAGE_ARG = re.compile(
    r"^(?:pagination|paging|offset|page|page_?(?:number|index|no|token)|cursor|after|before|skip|start|"
    r"rows_?per_?page|per_?page|page_?size|limit|first|size|max_?results)$",
    re.I,
)
_ID_KEY = re.compile(r"(?:^|_|[a-z])(?:id|uuid)s?$", re.I)
_PATH_LITERAL = re.compile(r"[\"'\x60]((?:https?://[\w.-]+(?::\d+)?)?/[A-Za-z_][^\"'\x60\s<>\\]{2,300})[\"'\x60]")
_REL_PAGE = re.compile(r"[\"'\x60](/?(?:[\w-]+/)+[\w-]+\.(?:html?|php|aspx?|jsp))(?=[?#\"'\x60])")
_AST_OP = re.compile(r'operation:"(query|mutation|subscription)",name:\{kind:"Name",value:"(\w+)"')
_AST_FIELD = re.compile(
    r'selectionSet:\{kind:"SelectionSet",selections:\[\{kind:"Field",(?:alias:\{[^{}]*\},)?name:\{kind:"Name",value:"(\w+)"'
)
_TEXT_OP = re.compile(r"\b(query|mutation|subscription)\s+([A-Za-z_]\w{2,})\s*(?:\((?:[^()]|\([^()]*\))*\))?\s*\{\s*(?:\w+\s*:\s*)?(\w+)")
_JS_FILE = re.compile(r"[\"'](?:https?://[^\"'\s]+/|/)?([\w./~-]*[\w~-]+\.m?js)[\"'?]")
_NOTICE = re.compile(r"^(?:errors?|warnings?|messages?|notices?|notifications?|extensions)$", re.I)
_CACHE_FIELD = re.compile(r'"([A-Za-z_]\w+)\(\{')


def landed_on_sign_in(asked: str, final: str, password_field: bool = False) -> bool:
    """Did a page that is not a sign-in page end on one?"""
    a, b = urllib.parse.urlsplit(asked), urllib.parse.urlsplit(final)
    if _SIGN_IN.search(a.netloc + a.path):
        return False
    return password_field or (a.netloc, a.path) != (b.netloc, b.path) and bool(_SIGN_IN.search(b.netloc + b.path))


def _loads(text: Any) -> Any:
    if not isinstance(text, str) or not text.lstrip()[:1] in ("{", "["):
        return None
    try:
        return json.loads(text)
    except (ValueError, RecursionError):
        return None


def _unescape(text: str) -> str:
    return text.replace("\\u002F", "/").replace("\\u002f", "/").replace("\\/", "/").replace('\\"', '"')


def find_captures(paths: Iterable[str | Path]) -> list[tuple[Path, str | None]]:
    """capture.json files under the paths, with the URL that was asked for when known."""
    found: dict[Path, str | None] = {}
    for item in paths:
        root = Path(item)
        if root.is_file():
            doc = _loads(root.read_text(encoding="utf-8", errors="replace")) if root.suffix == ".json" else None
            if isinstance(doc, dict) and isinstance(doc.get("requests"), list):
                found.setdefault(root.resolve(), None)
            continue
        if not root.is_dir():
            raise FileNotFoundError(f"nothing at {root}")
        for path in sorted(root.rglob("capture.json")):
            if "redacted" not in path.relative_to(root).parts:
                found.setdefault(path.resolve(), None)
        for state_path in root.rglob("crawl-state.json"):
            state = _loads(state_path.read_text(encoding="utf-8")) or {}
            for url, info in (state.get("urls") or {}).items():
                name = Path(str((info or {}).get("out_dir") or "")).name
                capture = (state_path.parent / "pages" / name / "capture.json").resolve()
                if name and capture in found:
                    found[capture] = url
    return list(found.items())


def _calls(request: dict[str, Any]) -> list[tuple[str, str, dict[str, Any], int | None]]:
    """(kind, name, arguments, index in a batch) for one API request."""
    url = urllib.parse.urlsplit(str(request.get("url") or ""))
    query = dict(urllib.parse.parse_qsl(url.query))
    body = request.get("requestBody")
    parsed = _loads(body)
    items = parsed if isinstance(parsed, list) else [parsed]
    out: list[tuple[str, str, dict[str, Any], int | None]] = []
    for index, item in enumerate(items):
        if not isinstance(item, dict):
            continue
        match = _TEXT_OP.search(str(item.get("query") or ""))
        name = item.get("operationName") or (match.group(2) if match else None)
        if isinstance(name, str) and name:
            given = item.get("variables")
            variables: dict[str, Any] = given if isinstance(given, dict) else {}
            out.append(("operation", name, variables, index if isinstance(parsed, list) else None))
    if out:
        return out
    if query.get("operationName"):
        return [("operation", query["operationName"], _loads(query.get("variables")) or {}, None)]
    args: dict[str, Any] = dict(query)
    if isinstance(parsed, dict):
        args.update(parsed)
    elif isinstance(body, str) and "=" in body[:200] and "\n" not in body[:200]:
        args.update(urllib.parse.parse_qsl(body))
    return [("endpoint", url.path, args, None)]


def _scalars(value: Any, key: str = "") -> Iterable[tuple[str, Any]]:
    if isinstance(value, dict):
        for name, inner in value.items():
            yield from _scalars(inner, str(name))
    elif isinstance(value, list):
        for inner in value:
            yield from _scalars(inner, key)
    else:
        yield key, value


def _without_paging(value: Any) -> Any:
    if isinstance(value, dict):
        return {k: _without_paging(v) for k, v in value.items() if not _PAGE_ARG.match(str(k))}
    if isinstance(value, list):
        return [_without_paging(v) for v in value]
    return value


def _row_id(row: Any) -> str:
    if isinstance(row, dict):
        for key in ("id", "uuid", "_id"):
            if isinstance(row.get(key), (str, int)):
                return str(row[key])
        for key, value in row.items():
            if _ID_KEY.search(str(key)) and isinstance(value, (str, int)) and not isinstance(value, bool):
                return str(value)
    return "#" + hashlib.sha1(json.dumps(row, sort_keys=True, default=str).encode()).hexdigest()[:16]


def _walk(value: Any, path: str = "") -> Iterable[tuple[str, dict[str, Any]]]:
    if isinstance(value, dict):
        yield path, value
        for key, inner in value.items():
            yield from _walk(inner, f"{path}.{key}" if path else str(key))
    elif isinstance(value, list):
        for inner in value:
            yield from _walk(inner, path + "[]")


def _more_flag(node: dict[str, Any]) -> bool | None:
    seen: bool | None = None
    for holder in [node] + [v for k, v in node.items() if isinstance(v, dict) and re.match(r"page_?info|pagination|paging|meta$", k, re.I)]:
        for key, value in holder.items():
            if _MORE.match(key) and isinstance(value, (bool, int)):
                seen = bool(value) or bool(seen)
            elif _CURSOR.match(key):
                seen = bool(value) or bool(seen)
    return seen


def _total(node: dict[str, Any], list_key: str) -> int | None:
    for key, value in node.items():
        if isinstance(value, bool) or not isinstance(value, int):
            continue
        if _TOTAL.match(key) or key.lower() in (f"{list_key}count".lower(), f"{list_key}_count".lower()):
            return value
    return None


class _Rows:
    def __init__(self) -> None:
        self.ids: Counter[str] = Counter()
        self.total: int | None = None
        self.more: bool | None = None
        self.page_size: int | None = None
        self.last = 0
        self.pages = 0
        self.counts_page = True


def _normal_route(raw: str) -> tuple[str, str] | None:
    raw = re.sub(r"\$\{[^{}]*\}", "EXPR", raw)
    parts = urllib.parse.urlsplit(raw)
    path = re.sub(r"/{2,}", "/", parts.path)
    if not path.startswith("/"):
        path = "/" + path
    if len(path) < 3 or _ASSET.search(path) or not re.fullmatch(r"[\w/.:~%@+*\[\]-]+", path):
        return None
    if not re.search(r"[A-Za-z]{2}", path.replace("EXPR", "")):
        return None
    return parts.netloc, path


def _seen_route(path: str, seen: set[str]) -> bool:
    if path in seen or path.rstrip("/") in seen:
        return True
    if "EXPR" in path or re.search(r"/:\w+|\[\w+\]", path):
        pattern = re.escape(path).replace("EXPR", r"[^/]+")
        pattern = re.sub(r"/:\w+|/\\\[\w+\\\]", r"/[^/]+", pattern)
        return any(re.fullmatch(pattern, item) for item in seen)
    return False


def build_coverage(
    paths: Iterable[str | Path],
    *,
    focus: str | None = None,
    skip: str | Path | dict[str, str] | None = None,
    rules: str | Path | dict[str, Any] | None = None,
    expected: str | Path | list[Any] | dict[str, Any] | None = None,
    previous: str | Path | dict[str, Any] | None = None,
    removal_test: bool = True,
) -> dict[str, Any]:
    """Compare what the captures mention with what they contain, and all data with each other.

    paths may also hold plain JSON, JSON lines and CSV files; their IDs are
    compared with each other and with the captured ones. rules says which IDs
    must exist where and which gaps are fine, see id_links.check_rules.

    focus limits which names count as open (a case-insensitive regex); the
    rest are counted as out of focus, never dropped silently. skip maps a
    regex to the reason it does not matter; a reason is required.

    expected lists what should be there according to another source; the list
    that a crawl kept in its directory always counts too. previous is an earlier
    report: what it had and this run lacks is open. See known_before.
    """
    wanted = re.compile(focus, re.I) if focus else None
    reasons: Any = json.loads(Path(skip).read_text(encoding="utf-8")) if isinstance(skip, (str, Path)) else skip or {}
    skips: list[tuple[re.Pattern[str], str]] = []
    for pattern, reason in reasons.items():
        if not isinstance(reason, str) or not reason.strip():
            raise ValueError(f"skip entry {pattern!r} needs a reason")
        skips.append((re.compile(pattern, re.I), reason.strip()))

    given = id_links.check_rules(json.loads(Path(rules).read_text(encoding="utf-8")) if isinstance(rules, (str, Path)) else rules)

    paths = [Path(item) for item in paths]
    wish, wish_changes = known_before.frozen_expected(paths), []
    if expected is not None:
        wish, wish_changes = known_before.join_expected(wish, known_before.load_expected(expected))
    before = known_before.load_previous(previous) if previous is not None else {}

    captures = find_captures(paths)
    links = id_links.IdLinks()
    own = [path for path, _url in captures] + [Path(item) for item in (skip, rules, expected, previous) if isinstance(item, (str, Path))]
    for path in paths:
        links.add_files(path, own)
    if not captures and not links.files:
        raise FileNotFoundError("no capture.json, JSON or CSV file found; give a capture, sweep, crawl or data directory")
    calls: dict[tuple[str, str], dict[str, Any]] = {}
    defined: dict[str, dict[str, Any]] = {}
    literals: dict[str, set[str]] = defaultdict(set)
    page_only: set[str] = set()
    rows: dict[tuple[str, str, str], _Rows] = {}
    received: dict[str, dict[str, set[str]]] = defaultdict(lambda: defaultdict(set))
    source_of: dict[str, str] = {}
    universes: dict[tuple[str, str], set[str]] = defaultdict(set)
    arguments: dict[tuple[str, str], dict[str, set[str]]] = defaultdict(lambda: defaultdict(set))
    embedded_fields: dict[str, set[str]] = defaultdict(set)
    pages: list[dict[str, Any]] = []
    loaded_js: set[str] = set()
    named_js: set[str] = set()
    controls: dict[str, list[str]] = {}
    hosts: set[str] = set()
    scanned: set[str] = set()

    for capture_path, requested in captures:
        doc = json.loads(capture_path.read_text(encoding="utf-8"))
        info = doc.get("page") if isinstance(doc.get("page"), dict) else {}
        final = urllib.parse.urlsplit(str(doc.get("url") or ""))
        asked = urllib.parse.urlsplit(str(info.get("requestedUrl") or requested or doc.get("url") or ""))
        hosts.add(final.netloc)
        hosts.add(asked.netloc)
        page = {"path": final.path, "asked": asked.path, "status": "opened", "calls": set(), "embedded": False}
        if (asked.netloc, asked.path.rstrip("/")) != (final.netloc, final.path.rstrip("/")):
            page["status"] = "redirected"
        if info.get("signIn") or landed_on_sign_in(urllib.parse.urlunsplit(asked), urllib.parse.urlunsplit(final)):
            page["status"] = "sign_in"
        pages.append(page)
        for link in info.get("links") or []:
            route = _normal_route(str(link))
            if route and route[0] in hosts | {""}:
                literals[route[1]].add("link")
                page_only.add(route[1])
        if info.get("controls"):
            controls[final.path] = [str(item) for item in info["controls"]]

        for request in doc.get("requests") or []:
            url = urllib.parse.urlsplit(str(request.get("url") or ""))
            mime = str(request.get("mimeType") or "")
            text = request.get("responseBody") if not request.get("base64Encoded") else None
            text = text if isinstance(text, str) else ""
            kind = str(request.get("resourceType") or "").lower()
            is_script = "javascript" in mime or url.path.endswith((".js", ".mjs"))
            if is_script:
                loaded_js.add(url.path.rsplit("/", 1)[-1])
            is_api = kind in ("xhr", "fetch") or (not kind and "json" in mime)
            if is_api and not is_script and "html" not in mime and url.netloc.split(":")[0].split(".")[-2:] in [
                host.split(":")[0].split(".")[-2:] for host in hosts if host
            ]:
                response = _loads(text)
                for call_kind, name, args, index in _calls(request):
                    key = (call_kind, name)
                    call = calls.setdefault(key, {"times": 0, "good": 0, "pending": 0, "errors": set(), "data": 0, "lists": 0})
                    call["times"] += 1
                    page["calls"].add(key)
                    part = response
                    if index is not None and isinstance(response, list):
                        part = response[index] if index < len(response) else None
                    status = request.get("statusCode")
                    if status is None:
                        call["pending"] += 1
                        continue
                    if status >= 400:
                        call["errors"].add(f"HTTP {status}")
                        continue
                    errors = part.get("errors") if isinstance(part, dict) else None
                    if isinstance(part, dict) and isinstance(errors, list) and errors:
                        first = errors[0]
                        call["errors"].add(str(first.get("message") if isinstance(first, dict) else first)[:120])
                        if not part.get("data"):
                            continue
                    call["good"] += 1
                    source_of[name] = links.add_response(name, part)
                    for arg, value in _scalars(args):
                        if _ID_KEY.search(arg) and isinstance(value, (str, int)) and len(str(value)) >= 4:
                            arguments[key][arg].add(str(value))
                    base = json.dumps(_without_paging(args), sort_keys=True, default=str)
                    size = next(
                        (int(v) for k, v in _scalars(args) if _PAGE_SIZE.match(k) and re.fullmatch(r"\d{1,5}", str(v))), None
                    )
                    for node_path, node in _walk(part):
                        arrays = {k: v for k, v in node.items() if isinstance(v, list) and not _NOTICE.match(k)}
                        call["lists"] += len(arrays)
                        call["data"] += sum(len(v) for v in arrays.values())
                        objects = {k: v for k, v in arrays.items() if v and isinstance(v[0], dict)}
                        for list_key, value in objects.items():
                            ids = {_row_id(row) for row in value}
                            universes[(name, f"{node_path}.{list_key}".lstrip("."))] |= {i for i in ids if i[0] != "#" and len(i) >= 4}
                        if "[]" in node_path or not arrays:
                            continue
                        for list_key, value in objects.items():
                            received[name][f"{node_path}.{list_key}".lstrip(".")] |= {_row_id(row) for row in value}
                        # Keep every list here: on a short last page the longest one may be another list.
                        more = _more_flag(node)
                        for list_key, value in arrays.items():
                            total = _total(node, list_key)
                            full_page = size is not None and size > 1 and len(value) == size
                            group = (name, f"{node_path}.{list_key}".lstrip("."), base)
                            if total is None and more is None and not full_page and group not in rows:
                                continue
                            state = rows.setdefault(group, _Rows())
                            state.ids.update(_row_id(row) for row in value)
                            state.total = total if total is not None else state.total
                            state.counts_page = state.counts_page and total == len(value)
                            state.more, state.last, state.page_size = more, len(value), size
                            state.pages += 1

            readable = is_script or "html" in mime or "json" in mime
            digest = hashlib.sha1(text.encode("utf-8", "replace")).hexdigest() if readable and text else ""
            if not digest or (digest in scanned and "html" not in mime):
                continue
            scanned.add(digest)
            source = url.path.rsplit("/", 1)[-1][:80] or url.path
            plain = _unescape(text)
            if "html" in mime:
                at = plain.find("ROOT_QUERY")
                if at >= 0:
                    for field in _CACHE_FIELD.findall(plain, at):
                        embedded_fields[field].add(final.path)
                        page["embedded"] = True
                if re.search(r'id="__NEXT_DATA__"|__NUXT__|__INITIAL_STATE__|__PRELOADED_STATE__', plain):
                    page["embedded"] = True
            if is_script or "html" in mime:
                for match in _AST_OP.finditer(plain):
                    field = _AST_FIELD.search(plain, match.end(), match.end() + 6000)
                    defined.setdefault(match.group(2), {"type": match.group(1), "field": field and field.group(1), "in": source})
                for match in _TEXT_OP.finditer(plain):
                    defined.setdefault(match.group(2), {"type": match.group(1), "field": match.group(3), "in": source})
            named_js.update(name.rsplit("/", 1)[-1] for name in _JS_FILE.findall(plain))
            for raw in _PATH_LITERAL.findall(plain):
                route = _normal_route(raw)
                if route and route[0] in hosts | {""}:
                    literals[route[1]].add(source)
            for raw in _REL_PAGE.findall(plain):
                route = _normal_route(raw)
                if route:
                    literals[route[1]].add(source)

    opened = {p["path"] for p in pages if p["status"] == "opened"} | {p["asked"] for p in pages if p["status"] == "opened"}
    called_paths = {name for kind, name in calls if kind == "endpoint"}
    page_roots = {path.split("/")[1] for path in opened if path.count("/") > 1}
    api_roots = {path.split("/")[1] for path in called_paths if path.count("/") > 1}

    items: list[dict[str, Any]] = []

    def add(kind: str, name: str, status: str, why: str = "", next_step: str = "", closed: bool = False, reason: str | None = None, **extra: Any) -> str:
        item: dict[str, Any] = {"kind": kind, "name": name, "status": status}
        if why:
            item["why"] = why
        reason = reason or next((text for pattern, text in skips if pattern.search(name) or pattern.search(f"{kind}:{name}")), None)
        if closed and status != "may_change_data":
            state = "closed"
        elif reason is not None:
            state, item["reason"] = "skipped", reason
        elif wanted is not None and not wanted.search(f"{name} {extra.get('about', '')}"):
            state = "out_of_focus"
        elif closed:
            state = "held_back"
        else:
            state = "not_checked" if status == "not_checked" else "open"
            if next_step:
                item["next"] = next_step
        item["state"] = state
        item.update({k: v for k, v in extra.items() if v and k != "about"})
        items.append(item)
        return state

    # Pages: a path is a page when a page or link shows it is one.
    shared = Counter(key for page in pages for key in page["calls"])
    many = max(3, int(len(pages) * 0.6))
    done: set[str] = set()
    for page in pages:
        name = page["asked"]
        if page["status"] == "sign_in":
            add("page", name, "sign_in", "the browser ended on a sign-in page, so this capture has no data", "sign in and capture it again")
        elif page["status"] == "redirected":
            add("page", name, "redirected", f"landed on {page['path']}", "check that this is the page you wanted")
        elif name not in done and len(pages) >= 3 and not page["embedded"] and all(shared[key] >= many for key in page["calls"]):
            add("page", name, "no_own_data", "only made the calls that most pages make", "the data may be in the page's HTML, or behind a control")
        elif name not in done:
            add("page", name, "opened", closed=True)
        done.add(name)
    for path, sources in sorted(literals.items()):
        if _seen_route(path, opened | done):
            continue
        root = path.split("/")[1]
        # Bundlers repeat a route behind a build prefix: /<bundle>/real/route.html
        inner = path[len(root) + 1:]
        if inner.count("/") > 1 and (inner in literals or _seen_route(inner, opened | done)):
            continue
        is_page = path in page_only or bool(_PAGE_EXT.search(path)) or (root in page_roots and root not in api_roots)
        is_endpoint = not is_page and (root in api_roots or re.match(r"/(?:api|rest|graphql|v\d+)\b", path) is not None)
        if is_page:
            if _MAY_CHANGE.search(path):
                add("page", path, "may_change_data", "not opened on purpose: its name suggests an action", closed=True, seen_in=sorted(sources)[:3])
            else:
                add("page", path, "never_opened", "named by the site, never opened", "open it", seen_in=sorted(sources)[:3])
        elif is_endpoint and not _seen_route(path, called_paths) and not any(seen.startswith(path.rstrip("/") + "/") for seen in called_paths):
            if _MAY_CHANGE.search(path):
                add("endpoint", path, "may_change_data", "in the code, never called; its name suggests an action or a file", closed=True, seen_in=sorted(sources)[:3])
            else:
                add("endpoint", path, "never_called", "in the code, never called", "find the page or control that calls it", seen_in=sorted(sources)[:3])

    # Operations and endpoints.
    for (kind, name), call in sorted(calls.items()):
        if call["good"] and call["lists"] and not call["data"]:
            add(kind, name, "empty", f"every list it returned was empty ({call['times']} calls)", "widen the dates or filters before you treat this as no data")
        elif call["good"]:
            add(kind, name, "called", closed=True)
        elif call["pending"]:
            add(kind, name, "unfinished", "no response had arrived when the capture stopped", "capture again with a longer --wait-ms or --wait-for-operation")
        else:
            add(kind, name, "failed", "; ".join(sorted(call["errors"]))[:300], "fix the cause and capture it again")
        if call["good"] and call["pending"]:
            add(kind, name, "partly_unfinished", f"{call['pending']} of {call['times']} calls had no response", "capture those again with a longer wait")
    for name, info in sorted(defined.items()):
        if ("operation", name) in calls:
            continue
        where = embedded_fields.get(info["field"] or "")
        if where:
            add("operation", name, "default_view_only", f"never called; its data is in the HTML of {sorted(where)[0]}, for that page's default filters only", "change the date or filter on that page so that it sends the request")
        elif info["type"] == "mutation" :
            add("operation", name, "may_change_data", "a mutation; listed, never called", closed=True, seen_in=[info["in"]])
        else:
            add("operation", name, "never_called", f"a {info['type']} in the code, never called", "find the page, tab, filter or button that calls it", seen_in=[info["in"]])

    # Lists: received rows against the server's own numbers.
    # A total next to several lists counts the longest one, judged over every call of the operation.
    weight: Counter[tuple[str, str]] = Counter()
    for (name, path, _base), state in rows.items():
        weight[(name, path)] += len(state.ids)
    owner: dict[tuple[str, str, str], str] = {}
    for name, path, base in rows:
        parent = (name, path.rpartition(".")[0], base)
        if parent not in owner or weight[(name, path)] > weight[(name, owner[parent])]:
            owner[parent] = path
    for (name, path, base), state in sorted(rows.items(), key=lambda item: item[0]):
        if owner[(name, path.rpartition(".")[0], base)] != path:
            continue
        unique = len(state.ids)
        if state.pages > 1 and state.counts_page and state.total is not None and unique > state.total:
            state.total = None  # It counts the rows of one page, not of the list.
        got = sum(state.ids.values())
        label = f"{name} {path}"
        repeat = f"; {got - unique} rows came twice" if got > unique else ""
        extra = {"rows": unique, "total": state.total, "arguments": json.loads(base)}
        if state.total is not None and unique < state.total:
            add("list", label, "short", f"{unique} different rows of {state.total}{repeat}", "fetch the other pages, then compare IDs, not row counts", **extra)
        elif state.total is not None and unique > state.total:
            add("list", label, "over_total", f"{unique} different rows, but the server says {state.total}{repeat}", "the list changed while you read it, or two lists were mixed: fetch it again in one go, then compare IDs", **extra)
        elif state.total is None and state.more:
            add("list", label, "more_pages", f"the last response says there is more after {unique} rows", "fetch the other pages", **extra)
        elif state.total is None and state.more is None and state.page_size and state.last == state.page_size:
            add("list", label, "full_page", f"exactly one full page ({state.last}) and no total, so it may be cut off", "ask for the next page or a larger one", **extra)
        else:
            add("list", label, "all_rows", closed=True, rows=unique, total=state.total)

    # Scope: called for one property while the site lists 45. One item per list, not per call.
    scopes: dict[tuple[tuple[str, str], frozenset[str]], list[str]] = defaultdict(list)
    for (kind, name), by_arg in sorted(arguments.items()):
        for arg, values in sorted(by_arg.items()):
            matches = [(len(ids), where, ids) for where, ids in universes.items() if where[0] != name and len(ids) > 1 and values <= ids]
            if not matches:
                continue
            size, where = max(match[:2] for match in matches)
            if len(values) < size and (wanted is None or wanted.search(name)):
                scopes[(where, frozenset(values))].append(name)
    for (where, values), names in sorted(scopes.items(), key=lambda pair: (pair[0][0], -len(pair[1]))):
        size = len(universes[where])
        names = sorted(set(names))
        add(
            "scope", f"{where[0]} {where[1]}", "partial_scope", f"{len(names)} calls used {len(values)} of the {size} IDs this list has",
            "repeat the ones you need for the other IDs, or say why these are enough", about=" ".join(names), calls=names,
        )

    # Datasets that should agree, whatever they call their IDs.
    gaps = links.compare(given)
    for gap in gaps:
        gap = dict(gap)
        add("datasets", gap.pop("name"), gap.pop("status"), gap.pop("why"), gap.pop("next"), about=" ".join([*gap.get("in", ()), *gap.get("not_in", ())]), **gap)
    for place, broken in sorted(links.unreadable.items()):
        add("files", place, "unreadable", f"{len(broken)} empty or broken file{'s' if len(broken) > 1 else ''}, so this data was not compared", "get them again", files=broken)
    for place in links.empty:
        add("files", place, "empty", "its files hold no values", "check the filter or the sign-in that produced them")

    # What this run has, by name: to compare with what was known before.
    main = {name: max(by_path, key=lambda path: (len(by_path[path]), path)) for name, by_path in received.items()}
    seen: known_before.Seen = {f"page:{page['asked']}": {} for page in pages if page["status"] == "opened"}
    for (kind, name), call in calls.items():
        if call["good"]:
            # An answer without any list has no number of rows; one with only empty lists has 0.
            count = len(received[name][main[name]]) if name in main else 0 if call["lists"] and not call["data"] else None
            seen[f"{kind}:{name}"] = {"rows": count, "fields": links.fields(source_of[name])}
    for source in links.from_files:
        seen[f"datasets:{source}"] = {"rows": links.size(source), "fields": links.fields(source)}
    for source, count in links.without_ids.items():
        seen[f"datasets:{source}"] = {"rows": count}

    outcomes = known_before.judge(wish, seen)
    for result in outcomes:
        if result["status"] not in ("found", "not_needed"):
            # Focus and skip cannot hide this: only the list itself says what is not needed.
            items.append({"kind": "expected", **result, "state": "open"})
    has_item = {(item["kind"], item["name"]) for item in items if item["state"] == "open"}
    accepted = []
    for key, status, why, next_step in known_before.losses(before, seen):
        kind, _, name = key.partition(":")
        if kind == "datasets" and links.ignored_source(name, given):
            accepted.append(key)
            continue
        if (status == "lost" and (kind, name) in has_item) or add(kind, name, status, why, next_step) != "skipped":
            continue
        accepted.append(key)

    # Would a missing row have shown? Only a total, another dataset or an expected number can tell.
    counted = {result["found_in"] for result in outcomes if result.get("counted")}
    with_total = {(name, path) for name, path, _base in rows}
    checks: list[dict[str, Any]] = []
    small = 0
    sources = {source_of[name]: ("operation" if ("operation", name) in calls else "endpoint", name) for name in main}
    for source in [*links.from_files, *links.without_ids, *sources]:
        if links.ignored_source(source, given):
            continue
        kind, name = sources.get(source, ("datasets", source))
        count = seen[f"{kind}:{name}"]["rows"] or 0
        if count < id_links.FEW_NAMED:
            small += count > 0 and f"{kind}:{name}" not in counted and (name, main.get(name)) not in with_total
            continue
        check: dict[str, Any] = {"dataset": source, "rows": count}
        others = sorted({other for family in links.families if source in family["datasets"] for other in family["datasets"]} - {source})
        if f"{kind}:{name}" in counted:
            check["checked_by"] = "the expected number of rows"
        elif kind != "datasets" and (name, main[name]) in with_total:
            check["checked_by"] = "the server's own total or page flags"
        elif not removal_test:
            check["checked_by"] = "IDs, without a removal test" if others else None
        else:
            result = links.removal_test(source, gaps, given) if source in links.sources else None
            if result:
                check["noticed"] = {how: f"{noticed} of {removed}" for how, (noticed, removed) in result.items()}
                check["compared_with"] = others
                check["checked_by"] = "IDs in other data" if all(noticed for noticed, _removed in result.values()) else None
                check["weak"] = any(2 * noticed < removed for noticed, removed in result.values())
            else:
                check["checked_by"] = None
        if not check["checked_by"]:
            if check.get("noticed"):
                told = " and ".join(f"{text} {how}" for how, text in check["noticed"].items())
                why = f"{count} rows; when rows were removed as a test, only this many were noticed: {told}"
            else:
                why = f"{count} rows, and nothing else tells whether that is all of them"
            state = add("datasets", source, "not_checked", why, "find the site's own total or a second source, then use an expected number of rows or a must_exist rule")
            check["state"] = state
        checks.append(check)

    unloaded = sorted(named_js - loaded_js)
    unopened = sum(len(names) for names in controls.values())
    blind = [
        "Routes and calls that only the server knows, or that another role or country sees, cannot appear in a capture.",
        "Filters and date ranges you did not try: a list that matches its total is only complete for its own arguments.",
        "Rows that every dataset lacks: only a source outside the site, such as a bank statement, can show those.",
    ]
    if not wish:
        blind.append("No expected list was given, so something that no capture or file mentions cannot show here.")
    if wish_changes:
        blind.append("The expected list differs from the one that the crawl kept: " + "; ".join(wish_changes) + ".")
    weak = [f"{check['dataset']} ({', '.join(f'{text} {how}' for how, text in check['noticed'].items())})" for check in checks if check["checked_by"] and check.get("weak")]
    if weak:
        blind.append(f"Weakly checked, because under half of the rows removed as a test were noticed: {'; '.join(weak[:8])}{f' and {len(weak) - 8} more' if len(weak) > 8 else ''}.")
    if small:
        blind.append(f"{small} lists or files with fewer than {id_links.FEW_NAMED} rows were not checked.")
    if not removal_test:
        blind.append("The removal test was off, so it is unknown whether the ID comparison would notice missing rows.")
    if links.files:
        blind.append("Plain data files are compared by ID only: their pages and totals are not checked.")
    if (links.filled or links.sources) and not any(len(family["datasets"]) > 1 for family in links.families):
        blind.append("No two datasets share enough IDs, so none was checked against another. A must_exist rule can compare them.")
    if links.unsure:
        blind.append(f"{len(links.unsure)} pairs of columns hold similar counting numbers under different names and were not compared; see unsure_links.")
    if links.families and links.unmatched:
        blind.append(f"{len(links.unmatched)} columns named like an ID match no other dataset, so nothing checked them; see unmatched_columns.")
    if links.unread_types:
        blind.append("Not read: " + ", ".join(f"{count} {kind}" for kind, count in links.unread_types.most_common(8)) + " files.")
    if links.left_out:
        blind.append("Left out as this toolkit's own or sign-in files: " + ", ".join(sorted(links.left_out)) + ".")
    if links.ignored:
        blind.append(f"{links.ignored} columns were ignored because of your rules.")
    if unloaded:
        blind.append(f"{len(unloaded)} scripts are named by the site and were never loaded; they may name more routes and calls.")
    if unopened:
        blind.append(f"{unopened} menus, tabs and similar controls were never opened.")
    if captures and not controls:
        blind.append("These captures have no list of page controls, so unopened menus and tabs are unknown.")
    if (captures or not links.filled) and not any(call["good"] for call in calls.values()) and not any(page["embedded"] for page in pages):
        # Nothing to compare is not the same as nothing missing. Focus and skip cannot hide this.
        items.append(
            {
                "kind": "capture", "name": "all captures", "status": "no_data_seen", "state": "open",
                "why": "no data call was answered and no page held data, so there is nothing to judge",
                "next": "check that the capture worked and that you are signed in",
            }
        )
    open_items = [item for item in items if item["state"] == "open"]
    held = [item for item in items if item["state"] == "held_back"]
    unchecked = [item for item in items if item["state"] == "not_checked"]
    return {
        "schema": SCHEMA,
        "paths": known_before.place(paths),
        "result": "open_items" if open_items else "held_back_items" if held else "not_checked" if unchecked else "no_known_gaps",
        "ok": not open_items and not held and not unchecked,
        "captures": len(captures),
        "data_files": links.files,
        "compared": f"{len(links.families)} kind{'' if len(links.families) == 1 else 's'} of ID across {len({s for f in links.families for s in f['datasets']})} datasets",
        "checked": f"{sum(bool(check['checked_by']) for check in checks)} of {len(checks)} datasets",
        "expected": {"line": known_before.count_line(outcomes), "blocked_by": known_before.blockers(outcomes)} if wish else None,
        "compared_with_earlier_run": previous is not None,
        "focus": focus,
        "open_count": len(open_items),
        "counts": {
            f"{kind}:{status}": count for (kind, status), count in sorted(Counter((i["kind"], i["status"]) for i in items).items())
        },
        "states": dict(Counter(item["state"] for item in items)),
        "open": open_items,
        "held_back": [f"{item['kind']}:{item['name']}" for item in held],
        "not_checked": sorted(unchecked, key=lambda item: -next(check["rows"] for check in checks if check["dataset"] == item["name"])),
        "blind_spots": blind,
        "unopened_controls": controls,
        "scripts_not_loaded": unloaded,
        "id_families": links.families,
        "unsure_links": links.unsure,
        "unmatched_columns": links.unmatched,
        "checks": checks,
        "expected_items": outcomes,
        "seen": known_before.best_of(before, seen, accepted),
        "items": items,
    }


def summarize(report: dict[str, Any], limit: int = 40) -> dict[str, Any]:
    """The part to read first; the full report is in coverage.json."""
    order = ["no_data_seen", "sign_in", "lost", "expected_missing", "expected_empty", "expected_short", "expected_more", "blocked", "fewer_rows", "emptier_fields", "unreadable", "rule_unmet", "rule_broken", "more_than_explained", "short", "over_total", "more_pages", "full_page", "disagree", "partial_ids", "unfinished", "partly_unfinished", "failed", "empty", "partial_scope"]
    ranked = sorted(report["open"], key=lambda item: order.index(item["status"]) if item["status"] in order else len(order))
    out = {key: report[key] for key in ("result", "ok", "captures", "data_files", "compared", "checked", "expected", "compared_with_earlier_run", "focus", "open_count", "counts", "states", "held_back", "blind_spots")}
    out["open"] = [{k: v for k, v in item.items() if k not in ("arguments", "state", "ids", "files", "in", "not_in")} for item in ranked[:limit]]
    out["not_checked"] = [f"{item['name']}: {item['why']}" for item in report["not_checked"][:limit]]
    if out["not_checked"]:
        out["not_checked_next"] = report["not_checked"][0]["next"]
        if len(report["not_checked"]) > limit:
            out["not_checked"].append(f"and {len(report['not_checked']) - limit} more")
    if any(item.get("ids") for item in ranked):
        out["ids"] = "The IDs themselves are only in the full report."
    if len(out["held_back"]) > limit:
        out["held_back"] = out["held_back"][:limit] + [f"and {len(report['held_back']) - limit} more"]
    if len(ranked) > limit:
        out["not_shown"] = len(ranked) - limit
    return out


def pages_to_open(report: dict[str, Any]) -> list[str]:
    """Unopened pages that look safe to load and have no unknown part."""
    return [
        item["name"]
        for item in report["open"]
        if item["kind"] == "page" and item["status"] == "never_opened" and not re.search(r"EXPR|[:*\[\]]", item["name"])
    ]
