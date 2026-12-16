"""OpenAPI / Swagger adapter (PRD FR-017 "external catalogs enrich and corroborate", FR-018 full comparison).

A specification file in a repository declares endpoints, request and response schemas, parameter rules, security, descriptions and error
responses. They are extracted like code-declared ones, so the same contract comparison applies to them. Where the code of the same
repository declares the same endpoint, the code wins on structure and the specification adds its description and error responses
(merged at assembly). Parsed with yaml.safe_load / json only; nothing is fetched from the network.

Plan Part B (TODO-UPGRADE.md, 10 Dec 2026):
* B1 a specification is recognised by its content (a top-level ``openapi:`` / ``swagger:`` key in the first 4 KB), whatever its name;
* B2 ``$ref`` inside the same file is resolved for parameters, request bodies and responses (schemas stay referenced by name);
* B3 ``$ref`` to another file of the repository is recorded in ``spec_refs`` with a ``ref:<path>#<pointer>`` placeholder and resolved
  at assembly (``spec_refs.resolve_spec_refs``), never here: a file's card depends only on that file;
* B4 summary, description, tags, operationId and deprecated are kept (shown, never used to match or link anything);
* B5 every 4xx / 5xx / 4XX / 5XX / default response is kept as contract, with its schema.
"""
from __future__ import annotations

import json
import posixpath
import re

import yaml

from . import EXTRACTOR_VERSION
from .models import Endpoint, RepoExtract, Schema, normalize_path

SPEC_NAME = re.compile(r"(?:^|/)(openapi|swagger)[^/]*\.(ya?ml|json)$", re.I)
SPEC_EXT = (".yaml", ".yml", ".json")
METHODS = ("get", "post", "put", "patch", "delete")
MAX_SPEC = 10 * 1024 * 1024
SNIFF_BYTES = 4096
MAX_SUMMARY, MAX_DESCRIPTION, MAX_ERROR_DESCRIPTION, MAX_TAGS = 300, 2000, 500, 20
MAX_REF_DEPTH = 32
_YAML_KEY = re.compile(r"^(openapi|swagger)\s*:", re.M)
_JSON_KEY = re.compile(r'"(openapi|swagger)"\s*:')
REF_PREFIX = "ref:"


def is_openapi_candidate(path: str) -> bool:
    """A file that may hold a specification: YAML or JSON, outside node_modules."""
    return path.lower().endswith(SPEC_EXT) and "/node_modules/" not in "/" + path


def looks_like_openapi(path: str, text: str) -> bool:
    """B1: a top-level openapi / swagger key near the top of the file (the full parse still confirms it)."""
    if not is_openapi_candidate(path) or not text:
        return False
    head = text[:SNIFF_BYTES]
    return bool(_YAML_KEY.search(head) or _JSON_KEY.search(head))      # YAML may hold JSON text: either form counts


def is_openapi_file(path: str, text: str | None = None) -> bool:
    """With the text: recognised by content. Without it (only a path is known): the name rule openapi*/swagger*."""
    if text is not None:
        return looks_like_openapi(path, text)
    return bool(SPEC_NAME.search(path)) and is_openapi_candidate(path)


def _ref_name(ref: str) -> str:
    return ref.rsplit("/", 1)[-1]


def split_ref(ref: str) -> tuple[str, str]:
    """'common.yaml#/components/schemas/Error' -> ('common.yaml', '/components/schemas/Error'); '#/x' -> ('', '/x')."""
    f, _, p = str(ref).partition("#")
    return f, p


def walk_pointer(doc, pointer: str):
    """JSON pointer (RFC 6901: ~1 is /, ~0 is ~) inside a parsed document; None when it does not exist."""
    node = doc
    for part in [p for p in pointer.split("/") if p != ""]:
        part = part.replace("~1", "/").replace("~0", "~")
        if isinstance(node, dict) and part in node:
            node = node[part]
        elif isinstance(node, list) and part.isdigit() and int(part) < len(node):
            node = node[int(part)]
        else:
            return None
    return node


