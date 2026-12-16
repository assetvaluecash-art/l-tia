"""GraphQL schema adapter: a GraphQL schema declares operations the way an OpenAPI document does.

What is read (no external dependency; nothing is fetched or executed):

* SDL schema files (``.graphql``, ``.graphqls``, ``.gql``) with a tolerant tokenizer / parser: ``#`` comments, triple-quoted block strings and
  descriptions, directives (``@deprecated(reason: ...)``), ``extend type``, ``schema { query: Q mutation: M }`` root renames,
  interfaces, unions, enums, input types, scalars, directive definitions, lists ``[T!]!``, non-null ``!`` and default values. A
  definition that does not parse is reported (``route_unknowns`` kind ``graphql_parse``) and the reader resumes at the next definition.
* Introspection results (``{"data": {"__schema": ...}}`` or ``{"__schema": ...}``) in ``*.json`` files, recognised by content and mapped
  to the same model.

What is extracted:

* One ``Endpoint`` per root field (``Query.user``): method ``QUERY`` / ``MUTATION`` / ``SUBSCRIPTION``, path ``/graphql/<Root>.<field>``
  (the root type as the schema names it), ``source="openapi"`` (TIA's convention for an operation declared by a specification only),
  handler ``graphql:<Root>.<field>``. Arguments are parameters with ``"in": "query"``: GraphQL has no path / header / body split, an
  argument is a named input of the operation like a query parameter, and ``query`` is the location the rest of TIA (drift, endpoint card,
  test design) already treats as "named optional-or-required input". Input object types used by arguments are the request schemas;
  the named return type is the response schema.
* Object, input and interface types (roots excluded) as ``Schema`` records; enums in ``RepoExtract.enums``.

``link_graphql`` (assembly) links a root field to its resolver function when exactly one candidate exists (graphene, Strawberry, Ariadne,
Spring for GraphQL / DGS / graphql-java-kickstart, gqlgen, Apollo / NestJS / type-graphql), like
``extract_python.operation_handlers`` does for OpenAPI operations: several candidates are listed in ``route_unknowns``, never guessed.
"""
from __future__ import annotations

import dataclasses
import json
import posixpath
import re
from typing import Optional

from . import EXTRACTOR_VERSION
from .models import Endpoint, RepoExtract, Schema, normalize_path

SDL_EXT = (".graphql", ".graphqls", ".gql")
MAX_BYTES = 5 * 1024 * 1024
MAX_TOKENS = 1_000_000
MAX_DEPTH = 64                       # nesting of list types, values and selection sets
SNIFF_BYTES = 4096
MAX_SUMMARY, MAX_DESCRIPTION = 300, 2000
BUILTIN_SCALARS = {"String", "Int", "Float", "Boolean", "ID"}
DEFAULT_ROOTS = {"query": "Query", "mutation": "Mutation", "subscription": "Subscription"}
METHOD_OF = {"query": "QUERY", "mutation": "MUTATION", "subscription": "SUBSCRIPTION"}
SDL_KEYWORDS = {"schema", "type", "interface", "input", "enum", "union", "scalar", "directive", "extend"}
OPERATION_KEYWORDS = {"query", "mutation", "subscription", "fragment"}
TOP_KEYWORDS = SDL_KEYWORDS | OPERATION_KEYWORDS
_PUNCT = set("{}()[]:=!@|&$")
_OPEN, _CLOSE = set("{(["), set("})]")
_NUMBER = re.compile(r"-?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?")
_NAME = re.compile(r"[_A-Za-z][_0-9A-Za-z]*")
_INTROSPECTION = re.compile(r'"__schema"\s*:')


class GraphQLError(ValueError):
    """A definition that does not parse (the reader resumes at the next one)."""


# ---- tokenizer ------------------------------------------------------------------------------------------------------------------------

def _block_string(raw: str) -> str:
    """GraphQL block string value: common indentation of the lines after the first removed, blank first / last lines dropped."""
    lines = raw.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    indents = [len(ln) - len(ln.lstrip(" \t")) for ln in lines[1:] if ln.strip()]
    common = min(indents) if indents else 0
    lines = lines[:1] + [ln[common:] for ln in lines[1:]]
    while lines and not lines[0].strip():
        lines.pop(0)
    while lines and not lines[-1].strip():
        lines.pop()
    return "\n".join(lines)


_ESCAPES = {'"': '"', "\\": "\\", "/": "/", "b": "\b", "f": "\f", "n": "\n", "r": "\r", "t": "\t"}


def _string_value(raw: str) -> str:
    out, i = [], 0
    while i < len(raw):
        c = raw[i]
        if c == "\\" and i + 1 < len(raw):
            e = raw[i + 1]
            if e == "u" and re.fullmatch(r"[0-9A-Fa-f]{4}", raw[i + 2:i + 6] or ""):
                out.append(chr(int(raw[i + 2:i + 6], 16)))
                i += 6
                continue
            out.append(_ESCAPES.get(e, e))
            i += 2
            continue
        out.append(c)
        i += 1
    return "".join(out)


