#!/usr/bin/env python3
"""Redact credentials without destroying business codes.

The api-reverse-engineer extension's default redaction matches the substring
"code" and therefore corrupts ``currencyCode``, ``countryCode`` and
``propertyCountryCode``.  This module matches key boundaries instead.

Standalone, stdlib only.  Import the functions from another script or run:

    python3 redact.py capture.json [capture2.jsonl ...]
    python3 redact.py --url 'https://host/path?ses=abc&currencyCode=AUD'
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, quote, quote_plus, unquote, urlencode, urlsplit, urlunsplit

REDACTED = "[REDACTED]"

# Normalised key (lowercase, alphanumeric only) exact matches.  Keep this list
# deliberately boundary-based: "code" is sensitive, "currencycode" is not.
_SENSITIVE_EXACT = frozenset(
    {
        "auth",
        "authorization",
        "bearer",
        "clientsecret",
        "code",
        "cookie",
        "csrf",
        "csrftoken",
        "jwt",
        "passwd",
        "password",
        "proxyauthorization",
        "secret",
        "ses",
        "session",
        "sessionid",
        "setcookie",
        "sid",
        "token",
        "xsrf",
        "xsrftoken",
    }
)

# Suffixes that identify credentials without matching business codes such as
# currencyCode / countryCode / propertyCountryCode.
_SENSITIVE_SUFFIXES = (
    "accesstoken",
    "apikey",
    "authtoken",
    "bearer",
    "clientsecret",
    "csrftoken",
    "idtoken",
    "password",
    "passwd",
    "privatekey",
    "refreshtoken",
    "secret",
    "sessionid",
    "sessiontoken",
    "token",
    "xsrftoken",
)

_QUERY_NAMES = r"(?:ses|token|access_token|refresh_token|id_token|api_key|apikey|secret|password|passwd|code)"
_EMBEDDED_QUERY_RE = re.compile(r"([?&]" + _QUERY_NAMES + r"=)([^&#\s]+)", re.IGNORECASE)
# The same inside a URL that is itself a parameter: ...?back=https%3A%2F%2Fx%2F%3Fses%3Dabc
_ENCODED_QUERY_RE = re.compile(
    r"(%(?:25)*(?:3F|26)" + _QUERY_NAMES + r"%(?:25)*3D)((?:(?!%(?:25)*(?:26|23))[^&#\s\"'<>\\])+)", re.IGNORECASE
)


def _redact_query_values(text: str) -> str:
    text = _EMBEDDED_QUERY_RE.sub(r"\1" + REDACTED, text)
    return _ENCODED_QUERY_RE.sub(r"\1" + REDACTED, text)


def _norm_key(key: str) -> str:
    return re.sub(r"[^a-z0-9]", "", str(key).lower())


def is_sensitive_key(key: str) -> bool:
    """Return True when *key* names a credential, not a business code."""
    norm = _norm_key(key)
    if not norm:
        return False
    if norm in _SENSITIVE_EXACT:
        return True
    return any(norm.endswith(suffix) for suffix in _SENSITIVE_SUFFIXES)


def _redact_query_string(query: str) -> str:
    if not query:
        return query
    pairs = parse_qsl(query, keep_blank_values=True)
    redacted_pairs: list[tuple[str, str]] = []
    changed = False
    for key, value in pairs:
        if is_sensitive_key(key) and value != "":
            redacted_pairs.append((key, REDACTED))
            changed = True
        else:
            redacted_pairs.append((key, value))
    if not changed:
        return query
    encoded = urlencode(redacted_pairs, doseq=True)
    # Keep the placeholder readable instead of %5BREDACTED%5D.
    return encoded.replace("%5BREDACTED%5D", REDACTED)


def redact_url(url: str) -> str:
    """Redact credential query params and URL userinfo passwords."""
    if not isinstance(url, str) or not url:
        return url
    try:
        parts = urlsplit(url)
    except ValueError:
        return _redact_query_values(url)
    netloc = parts.netloc
    if "@" in netloc:
        userinfo, host = netloc.rsplit("@", 1)
        if ":" in userinfo:
            user, _password = userinfo.split(":", 1)
            netloc = f"{user}:{REDACTED}@{host}"
    query = _redact_query_string(parts.query)
    rebuilt = urlunsplit((parts.scheme, netloc, parts.path, query, parts.fragment))
    return _redact_query_values(rebuilt)


# A credential written as a literal in JavaScript or GraphQL, such as
# {'x-csrf-token': 'abc123'}, headers["x-csrf-token"] = "abc123" or
# setRequestHeader("x-csrf-token", "abc123").
_LITERAL_RE = re.compile(
    r"""(?<![\w$-])(\\*["'])?([A-Za-z_][\w.-]{1,60})(?(1)(?:\1\]?\s*[:=,])|\s*[:=])"""
    r"""\s*(\\*["'`])([^"'`\\\n]{6,4096})\3"""
)
_TAG_RE = re.compile(r"<(?:meta|input)\b[^<>]{1,4096}>", re.IGNORECASE)
_TAG_NAME_RE = re.compile(r"""\b(?:name|id|property)\s*=\s*\\*["']?([\w.:-]+)""", re.IGNORECASE)
_TAG_VALUE_RE = re.compile(r"""(\b(?:content|value)\s*=\s*)(\\*["'])(.+?)\2""", re.IGNORECASE)
_JWT_RE = re.compile(r"\beyJ[\w-]{8,}\.[\w-]{8,}\.[\w-]*")
_BEARER_RE = re.compile(r"\b(Bearer\s+)[\w.~+/=-]{8,}")


def _redact_literal(match: re.Match[str]) -> str:
    # A bare "code" is far more often a status than a credential in source.
    if _norm_key(match[2]) == "code" or not is_sensitive_key(match[2]):
        return match[0]
    start, end = match.start(4) - match.start(), match.end(4) - match.start()
    return match[0][:start] + REDACTED + match[0][end:]


def _redact_tag(match: re.Match[str]) -> str:
    tag = match[0]
    if not any(is_sensitive_key(name) for name in _TAG_NAME_RE.findall(tag)):
        return tag
    return _TAG_VALUE_RE.sub(lambda m: m[1] + m[2] + REDACTED + m[2], tag)


def _redact_embedded(text: str) -> str:
    text = _redact_query_values(text)
    text = _LITERAL_RE.sub(_redact_literal, text)
    text = _TAG_RE.sub(_redact_tag, text)
    text = _JWT_RE.sub(REDACTED, text)
    return _BEARER_RE.sub(r"\1" + REDACTED, text)


def redact_string(value: str) -> str:
    """Redact credentials embedded in a plain string or URL."""
    if not isinstance(value, str) or not value:
        return value
    if value.startswith("Bearer "):
        return "Bearer " + REDACTED
    if value.startswith(("http://", "https://")):
        return redact_url(value)
    return _redact_embedded(value)


def redact_obj(obj: Any) -> Any:
    """Return a deep copy of *obj* with credential keys/URLs redacted."""
    if isinstance(obj, dict):
        out: dict[Any, Any] = {}
        for key, value in obj.items():
            if is_sensitive_key(str(key)) and value not in (None, ""):
                out[key] = REDACTED
            elif isinstance(value, str):
                out[key] = redact_string(value)
            else:
                out[key] = redact_obj(value)
        return out
    if isinstance(obj, list):
        return [redact_obj(item) for item in obj]
    if isinstance(obj, tuple):
        return tuple(redact_obj(item) for item in obj)
    if isinstance(obj, str):
        return redact_string(obj)
    return obj


def redact_text(text: str) -> str:
    """Redact a JSON document, JSONL document, or raw text."""
    stripped = text.lstrip()
    if stripped.startswith(("{", "[")):
        try:
            return json.dumps(redact_obj(json.loads(text)), ensure_ascii=False)
        except json.JSONDecodeError:
            pass
    return _redact_embedded(text)


# A single word or a short number is more likely an ordinary value than a
# credential, and replacing it everywhere would damage unrelated data.
_PLAIN_VALUE_RE = re.compile(r"[a-z]+|[A-Z_]+|[A-Z][a-z]+|\d{1,7}")


def secret_values(obj: Any) -> set[str]:
    """Collect the credential values in a capture, HAR or storage state."""
    found: set[str] = set()

    def add(key: str, value: Any) -> None:
        if not isinstance(value, str):
            return
        value = re.sub(r"^(?:Bearer|Basic|Token)\s+", "", value.strip(), flags=re.IGNORECASE)
        norm = _norm_key(key)
        if value in ("", REDACTED):
            return
        shortest = 16 if norm == "code" else 4 if norm.endswith(("password", "passwd")) else 6
        if len(value) >= shortest and not _PLAIN_VALUE_RE.fullmatch(value):
            found.add(value)

    def add_cookies(header: str) -> None:
        # Set-Cookie headers of one response can be joined with newlines.
        for part in re.split(r"[;\n]", header):
            name, separator, value = part.partition("=")
            if separator and (is_sensitive_key(name) or len(value.strip()) >= 20):
                add(name, value)

    def add_pair(name: str, value: Any, *, private: bool = False) -> None:
        if name.lower() in ("cookie", "set-cookie") and isinstance(value, str):
            add_cookies(value)
        elif private or is_sensitive_key(name):
            add(name, value)

    def walk(value: Any) -> None:
        if isinstance(value, dict):
            if isinstance(value.get("name"), str):
                add_pair(value["name"], value.get("value"), private=value.get("httpOnly") is True)
            for key, item in value.items():
                add_pair(str(key), item)
                walk(item)
        elif isinstance(value, (list, tuple)):
            for item in value:
                walk(item)
        elif isinstance(value, str):
            if value.lstrip().startswith(("{", "[")):
                try:
                    walk(json.loads(value))
                except json.JSONDecodeError:
                    pass
                return
            query = value.partition("?")[2] if "://" in value[:16] else value
            if "=" in query and len(query) < 65536 and not re.search(r"\s", query):
                for name, item in parse_qsl(query):
                    add_pair(name, item)

    walk(obj)
    return found


def secret_pattern(values: set[str]) -> re.Pattern[str] | None:
    """Match the values as they are, URL-encoded or escaped in JSON."""
    variants: set[str] = set()
    for value in values:
        for form in (value, unquote(value)):
            variants.update({form, quote(form, safe=""), quote_plus(form), json.dumps(form)[1:-1]})
    variants = {item for item in variants if len(item) >= 4}
    if not variants:
        return None
    return re.compile("|".join(re.escape(item) for item in sorted(variants, key=len, reverse=True)))


def scrub(obj: Any, pattern: re.Pattern[str] | None) -> Any:
    """Replace known credential values wherever they occur in the strings of *obj*."""
    if pattern is None:
        return obj
    if isinstance(obj, dict):
        return {key: scrub(value, pattern) for key, value in obj.items()}
    if isinstance(obj, list):
        return [scrub(item, pattern) for item in obj]
    if isinstance(obj, str):
        return pattern.sub(REDACTED, obj)
    return obj


def _iter_input_records(path: Path) -> list[tuple[str, Any]]:
    text = path.read_text(encoding="utf-8", errors="replace")
    if path.suffix.lower() == ".jsonl":
        records: list[tuple[str, Any]] = []
        for line_no, line in enumerate(text.splitlines(), 1):
            if not line.strip():
                continue
            try:
                records.append((f"line {line_no}", json.loads(line)))
            except json.JSONDecodeError as exc:
                raise ValueError(f"{path}:{line_no}: invalid JSON: {exc}") from exc
        return records
    try:
        return [("document", json.loads(text))]
    except json.JSONDecodeError:
        return [("text", redact_text(text))]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Redact credentials; preserve business codes.")
    parser.add_argument("paths", nargs="*", type=Path, help="JSON or JSONL files")
    parser.add_argument("--url", help="Redact one URL and exit")
    parser.add_argument("--compact", action="store_true", help="Emit compact JSON")
    args = parser.parse_args(argv)

    if args.url:
        print(redact_url(args.url))
        return 0
    if not args.paths:
        parser.print_help(sys.stderr)
        return 2

    indent = None if args.compact else 2
    for path in args.paths:
        try:
            records = _iter_input_records(path)
        except (OSError, ValueError) as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 1
        if path.suffix.lower() == ".jsonl":
            for _label, record in records:
                print(json.dumps(redact_obj(record), ensure_ascii=False, separators=(",", ":")))
        else:
            for _label, record in records:
                print(json.dumps(redact_obj(record), ensure_ascii=False, indent=indent))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
