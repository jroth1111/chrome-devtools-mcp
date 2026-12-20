#!/usr/bin/env python3
"""Infer a deterministic GraphQL SDL skeleton from captured operations.

Stdlib-only counterpart to spectral's LLM-free GraphQL analyzer.  It parses
GraphQL query documents from HAR/JSONL/ghostwire/mcp-chrome/ARE captures,
pairs each operation with its response data, and merges field selections with
observed response value types.

Usage:
  python3 graphql_sdl.py bookings.har payments.har --out schema.graphql
  python3 graphql_sdl.py bookings.har --operation searchReservations --summary
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable

try:  # executed as a script
    from extract_network import Capture, CaptureError, load_captures
except ImportError:  # imported as a package
    from .extract_network import Capture, CaptureError, load_captures  # type: ignore

BUILTIN_SCALARS = frozenset({"String", "Int", "Float", "Boolean", "ID", "JSON"})
ROOT_TYPES = {"query": "Query", "mutation": "Mutation", "subscription": "Subscription"}
OPERATION_KEYWORDS = frozenset(ROOT_TYPES)
_PUNCT = frozenset("!$&():=@[]{}|")


class GraphQLParseError(ValueError):
    """Raised for malformed GraphQL syntax."""


@dataclass(frozen=True)
class Token:
    kind: str
    value: str
    pos: int


@dataclass
class VariableRef:
    name: str


@dataclass
class FieldNode:
    name: str
    alias: str | None
    args: dict[str, Any]
    directives: list[Any]
    selections: list[Any] | None


@dataclass
class FragmentSpread:
    name: str
    directives: list[Any] = field(default_factory=list)


@dataclass
class InlineFragment:
    type_condition: str | None
    selections: list[Any]
    directives: list[Any] = field(default_factory=list)


@dataclass
class FragmentDef:
    name: str
    type_condition: str
    selections: list[Any]


@dataclass
class VariableDef:
    name: str
    type_ref: str
    default: Any = None


@dataclass
class OperationDef:
    kind: str
    name: str | None
    variables: dict[str, VariableDef]
    selections: list[Any]


@dataclass
class Document:
    operations: list[OperationDef]
    fragments: dict[str, FragmentDef]


def _tokenize(text: str) -> list[Token]:
    tokens: list[Token] = []
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if ch in " \t\r\n,":
            i += 1
            continue
        if ch == "#":
            while i < n and text[i] not in "\r\n":
                i += 1
            continue
        if text.startswith("...", i):
            tokens.append(Token("PUNCT", "...", i))
            i += 3
            continue
        if ch == '"':
            start = i
            if text.startswith('"""', i):
                i += 3
                end = text.find('"""', i)
                if end == -1:
                    raise GraphQLParseError(f"unterminated block string at {start}")
                tokens.append(Token("STRING", text[i:end], start))
                i = end + 3
                continue
            i += 1
            chars: list[str] = []
            while i < n:
                c = text[i]
                if c == '"':
                    i += 1
                    break
                if c == "\\":
                    i += 1
                    if i >= n:
                        raise GraphQLParseError(f"unterminated string escape at {start}")
                    esc = text[i]
                    mapping = {'"': '"', "\\": "\\", "/": "/", "b": "\b", "f": "\f", "n": "\n", "r": "\r", "t": "\t"}
                    if esc in mapping:
                        chars.append(mapping[esc])
                        i += 1
                    elif esc == "u":
                        hex_digits = text[i + 1 : i + 5]
                        if len(hex_digits) != 4 or not re.fullmatch(r"[0-9a-fA-F]{4}", hex_digits):
                            raise GraphQLParseError(f"bad unicode escape at {i}")
                        chars.append(chr(int(hex_digits, 16)))
                        i += 5
                    else:
                        chars.append(esc)
                        i += 1
                else:
                    chars.append(c)
                    i += 1
            else:
                raise GraphQLParseError(f"unterminated string at {start}")
            tokens.append(Token("STRING", "".join(chars), start))
            continue
        if ch.isdigit() or (ch == "-" and i + 1 < n and text[i + 1].isdigit()):
            start = i
            i += 1
            while i < n and (text[i].isdigit() or text[i] in ".eE+-"):
                i += 1
            tokens.append(Token("NUMBER", text[start:i], start))
            continue
        if ch.isalpha() or ch == "_":
            start = i
            i += 1
            while i < n and (text[i].isalnum() or text[i] == "_"):
                i += 1
            tokens.append(Token("NAME", text[start:i], start))
            continue
        if ch in _PUNCT:
            tokens.append(Token("PUNCT", ch, i))
            i += 1
            continue
        raise GraphQLParseError(f"unexpected character {ch!r} at {i}")
    tokens.append(Token("EOF", "", n))
    return tokens


