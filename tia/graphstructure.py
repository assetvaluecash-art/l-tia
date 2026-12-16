"""Use-case structure in the graph (docs/GRAPH-SCHEMA.md): screens, elements and locators for automation; requests, responses and fields for
API testing; business rules found in code. The facts are the ones the extractors already produce (tia.extract_ui pages, schemas and
endpoint parameters, function filters); this module stores them as nodes and relationships so a retriever can walk them.

None of these relationships carries impact: adding them changes no analysis result. Values a UI loads at run time stay "dynamic" as the
extractor reports them; nothing is guessed.
"""
from __future__ import annotations

import json

from .graphschema import LIMITS
from .models import normalize_path
from .models import CONTRACT_CONFIRMED, INFERRED, SOURCE_CONFIRMED, Edge


def _limits(constraints: dict) -> dict:
    """Constraint values as flat scalar properties (a graph store keeps no nested maps)."""
    out = {}
    for k, v in (constraints or {}).items():
        if k in LIMITS and isinstance(v, (str, int, float, bool)):
            out[k] = v
        elif k in LIMITS:
            out[k] = json.dumps(v, sort_keys=True, default=str)
    return out


def _options(el: dict) -> list:
    out = []
    for o in el.get("options", []):
        v = o.get("value")
        if v == "":
            continue                                    # the "Choose ..." placeholder is not a value
        v = v if v is not None else o.get("text")
        if v not in (None, "") and str(v) not in out:
            out.append(str(v))
    return out


_INDEX: dict = {}


def function_index(ex) -> tuple:
    """(by id, by short name) of an extract's functions, built once per extract (a per-endpoint rebuild made a repository of 35,000
    functions and 1,000 endpoints take minutes). Keyed by the extract object; the latest few are kept."""
    key = id(ex)
    hit = _INDEX.get(key)
    if hit is not None and hit[0] is ex and hit[1] == len(ex.functions):
        return hit[2]
    by_id = {f.id: f for f in ex.functions}
    by_name: dict = {}
    for f in ex.functions:
        by_name.setdefault(f.qualname.split(".")[-1], []).append(f)
    if len(_INDEX) > 16:
        _INDEX.clear()
    _INDEX[key] = (ex, len(ex.functions), (by_id, by_name))
    return by_id, by_name


def _statuses(ex, handler_id: str) -> list:
    """Error statuses the handler (the functions it calls, resolved by unique name, and the code the framework runs for it) answers with.
    The walk lives in the rules layer (contracts.handler_statuses), which the contract comparison uses too."""
    from .contracts import handler_statuses
    return handler_statuses(function_index(ex), handler_id)


def add_structure(g, extracts: dict):
    endpoints_by_key: dict = {}
    for ex in extracts.values():
        for e in ex.endpoints:
            endpoints_by_key.setdefault((e.method, e.norm_path), []).append(e.id)
    for repo, ex in sorted(extracts.items()):
        ev = lambda file, line, repo=repo, ex=ex: {"repo": repo, "file": file, "line": line, "commit": ex.commit}    # noqa: E731
        _api(g, repo, ex, ev)
        _ui(g, repo, ex, ev, endpoints_by_key)
        _rules(g, repo, ex, ev)