def _tokenize(text: str) -> list:
    """-> [(kind, value, line, depth)]: kind name | punct | string | number | spread; depth = brackets ({ ( [) open before the token
    (an opening bracket carries the depth outside it, a closing one too). Commas are insignificant in GraphQL and dropped."""
    toks: list = []
    stack: list = []
    i, n, line, depth = 0, len(text), 1, 0
    while i < n:
        if len(toks) > MAX_TOKENS:
            raise GraphQLError(f"more than {MAX_TOKENS} tokens")
        c = text[i]
        if c == "\n":
            line += 1
            i += 1
        elif c in " \t\r,﻿":
            i += 1
        elif c == "#":
            j = text.find("\n", i)
            i = n if j < 0 else j
        elif c == '"':
            if text.startswith('"""', i):
                j, parts = i + 3, []
                while True:
                    k = text.find('"""', j)
                    if k < 0:                                   # unterminated: the rest of the file is the string
                        parts.append(text[j:])
                        k = n - 3
                        break
                    if text[k - 1] == "\\":                     # \""" is an escaped triple quote
                        parts.append(text[j:k - 1] + '"""')
                        j = k + 3
                        continue
                    parts.append(text[j:k])
                    break
                toks.append(("string", _block_string("".join(parts)), line, depth))
                end = min(n, k + 3)
                line += text.count("\n", i, end)
                i = end
            else:
                j = i + 1
                while j < n and text[j] not in '"\n':
                    j += 2 if text[j] == "\\" else 1
                toks.append(("string", _string_value(text[i + 1:min(j, n)]), line, depth))
                i = j + 1 if j < n and text[j] == '"' else j
        elif c.isalpha() or c == "_":
            m = _NAME.match(text, i)
            toks.append(("name", m.group(), line, depth))
            i = m.end()
        elif c.isdigit() or (c == "-" and i + 1 < n and text[i + 1].isdigit()):
            m = _NUMBER.match(text, i)
            toks.append(("number", m.group(), line, depth))
            i = m.end()
        elif text.startswith("...", i):
            toks.append(("spread", "...", line, depth))
            i += 3
        elif c in _PUNCT:
            if c in _CLOSE:
                # a stray or mismatched bracket must not shift every later depth: "}" closes back to its "{" (an unclosed "[" or "(" inside
                # it is dropped), ")" / "]" close only their own opener
                opener = {"}": "{", ")": "(", "]": "["}[c]
                if opener in stack:
                    if c == "}":
                        while stack and stack.pop() != "{":
                            pass
                    elif stack[-1] == opener:
                        stack.pop()
                depth = len(stack)
            toks.append(("punct", c, line, depth))
            if c in _OPEN:
                stack.append(c)
                depth = len(stack)
            i += 1
        else:
            i += 1                                              # tolerant: an unknown character is skipped
    return toks


# ---- parser ---------------------------------------------------------------------------------------------------------------------------

