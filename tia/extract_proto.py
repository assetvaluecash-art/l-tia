"""Protocol Buffers / gRPC adapter.

A ``.proto`` file declares gRPC services (each ``rpc`` is an operation with a request and a response message, either of which may be a
stream), the messages they exchange and, through the ``google.api.http`` option, the HTTP/JSON routes a transcoding gateway (grpc-gateway,
Envoy, Cloud Endpoints) serves for them. They are read like an OpenAPI document: declared in a specification only (``source="openapi"``,
TIA's spec-only convention), until ``link_grpc`` finds, at assembly, the one function that implements the operation.

* one endpoint per rpc: method ``GRPC``, path ``/<package>.<Service>/<Method>`` (the gRPC wire path), request / response schema, a
  streaming response answers a list;
* one HTTP endpoint per ``google.api.http`` rule and per ``additional_bindings`` entry: path variables are required path parameters,
  ``body: "*"`` sends the whole request message, ``body: "field"`` that field's message, and the request fields bound by neither are
  query parameters (google.api.http semantics);
* messages are schemas (nested messages included, by simple name), enums are allowed values;
* the implementation (``link_grpc``): a Python class deriving the generated ``<Svc>Servicer``, a Java / Kotlin class extending
  ``<Svc>Grpc.<Svc>ImplBase`` (method in lower camel case), a Go struct embedding ``Unimplemented<Svc>Server``. Exactly one candidate
  links; several are listed in route_unknowns, never guessed; generated code (``*_pb2*.py``, ``*.pb.go``) never counts.

A small tolerant parser (comments, nested braces, options, text-format option values): no protoc, no dependency, nothing fetched.
"""
from __future__ import annotations

import posixpath
import re
from typing import Optional

from . import EXTRACTOR_VERSION
from .models import Endpoint, RepoExtract, Schema, normalize_path

_VENDORED = re.compile(r"(?:^|/)(?:google|third_party|node_modules|vendor)/")
_GENERATED = re.compile(r"(_pb2\.pyi?|_pb2_grpc\.pyi?|\.pb\.go|_grpc\.pb\.go|\.pb\.gw\.go)$")
HTTP_VERBS = ("get", "put", "post", "delete", "patch")
SCALARS = {"double", "float", "int32", "int64", "uint32", "uint64", "sint32", "sint64", "fixed32", "fixed64", "sfixed32", "sfixed64",
           "bool", "string", "bytes"}
MAX_SUMMARY = 300

_TOKEN = re.compile(r"""
    (?P<ws>\s+)
  | (?P<lc>//[^\n]*)
  | (?P<bc>/\*.*?(?:\*/|\Z))
  | (?P<str>"(?:[^"\\\n]|\\.)*"?|'(?:[^'\\\n]|\\.)*'?)
  | (?P<num>[-+]?(?:0[xX][0-9a-fA-F]+|\d+\.?\d*(?:[eE][-+]?\d+)?|\.\d+(?:[eE][-+]?\d+)?))
  | (?P<id>\.?[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)*)
  | (?P<sym>.)
""", re.S | re.X)


def is_proto_file(path: str) -> bool:
    """A Protocol Buffers definition of the repository itself: vendored copies (google/, third_party/, node_modules/, vendor/) are not."""
    return path.lower().endswith(".proto") and not _VENDORED.search(path)


def is_generated(path: str) -> bool:
    """Code protoc generates from a .proto (stubs, servicer bases, gateways): never the implementation of an operation."""
    return bool(_GENERATED.search(path))


# ---------------------------------------------------------------------------------------------------------------------------- lexer
class _Tok:
    __slots__ = ("kind", "text", "line")

    def __init__(self, kind, text, line):
        self.kind, self.text, self.line = kind, text, line

    def __repr__(self):
        return f"{self.kind}:{self.text}@{self.line}"


