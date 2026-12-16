"""Resolve OpenAPI references to other files of the repository at assembly (TODO-UPGRADE.md / plan B3, 10 Dec 2026).

``extract_openapi`` leaves ``ref:<path>#<pointer>`` placeholders and records them in ``RepoExtract.spec_refs``; a file's card depends
only on that file. Here, with every card of the commit, the referenced files are read (from git, or the files of an in-memory
extraction) and the placeholders are replaced:

* a schema reference becomes the name of a schema made from the target (``common.yaml#/components/schemas/Error`` -> ``Error``);
* a response reference (an error declared as ``$ref: common.yaml#/components/responses/NotFound``) gets its description and body schema;
* a parameter reference becomes the parameter.

Only relative paths inside the repository are followed (never the network), at most 8 files deep, each at most 10 MB; a loop stops.
What cannot be resolved is reported as a route unknown, and the placeholder is removed rather than left as a type.
"""
from __future__ import annotations

import json
import posixpath
import re
from typing import Callable, Optional

import yaml

from .extract_openapi import MAX_SPEC, REF_PREFIX, _ref_name, json_field, ref_target, schema_record, split_ref, walk_pointer
from .models import RepoExtract

MAX_FILE_DEPTH = 8
_PLACEHOLDER = re.compile(re.escape(REF_PREFIX) + r"[^\]\s,]+")


def _stem(path: str) -> str:
    return posixpath.splitext(posixpath.basename(path))[0]


class _Resolver:
    def __init__(self, out: RepoExtract, read_texts: Optional[Callable[[list], dict]]):
        self.out, self.read_texts = out, read_texts
        self.docs: dict = {}
        self.schema_names: dict = {}             # "path#pointer" -> schema name (or None while being made: a loop)
        self.existing = {s.name for s in out.schemas}

    def load(self, path: str):
        if path not in self.docs:
            text = (self.read_texts([path]) if self.read_texts else {}).get(path)
            doc = None
            if text is not None and len(text) <= MAX_SPEC:
                try:
                    doc = json.loads(text) if path.lower().endswith(".json") else yaml.safe_load(text)
                except (json.JSONDecodeError, yaml.YAMLError):
                    doc = None
            self.docs[path] = doc
        return self.docs[path]

    def node(self, path: str, pointer: str, depth: int):
        """(node, its document path, its pointer) after following $refs; None when it cannot be reached."""
        seen = set()
        while depth <= MAX_FILE_DEPTH:
            doc = self.load(path)
            if doc is None:
                return None
            node = walk_pointer(doc, pointer) if pointer else doc
            if not (isinstance(node, dict) and "$ref" in node):
                return (node, path, pointer) if node is not None else None
            f, p = split_ref(node["$ref"])
            target = ref_target(path, f) if f else path
            if target is None or (target, p) in seen:
                return None
            seen.add((target, p))
            if f:
                depth += 1
            path, pointer = target, p
        return None

    def ref_name_in(self, doc_path: str, depth: int) -> Callable[[str], str]:
        """The ref_name function for schemas made from doc_path: its references resolve relative to it."""
        def name(ref: str) -> str:
            f, p = split_ref(ref)
            if not f and not (p.startswith("/components/schemas/") or p.startswith("/definitions/")):
                return _ref_name(ref)
            target = ref_target(doc_path, f) if f else doc_path
            return (self.schema(target, p, depth + (1 if f else 0)) or "object") if target else "object"
        return name

    def schema(self, path: str, pointer: str, depth: int) -> Optional[str]:
        key = f"{path}#{pointer}"
        if key in self.schema_names:
            return self.schema_names[key] or _ref_name(pointer or _stem(path))     # a loop: refer by name
        if depth > MAX_FILE_DEPTH:
            return None
        hit = self.node(path, pointer, depth)
        if hit is None or not isinstance(hit[0], dict):
            return None
        node, at, ptr = hit
        name = ptr.rsplit("/", 1)[-1] if ptr else _stem(at)
        self.schema_names[key] = None
        if name not in self.existing and (node.get("properties") or node.get("type") or node.get("enum")):
            self.existing.add(name)
            self.out.schemas.append(schema_record(name, node, self.out.repo, self.out.service_of(at), at, 1,
                                                  self.ref_name_in(at, depth)))
        self.schema_names[key] = name
        return name

    def placeholder_schema(self, placeholder: str) -> Optional[str]:
        target, _, pointer = placeholder[len(REF_PREFIX):].partition("#")
        if target.startswith("unresolved:"):
            return None
        return self.schema(target, pointer, 1)

    def response(self, placeholder: str) -> Optional[tuple]:
        target, _, pointer = placeholder[len(REF_PREFIX):].partition("#")
        hit = None if target.startswith("unresolved:") else self.node(target, pointer, 1)
        if hit is None or not isinstance(hit[0], dict):
            return None
        node, at, ptr = hit
        cont = node.get("content") or {}
        sch = next((v.get("schema") for k, v in cont.items() if "json" in str(k) and isinstance(v, dict)), None) or node.get("schema")
        schema_name = None
        if isinstance(sch, dict):
            inner = sch.get("items") if sch.get("type") == "array" else sch
            if isinstance(inner, dict) and "$ref" in inner:
                schema_name = self.ref_name_in(at, 1)(inner["$ref"])
            elif isinstance(inner, dict) and inner.get("properties"):
                schema_name = re.sub(r"[^A-Za-z0-9_]", "_", f"{_stem(at)}_{(ptr or 'response').rsplit('/', 1)[-1]}")
                if schema_name not in self.existing:
                    self.existing.add(schema_name)
                    self.out.schemas.append(schema_record(schema_name, inner, self.out.repo, self.out.service_of(at), at, 1,
                                                          self.ref_name_in(at, 1)))
        desc = node.get("description")
        desc = " ".join(desc.split())[:500] if isinstance(desc, str) and desc.strip() else None
        return desc, schema_name

    def parameter(self, placeholder: str) -> Optional[dict]:
        target, _, pointer = placeholder[len(REF_PREFIX):].partition("#")
        hit = None if target.startswith("unresolved:") else self.node(target, pointer, 1)
        if hit is None or not isinstance(hit[0], dict) or hit[0].get("in") not in ("path", "query", "header", "cookie"):
            return None
        prm, at, _ = hit
        sch = prm.get("schema") or {k: v for k, v in prm.items() if k in ("type", "enum", "minimum", "maximum", "pattern", "maxLength", "minLength", "items")}
        return {"name": prm.get("name"), "in": prm["in"],
                **json_field(sch, prm.get("required") or prm["in"] == "path", self.ref_name_in(at, 1))}