def ref_target(from_file: str, file_part: str) -> str | None:
    """The repository path an external $ref points to, or None when it leaves the repository or is not a relative path (B3 rule)."""
    if not file_part or "://" in file_part or file_part.startswith(("/", "\\")) or re.match(r"^[A-Za-z]:", file_part):
        return None
    target = posixpath.normpath(posixpath.join(posixpath.dirname(from_file), file_part.replace("\\", "/")))
    return None if target.startswith("../") or target == ".." else target


class _Refs:
    """Reference handling for one specification file: local pointers are followed, others become placeholders (B2, B3)."""

    def __init__(self, spec: dict, path: str, out: RepoExtract):
        self.spec, self.path, self.out = spec, path, out

    def placeholder(self, ref: str) -> str:
        f, p = split_ref(ref)
        target = ref_target(self.path, f)
        if target is None:
            reason = f"reference {ref} leaves the repository or is not a relative path; not followed"
            if not any(u.get("reason") == reason for u in self.out.route_unknowns):
                self.out.route_unknowns.append({"file": self.path, "line": 0, "kind": "spec_ref", "reason": reason})
            return f"{REF_PREFIX}unresolved:{ref}"
        key = f"{REF_PREFIX}{target}#{p}"
        if not any(r["ref"] == key for r in self.out.spec_refs):
            self.out.spec_refs.append({"from_file": self.path, "target_path": target, "pointer": p, "ref": key})
        return key

    def schema_name(self, ref: str) -> str:
        f, p = split_ref(ref)
        return _ref_name(ref) if not f else self.placeholder(ref)

    def deref(self, node):
        """Follow local $refs (with cycle protection). -> (node, placeholder or None for an external reference)."""
        seen: set = set()
        depth = 0
        while isinstance(node, dict) and "$ref" in node and depth < MAX_REF_DEPTH:
            f, p = split_ref(node["$ref"])
            if f:
                return node, self.placeholder(node["$ref"])
            if p in seen:
                return {}, None
            seen.add(p)
            node = walk_pointer(self.spec, p)
            depth += 1
        return (node if isinstance(node, dict) else {}), None


def json_field(schema: dict, required: bool, ref_name=_ref_name) -> dict:
    """A JSON-schema property -> TIA field: type, required, multi, constraints (allowed, lengths, ranges, pattern, format)."""
    schema = schema or {}
    multi = schema.get("type") == "array"
    inner = schema.get("items") or {} if multi else schema
    t = ref_name(inner["$ref"]) if "$ref" in inner else str(inner.get("type") or "object")
    c = {}
    for k, ck in (("minLength", "min_length"), ("maxLength", "max_length"), ("minimum", "minimum"), ("maximum", "maximum"),
                  ("pattern", "pattern"), ("minItems", "min_items"), ("maxItems", "max_items"), ("multipleOf", "multiple_of")):
        src = schema if k in ("minItems", "maxItems") else inner
        if k in src and isinstance(src[k], (int, float, str)):
            c[ck] = src[k]
    for k, ck in (("exclusiveMinimum", "exclusive_minimum"), ("exclusiveMaximum", "exclusive_maximum")):
        v = inner.get(k)
        if isinstance(v, bool) and v and ("minimum" if ck == "exclusive_minimum" else "maximum") in c:   # OpenAPI 3.0 boolean form
            c[ck] = c.pop("minimum" if ck == "exclusive_minimum" else "maximum")
        elif isinstance(v, (int, float)) and not isinstance(v, bool):
            c[ck] = v
    if isinstance(inner.get("enum"), list):
        c["allowed"] = [x for x in inner["enum"] if isinstance(x, (str, int, float, bool))]
    if inner.get("format") == "email":
        c["format"] = "email"
    out = {"type": f"List[{t}]" if multi else t, "required": bool(required)}
    if multi:
        out["multi"] = True
    if inner.get("nullable"):
        out["nullable"] = True
    if c:
        out["constraints"] = c
    return out