class _Parser:
    def __init__(self, toks: list):
        self.t, self.i = toks, 0

    def peek(self, k: int = 0):
        j = self.i + k
        return self.t[j] if j < len(self.t) else None

    def at(self, kind: str, value=None, k: int = 0) -> bool:
        tok = self.peek(k)
        return tok is not None and tok[0] == kind and (value is None or tok[1] == value)

    def line(self) -> int:
        tok = self.peek() or (self.t[-1] if self.t else None)
        return tok[2] if tok else 1

    def take(self, kind: str, value=None):
        tok = self.peek()
        if tok is None or tok[0] != kind or (value is not None and tok[1] != value):
            got = "end of file" if tok is None else repr(tok[1])
            raise GraphQLError(f"expected {value or kind}, found {got} at line {self.line()}")
        self.i += 1
        return tok

    def opt(self, kind: str, value=None):
        return self.take(kind, value) if self.at(kind, value) else None

    def name(self) -> str:
        return self.take("name")[1]

    def resync(self, start: int) -> None:
        """After an error: the next top-level definition keyword (outside every bracket)."""
        j = max(start + 1, self.i if self.i > start else start + 1)
        while j < len(self.t) and not (self.t[j][3] == 0 and self.t[j][0] == "name" and self.t[j][1] in TOP_KEYWORDS):
            j += 1
        self.i = j

    # -- shared pieces --
    def value(self, depth: int = 0):
        if depth > MAX_DEPTH:
            raise GraphQLError("value nested too deeply")
        tok = self.peek()
        if tok is None:
            raise GraphQLError("expected a value, found end of file")
        kind, v = tok[0], tok[1]
        if kind == "string":
            self.i += 1
            return v
        if kind == "number":
            self.i += 1
            try:
                return int(v) if re.fullmatch(r"-?\d+", v) else float(v)
            except ValueError:
                return v
        if kind == "name":
            self.i += 1
            return {"true": True, "false": False, "null": None}.get(v, v)
        if self.at("punct", "$"):
            self.i += 1
            return "$" + self.name()
        if self.opt("punct", "["):
            out = []
            while not self.at("punct", "]"):
                out.append(self.value(depth + 1))
            self.take("punct", "]")
            return out
        if self.opt("punct", "{"):
            obj = {}
            while not self.at("punct", "}"):
                k = self.name()
                self.take("punct", ":")
                obj[k] = self.value(depth + 1)
            self.take("punct", "}")
            return obj
        raise GraphQLError(f"expected a value, found {v!r} at line {tok[2]}")

    def directives(self) -> list:
        out = []
        while self.at("punct", "@"):
            self.i += 1
            nm = self.name()
            args = {}
            if self.opt("punct", "("):
                while not self.at("punct", ")"):
                    k = self.name()
                    self.take("punct", ":")
                    args[k] = self.value()
                self.take("punct", ")")
            out.append({"name": nm, "args": args})
        return out

    def type_ref(self, depth: int = 0) -> dict:
        """-> {"named", "list", "required", "text"}: [User!]! is named User, a list, required."""
        if depth > MAX_DEPTH:
            raise GraphQLError("type nested too deeply")
        if self.opt("punct", "["):
            inner = self.type_ref(depth + 1)
            self.take("punct", "]")
            t = {"named": inner["named"], "list": True, "required": False, "text": f"[{inner['text']}]"}
        else:
            nm = self.name()
            t = {"named": nm, "list": False, "required": False, "text": nm}
        if self.opt("punct", "!"):
            t["required"] = True
            t["text"] += "!"
        return t

    def input_value(self) -> dict:
        desc = self.opt("string")
        line = self.line()
        nm = self.name()
        self.take("punct", ":")
        t = self.type_ref()
        iv = {"name": nm, "type": t, "line": line, "description": desc[1] if desc else None, "has_default": False}
        if self.opt("punct", "="):
            iv["default"] = self.value()
            iv["has_default"] = True
        iv["directives"] = self.directives()
        return iv

    def arg_defs(self) -> list:
        self.take("punct", "(")
        out = []
        while not self.at("punct", ")"):
            out.append(self.input_value())
        self.take("punct", ")")
        return out

    def field_def(self) -> dict:
        desc = self.opt("string")
        line = self.line()
        nm = self.name()
        args = self.arg_defs() if self.at("punct", "(") else []
        self.take("punct", ":")
        t = self.type_ref()
        return {"name": nm, "type": t, "args": args, "line": line, "description": desc[1] if desc else None,
                "directives": self.directives()}

    def skip_balanced(self, open_: str, close: str) -> None:
        self.take("punct", open_)
        level = 1
        while level:
            tok = self.peek()
            if tok is None:
                raise GraphQLError(f"unclosed {open_}")
            self.i += 1
            if tok[0] == "punct" and tok[1] == open_:
                level += 1
            elif tok[0] == "punct" and tok[1] == close:
                level -= 1

    # -- client operations (executable documents) --
    def selection_fields(self, depth: int = 0) -> list:
        """The field names of one selection set (aliases resolved; inline fragments' fields included; nested sets skipped)."""
        if depth > MAX_DEPTH:
            raise GraphQLError("selection nested too deeply")
        self.take("punct", "{")
        names: list = []
        while not self.at("punct", "}"):
            if self.opt("spread"):
                if self.at("name", "on"):
                    self.i += 1
                    self.name()
                    self.directives()
                    names += self.selection_fields(depth + 1)
                elif self.at("punct", "@") or self.at("punct", "{"):
                    self.directives()
                    names += self.selection_fields(depth + 1)
                else:
                    self.name()                                  # a named fragment spread: its fields are in the fragment
                    self.directives()
                continue
            nm = self.name()
            if self.opt("punct", ":"):
                nm = self.name()
            if self.at("punct", "("):
                self.skip_balanced("(", ")")
            self.directives()
            if self.at("punct", "{"):
                self.skip_balanced("{", "}")
            if nm not in names:
                names.append(nm)
        self.take("punct", "}")
        return names

    def operation(self, kind: str) -> dict:
        line = self.line()
        name = None
        if kind == "fragment":
            name = self.name()
            self.take("name", "on")
            on = self.name()
            self.directives()
            return {"kind": "fragment", "name": name, "on": on, "root_fields": self.selection_fields(), "line": line}
        if self.at("name"):
            name = self.name()
        if self.at("punct", "("):
            self.skip_balanced("(", ")")
        self.directives()
        return {"kind": kind, "name": name, "root_fields": self.selection_fields(), "line": line}

    # -- type system definitions --
    def definition(self, doc: dict) -> None:
        desc = self.opt("string")
        if self.at("punct", "{"):                                 # an anonymous query
            doc["operations"].append({"kind": "query", "name": None, "root_fields": self.selection_fields(), "line": self.line()})
            return
        line = self.line()
        kw = self.name()
        extend = False
        if kw == "extend":
            extend, kw = True, self.name()
        if kw in OPERATION_KEYWORDS and not extend:
            doc["operations"].append(self.operation(kw))
            return
        if kw == "schema":
            self.directives()
            roots = {}
            if self.opt("punct", "{"):
                while not self.at("punct", "}"):
                    op = self.name()
                    self.take("punct", ":")
                    roots[op] = self.name()
                self.take("punct", "}")
            doc["schema"] = {**(doc["schema"] or {}), **roots}
            return
        if kw not in ("type", "interface", "input", "enum", "union", "scalar", "directive"):
            raise GraphQLError(f"unknown definition {kw!r} at line {line}")
        if kw == "directive":
            self.take("punct", "@")
            self.name()
            if self.at("punct", "("):
                self.arg_defs()
            self.opt("name", "repeatable")
            self.take("name", "on")
            self.opt("punct", "|")
            self.name()
            while self.opt("punct", "|"):
                self.name()
            return
        name = self.name()
        rec = {"kind": {"type": "object"}.get(kw, kw), "name": name, "line": line, "description": desc[1] if desc else None,
               "fields": {}, "interfaces": [], "values": [], "members": [], "directives": [], "extension": extend}
        if kw in ("type", "interface") and self.opt("name", "implements"):
            self.opt("punct", "&")
            while self.at("name") and self.peek()[1] not in TOP_KEYWORDS:
                rec["interfaces"].append(self.name())
                self.opt("punct", "&")
        rec["directives"] = self.directives()
        if kw in ("type", "interface", "input") and self.opt("punct", "{"):
            while not self.at("punct", "}"):
                f = self.input_value() if kw == "input" else self.field_def()
                rec["fields"][f["name"]] = f
            self.take("punct", "}")
        elif kw == "enum" and self.opt("punct", "{"):
            while not self.at("punct", "}"):
                self.opt("string")
                rec["values"].append(self.name())
                self.directives()
            self.take("punct", "}")
        elif kw == "union" and self.opt("punct", "="):
            self.opt("punct", "|")
            rec["members"].append(self.name())
            while self.opt("punct", "|"):
                rec["members"].append(self.name())
        doc["defs"].append(rec)