class _Parser:
    def __init__(self, text: str):
        self.tokens = _tokenize(text)
        self.pos = 0

    def peek(self) -> Token:
        return self.tokens[self.pos]

    def next(self) -> Token:
        token = self.tokens[self.pos]
        self.pos += 1
        return token

    def match(self, kind: str, value: str | None = None) -> bool:
        token = self.peek()
        return token.kind == kind and (value is None or token.value == value)

    def expect(self, kind: str, value: str | None = None) -> Token:
        token = self.peek()
        if token.kind != kind or (value is not None and token.value != value):
            wanted = value if value is not None else kind
            raise GraphQLParseError(f"expected {wanted!r}, got {token.value!r} at {token.pos}")
        self.pos += 1
        return token

    def parse_document(self) -> Document:
        operations: list[OperationDef] = []
        fragments: dict[str, FragmentDef] = {}
        while not self.match("EOF"):
            token = self.peek()
            if token.kind == "PUNCT" and token.value == "{":
                operations.append(self.parse_operation("query", shorthand=True))
            elif token.kind == "NAME" and token.value == "fragment":
                fragment = self.parse_fragment()
                fragments[fragment.name] = fragment
            elif token.kind == "NAME" and token.value in OPERATION_KEYWORDS:
                operations.append(self.parse_operation())
            else:
                raise GraphQLParseError(f"unexpected token {token.value!r} at {token.pos}")
        if not operations and not fragments:
            raise GraphQLParseError("empty GraphQL document")
        return Document(operations=operations, fragments=fragments)

    def parse_operation(self, kind: str | None = None, shorthand: bool = False) -> OperationDef:
        if shorthand:
            selections = self.parse_selection_set()
            return OperationDef(kind="query", name=None, variables={}, selections=selections)
        assert kind is None
        kind_token = self.expect("NAME")
        if kind_token.value not in OPERATION_KEYWORDS:
            raise GraphQLParseError(f"expected operation kind, got {kind_token.value!r}")
        kind = kind_token.value
        name: str | None = None
        if self.match("NAME"):
            name = self.next().value
        variables = self.parse_variable_definitions() if self.match("PUNCT", "(") else {}
        self.parse_directives()
        selections = self.parse_selection_set()
        return OperationDef(kind=kind, name=name, variables=variables, selections=selections)

    def parse_fragment(self) -> FragmentDef:
        self.expect("NAME", "fragment")
        name = self.expect("NAME").value
        self.expect("NAME", "on")
        type_condition = self.expect("NAME").value
        self.parse_directives()
        selections = self.parse_selection_set()
        return FragmentDef(name=name, type_condition=type_condition, selections=selections)

    def parse_variable_definitions(self) -> dict[str, VariableDef]:
        self.expect("PUNCT", "(")
        variables: dict[str, VariableDef] = {}
        while not self.match("PUNCT", ")"):
            if self.match("EOF"):
                raise GraphQLParseError("unterminated variable definitions")
            self.expect("PUNCT", "$")
            name = self.expect("NAME").value
            self.expect("PUNCT", ":")
            type_ref = self.parse_type_ref()
            default = None
            if self.match("PUNCT", "="):
                self.next()
                default = self.parse_value()
            self.parse_directives()
            variables[name] = VariableDef(name=name, type_ref=type_ref, default=default)
        self.expect("PUNCT", ")")
        return variables

    def parse_type_ref(self) -> str:
        if self.match("PUNCT", "["):
            self.next()
            inner = self.parse_type_ref()
            self.expect("PUNCT", "]")
            result = f"[{inner}]"
        else:
            result = self.expect("NAME").value
        if self.match("PUNCT", "!"):
            self.next()
            result += "!"
        return result

    def parse_directives(self) -> list[Any]:
        directives: list[Any] = []
        while self.match("PUNCT", "@"):
            self.next()
            name = self.expect("NAME").value
            args = self.parse_arguments() if self.match("PUNCT", "(") else {}
            directives.append((name, args))
        return directives

    def parse_arguments(self) -> dict[str, Any]:
        self.expect("PUNCT", "(")
        args: dict[str, Any] = {}
        while not self.match("PUNCT", ")"):
            if self.match("EOF"):
                raise GraphQLParseError("unterminated arguments")
            name = self.expect("NAME").value
            self.expect("PUNCT", ":")
            args[name] = self.parse_value()
        self.expect("PUNCT", ")")
        return args

    def parse_value(self) -> Any:
        token = self.peek()
        if token.kind == "PUNCT" and token.value == "$":
            self.next()
            return VariableRef(self.expect("NAME").value)
        if token.kind == "STRING":
            self.next()
            return token.value
        if token.kind == "NUMBER":
            self.next()
            if any(c in token.value for c in ".eE"):
                try:
                    return float(token.value)
                except ValueError:
                    return token.value
            try:
                return int(token.value)
            except ValueError:
                return token.value
        if token.kind == "NAME":
            self.next()
            if token.value == "true":
                return True
            if token.value == "false":
                return False
            if token.value == "null":
                return None
            return token.value
        if token.kind == "PUNCT" and token.value == "[":
            self.next()
            values: list[Any] = []
            while not self.match("PUNCT", "]"):
                if self.match("EOF"):
                    raise GraphQLParseError("unterminated list value")
                values.append(self.parse_value())
            self.expect("PUNCT", "]")
            return values
        if token.kind == "PUNCT" and token.value == "{":
            self.next()
            obj: dict[str, Any] = {}
            while not self.match("PUNCT", "}"):
                if self.match("EOF"):
                    raise GraphQLParseError("unterminated object value")
                key = self.expect("NAME").value
                self.expect("PUNCT", ":")
                obj[key] = self.parse_value()
            self.expect("PUNCT", "}")
            return obj
        raise GraphQLParseError(f"unexpected value token {token.value!r} at {token.pos}")

    def parse_selection_set(self) -> list[Any]:
        self.expect("PUNCT", "{")
        selections: list[Any] = []
        while not self.match("PUNCT", "}"):
            if self.match("EOF"):
                raise GraphQLParseError("unterminated selection set")
            selections.append(self.parse_selection())
        self.expect("PUNCT", "}")
        if not selections:
            raise GraphQLParseError("empty selection set")
        return selections

    def parse_selection(self) -> Any:
        if self.match("PUNCT", "..."):
            self.next()
            if self.match("NAME", "on"):
                self.next()
                type_condition = self.expect("NAME").value
                directives = self.parse_directives()
                return InlineFragment(type_condition=type_condition, selections=self.parse_selection_set(), directives=directives)
            if self.match("NAME"):
                name = self.next().value
                directives = self.parse_directives()
                return FragmentSpread(name=name, directives=directives)
            directives = self.parse_directives()
            return InlineFragment(type_condition=None, selections=self.parse_selection_set(), directives=directives)
        first = self.expect("NAME").value
        alias: str | None = None
        if self.match("PUNCT", ":"):
            self.next()
            alias = first
            name = self.expect("NAME").value
        else:
            name = first
        args = self.parse_arguments() if self.match("PUNCT", "(") else {}
        directives = self.parse_directives()
        selections = self.parse_selection_set() if self.match("PUNCT", "{") else None
        return FieldNode(name=name, alias=alias, args=args, directives=directives, selections=selections)