def schema_record(name: str, s: dict, repo: str, service: str, path: str, line: int, ref_name=_ref_name) -> Schema:
    req = set(s.get("required") or [])
    props = s.get("properties") or {}
    return Schema(id=f"{service}:schema:{name}", service=service, repo=repo, name=name,
                  fields={k: json_field(v if isinstance(v, dict) else {}, k in req, ref_name) for k, v in props.items()},
                  file=path, line=line)


_schema = schema_record          # the name earlier modules used


MAX_EXAMPLE = 4000          # characters of JSON: an example is a sample, not a data dump


def _examples(resp) -> list:
    """The example bodies an OpenAPI response declares: content.<json>.example, content.<json>.examples.*.value, the schema's
    example (OpenAPI 3), or examples.<mime> (Swagger 2). Bounded in size; an $ref to an external example is not fetched."""
    if not isinstance(resp, dict):
        return []
    out = []
    for mime, c in (resp.get("content") or {}).items():
        if "json" not in str(mime) or not isinstance(c, dict):
            continue
        if "example" in c:
            out.append(c["example"])
        for ex in (c.get("examples") or {}).values():
            if isinstance(ex, dict) and "value" in ex:
                out.append(ex["value"])
        sch = c.get("schema")
        if not out and isinstance(sch, dict) and "example" in sch:
            out.append(sch["example"])
    for mime, ex in (resp.get("examples") or {}).items():               # Swagger 2
        if "json" in str(mime):
            out.append(ex)
    return [x for x in out if len(json.dumps(x, default=str)) <= MAX_EXAMPLE]


def _key_at(text: str, key: str, start: int = 0) -> int:
    """Offset of a mapping key written on its own line (YAML `  /pets:`, `'/pets':`, JSON `"/pets":`), from start; -1 when absent.
    A plain substring search would find `/pets:` inside `/owners/{id}/pets:`."""
    m = re.compile(r"""(?m)^[ \t]*[{,]?[ \t]*["']?""" + re.escape(str(key)) + r"""["']?[ \t]*:""").search(text, start)
    if m is None:                                                    # one-line JSON: no key starts a line
        m = re.compile(r'"' + re.escape(str(key)) + r'"\s*:').search(text, start)
    return m.start() if m else -1


def _line_at(text: str, offset: int) -> int:
    return text.count("\n", 0, offset) + 1 if offset >= 0 else 1


def server_prefix(spec: dict) -> str:
    """OpenAPI 3: the path of the servers' URL is part of every route (`url: https://host/petclinic/api` serves /owners at
    /petclinic/api/owners). Used only when every server agrees on one literal path; a templated path ({basePath}) is not guessed."""
    urls = [s.get("url") for s in (spec.get("servers") or []) if isinstance(s, dict) and isinstance(s.get("url"), str)]
    paths = set()
    for u in urls:
        rest = u.split("://", 1)[1] if "://" in u else u
        path = "/" + rest.split("/", 1)[1] if "://" in u and "/" in rest else (rest if rest.startswith("/") else "")
        paths.add(path.split("?")[0].rstrip("/"))
    if len(paths) != 1:
        return ""
    p = paths.pop()
    return "" if "{" in p else p


def _text(v, limit: int):
    if not isinstance(v, str) or not v.strip():
        return None
    v = " ".join(v.split())
    return v if len(v) <= limit else v[: limit - 3] + "..."


def error_status(code) -> object | None:
    """A documented error response key: 409, '4XX', '5XX' or 'default'; None for anything else (success, informational)."""
    s = str(code).strip().upper()
    if s.isdigit():
        return int(s) if int(s) >= 400 else None
    if s in ("4XX", "5XX"):
        return s
    return "default" if s == "DEFAULT" else None


def _body_schema(resp: dict):
    """The JSON body schema of a response (OpenAPI 3 content.<json>.schema, Swagger 2 schema)."""
    cont = (resp or {}).get("content") or {}
    sch = next((v.get("schema") for k, v in cont.items() if "json" in str(k) and isinstance(v, dict)), None)
    return sch if isinstance(sch, dict) else ((resp or {}).get("schema") if isinstance((resp or {}).get("schema"), dict) else None)