def _lex(text: str) -> tuple:
    """-> (tokens, comments: {last line: (first line, text)})."""
    toks, comments = [], {}
    line = 1
    for m in _TOKEN.finditer(text):
        kind, s = m.lastgroup, m.group()
        if kind in ("lc", "bc"):
            body = s[2:] if kind == "lc" else s[2:-2] if s.endswith("*/") else s[2:]
            body = "\n".join(re.sub(r"^\s*\*?\s?", "", ln) for ln in body.splitlines()) if kind == "bc" else body.strip()
            end = line + s.count("\n")
            if not (toks and toks[-1].line == line):      # a comment after code on its line belongs to that code, not the next
                comments[end] = (line, body.strip())
        elif kind != "ws":
            toks.append(_Tok(kind, s, line))
        line += s.count("\n")
    return toks, comments


def _unquote(s: str) -> str:
    if len(s) >= 2 and s[0] == s[-1] and s[0] in "\"'":
        s = s[1:-1]
    elif s[:1] in "\"'":
        s = s[1:]
    return re.sub(r"\\(.)", r"\1", s)


class _Parser:
    def __init__(self, text: str):
        self.toks, self.comments = _lex(text)
        self.i = 0
        self.syntax = "proto2"          # the default when a file declares none
        self.package = ""
        self.messages: list = []        # {"name", "full", "line", "fields": {name: {...}}}
        self.enums: dict = {}           # simple name -> [values]
        self.services: list = []        # {"name", "line", "rpcs": [...]}

    # ---- token helpers
    def peek(self, k: int = 0) -> Optional[_Tok]:
        j = self.i + k
        return self.toks[j] if j < len(self.toks) else None

    def at(self, text: str, k: int = 0) -> bool:
        t = self.peek(k)
        return t is not None and t.text == text

    def next(self) -> Optional[_Tok]:
        t = self.peek()
        if t is not None:
            self.i += 1
        return t

    def eat(self, text: str) -> bool:
        if self.at(text):
            self.i += 1
            return True
        return False

    def skip_block(self) -> None:
        """At '{': past the matching '}'."""
        depth = 0
        while self.peek() is not None:
            t = self.next().text
            if t == "{":
                depth += 1
            elif t == "}":
                depth -= 1
                if depth <= 0:
                    return

    def skip_statement(self) -> None:
        """Past the next ';' at this depth, or past a block (and a ';' right after it)."""
        while self.peek() is not None:
            t = self.peek().text
            if t == ";":
                self.i += 1
                return
            if t == "{":
                self.skip_block()
                self.eat(";")
                return
            if t == "}":
                return                   # the end of the enclosing block: left to its owner
            self.i += 1

    def leading_comment(self, line: int) -> Optional[str]:
        parts, ln = [], line - 1
        while ln in self.comments:
            first, body = self.comments[ln]
            parts.insert(0, body)
            ln = first - 1
        s = " ".join(" ".join(parts).split())
        return s[:MAX_SUMMARY] or None

    # ---- grammar
    def parse(self) -> "_Parser":
        while self.peek() is not None:
            t = self.peek()
            if t.text == "syntax" or t.text == "edition":
                self.i += 1
                self.eat("=")
                v = self.next()
                self.syntax = _unquote(v.text) if v is not None and v.kind == "str" else self.syntax
                if t.text == "edition":
                    self.syntax = "editions"
                self.skip_statement()
            elif t.text == "package":
                self.i += 1
                v = self.next()
                self.package = v.text.lstrip(".") if v is not None and v.kind == "id" else ""
                self.skip_statement()
            elif t.text == "message" and self.peek(1) is not None and self.peek(1).kind == "id":
                self.message(())
            elif t.text == "enum" and self.peek(1) is not None and self.peek(1).kind == "id":
                self.enum()
            elif t.text == "service" and self.peek(1) is not None and self.peek(1).kind == "id":
                self.service()
            elif t.text == "}":
                self.i += 1              # unbalanced: tolerated
            else:
                self.skip_statement()    # import, option, extend, anything unknown
        return self

    def enum(self) -> list:
        self.i += 1
        name = self.next().text
        vals = []
        if not self.eat("{"):
            self.skip_statement()
            return vals
        while self.peek() is not None and not self.at("}"):
            t = self.peek()
            if t.text in ("option", "reserved") or t.kind != "id":
                self.skip_statement()
                continue
            if self.at("=", 1):
                vals.append(t.text)
            self.skip_statement()
        self.eat("}")
        self.eat(";")
        self.enums.setdefault(name, vals)
        return vals

    def message(self, outer: tuple) -> None:
        self.i += 1
        nt = self.next()
        name = nt.text
        msg = {"name": name, "full": ".".join(outer + (name,)), "line": nt.line, "fields": {}}
        self.messages.append(msg)
        if not self.eat("{"):
            self.skip_statement()
            return
        self.body(msg, outer + (name,), oneof=False)
        self.eat("}")
        self.eat(";")

    def body(self, msg: dict, scope: tuple, oneof: bool) -> None:
        while self.peek() is not None and not self.at("}"):
            t = self.peek()
            nxt = self.peek(1)
            if t.text == "message" and nxt is not None and nxt.kind == "id" and self.at("{", 2):
                self.message(scope)
            elif t.text == "enum" and nxt is not None and nxt.kind == "id" and self.at("{", 2):
                self.enum()
            elif t.text == "oneof" and nxt is not None and nxt.kind == "id" and self.at("{", 2):
                self.i += 3
                self.body(msg, scope, oneof=True)
                self.eat("}")
            elif t.text in ("option", "reserved", "extensions", "extend", "group") or t.text == ";":
                self.skip_statement()
            elif t.text == "map" and self.at("<", 1):
                self.i += 2
                k = self.next()
                self.eat(",")
                v = self.next()
                self.eat(">")
                fname = self.next()
                if k is not None and v is not None and fname is not None and fname.kind == "id":
                    msg["fields"][fname.text] = {"type": f"Dict[{k.text}, {_type_name(v.text)}]", "required": False,
                                                 "_raw": "map", "_line": fname.line}
                self.skip_statement()
            elif t.kind == "id":
                label = None
                if t.text in ("repeated", "optional", "required") and nxt is not None and nxt.kind == "id" and not self.at("=", 1):
                    label = t.text
                    self.i += 1
                typ = self.next()
                fname = self.peek()
                if fname is not None and fname.kind == "id" and self.at("=", 1):
                    self.i += 1
                    raw = typ.text
                    f = {"type": _type_name(raw), "required": label == "required", "_raw": raw, "_line": fname.line}
                    if label == "repeated":
                        f["type"], f["multi"] = f"List[{f['type']}]", True
                    if label == "optional" or oneof:
                        f["nullable"] = True
                    opts = self.field_options()
                    if opts.get("deprecated") == "true":
                        f["deprecated"] = True
                    msg["fields"][fname.text] = f
                self.skip_statement()
            else:
                self.skip_statement()

    def field_options(self) -> dict:
        """[deprecated = true, json_name = "x", (validate.rules)... ]: the simple ones only."""
        out = {}
        if not self.at("=") or self.peek(1) is None:
            return out
        j = self.i + 2                               # past '=' and the field number
        if j < len(self.toks) and self.toks[j].text == "[":
            depth, k = 0, j
            while k < len(self.toks):
                tx = self.toks[k].text
                depth += tx == "["
                depth -= tx == "]"
                if tx == "=" and depth == 1 and k > 0 and self.toks[k - 1].kind == "id" and k + 1 < len(self.toks):
                    out[self.toks[k - 1].text] = _unquote(self.toks[k + 1].text)
                if depth == 0 or tx == ";":
                    break
                k += 1
        return out

    def service(self) -> None:
        self.i += 1
        nt = self.next()
        svc = {"name": nt.text, "line": nt.line, "rpcs": [], "deprecated": False}
        self.services.append(svc)
        if not self.eat("{"):
            self.skip_statement()
            return
        while self.peek() is not None and not self.at("}"):
            if self.at("rpc") and self.peek(1) is not None and self.peek(1).kind == "id":
                self.rpc(svc)
            elif self.at("option"):
                name, val = self.option()
                if name == "deprecated" and val == "true":
                    svc["deprecated"] = True
            else:
                self.skip_statement()
        self.eat("}")
        self.eat(";")

    def _rpc_type(self) -> tuple:
        if not self.eat("("):
            return None, False
        stream = False
        if self.at("stream") and self.peek(1) is not None and self.peek(1).kind == "id":
            self.i += 1
            stream = True
        t = self.next()
        typ = t.text if t is not None and t.kind == "id" else None
        while self.peek() is not None and not self.at(")") and not self.at(";") and not self.at("{"):
            self.i += 1
        self.eat(")")
        return typ, stream

    def rpc(self, svc: dict) -> None:
        start = self.next()
        nt = self.next()
        rpc = {"name": nt.text, "line": start.line, "summary": self.leading_comment(start.line), "http": [], "deprecated": False}
        rpc["request"], rpc["client_stream"] = self._rpc_type()
        if self.eat("returns"):
            rpc["response"], rpc["server_stream"] = self._rpc_type()
        else:
            rpc["response"], rpc["server_stream"] = None, False
        if self.eat("{"):
            while self.peek() is not None and not self.at("}"):
                if self.at("option"):
                    line = self.peek().line
                    name, val = self.option()
                    if name in ("google.api.http", ".google.api.http") and isinstance(val, list):
                        rpc["http"] += _http_rules(val, line)
                    elif name == "deprecated" and val == "true":
                        rpc["deprecated"] = True
                else:
                    self.skip_statement()
            self.eat("}")
        self.eat(";")
        svc["rpcs"].append(rpc)

    def option(self) -> tuple:
        """option (google.api.http) = { ... }; -> ("google.api.http", [(key, value, line)...]); a scalar value -> its text."""
        self.i += 1
        name = []
        while self.peek() is not None and not self.at("=") and not self.at(";") and not self.at("}"):
            tx = self.next().text
            if tx not in ("(", ")"):
                name.append(tx)
        nm = "".join(name)
        val = None
        if self.eat("="):
            if self.at("{"):
                val = self.aggregate()
            else:
                t = self.next()
                val = _unquote(t.text) if t is not None else None
                while self.peek() is not None and self.peek().kind == "str" and t is not None and t.kind == "str":
                    val += _unquote(self.next().text)             # "a" "b": adjacent strings concatenate
        self.skip_statement()
        return nm, val

    def aggregate(self) -> list:
        """A text-format message value { key: value key { ... } } -> [(key, value, line)], value a string or a nested list."""
        self.eat("{")
        items = []
        while self.peek() is not None and not self.at("}"):
            t = self.next()
            if t.text in (",", ";"):
                continue
            key = t.text
            if key == "[":                                       # [extension.name]
                key = ""
                while self.peek() is not None and not self.at("]"):
                    key += self.next().text
                self.eat("]")
            self.eat(":")
            if self.at("{"):
                items.append((key, self.aggregate(), t.line))
            elif self.at("["):                                   # a list of values
                self.i += 1
                while self.peek() is not None and not self.at("]"):
                    if self.at("{"):
                        items.append((key, self.aggregate(), t.line))
                    else:
                        v = self.next()
                        if v.text != ",":
                            items.append((key, _unquote(v.text), t.line))
                self.eat("]")
            else:
                v = self.next()
                if v is None:
                    break
                s = _unquote(v.text) if v.kind == "str" else v.text
                while v.kind == "str" and self.peek() is not None and self.peek().kind == "str":
                    s += _unquote(self.next().text)
                items.append((key, s, t.line))
        self.eat("}")
        return items