def parse_graphql(text: str) -> Document:
    if not isinstance(text, str) or not text.strip():
        raise GraphQLParseError("empty GraphQL document")
    return _Parser(text).parse_document()


def _resolve_fields(
    selections: list[Any],
    fragments: dict[str, FragmentDef],
    seen: frozenset[str] = frozenset(),
) -> list[FieldNode]:
    fields: list[FieldNode] = []
    for selection in selections:
        if isinstance(selection, FieldNode):
            fields.append(selection)
        elif isinstance(selection, FragmentSpread):
            if selection.name in seen:
                continue
            fragment = fragments.get(selection.name)
            if fragment is not None:
                fields.extend(_resolve_fields(fragment.selections, fragments, seen | {selection.name}))
        elif isinstance(selection, InlineFragment):
            fields.extend(_resolve_fields(selection.selections, fragments, seen))
    return fields


def _merge_field_nodes(fields: list[FieldNode]) -> list[FieldNode]:
    merged: dict[str, FieldNode] = {}
    order: list[str] = []
    for node in fields:
        if node.name not in merged:
            merged[node.name] = FieldNode(
                name=node.name,
                alias=node.alias,
                args=dict(node.args),
                directives=list(node.directives),
                selections=list(node.selections) if node.selections is not None else None,
            )
            order.append(node.name)
        else:
            existing = merged[node.name]
            for key, value in node.args.items():
                existing.args.setdefault(key, value)
            if node.selections is not None:
                if existing.selections is None:
                    existing.selections = list(node.selections)
                else:
                    existing.selections.extend(node.selections)
    return [merged[name] for name in order]