def _merge(types: dict, rec: dict) -> None:
    """A definition or extension into the model: an extension (or a repeated definition) adds its fields, values and members."""
    cur = types.get(rec["name"])
    if cur is None:
        types[rec["name"]] = {k: (dict(v) if isinstance(v, dict) else list(v) if isinstance(v, list) else v) for k, v in rec.items()}
        return
    if cur.get("extension") and not rec.get("extension"):         # the base definition after its extension: its line and description
        cur.update(line=rec["line"], description=rec["description"], extension=False)
    for k, v in rec["fields"].items():
        cur["fields"].setdefault(k, v)
    for key in ("interfaces", "values", "members", "directives"):
        cur[key] += [x for x in rec[key] if x not in cur[key]]


def parse_sdl(text: str) -> dict:
    """-> {"types": {name: {...}}, "schema": {op: root} | None, "operations": [...], "errors": [{"line", "error"}]}."""
    p = _Parser(_tokenize(text))
    doc = {"defs": [], "schema": None, "operations": [], "errors": []}
    while p.peek() is not None:
        start = p.i
        try:
            p.definition(doc)
        except GraphQLError as e:
            tok = p.t[start] if start < len(p.t) else None
            doc["errors"].append({"line": tok[2] if tok else 1, "error": str(e)[:200]})
            p.resync(start)
    types: dict = {}
    for rec in sorted(doc.pop("defs"), key=lambda r: r["extension"]):     # base definitions first, then extensions
        _merge(types, rec)
    doc["types"] = types
    return doc


def client_operations(text: str) -> list:
    """The client operations of a GraphQL document (query / mutation / subscription / fragment): [{"kind", "name", "root_fields"}].
    For later use (a front end's or a test's GraphQL calls); an unparsable operation is skipped."""
    try:
        doc = parse_sdl(text)
    except (GraphQLError, RecursionError):
        return []
    return [{"kind": o["kind"], "name": o["name"], "root_fields": list(o["root_fields"])} for o in doc["operations"]]


# ---- recognition ----------------------------------------------------------------------------------------------------------------------