MAX_TESTING_ITEMS = 60


def _small(v):
    """A default / example value kept for a tester: scalars and small structures only."""
    if isinstance(v, (str, int, float, bool)) or v is None:
        return v if not isinstance(v, str) else v[:300]
    return v if len(json.dumps(v, default=str)) <= MAX_EXAMPLE else None


def _field_docs(schema, refs, depth: int = 0) -> dict:
    """What a body schema says about each field beyond its type and rules: description, example, default, format, read-only.
    Local references are followed (one level of nesting is named parent.child)."""
    sch, _ = refs.deref(schema) if isinstance(schema, dict) else ({}, None)
    if sch.get("type") == "array" and isinstance(sch.get("items"), dict):
        sch, _ = refs.deref(sch["items"])
    out = {}
    for name, raw in list((sch.get("properties") or {}).items())[:MAX_TESTING_ITEMS]:
        f, _ = refs.deref(raw) if isinstance(raw, dict) else ({}, None)
        d = {k: v for k, v in (("description", _text(f.get("description"), MAX_ERROR_DESCRIPTION)), ("example", _small(f.get("example"))),
                                ("default", _small(f.get("default"))), ("format", f.get("format") if isinstance(f.get("format"), str) else None),
                                ("read_only", True if f.get("readOnly") else None), ("write_only", True if f.get("writeOnly") else None))
             if v is not None}
        if d:
            out[str(name)] = d
        if depth == 0 and isinstance(raw, dict):
            for k, v in _field_docs(raw, refs, 1).items():
                out[f"{name}.{k}"] = v
    return out


def _security_schemes(spec: dict) -> dict:
    """name -> how a tester authenticates: type, where the credential goes, the scheme, the token URL and scopes."""
    raw = ((spec.get("components") or {}).get("securitySchemes") or spec.get("securityDefinitions") or {})
    out = {}
    for name, sc in list(raw.items())[:20] if isinstance(raw, dict) else []:
        if not isinstance(sc, dict):
            continue
        d = {k: sc[k] for k in ("type", "in", "name", "scheme", "bearerFormat", "openIdConnectUrl", "flow", "authorizationUrl",
                                "tokenUrl") if isinstance(sc.get(k), str)}
        for fname, flow in ((sc.get("flows") or {}).items() if isinstance(sc.get("flows"), dict) else []):
            if isinstance(flow, dict):
                d.setdefault("flows", {})[fname] = {k: flow[k] for k in ("authorizationUrl", "tokenUrl") if isinstance(flow.get(k), str)}
                if isinstance(flow.get("scopes"), dict):
                    d["flows"][fname]["scopes"] = sorted(map(str, flow["scopes"]))[:MAX_TESTING_ITEMS]
        if isinstance(sc.get("scopes"), dict):
            d["scopes"] = sorted(map(str, sc["scopes"]))[:MAX_TESTING_ITEMS]
        if isinstance(sc.get("description"), str):
            d["description"] = _text(sc["description"], MAX_ERROR_DESCRIPTION)
        out[str(name)] = d
    return out


def _servers(spec: dict) -> list:
    if "openapi" in spec:
        return [{"url": x["url"], **({"description": _text(x.get("description"), 200)} if x.get("description") else {})}
                for x in (spec.get("servers") or []) if isinstance(x, dict) and isinstance(x.get("url"), str)][:5]
    host = spec.get("host")
    if not isinstance(host, str):
        return []
    return [{"url": f"{sch}://{host}{spec.get('basePath') or ''}"} for sch in (spec.get("schemes") or ["https"]) if isinstance(sch, str)][:5]