def _pascal(name: str) -> str:
    parts = [part for part in re.split(r"[^A-Za-z0-9]+", name) if part]
    if not parts:
        return "Anonymous"
    result = "".join(part[:1].upper() + part[1:] for part in parts)
    if not result[0].isalpha():
        result = "T" + result
    return result


@dataclass
class FieldDef:
    name: str
    args: dict[str, str] = field(default_factory=dict)
    type_str: str = "JSON"


@dataclass
class TypeDef:
    name: str
    fields: dict[str, FieldDef] = field(default_factory=dict)


class SchemaBuilder:
    def __init__(self) -> None:
        self.types: dict[str, TypeDef] = {}
        self.root_fields: dict[str, dict[str, FieldDef]] = {"Query": {}, "Mutation": {}, "Subscription": {}}
        self.path_to_type: dict[tuple[str, ...], str] = {}
        self.type_paths: dict[str, tuple[str, ...]] = {}
        self.scalars_used: set[str] = set()
        self.operations: list[dict[str, Any]] = []

    def _reserve_type_name(self, candidate: str, path: tuple[str, ...]) -> str:
        candidate = _pascal(candidate)
        if candidate in BUILTIN_SCALARS or candidate in ROOT_TYPES.values():
            candidate += "Type"
        if candidate in self.type_paths and self.type_paths[candidate] != path:
            if len(path) >= 2:
                parent = self.type_paths.get(self.path_to_type.get(path[:-1], ""), "")
                prefix = _pascal(parent) if parent else _pascal(path[-2])
                candidate = prefix + candidate
            counter = 2
            base = candidate
            while candidate in self.type_paths and self.type_paths[candidate] != path:
                candidate = f"{base}{counter}"
                counter += 1
        self.type_paths[candidate] = path
        self.path_to_type[path] = candidate
        self.types.setdefault(candidate, TypeDef(candidate))
        return candidate

    def _object_type_for(
        self,
        path: tuple[str, ...],
        field_name: str,
        value: Any,
        parent_type: str,
    ) -> str:
        if path in self.path_to_type:
            return self.path_to_type[path]
        if isinstance(value, dict):
            typename = value.get("__typename")
            if isinstance(typename, str) and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", typename):
                candidate = _pascal(typename)
                if candidate not in self.type_paths or self.type_paths[candidate] == path:
                    self.type_paths[candidate] = path
                    self.path_to_type[path] = candidate
                    self.types.setdefault(candidate, TypeDef(candidate))
                    return candidate
        candidate = _pascal(field_name)
        if candidate in self.type_paths and self.type_paths[candidate] != path:
            candidate = _pascal(parent_type) + candidate
        return self._reserve_type_name(candidate, path)

    def _scalar_type(self, value: Any) -> str:
        if isinstance(value, bool):
            self.scalars_used.add("Boolean")
            return "Boolean"
        if isinstance(value, int):
            self.scalars_used.add("Int")
            return "Int"
        if isinstance(value, float):
            self.scalars_used.add("Float")
            return "Float"
        if isinstance(value, str):
            self.scalars_used.add("String")
            return "String"
        self.scalars_used.add("JSON")
        return "JSON"

    def _value_type(self, value: Any) -> str:
        if isinstance(value, list):
            first = next((item for item in value if item is not None), None)
            if first is None:
                self.scalars_used.add("JSON")
                return "[JSON]"
            inner = self._value_type(first)
            return f"[{inner}]"
        if isinstance(value, dict):
            self.scalars_used.add("JSON")
            return "JSON"
        if value is None:
            self.scalars_used.add("JSON")
            return "JSON"
        return self._scalar_type(value)

    def _arg_type(self, value: Any, variables: dict[str, VariableDef]) -> str:
        if isinstance(value, VariableRef):
            var = variables.get(value.name)
            return var.type_ref if var is not None else "JSON"
        if isinstance(value, list):
            first = value[0] if value else None
            inner = self._arg_type(first, variables) if first is not None else "JSON"
            return f"[{inner}]"
        if isinstance(value, dict):
            return "JSON"
        if value is None:
            return "JSON"
        return self._scalar_type(value)

    @staticmethod
    def _merge_field(container: dict[str, FieldDef], incoming: FieldDef) -> None:
        existing = container.get(incoming.name)
        if existing is None:
            container[incoming.name] = incoming
            return
        for key, value in incoming.args.items():
            existing.args.setdefault(key, value)
        if existing.type_str == "JSON" and incoming.type_str != "JSON":
            existing.type_str = incoming.type_str

    def _process_selections(
        self,
        parent_type: str,
        container: dict[str, FieldDef],
        selections: list[Any],
        response_value: Any,
        fragments: dict[str, FragmentDef],
        variables: dict[str, VariableDef],
        path: tuple[str, ...],
    ) -> None:
        if isinstance(response_value, list):
            response_value = next((item for item in response_value if isinstance(item, dict)), None)
        response_dict = response_value if isinstance(response_value, dict) else {}
        fields = _merge_field_nodes(_resolve_fields(selections, fragments))
        for node in fields:
            if node.name == "__typename":
                continue
            value = response_dict.get(node.alias or node.name) if response_dict else None
            args = {name: self._arg_type(arg_value, variables) for name, arg_value in node.args.items()}
            if node.selections is not None:
                child_path = path + (node.name,)
                child_type = self._object_type_for(child_path, node.name, value, parent_type)
                if isinstance(value, list):
                    element = next((item for item in value if isinstance(item, dict)), None)
                    self._process_selections(child_type, self.types[child_type].fields, node.selections, element or {}, fragments, variables, child_path)
                    field_type = f"[{child_type}]"
                else:
                    self._process_selections(child_type, self.types[child_type].fields, node.selections, value or {}, fragments, variables, child_path)
                    field_type = child_type
            else:
                field_type = self._value_type(value)
            self._merge_field(container, FieldDef(name=node.name, args=args, type_str=field_type))

    def add_operation(
        self,
        document: Document,
        operation: OperationDef,
        response_data: Any,
    ) -> None:
        root_type = ROOT_TYPES[operation.kind]
        response_dict = response_data if isinstance(response_data, dict) else {}
        fields = _merge_field_nodes(_resolve_fields(operation.selections, document.fragments))
        for node in fields:
            if node.name == "__typename":
                continue
            value = response_dict.get(node.alias or node.name) if response_dict else None
            args = {name: self._arg_type(arg_value, operation.variables) for name, arg_value in node.args.items()}
            if node.selections is not None:
                child_path = (node.name,)
                child_type = self._object_type_for(child_path, node.name, value, root_type)
                if isinstance(value, list):
                    element = next((item for item in value if isinstance(item, dict)), None)
                    self._process_selections(child_type, self.types[child_type].fields, node.selections, element or {}, document.fragments, operation.variables, child_path)
                    field_type = f"[{child_type}]"
                else:
                    self._process_selections(child_type, self.types[child_type].fields, node.selections, value or {}, document.fragments, operation.variables, child_path)
                    field_type = child_type
            else:
                field_type = self._value_type(value)
            self._merge_field(self.root_fields[root_type], FieldDef(name=node.name, args=args, type_str=field_type))
        self.operations.append({"kind": operation.kind, "name": operation.name})

    def render(self) -> str:
        lines: list[str] = []
        used = set(self.scalars_used) | {"JSON"}
        for scalar in sorted(used):
            if scalar not in BUILTIN_SCALARS:
                lines.append(f"scalar {scalar}")
        if lines:
            lines.append("")
        for root_name in ("Query", "Mutation", "Subscription"):
            fields = self.root_fields[root_name]
            if not fields:
                continue
            lines.append(f"type {root_name} {{")
            for field_def in sorted(fields.values(), key=lambda item: item.name):
                lines.append("  " + _format_field(field_def))
            lines.append("}")
            lines.append("")
        for type_name in sorted(self.types):
            type_def = self.types[type_name]
            if not type_def.fields:
                continue
            lines.append(f"type {type_name} {{")
            for field_def in sorted(type_def.fields.values(), key=lambda item: item.name):
                lines.append("  " + _format_field(field_def))
            lines.append("}")
            lines.append("")
        return "\n".join(lines).rstrip() + "\n"