def _has_sdl(text: str) -> bool:
    try:
        toks = _tokenize(text if len(text) <= MAX_BYTES else text[:256 * 1024])
    except GraphQLError:
        return False
    return any(t[3] == 0 and t[0] == "name" and t[1] in SDL_KEYWORDS
               and (i + 1 < len(toks) and toks[i + 1][0] in ("name", "punct")) for i, t in enumerate(toks))


def is_graphql_file(path: str, text: Optional[str] = None) -> bool:
    """A GraphQL schema: an SDL file (.graphql / .graphqls / .gql) holding type-system definitions, or an introspection result in a
    .json file (recognised by content). A .graphql file holding only client operations is not a schema (see client_operations).
    Without the text, the name rule only (.graphql / .graphqls / .gql)."""
    p = path.lower()
    if "/node_modules/" in "/" + p:
        return False
    if p.endswith(SDL_EXT):
        return True if text is None else _has_sdl(text)
    if p.endswith(".json") and text is not None:
        head = text[:SNIFF_BYTES]
        return head.lstrip("﻿ \t\r\n").startswith("{") and bool(_INTROSPECTION.search(head))
    return False


# ---- introspection --------------------------------------------------------------------------------------------------------------------

def _itype(t, depth: int = 0) -> dict:
    if not isinstance(t, dict) or depth > MAX_DEPTH:
        return {"named": "Unknown", "list": False, "required": False, "text": "Unknown"}
    kind = t.get("kind")
    if kind == "NON_NULL":
        inner = _itype(t.get("ofType"), depth + 1)
        return {**inner, "required": True, "text": inner["text"] + "!"}
    if kind == "LIST":
        inner = _itype(t.get("ofType"), depth + 1)
        return {"named": inner["named"], "list": True, "required": False, "text": f"[{inner['text']}]"}
    nm = str(t.get("name") or "Unknown")
    return {"named": nm, "list": False, "required": False, "text": nm}


def _json_line(text: str, name: str, start: int = 0) -> tuple:
    m = re.compile(r'"name"\s*:\s*"' + re.escape(name) + '"').search(text, start)
    return (text.count("\n", 0, m.start()) + 1, m.end()) if m else (1, start)


def _deprecation(is_dep, reason) -> list:
    return [{"name": "deprecated", "args": {"reason": reason} if isinstance(reason, str) else {}}] if is_dep else []


def parse_introspection(data: dict, text: str) -> dict:
    """The same model as parse_sdl from an introspection result."""
    sch = data.get("data", data).get("__schema") if isinstance(data.get("data", data), dict) else None
    if not isinstance(sch, dict):
        raise GraphQLError("no __schema in the document")
    roots = {op: (sch.get(f"{op}Type") or {}).get("name") for op in METHOD_OF if isinstance(sch.get(f"{op}Type"), dict)}
    kinds = {"OBJECT": "object", "INPUT_OBJECT": "input", "INTERFACE": "interface", "ENUM": "enum", "UNION": "union", "SCALAR": "scalar"}
    types: dict = {}
    for t in sch.get("types") or []:
        if not isinstance(t, dict) or not isinstance(t.get("name"), str) or t["name"].startswith("__") or t.get("kind") not in kinds:
            continue
        line, pos = _json_line(text, t["name"])
        rec = {"kind": kinds[t["kind"]], "name": t["name"], "line": line, "description": t.get("description"), "fields": {},
               "interfaces": [i.get("name") for i in t.get("interfaces") or [] if isinstance(i, dict) and i.get("name")],
               "values": [v.get("name") for v in t.get("enumValues") or [] if isinstance(v, dict) and isinstance(v.get("name"), str)],
               "members": [m.get("name") for m in t.get("possibleTypes") or [] if isinstance(m, dict) and m.get("name")] if t["kind"] == "UNION" else [],
               "directives": [], "extension": False}
        for f in (t.get("fields") or []) + (t.get("inputFields") or []):
            if not isinstance(f, dict) or not isinstance(f.get("name"), str):
                continue
            fline, _ = _json_line(text, f["name"], pos)
            args = []
            for a in f.get("args") or []:
                if isinstance(a, dict) and isinstance(a.get("name"), str):
                    dv = a.get("defaultValue")
                    args.append({"name": a["name"], "type": _itype(a.get("type")), "line": fline, "description": a.get("description"),
                                 "has_default": dv is not None, **({"default": dv} if dv is not None else {}), "directives": []})
            dv = f.get("defaultValue")
            rec["fields"][f["name"]] = {"name": f["name"], "type": _itype(f.get("type")), "args": args, "line": fline,
                                        "description": f.get("description"), "has_default": dv is not None,
                                        **({"default": dv} if dv is not None else {}),
                                        "directives": _deprecation(f.get("isDeprecated"), f.get("deprecationReason"))}
        types[t["name"]] = rec
    return {"types": types, "schema": roots, "operations": [], "errors": []}