def resolve_spec_refs(out: RepoExtract, read_texts: Optional[Callable[[list], dict]] = None) -> None:
    """Replace every ``ref:`` placeholder in endpoints and schemas; report what cannot be resolved (B3)."""
    if not out.spec_refs and not any(_has_placeholder(e) for e in out.endpoints):
        return
    r = _Resolver(out, read_texts)
    unknown: dict = {}

    def note(placeholder: str, where: str):
        if not placeholder.startswith(REF_PREFIX + "unresolved:"):      # already reported when the file was read
            unknown.setdefault(placeholder, where)

    def schema_or_none(value: Optional[str], where: str) -> Optional[str]:
        if not value or not value.startswith(REF_PREFIX):
            return value
        name = r.placeholder_schema(value)
        if name is None:
            note(value, where)
        return name

    for e in out.endpoints:
        e.response_schema = schema_or_none(e.response_schema, e.file)
        e.request_schemas = [n for n in (schema_or_none(x, e.file) for x in e.request_schemas) if n]
        params = []
        for p in e.params:
            if p.get("ref"):
                resolved = r.parameter(p["ref"])
                if resolved is None:
                    note(p["ref"], e.file)
                else:
                    params.append(resolved)
            else:
                params.append(_types_resolved(p, r, note, e.file))
        e.params = params
        for err in e.errors:
            if err.pop("ref_kind", None) == "response":
                placeholder = err.get("schema") or ""
                got = r.response(placeholder)
                if got is None:
                    note(placeholder, err.get("file") or e.file)
                    err["schema"] = None
                else:
                    err["description"] = err.get("description") or got[0]
                    err["schema"] = got[1]
            else:
                err["schema"] = schema_or_none(err.get("schema"), err.get("file") or e.file)
    for s in list(out.schemas):
        s.fields = {k: _types_resolved(v, r, note, s.file) for k, v in s.fields.items()}
    for placeholder, where in sorted(unknown.items()):
        target = placeholder[len(REF_PREFIX):]
        out.route_unknowns.append({"file": where, "line": 0, "kind": "spec_ref",
                                   "reason": f"OpenAPI reference to {target} could not be resolved (file missing, outside the repository, "
                                             "not parseable, or the pointer does not exist)"})


def _has_placeholder(e) -> bool:
    return (str(e.response_schema or "").startswith(REF_PREFIX) or any(str(x).startswith(REF_PREFIX) for x in e.request_schemas)
            or any(p.get("ref") for p in e.params) or any(str(err.get("schema") or "").startswith(REF_PREFIX) for err in e.errors))


def _types_resolved(field: dict, r: _Resolver, note, where: str) -> dict:
    """A field / parameter whose type names a placeholder (``ref:...`` or ``List[ref:...]``) gets the schema name, else ``object``."""
    t = field.get("type")
    if not isinstance(t, str) or REF_PREFIX not in t:
        return field

    def sub(m):
        name = r.placeholder_schema(m.group(0))
        if name is None:
            note(m.group(0), where)
        return name or "object"
    return {**field, "type": _PLACEHOLDER.sub(sub, t)}