def _api(g, repo, ex, ev):
    schemas = {s.name: s for s in ex.schemas}
    enums = ex.enums or {}
    examples: dict = {}
    # every collection is walked in a fixed order: the same inputs must build the same graph, whether extracted in full or incrementally
    for x in sorted(ex.api_examples, key=lambda x: (x["method"], x["norm_path"], x.get("status") or 0, x["source"], x.get("file") or "",
                                                    x.get("line") or 0, json.dumps(x.get("body"), sort_keys=True, default=str))):
        examples.setdefault((x["method"], x["norm_path"]), []).append(x)

    def field(owner: str, place: str, name: str, spec: dict):
        fid = f"{owner}:{place}:{name}"
        t = str(spec.get("type") or "")
        base = t.split("[")[-1].split("<")[-1].strip("]> ").split(".")[-1]
        # every extractor writes constraints["allowed"]; this read only "enum", so allowed values given that way never reached the
        # graph (plan B0.9)
        cons = spec.get("constraints") or {}
        allowed = [str(v) for v in enums.get(base, [])] or [str(v) for v in (cons.get("allowed") or cons.get("enum") or [])]
        g.add_node(fid, type="field", repo=repo, service=ex.service, name=name, field_type=t or None, required=bool(spec.get("required")),
                   multi=bool(spec.get("multi")), nullable=bool(spec.get("nullable")), **{"in": place},
                   **({"allowed_values": allowed} if allowed else {}), **_limits(spec.get("constraints") or {}))
        return fid

    for e in sorted(ex.endpoints, key=lambda e: e.id):
        rid, sid = f"{e.id}#request", f"{e.id}#response"
        body = next((schemas[n] for n in e.request_schemas if n in schemas), None)
        g.add_node(rid, type="request", repo=repo, service=ex.service, name=f"{e.method} {e.path} request", file=e.file, line=e.line,
                   body_schema=body.name if body else None)
        g.add_edge(Edge(e.id, "ACCEPTS", rid, SOURCE_CONFIRMED, "extract", None, ev(e.file, e.line)))
        for p in sorted(e.params, key=lambda p: (p.get("in") or "query", p["name"])):
            fid = field(rid, p.get("in") or "query", p["name"], {"type": p.get("type"), "required": p.get("required"), "multi": p.get("multi"),
                                                                 "constraints": p.get("constraints") or {}})
            g.add_edge(Edge(rid, "HAS_FIELD", fid, SOURCE_CONFIRMED, "extract", None, ev(e.file, e.line)))
        if body:
            for name, spec in sorted(body.fields.items()):
                fid = field(rid, "body", name, spec)
                g.add_edge(Edge(rid, "HAS_FIELD", fid, SOURCE_CONFIRMED, "extract", None, ev(body.file, body.line)))
        resp = schemas.get(e.response_schema or "")
        g.add_node(sid, type="response", repo=repo, service=ex.service, name=f"{e.method} {e.path} response", file=e.file, line=e.line,
                   schema=resp.name if resp else None, success_status=e.success_status, shape=e.response_shape,
                   error_statuses=_statuses(ex, e.handler_id) if e.source == "code" else [])
        g.add_edge(Edge(e.id, "RETURNS", sid, SOURCE_CONFIRMED, "extract", None, ev(e.file, e.line)))
        if resp:
            for name, spec in sorted(resp.fields.items()):
                fid = field(sid, "body", name, spec)
                g.add_edge(Edge(sid, "HAS_FIELD", fid, SOURCE_CONFIRMED, "extract", None, ev(resp.file, resp.line)))
        _documentation_and_errors(g, repo, ex, ev, e, schemas, field)
        for n, x in enumerate(examples.get((e.method, e.norm_path), []), 1):
            xid = f"{sid}:example{n}"
            g.add_node(xid, type="example", repo=repo, service=ex.service, file=x.get("file"), line=x.get("line"),
                       name=f"{x.get('status') or ''} {x['source']} example".strip(), status=x.get("status"), source=x["source"],
                       partial=bool(x.get("partial")), body_json=json.dumps(x.get("body"), sort_keys=True, default=str),
                       **({"test": x["test"]} if x.get("test") else {}))
            g.add_edge(Edge(sid, "HAS_EXAMPLE", xid, SOURCE_CONFIRMED, f"{x['source']}-example", None, ev(x.get("file"), x.get("line"))))