# ---- extraction -----------------------------------------------------------------------------------------------------------------------

def _text(v, limit: int):
    if not isinstance(v, str) or not v.strip():
        return None
    v = " ".join(v.split())
    return v if len(v) <= limit else v[: limit - 3] + "..."


def _summary(desc) -> Optional[str]:
    if not isinstance(desc, str) or not desc.strip():
        return None
    first = desc.strip().split("\n\n", 1)[0]
    m = re.match(r"(.+?[.!?])(\s|$)", " ".join(first.split()))
    return _text(m.group(1) if m else first, MAX_SUMMARY)


def _field_rec(t: dict, enums: dict) -> dict:
    """A GraphQL type reference -> TIA field: type (List[T] for a list), required (non-null), multi, constraints.allowed for enums."""
    out = {"type": f"List[{t['named']}]" if t["list"] else t["named"], "required": bool(t["required"])}
    if t["list"]:
        out["multi"] = True
    if t["named"] in enums:
        out["constraints"] = {"allowed": list(enums[t["named"]])}
    return out


def _deprecated(directives: list) -> tuple:
    d = next((x for x in directives or [] if x.get("name") == "deprecated"), None)
    if d is None:
        return False, None
    reason = d.get("args", {}).get("reason")
    return True, reason if isinstance(reason, str) else "No longer supported"


def _small(v):
    if isinstance(v, (str, int, float, bool)) or v is None:
        return v[:300] if isinstance(v, str) else v
    return v if len(json.dumps(v, default=str)) <= 2000 else None


def _emit(model: dict, repo: str, service: str, path: str, out: RepoExtract) -> None:
    types = model["types"]
    explicit_roots = model.get("schema")
    roots = {op: (explicit_roots or {}).get(op) for op in METHOD_OF} if explicit_roots else dict(DEFAULT_ROOTS)
    roots = {op: r for op, r in roots.items() if r and r in types and types[r]["kind"] == "object"}
    enums = {n: t["values"] for n, t in types.items() if t["kind"] == "enum" and t["values"]}
    out.enums.update({n: list(v) for n, v in enums.items()})
    local_non_input = {n for n, t in types.items() if t["kind"] in ("enum", "scalar", "object", "interface", "union")}
    root_names = set(roots.values())
    for n, t in types.items():
        if t["kind"] in ("object", "input", "interface") and n not in root_names and t["fields"]:
            out.schemas.append(Schema(id=f"{service}:schema:{n}", service=service, repo=repo, name=n,
                                      fields={fn: _field_rec(f["type"], enums) for fn, f in t["fields"].items()}, file=path, line=t["line"]))
    for op, root in roots.items():
        method = METHOD_OF[op]
        for f in types[root]["fields"].values():
            full = f"/graphql/{root}.{f['name']}"
            np_ = normalize_path(full)          # gateway prefixes (strip) are for HTTP paths, not for these operation names
            params, req = [], []
            for a in f["args"]:
                prm = {"name": a["name"], "in": "query", **_field_rec(a["type"], enums),
                       "required": bool(a["type"]["required"]) and not a.get("has_default"), "graphql_type": a["type"]["text"],
                       "explicit": True}   # an input-object argument is still a named argument (assembly drops "explicit" after use)
                if a.get("has_default"):
                    prm["default"] = _small(a.get("default"))
                params.append(prm)
                nt = a["type"]["named"]
                if nt not in BUILTIN_SCALARS and nt not in local_non_input and nt not in req:
                    req.append(nt)               # an input object type (one declared in another file is kept; assembly prunes undeclared)
            ret = f["type"]
            dep, reason = _deprecated(f.get("directives"))
            doc = {"protocol": "graphql", "summary": _summary(f.get("description")), "description": _text(f.get("description"), MAX_DESCRIPTION),
                   "tags": [], "operation_id": f["name"], "file": path, "line": f["line"], "root": root, "operation_type": op,
                   "return_type": ret["text"]}
            if reason:
                doc["deprecation_reason"] = _text(reason, MAX_SUMMARY)
            scalar = ret["named"] in BUILTIN_SCALARS or types.get(ret["named"], {}).get("kind") in ("scalar", "enum")
            out.endpoints.append(Endpoint(
                id=f"{service}:{method} {np_}", service=service, repo=repo, method=method, path=full, norm_path=np_,
                handler=f"graphql:{root}.{f['name']}", handler_id=f"{repo}:{path}::graphql:{root}.{f['name']}", file=path, line=f["line"],
                response_schema=None if ret["named"] in BUILTIN_SCALARS else ret["named"], request_schemas=req, params=params,
                response_shape="list" if ret["list"] else (None if scalar else "object"), source="openapi", operation=f["name"],
                doc=doc, deprecated=dep))