def testing_details(spec: dict, item: dict, op: dict, refs, security, schemes: dict, servers: list) -> dict:
    """What a test agent needs beyond the contract (11 Dec 2026): content types, servers, how to authenticate, what each parameter and
    body field means with its default and example, request examples, what every response (success too) means, and external docs.
    Shown and handed to testing agents; never compared as contract (a reworded description is not a change for consumers)."""
    out: dict = {}
    body, _ = refs.deref(op.get("requestBody") or {})
    consumes = list((body.get("content") or {}).keys()) or op.get("consumes") or spec.get("consumes") or []
    produces = set(op.get("produces") or spec.get("produces") or [])
    responses = {}
    for code, raw in (op.get("responses") or {}).items():
        r, _ = refs.deref(raw)
        produces |= set((r.get("content") or {}).keys())
        d = {k: v for k, v in (("description", _text(r.get("description"), MAX_ERROR_DESCRIPTION)),
                                ("headers", sorted(map(str, r.get("headers") or {}))[:20] or None)) if v}
        if d:
            responses[str(code)] = d
    params = []
    for raw in (item.get("parameters") or []) + (op.get("parameters") or []):
        prm, external = refs.deref(raw)
        if external or not isinstance(prm, dict) or prm.get("in") == "body":
            continue
        sch = prm.get("schema") if isinstance(prm.get("schema"), dict) else prm
        d = {k: v for k, v in (("description", _text(prm.get("description"), MAX_ERROR_DESCRIPTION)),
                                ("example", _small(prm.get("example", sch.get("example")))), ("default", _small(sch.get("default"))),
                                ("format", sch.get("format") if isinstance(sch.get("format"), str) else None),
                                ("deprecated", True if prm.get("deprecated") else None)) if v is not None}
        if d:
            params.append({"name": prm.get("name"), "in": prm.get("in"), **d})
    req_examples, field_docs = [], {}
    for mime, c in (body.get("content") or {}).items():
        if isinstance(c, dict):
            if "example" in c:
                req_examples.append(c["example"])
            req_examples += [x["value"] for x in (c.get("examples") or {}).values() if isinstance(x, dict) and "value" in x]
            if "json" in str(mime) and isinstance(c.get("schema"), dict):
                field_docs = field_docs or _field_docs(c["schema"], refs)
                if not req_examples and "example" in c["schema"]:
                    req_examples.append(c["schema"]["example"])
    for raw in (op.get("parameters") or []):                         # Swagger 2 body parameter
        prm, _ = refs.deref(raw)
        if isinstance(prm, dict) and prm.get("in") == "body" and isinstance(prm.get("schema"), dict):
            field_docs = field_docs or _field_docs(prm["schema"], refs)
            if "example" in prm["schema"]:
                req_examples.append(prm["schema"]["example"])
    req_examples = [x for x in (_small(x) for x in req_examples) if x is not None][:5]
    resp_docs = {}
    for code, raw in (op.get("responses") or {}).items():
        if str(code).startswith("2"):
            r, _ = refs.deref(raw)
            sch = _body_schema(r)
            if isinstance(sch, dict):
                resp_docs = _field_docs(sch, refs)
            break
    used = {k for req in (security or []) if isinstance(req, dict) for k in req}
    ext = op.get("externalDocs") if isinstance(op.get("externalDocs"), dict) else None
    for k, v in (("consumes", list(consumes)[:10]), ("produces", sorted(produces)[:10]), ("servers", servers),
                 ("security_schemes", {k: schemes[k] for k in sorted(used) if k in schemes}), ("parameters", params[:MAX_TESTING_ITEMS]),
                 ("request_body", {k2: v2 for k2, v2 in (("required", bool(body.get("required")) if body else None),
                                                          ("description", _text(body.get("description"), MAX_ERROR_DESCRIPTION)),
                                                          ("examples", req_examples or None), ("fields", field_docs or None))
                                   if v2 is not None} or None),
                 ("response_fields", resp_docs), ("responses", responses),
                 ("external_docs", ext.get("url") if ext and isinstance(ext.get("url"), str) else None)):
        if v:
            out[k] = v
    return out