def _documentation_and_errors(g, repo, ex, ev, e, schemas: dict, field) -> None:
    """Plan B4/B5: the operation's description (doc, DOCUMENTED_BY) and its error responses (error, RETURNS_ERROR). An error the
    specification documents is contract_confirmed; one the code returns is source_confirmed (documented or not)."""
    if e.id in g.nodes:
        if e.doc and e.doc.get("summary"):
            g.nodes[e.id]["summary"] = e.doc["summary"]          # shown beside METHOD /path, never part of the label (plan B10)
        for k in ("description", "operation_id"):
            if e.doc and e.doc.get(k):
                g.nodes[e.id][k] = e.doc[k]
        if e.doc and e.doc.get("tags"):
            g.nodes[e.id]["tags"] = list(e.doc["tags"])
        if e.deprecated:
            g.nodes[e.id]["deprecated"] = True
        spec_file = e.spec_file or (e.file if e.source == "openapi" else None)
        if spec_file:
            spec_line = e.spec_line or e.line
            g.nodes[e.id].update(spec_file=spec_file, spec_line=spec_line, **({"routed_by": e.routed_by} if e.routed_by else {}))
            spid = f"{repo}:spec:{spec_file}"
            if spid not in g.nodes:
                g.add_node(spid, type="specification", repo=repo, service=ex.service, name=spec_file, file=spec_file,
                           **{k: e.doc[f"api_{k}"] for k in ("title", "version") if e.doc and e.doc.get(f"api_{k}")})
            g.add_edge(Edge(spid, "DESCRIBES", e.id, CONTRACT_CONFIRMED, "openapi", None, ev(spec_file, spec_line)))
    if e.doc:
        did = f"{e.id}#doc"
        g.add_node(did, type="doc", repo=repo, service=ex.service, name=f"{e.method} {e.path} documentation",
                   summary=e.doc.get("summary"), description=e.doc.get("description"), tags=list(e.doc.get("tags") or []),
                   operation_id=e.doc.get("operation_id"), file=e.doc.get("file") or e.spec_file or e.file,
                   line=e.doc.get("line") or e.spec_line or e.line, **({"controller": e.doc["controller"]} if e.doc.get("controller") else {}))
        g.add_edge(Edge(e.id, "DOCUMENTED_BY", did, CONTRACT_CONFIRMED, "openapi", None,
                        ev(e.doc.get("file") or e.spec_file or e.file, e.doc.get("line") or e.spec_line or e.line)))
    documented = {err["status"]: err for err in e.errors or []}
    returned = set(_statuses(ex, e.handler_id)) if e.source == "code" else set()
    for status in sorted(set(documented) | returned, key=str):
        err = documented.get(status) or {}
        source = "both" if status in documented and status in returned else ("openapi" if status in documented else "code")
        xid = f"{e.id}#error:{status}"
        g.add_node(xid, type="error", repo=repo, service=ex.service, name=f"{e.method} {e.path} {status}", status=status,
                   description=err.get("description"), schema=err.get("schema"), source=source, documented=status in documented,
                   file=err.get("file") or e.file, line=err.get("line") or e.line)
        g.add_edge(Edge(e.id, "RETURNS_ERROR", xid, SOURCE_CONFIRMED if status in returned else CONTRACT_CONFIRMED,
                        "openapi" if source == "openapi" else "extract", None, ev(err.get("file") or e.file, err.get("line") or e.line)))
        body = schemas.get(err.get("schema") or "")
        if body:
            for name, spec in sorted(body.fields.items()):
                fid = field(xid, "body", name, spec)
                g.add_edge(Edge(xid, "HAS_FIELD", fid, CONTRACT_CONFIRMED, "openapi", None, ev(body.file, body.line)))