def extract_graphql(repo: str, service: str, path: str, text: str, strip: tuple = ()) -> RepoExtract:
    """Endpoints (one per root field), schemas and enums declared by one GraphQL schema file (SDL or introspection JSON).
    strip is accepted for the extractor signature; it is not applied (the /graphql/<Root>.<field> paths are not HTTP routes)."""
    out = RepoExtract(repo=repo, service=service, commit="", extractor_version=EXTRACTOR_VERSION)
    if len(text) > MAX_BYTES:
        out.files_failed.append({"file": path, "error": "GraphQL schema larger than 5 MB"})
        return out
    try:
        if path.lower().endswith(".json"):
            try:
                data = json.loads(text)
            except json.JSONDecodeError as e:
                out.files_failed.append({"file": path, "error": f"introspection JSON does not parse: {str(e)[:80]}"})
                return out
            if not isinstance(data, dict) or not isinstance(data.get("data", data), dict) or "__schema" not in data.get("data", data):
                out.non_python_files = 1                         # a JSON file mentioning __schema that is not an introspection result
                return out
            model = parse_introspection(data, text)
        else:
            model = parse_sdl(text)
        if not model["types"]:
            if model.get("errors") and not model.get("operations"):
                out.files_failed.append({"file": path, "error": f"GraphQL schema does not parse: {model['errors'][0]['error'][:120]}"})
            else:
                out.non_python_files = 1                         # client operations only: not a schema
            return out
        for err in model.get("errors") or []:
            out.route_unknowns.append({"file": path, "line": err["line"], "kind": "graphql_parse",
                                       "reason": f"GraphQL definition not read: {err['error']}"})
        _emit(model, repo, service, path, out)
    except RecursionError:
        out.files_failed.append({"file": path, "error": "GraphQL schema nested too deeply"})
        return RepoExtract(repo=repo, service=service, commit="", extractor_version=EXTRACTOR_VERSION,
                           files_failed=out.files_failed)
    except GraphQLError as e:
        out.files_failed.append({"file": path, "error": f"GraphQL schema not read: {str(e)[:120]}"})
        return RepoExtract(repo=repo, service=service, commit="", extractor_version=EXTRACTOR_VERSION,
                           files_failed=out.files_failed)
    out.files_analysed = 1
    return out


# ---- linking root fields to resolvers (assembly) --------------------------------------------------------------------------------------

_INITIALISMS = {"ID", "URL", "URI", "HTTP", "HTTPS", "API", "JSON", "XML", "UUID", "SQL", "HTML", "CSS", "IP", "TCP", "UDP", "UI", "UTF8",
                "DNS", "SSH", "TLS", "TTL", "EOF", "ACL", "CPU", "RAM", "GUID", "UID", "LHS", "RHS", "QPS", "RPC", "SLA", "SMTP", "VM", "XSRF",
                "XSS"}
_PY_EXT, _GO_EXT, _JVM_EXT = (".py",), (".go",), (".java", ".kt", ".kts")
_JS_EXT = (".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs", ".mts", ".cts")
_JVM_CLASS = re.compile(r"(Controller|Resolver|Fetcher|DataFetcher|Query|Mutation|Subscription)$")
_KICKSTART = re.compile(r"^GraphQL(Query|Mutation|Subscription)Resolver$")


def _snake(name: str) -> str:
    s = re.sub(r"([A-Z]+)([A-Z][a-z])", r"\1_\2", name)
    return re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", s).lower()


def _pascal(name: str) -> str:
    return name[:1].upper() + name[1:]


def _go_names(field: str) -> set:
    """gqlgen's Go method names for a field: userById -> UserByID (common initialisms upper-cased), and the plain UserById."""
    words = re.findall(r"[A-Z]+(?![a-z])|[A-Z]?[a-z0-9]+|[A-Z]", field.replace("_", " "))
    go = "".join(w.upper() if w.upper() in _INITIALISMS else w[:1].upper() + w[1:] for w in words)
    return {go, _pascal(field)} - {""}


def _last(qualname: str) -> str:
    return qualname.rsplit("@", 1)[0].rsplit(".", 1)[-1]


def _owner(qualname: str) -> str:
    q = qualname.rsplit("@", 1)[0]
    return q.rsplit(".", 2)[-2] if "." in q else ""