def extract_openapi(repo: str, service: str, path: str, text: str, strip: tuple = ()) -> RepoExtract:
    out = RepoExtract(repo=repo, service=service, commit="", extractor_version=EXTRACTOR_VERSION)
    if len(text) > MAX_SPEC:
        out.files_failed.append({"file": path, "error": "specification larger than 10 MB"})
        return out
    try:
        spec = json.loads(text) if path.lower().endswith(".json") else yaml.safe_load(text)
    except (json.JSONDecodeError, yaml.YAMLError) as e:
        out.files_failed.append({"file": path, "error": f"specification does not parse: {str(e)[:80]}"})
        return out
    if not isinstance(spec, dict) or not ("openapi" in spec or "swagger" in spec):
        out.non_python_files = 1                                       # named like a specification but is not one
        return out
    refs = _Refs(spec, path, out)
    out.files_analysed = 1
    comps = (spec.get("components") or {}).get("schemas") or spec.get("definitions") or {}
    for name, s in comps.items():
        if isinstance(s, dict):
            if isinstance(s.get("enum"), list) and s.get("type") in ("string", "integer"):
                out.enums[name] = [x for x in s["enum"] if isinstance(x, (str, int))]
            out.schemas.append(schema_record(name, s, repo, service, path, _line_at(text, _key_at(text, name)), refs.schema_name))
    if not isinstance(spec.get("paths"), dict):
        return out                                                     # a component library: its schemas only
    base = server_prefix(spec) if "openapi" in spec else (spec.get("basePath") or "").rstrip("/")
    info = spec.get("info") if isinstance(spec.get("info"), dict) else {}
    api = {k: v for k, v in (("api_title", _text(info.get("title"), MAX_SUMMARY)),
                             ("api_version", _text(str(info["version"]) if info.get("version") is not None else None, 40))) if v}
    root_sec = spec.get("security")
    schemes, servers = _security_schemes(spec), _servers(spec)
    for p, item in spec["paths"].items():
        item, _ = refs.deref(item)
        if not isinstance(item, dict) or not str(p).startswith("/"):
            continue
        shared = item.get("parameters") or []
        at = _key_at(text, p)
        controller = item.get("x-openapi-router-controller")
        for m in METHODS:
            op = item.get(m)
            if not isinstance(op, dict):
                continue
            full = base + p
            np_ = normalize_path(full, strip)
            oid = op.get("operationId") or f"{m.upper()} {full}"
            line = _line_at(text, _key_at(text, m, at) if at >= 0 else -1)      # the operation's own line (get:, post:) under its path
            params, req_schema = [], None
            for raw in shared + (op.get("parameters") or []):
                prm, external = refs.deref(raw)
                if external:
                    params.append({"name": None, "in": None, "ref": external})   # resolved at assembly (B3)
                    continue
                if not isinstance(prm, dict):
                    continue
                if prm.get("in") == "body":                              # Swagger 2 body parameter
                    sch = prm.get("schema") or {}
                    req_schema = refs.schema_name(sch["$ref"]) if "$ref" in sch else None
                    continue
                if prm.get("in") not in ("path", "query", "header", "cookie"):
                    continue
                sch = prm.get("schema") or {k: v for k, v in prm.items() if k in ("type", "enum", "minimum", "maximum", "pattern", "maxLength", "minLength", "items")}
                params.append({"name": prm.get("name"), "in": prm["in"],
                               **json_field(sch, prm.get("required") or prm["in"] == "path", refs.schema_name)})
            body_obj, body_ext = refs.deref(op.get("requestBody") or {})
            if body_ext:
                req_schema = body_ext
            body = body_obj.get("content") or {}
            js = next((v.get("schema") for k, v in body.items() if "json" in k and isinstance(v, dict)), None)
            if isinstance(js, dict):
                if "$ref" in js:
                    req_schema = refs.schema_name(js["$ref"])
                elif js.get("properties"):
                    req_schema = f"{oid}Request".replace(" ", "_")
                    out.schemas.append(schema_record(req_schema, js, repo, service, path, line, refs.schema_name))
            status, resp, shape = None, None, None
            errors = []
            responses = op.get("responses") or {}
            for code, raw in sorted(responses.items(), key=lambda kv: str(kv[0])):
                r, external = refs.deref(raw)
                if str(code).startswith("2") and status is None:
                    status = int(code) if str(code).isdigit() else None
                    sch = _body_schema(r)
                    if external:
                        resp = external
                    elif isinstance(sch, dict):
                        shape = "list" if sch.get("type") == "array" else "object"
                        inner = sch.get("items") if shape == "list" else sch
                        if isinstance(inner, dict) and "$ref" in inner:
                            resp = refs.schema_name(inner["$ref"])
                    continue
                err = error_status(code)
                if err is None:
                    continue
                entry = {"status": err, "description": _text((r or {}).get("description"), MAX_ERROR_DESCRIPTION),
                         "schema": None, "file": path, "line": line}
                if external:
                    entry["schema"] = external                        # a response object in another file: resolved at assembly
                    entry["ref_kind"] = "response"
                else:
                    sch = _body_schema(r)
                    if isinstance(sch, dict):
                        inner = sch.get("items") if sch.get("type") == "array" else sch
                        if isinstance(inner, dict) and "$ref" in inner:
                            entry["schema"] = refs.schema_name(inner["$ref"])
                        elif isinstance(inner, dict) and inner.get("properties"):
                            entry["schema"] = re.sub(r"[^A-Za-z0-9_]", "_", f"{oid}_{err}_Error")
                            out.schemas.append(schema_record(entry["schema"], inner, repo, service, path, line, refs.schema_name))
                errors.append(entry)
            for code, r in responses.items():                            # example / expected responses, success and error alike
                for ex_body in _examples(refs.deref(r)[0]):
                    out.api_examples.append({"method": m.upper(), "norm_path": np_, "status": int(code) if str(code).isdigit() else None,
                                             "body": ex_body, "partial": False, "source": "openapi", "file": path,
                                             "line": line})
            sec = op.get("security", root_sec)
            auth = sorted({f"security:{k}" + (f"[{','.join(v)}]" if v else "") for req in (sec or []) if isinstance(req, dict) for k, v in req.items()})
            tags = [str(t)[:80] for t in (op.get("tags") or []) if isinstance(t, (str, int))][:MAX_TAGS]
            op_id = op.get("operationId") if isinstance(op.get("operationId"), str) else None
            ctl = op.get("x-openapi-router-controller", controller)
            doc = {"summary": _text(op.get("summary"), MAX_SUMMARY), "description": _text(op.get("description"), MAX_DESCRIPTION),
                   "tags": tags, "operation_id": op_id, "file": path, "line": line,
                   # Connexion: the controller module the operation id is relative to (where the handler is: see merge_specifications)
                   **({"controller": ctl} if isinstance(ctl, str) and ctl else {}), **api}
            try:
                testing = testing_details(spec, item, op, refs, sec, schemes, servers)
            except (TypeError, AttributeError, ValueError):            # an unusual document shape: the contract is still read
                testing = {}
            if testing:
                doc["testing"] = testing
            out.endpoints.append(Endpoint(id=f"{service}:{m.upper()} {np_}", service=service, repo=repo, method=m.upper(), path=full, norm_path=np_,
                                          handler=f"openapi:{oid}", handler_id=f"{repo}:{path}::openapi:{m.upper()} {full}", file=path,
                                          line=line, response_schema=resp, request_schemas=[req_schema] if req_schema else [],
                                          params=params, response_shape=shape, success_status=status, auth=auth, source="openapi",
                                          doc=doc if (doc["summary"] or doc["description"] or tags or doc["operation_id"] or api or doc.get("testing")) else None,
                                          deprecated=bool(op.get("deprecated")), errors=errors,
                                          operation=op_id.rsplit(".", 1)[-1] if op_id else None))
    return out