def _ui(g, repo, ex, ev, endpoints_by_key):
    if not ex.ui_pages:
        return
    app = f"{repo}:app"
    g.add_node(app, type="application", repo=repo, service=ex.service, name=ex.service,
               frameworks=sorted({p.get("framework") for p in ex.ui_pages if p.get("framework")}))
    g.add_edge(Edge(f"svc:{ex.service}", "HAS_APPLICATION", app, SOURCE_CONFIRMED, "extract", None, ev(None, None)))
    screens = {normalize_path(p["route"]): f"{repo}:screen:{p['page']}" for p in ex.ui_pages if p.get("route")}
    for p in sorted(ex.ui_pages, key=lambda p: (p.get("route") or "~", p["page"])):
        sid = f"{repo}:screen:{p['page']}"
        file = (p.get("files") or [None])[0]
        g.add_node(sid, type="screen", repo=repo, service=ex.service, name=p["page"], route=p.get("route"), component=p.get("component"),
                   framework=p.get("framework"), file=file)
        g.add_edge(Edge(app, "HAS_SCREEN", sid, SOURCE_CONFIRMED, "extract", None, ev(file, None)))
        for i, el in enumerate(p["elements"], 1):
            eid = f"{sid}#el{i}"
            name = el.get("label") or el.get("name") or el.get("text") or el.get("placeholder") or el["tag"]
            g.add_node(eid, type="element", repo=repo, service=ex.service, name=str(name)[:120], tag=el["tag"], input_type=el.get("type"),
                       label=el.get("label"), mandatory=bool(el.get("mandatory")), mandatory_source=el.get("mandatory_source"),
                       repeated=bool(el.get("repeated")), file=file, line=el.get("line"),
                       **({"options": _options(el), "options_source": el.get("options_source")} if el["tag"] == "select" else {}),
                       **_limits(el.get("constraints") or {}))
            g.add_edge(Edge(sid, "HAS_ELEMENT", eid, SOURCE_CONFIRMED, "extract", None, ev(file, el.get("line"))))
            best = el.get("locator") or {}
            for rank, loc in enumerate(el.get("locators") or [], 1):
                lid = f"{eid}#loc{rank}"
                g.add_node(lid, type="locator", repo=repo, service=ex.service, name=loc["strategy"], strategy=loc["strategy"], css=loc.get("css"),
                           xpath=loc.get("xpath"), playwright=loc.get("playwright"), unique=bool(loc.get("unique")),
                           best=loc.get("strategy") == best.get("strategy") and loc.get("xpath") == best.get("xpath"), rank=rank)
                g.add_edge(Edge(eid, "LOCATED_BY", lid, SOURCE_CONFIRMED, "extract", None, ev(file, el.get("line"))))
        for nav in p.get("navigations", []):
            dest = screens.get(normalize_path(nav["to"]))
            if dest and dest != sid:
                g.add_edge(Edge(sid, "NAVIGATES_TO", dest, SOURCE_CONFIRMED, f"ui-{nav['via']}", None, ev(file, nav.get("line"))))
        for c in p.get("api_calls", []):
            hits = endpoints_by_key.get((c.get("method"), c.get("norm_path")), [])
            for hit in hits:
                g.add_edge(Edge(sid, "CALLS_API", hit, SOURCE_CONFIRMED if len(hits) == 1 else INFERRED, "ui-call",
                                None if len(hits) == 1 else "INF-UI-CALL-AMBIGUOUS", ev(file, c.get("line"))))


def rule_id(function_id: str, expr: str, seen: dict) -> str:
    """A rule's id follows its CONDITION, not its position: `<function>#r-<12 hex of sha256(normalised condition)>`, `-2`, `-3` for the same
    condition repeated in one function (line order). A line added above a rule no longer moves a person's decision to another condition
    (hardening plan 2.5)."""
    import hashlib
    base = f"{function_id}#r-{hashlib.sha256(normalised_condition(expr).encode()).hexdigest()[:12]}"
    seen[base] = seen.get(base, 0) + 1
    return base if seen[base] == 1 else f"{base}-{seen[base]}"


def normalised_condition(expr: str) -> str:
    return " ".join(str(expr or "").split())


def _rules(g, repo, ex, ev):
    for f in sorted(ex.functions, key=lambda f: f.id):
        seen: dict = {}
        for flt in sorted(f.filters, key=lambda x: (x.get("line") or 0, x["expr"])):
            rid = rule_id(f.id, flt["expr"], seen)
            g.add_node(rid, type="rule", repo=repo, service=ex.service, name=flt["expr"], expr=flt["expr"], fields=list(flt.get("fields") or []),
                       function=f.qualname, file=f.file, line=flt.get("line"))
            g.add_edge(Edge(f.id, "APPLIES_RULE", rid, SOURCE_CONFIRMED, "extract", None, ev(f.file, flt.get("line"))))