def _candidates(e: Endpoint, funcs: list, kickstart: set) -> list:
    root, field = e.doc["root"], e.doc["operation_id"]
    names = {field, _snake(field)}
    py_exact = {f"{root}.{n}" for n in names} | {f"{root}.resolve_{n}" for n in names}
    if e.method == "MUTATION":
        py_exact.add(f"{_pascal(field)}.mutate")                     # graphene: class CreateUser(graphene.Mutation): def mutate(...)
    py_any = {f"resolve_{n}" for n in names}
    go_quals = {f"{root[:1].lower()}{root[1:]}Resolver.{g}" for g in _go_names(field)}
    jvm_names = {field, f"get{_pascal(field)}"}
    py_primary, py_fallback, out = [], [], []
    for f in funcs:
        q, file = f.qualname, f.file.lower()
        if file.endswith(_PY_EXT):
            if ".".join(q.split(".")[-2:]) in py_exact:            # Query.resolve_user, also inside an enclosing scope
                py_primary.append(f)
            elif _last(q) in py_any:
                py_fallback.append(f)
        elif file.endswith(_GO_EXT):
            if q in go_quals:
                out.append(f)
        elif file.endswith(_JVM_EXT):
            owner, meth = _owner(q), _last(q)
            if meth == field and (_JVM_CLASS.search(owner) or owner == root or owner in kickstart):
                out.append(f)
            elif meth in jvm_names and (owner == root or owner in kickstart):
                out.append(f)                                       # graphql-java-kickstart: getUser() on a GraphQLQueryResolver
        elif file.endswith(_JS_EXT):
            plain = q.rsplit("@", 1)[0]
            owner = _owner(q)
            if plain == f"{root}.{field}" or plain.endswith(f".{root}.{field}") or (_last(q) == field and owner.endswith("Resolver")):
                out.append(f)                                       # a class / object named for the root, NestJS / type-graphql resolver class
            elif plain == field and "resolver" in file:
                out.append(f)                                       # an Apollo resolver map's method (qualname is the bare name) in a resolver file
    return out + (py_primary or py_fallback)


def link_graphql(out: RepoExtract) -> None:
    """Each GraphQL root field declared by a schema is linked to its resolver function when exactly one candidate exists: the endpoint
    becomes a code endpoint routed by the schema (routed_by "graphql"), so a change to the resolver reaches the operation, its consumers
    and its tests. Several candidates are listed in route_unknowns (kind graphql_resolver), never guessed; none leaves it schema-only.
    Functions of test files, and functions already handling an HTTP route, are never candidates. Call at assembly, after the functions
    and types of every file are merged (after merge_specifications)."""
    from .testcases import is_test_path
    taken = {e.handler_id for e in out.endpoints if e.source == "code"}
    funcs = [f for f in out.functions if not is_test_path(f.file) and f.id not in taken]
    kickstart = {t.name for t in out.types if any(_KICKSTART.match(b) for b in t.bases)}
    found: dict = {}
    claims: dict = {}
    for idx, e in enumerate(out.endpoints):
        if e.source != "openapi" or not e.doc or e.doc.get("protocol") != "graphql":
            continue
        cands = list({f.id: f for f in _candidates(e, funcs, kickstart)}.values())
        if len(cands) == 1:
            found[idx] = cands[0]
            claims.setdefault(cands[0].id, []).append(idx)
        elif len(cands) > 1:
            where = ", ".join(sorted(f"{f.file}:{f.line} {f.qualname}" for f in cands)[:3])
            out.route_unknowns.append({"file": e.file, "line": e.line, "kind": "graphql_resolver",
                                       "reason": f"{e.method} {e.doc['root']}.{e.doc['operation_id']}: {len(cands)} resolver candidates ({where}); "
                                                 "none is linked"})
    for fid, idxs in claims.items():
        if len(idxs) > 1:                                            # one function for several fields: which one it serves is not known
            for idx in idxs:
                e = out.endpoints[idx]
                found.pop(idx, None)
                out.route_unknowns.append({"file": e.file, "line": e.line, "kind": "graphql_resolver",
                                           "reason": f"{e.method} {e.doc['root']}.{e.doc['operation_id']}: resolver {fid} also matches "
                                                     f"{len(idxs) - 1} other field(s); none is linked"})
    for idx, f in sorted(found.items()):
        s = out.endpoints[idx]
        params = [{k: v for k, v in p.items() if k != "explicit"} for p in s.params]
        out.endpoints[idx] = dataclasses.replace(
            s, source="code", routed_by="graphql", handler=f.qualname, handler_id=f.id, file=f.file, line=f.line,
            spec_file=s.file, spec_line=s.line, params=[dict(p) for p in s.params], request_schemas=list(s.request_schemas),
            spec_contract={"params": params, "success_status": None, "request_schemas": list(s.request_schemas),
                           "response_schema": s.response_schema, "request_fields": {}, "response_fields": {}})


def is_graphql_path(path: str) -> bool:
    """Name rule only: a file that may hold a GraphQL schema (SDL by extension). Introspection JSON is recognised by content."""
    return posixpath.splitext(path.lower())[1] in SDL_EXT and "/node_modules/" not in "/" + path.lower()