def _type_name(raw: str) -> str:
    """A field / rpc type -> how TIA names it: scalars as written, well-known types in full, messages by their simple name."""
    raw = raw.lstrip(".")
    if raw in SCALARS or raw.startswith("google.protobuf."):
        return raw
    return raw.rsplit(".", 1)[-1]


def _http_rules(items: list, line: int, nested: bool = False) -> list:
    """google.api.http option items -> [{"method", "path", "body", "response_body", "line"}], additional_bindings included."""
    rule = {"method": None, "path": None, "body": None, "response_body": None, "line": line}
    extra = []
    for key, val, ln in items:
        if key in HTTP_VERBS and isinstance(val, str):
            rule.update(method=key.upper(), path=val, line=ln)
        elif key == "custom" and isinstance(val, list):
            d = {k: v for k, v, _ in val if isinstance(v, str)}
            if d.get("kind", "").upper() in ("GET", "PUT", "POST", "DELETE", "PATCH", "HEAD", "OPTIONS") and d.get("path"):
                rule.update(method=d["kind"].upper(), path=d["path"], line=ln)
        elif key == "body" and isinstance(val, str):
            rule["body"] = val
        elif key == "response_body" and isinstance(val, str):
            rule["response_body"] = val
        elif key == "additional_bindings" and isinstance(val, list) and not nested:
            extra += _http_rules(val, ln, nested=True)
    return ([rule] if rule["method"] and rule["path"] else []) + extra


