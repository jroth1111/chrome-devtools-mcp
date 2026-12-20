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
from urllib.parse import parse_qsl, quote, urlencode, urlsplit, urlunsplit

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

_EMBEDDED_QUERY_RE = re.compile(
    r"([?&](?:ses|token|access_token|refresh_token|id_token|api_key|apikey|"
    r"secret|password|passwd|code)=)([^&#\s]+)",
    re.IGNORECASE,
)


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
        return _EMBEDDED_QUERY_RE.sub(r"\1" + REDACTED, url)
    netloc = parts.netloc
    if "@" in netloc:
        userinfo, host = netloc.rsplit("@", 1)
        if ":" in userinfo:
            user, _password = userinfo.split(":", 1)
            netloc = f"{user}:{REDACTED}@{host}"
    query = _redact_query_string(parts.query)
    rebuilt = urlunsplit((parts.scheme, netloc, parts.path, query, parts.fragment))
    return _EMBEDDED_QUERY_RE.sub(r"\1" + REDACTED, rebuilt)


def redact_string(value: str) -> str:
    """Redact credentials embedded in a plain string or URL."""
    if not isinstance(value, str) or not value:
        return value
    if value.startswith("Bearer "):
        return "Bearer " + REDACTED
    if value.startswith(("http://", "https://")):
        return redact_url(value)
    return _EMBEDDED_QUERY_RE.sub(r"\1" + REDACTED, value)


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
    return _EMBEDDED_QUERY_RE.sub(r"\1" + REDACTED, text)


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