def _format_field(field_def: FieldDef) -> str:
    if field_def.args:
        args = ", ".join(f"{name}: {type_str}" for name, type_str in sorted(field_def.args.items()))
        return f"{field_def.name}({args}): {field_def.type_str}"
    return f"{field_def.name}: {field_def.type_str}"


def build_sdl(captures: Iterable[Capture], *, operation_filter: str | None = None) -> tuple[str, dict[str, Any]]:
    builder = SchemaBuilder()
    errors: list[dict[str, Any]] = []
    query_count = 0
    for capture in captures:
        request_json = capture.request_json if isinstance(capture.request_json, dict) else None
        query_text = request_json.get("query") if request_json else None
        if not isinstance(query_text, str) or not query_text.strip():
            continue
        try:
            document = parse_graphql(query_text)
        except GraphQLParseError as exc:
            errors.append({"source": capture.source, "source_index": capture.index, "error": str(exc)})
            continue
        response_data: Any = None
        if isinstance(capture.response_json, dict):
            response_data = capture.response_json.get("data")
            if response_data is None and "data" not in capture.response_json:
                response_data = capture.response_json
        operations = document.operations
        if operation_filter:
            operations = [op for op in operations if op.name == operation_filter]
        for operation in operations:
            builder.add_operation(document, operation, response_data)
            query_count += 1
    sdl = builder.render()
    summary = {
        "ok": query_count > 0,
        "query_count": query_count,
        "operations": builder.operations,
        "types": sorted([*builder.root_fields, *builder.types]),
        "errors": errors,
        "sdl_bytes": len(sdl.encode("utf-8")),
    }
    return sdl, summary


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Infer GraphQL SDL from captured operations.")
    parser.add_argument("paths", nargs="+", type=Path, help="HAR, JSONL, ghostwire/mcp-chrome JSON, or .graphql files")
    parser.add_argument("--operation", help="Only include this operation name")
    parser.add_argument("--out", type=Path, help="Write SDL to this file")
    parser.add_argument("--summary", action="store_true", help="Print JSON summary instead of SDL")
    args = parser.parse_args(argv)

    captures: list[Capture] = []
    for path in args.paths:
        try:
            captures.extend(load_captures(path))
        except CaptureError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 2
    sdl, summary = build_sdl(captures, operation_filter=args.operation)
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(sdl, encoding="utf-8")
        summary["out"] = str(args.out)
    if args.summary or args.out:
        print(json.dumps(summary, ensure_ascii=False, indent=2))
    else:
        sys.stdout.write(sdl)
    return 0 if summary["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