_PATH_VAR = re.compile(r"\{([A-Za-z_][\w.]*)(?:=[^}]*)?\}")


def _schema_field(f: dict, enums: dict) -> dict:
    out = {k: v for k, v in f.items() if not k.startswith("_")}
    base = out["type"][5:-1] if out.get("multi") else out["type"]
    if base in enums and enums[base]:
        out["constraints"] = {"allowed": list(enums[base])}
    return out


def extract_proto(repo: str, service: str, path: str, text: str, strip: tuple = ()) -> RepoExtract:
    """Services, rpcs, HTTP transcoding rules, messages and enums of one .proto file."""
    out = RepoExtract(repo=repo, service=service, commit="", extractor_version=EXTRACTOR_VERSION)
    try:
        p = _Parser(text or "").parse()
    except Exception as e:                       # noqa: BLE001 - a tolerant reader: a file it cannot read is reported, never fatal
        out.files_failed.append({"file": path, "error": f"protobuf: {type(e).__name__}: {e}"[:300]})
        return out
    out.files_analysed = 1
    out.enums.update({k: v for k, v in p.enums.items() if v})
    by_name: dict = {}
    for m in p.messages:
        by_name.setdefault(m["name"], m)
        by_name.setdefault(m["full"], m)
    seen = set()
    for m in p.messages:
        if m["name"] in seen:
            continue                             # the same simple name nested twice: the first one is the schema
        seen.add(m["name"])
        fields = {k: _schema_field(f, p.enums) for k, f in m["fields"].items()}
        if fields:
            out.schemas.append(Schema(id=f"{service}:schema:{m['name']}", service=service, repo=repo, name=m["name"], fields=fields,
                                      file=path, line=m["line"]))

    def message_of(raw: Optional[str]) -> Optional[dict]:
        if not raw:
            return None
        r = raw.lstrip(".")
        if p.package and r.startswith(p.package + "."):
            r = r[len(p.package) + 1:]
        return by_name.get(r) or by_name.get(r.rsplit(".", 1)[-1])

    def param(name: str, where: str, f: Optional[dict], required: bool) -> dict:
        d = {"name": name, "in": where, "type": (f or {}).get("type", "string"), "required": required}
        if f and f.get("multi"):
            d["multi"] = True
        if f:
            sf = _schema_field(f, p.enums)
            if sf.get("constraints"):
                d["constraints"] = sf["constraints"]
        return d

    for svc in p.services:
        full_svc = f"{p.package}.{svc['name']}" if p.package else svc["name"]
        for r in svc["rpcs"]:
            m_name = r["name"]
            gpath = f"/{full_svc}/{m_name}"
            gnorm = normalize_path(gpath, strip)
            gid = f"{service}:GRPC {gnorm}"
            req, res = _type_name(r["request"]) if r["request"] else None, _type_name(r["response"]) if r["response"] else None
            doc = {"protocol": "grpc", "service": full_svc, "streaming": {"client": bool(r["client_stream"]), "server": bool(r["server_stream"])},
                   "file": path, "line": r["line"], "summary": r["summary"], "operation_id": m_name}
            handler = f"grpc:{full_svc}.{m_name}"
            deprecated = r["deprecated"] or svc["deprecated"]
            out.endpoints.append(Endpoint(
                id=gid, service=service, repo=repo, method="GRPC", path=gpath, norm_path=gnorm, handler=handler,
                handler_id=f"{repo}:{path}::grpc:{svc['name']}.{m_name}", file=path, line=r["line"], response_schema=res,
                request_schemas=[req] if req else [], response_shape="list" if r["server_stream"] else "object", source="openapi",
                operation=m_name, doc=doc, deprecated=deprecated))
            req_msg = message_of(r["request"])
            res_msg = message_of(r["response"])
            for rule in r["http"]:
                tmpl = rule["path"]
                path_vars = _PATH_VAR.findall(tmpl)
                bound = {v.split(".", 1)[0] for v in path_vars}
                params = [param(v, "path", (req_msg or {}).get("fields", {}).get(v) if "." not in v else None, True) for v in path_vars]
                body = rule["body"]
                req_schemas: list = []
                if body == "*":
                    req_schemas = [req] if req else []
                elif body:
                    bf = (req_msg or {}).get("fields", {}).get(body)
                    if bf and bf["_raw"] not in SCALARS and not bf["type"].startswith("Dict["):
                        req_schemas = [_type_name(bf["_raw"])]
                    bound.add(body)
                if body != "*" and req_msg:
                    for fname, f in req_msg["fields"].items():
                        if fname in bound or f["type"].startswith("Dict["):
                            continue
                        raw = f["_raw"]
                        if raw in SCALARS or _type_name(raw) in p.enums or raw.startswith("google.protobuf."):
                            params.append(param(fname, "query", f, False))
                resp, shape = res, "list" if r["server_stream"] else "object"
                if rule["response_body"] and res_msg:
                    rf = res_msg["fields"].get(rule["response_body"])
                    if rf:
                        resp = _type_name(rf["_raw"]) if rf["_raw"] not in SCALARS else None
                        shape = "list" if rf.get("multi") else shape
                np_ = normalize_path(tmpl, strip)
                out.endpoints.append(Endpoint(
                    id=f"{service}:{rule['method']} {np_}", service=service, repo=repo, method=rule["method"], path=tmpl, norm_path=np_,
                    handler=handler, handler_id=f"{repo}:{path}::grpc:{svc['name']}.{m_name}:{rule['method']} {tmpl}", file=path,
                    line=rule["line"], response_schema=resp, request_schemas=req_schemas, params=params, response_shape=shape,
                    source="openapi", operation=m_name, deprecated=deprecated,
                    doc={"protocol": "http", "transcoded_from": gid, "service": full_svc, "file": path, "line": rule["line"],
                         "summary": r["summary"], "operation_id": m_name, "body": body}))
    return out


# --------------------------------------------------------------------------------------------------------------------------- linking
def _lower_camel(name: str) -> str:
    return name[:1].lower() + name[1:] if name else name


def link_grpc(out: RepoExtract) -> None:
    """Link each gRPC operation (and the HTTP routes transcoded from it) to the function that implements it:
    * Python: a class deriving ``<Svc>Servicer`` (from ``*_pb2_grpc``) with a method ``<Method>``;
    * Java / Kotlin: a class extending ``<Svc>ImplBase`` (``<Svc>Grpc.<Svc>ImplBase``; grpc-kotlin ``<Svc>CoroutineImplBase``) with a
      method ``<method>`` (lower camel case, as grpc-java names it);
    * Go: a struct embedding ``Unimplemented<Svc>Server`` with a method ``<Method>`` (declared in any file of the struct's package);
    * C#: a class deriving ``<Svc>Base`` (Grpc.Core), when the adapter records class bases.
    Exactly one candidate: the endpoint becomes a code endpoint (routed_by "grpc") with that handler and the proto as its specification.
    Several: left as declared, and listed in route_unknowns. None: left as declared. Generated code and tests never count."""
    from .testcases import is_test_path
    eps = [e for e in out.endpoints if e.source == "openapi" and (e.doc or {}).get("protocol") in ("grpc", "http")
           and (e.method == "GRPC" or (e.doc or {}).get("transcoded_from"))]
    if not eps:
        return
    funcs = [f for f in out.functions if not is_generated(f.file) and not is_test_path(f.file)]
    types = [t for t in out.types if not is_generated(t.file) and not is_test_path(t.file)]
    by_base: dict = {}
    for t in types:
        for b in t.bases:
            by_base.setdefault(b, []).append(t)
    by_file_qual: dict = {}
    for f in funcs:
        by_file_qual.setdefault(f.file, []).append(f)

    def folder(p: str) -> str:
        return posixpath.dirname(p)

    def methods_of(t, meth: str) -> list:
        """The functions named meth of type t: in its file (Python, Java, Kotlin, C#), in its package folder (Go)."""
        if t.file.endswith(".go"):
            return [f for f in funcs if f.file.endswith(".go") and folder(f.file) == folder(t.file) and f.qualname == f"{t.name}.{meth}"]
        return [f for f in by_file_qual.get(t.file, []) if "." in f.qualname
                and f.qualname.rpartition(".")[2] == meth and f.qualname.rpartition(".")[0].rsplit(".", 1)[-1] == t.name]

    def candidates(svc: str, meth: str) -> list:
        found = {}
        rules = ((f"{svc}Servicer", (".py",), meth), (f"{svc}ImplBase", (".java", ".kt", ".kts"), _lower_camel(meth)),
                 (f"{svc}CoroutineImplBase", (".kt", ".kts"), _lower_camel(meth)), (f"Unimplemented{svc}Server", (".go",), meth),
                 (f"{svc}Base", (".cs",), meth))
        for base, exts, name in rules:
            for t in by_base.get(base, []):
                if t.file.endswith(exts):
                    for f in methods_of(t, name):
                        found[f.id] = f
        return sorted(found.values(), key=lambda f: f.id)

    spec_fields = {}
    for s in out.schemas:
        if s.file.endswith(".proto"):
            spec_fields.setdefault((s.file, s.name), s.fields)
            spec_fields.setdefault((None, s.name), s.fields)

    def fields_of(file: str, name: Optional[str]) -> dict:
        return spec_fields.get((file, name)) or spec_fields.get((None, name)) or {}

    def contract(s) -> dict:
        return {"params": [dict(p) for p in s.params if p.get("name")], "success_status": s.success_status,
                "request_schemas": list(s.request_schemas), "response_schema": s.response_schema,
                "request_fields": {k: v.get("type") for n in s.request_schemas for k, v in fields_of(s.file, n).items()},
                "response_fields": {k: v.get("type") for k, v in fields_of(s.file, s.response_schema).items()}}

    grpc_by_id: dict = {}
    for e in eps:
        if e.method == "GRPC":
            grpc_by_id.setdefault(e.id, []).append(e)
    resolved: dict = {}                       # grpc endpoint id -> Function | None
    for gid, es in grpc_by_id.items():
        e = es[0]
        full = (e.doc or {}).get("service") or ""
        svc = full.rsplit(".", 1)[-1]
        cands = candidates(svc, e.operation or "")
        if len(cands) == 1:
            resolved[gid] = cands[0]          # a .proto copied into several folders: every copy is the same operation, one handler
        elif len(cands) > 1:
            where = ", ".join(f"{f.file}:{f.line}" for f in cands[:3])
            out.route_unknowns.append({"file": e.file, "line": e.line, "kind": "grpc_handler",
                                       "reason": f"GRPC {e.path}: implemented by {len(cands)} functions ({where}); none is linked"})
    for e in eps:
        gid = e.id if e.method == "GRPC" else e.doc.get("transcoded_from")
        f = resolved.get(gid)
        if f is None:
            continue
        spec_file, spec_line, sc = e.file, e.line, contract(e)
        e.source, e.routed_by = "code", "grpc"
        e.handler, e.handler_id, e.file, e.line = f.qualname, f.id, f.file, f.line
        e.spec_file, e.spec_line, e.spec_contract = spec_file, spec_line, sc
