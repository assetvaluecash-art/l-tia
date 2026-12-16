"""OpenAPI check: one OpenAPI (Swagger) document, YAML or JSON, of a repository against the code, endpoint by endpoint, from the current graph (GET /api/v1/spec-check).

For every operation the document declares: whether a handler in the code serves it ("code + spec") or only the document has it ("spec only");
with ``include_code_only`` also the code endpoints of the same services the document does not mention ("code only"). Each endpoint carries
its node in the code graph and the nodes one step from it (documentation, errors, request, response, their fields, the handler), the error
statuses on both sides and the specification drift (tia.specdrift).
"""
from __future__ import annotations

from .models import RepoExtract
from .specdrift import _DOC_ROUTE, drift

NEIGHBOURS_MAX = 40          # direct edges of an endpoint besides its own structure (tests, callers, screens): enough to see, not a hairball


def spec_files(ex: RepoExtract) -> list[dict]:
    """The OpenAPI documents of a repository, with how many operations each declares."""
    count: dict = {}
    for e in ex.endpoints:
        f = e.file if e.source == "openapi" else e.spec_file
        if f:
            count[f] = count.get(f, 0) + 1
    return [{"file": f, "operations": n} for f, n in sorted(count.items())]


def _spec_of(e) -> str | None:
    return e.file if e.source == "openapi" else e.spec_file


def check(ex: RepoExtract, g, spec: str | None = None, include_code_only: bool = True) -> dict:
    files = spec_files(ex)
    if spec is None and files:
        spec = max(files, key=lambda x: x["operations"])["file"]
    if spec and spec not in {f["file"] for f in files}:
        raise KeyError(f"'{spec}' declares no operation TIA found in this repository")
    in_spec = [e for e in ex.endpoints if spec and _spec_of(e) == spec]
    services = {e.service for e in in_spec}
    # code-only endpoints of the same services; the routes that serve the documentation itself (Swagger UI, /v3/api-docs) are not listed
    extra = [e for e in ex.endpoints if include_code_only and e.source == "code" and not e.spec_file and e.service in services
             and not _DOC_ROUTE.search(f"{e.path} {e.handler}")]
    chosen = sorted(in_spec + extra, key=lambda e: (e.norm_path, e.method))
    ids = {e.id for e in chosen}

    out_edges: dict = {i: [] for i in ids}
    for ed in g.edges:
        a, b = ed.src.split("#", 1)[0], ed.dst.split("#", 1)[0]
        if a in ids:
            out_edges[a].append(ed)
        elif b in ids:
            out_edges[b].append(ed)
    drifts: dict = {}
    for d in drift(ex):
        if d["endpoint"] in ids:
            drifts.setdefault(d["endpoint"], []).append({k: d[k] for k in ("rule", "kind", "item", "detail")})

    endpoints = [_entry(e, g, out_edges[e.id], drifts.get(e.id, [])) for e in chosen]
    by = lambda s: sum(1 for x in endpoints if x["source"] == s)                               # noqa: E731
    return {"repository": ex.repo, "commit": ex.commit, "spec": spec, "spec_files": files,
            "summary": {"operations": len(in_spec), "code + spec": by("code + spec"), "spec only": by("spec only"),
                        "code only": by("code only"), "match": sum(1 for x in endpoints if x["verdict"] == "match"),
                        "differs": sum(1 for x in endpoints if x["verdict"] == "differs"),
                        "drift": sum(len(x["drift"]) for x in endpoints)},
            "endpoints": endpoints}


def _entry(e, g, edges: list, drift_items: list) -> dict:
    source = "spec only" if e.source == "openapi" else ("code + spec" if e.spec_file else "code only")
    node = g.nodes.get(e.id, {})
    keep, links, side = {e.id}, [], 0
    for ed in edges:
        own = ed.src.startswith(e.id + "#") or ed.dst.startswith(e.id + "#")
        if not own and ed.src != e.id and ed.dst != e.id:
            continue
        if not own:
            side += 1
            if side > NEIGHBOURS_MAX:
                continue
        keep |= {ed.src, ed.dst}
        links.append({"id": f"{ed.src}|{ed.rel}|{ed.dst}", "source": ed.src, "target": ed.dst, "rel": ed.rel, "status": ed.status})
    nodes = [{"id": n, "label": _label(n, g.nodes.get(n, {})), **_plain(g.nodes.get(n, {}))} for n in sorted(keep)]
    handler = next((ed.src for ed in edges if ed.dst == e.id and ed.rel == "HANDLES"), None)
    err_nodes = [g.nodes[x] for x in keep if x.startswith(e.id + "#error:") and g.nodes.get(x, {}).get("type") == "error"]
    errors = sorted(({k: n.get(k) for k in ("status", "description", "schema", "source")} for n in err_nodes), key=lambda x: str(x["status"]))
    real = [d for d in drift_items if d["rule"] != "DRIFT-UNVERIFIED"]
    verdict = "spec only" if source == "spec only" else "not in spec" if source == "code only" else ("differs" if real else "match")
    return {"id": e.id, "method": e.method, "path": e.path, "source": source, "verdict": verdict,
            "operation_id": (e.doc or {}).get("operation_id") or e.operation, "summary": (e.doc or {}).get("summary") or node.get("summary"),
            "description": (e.doc or {}).get("description"), "tags": list((e.doc or {}).get("tags") or []), "deprecated": e.deprecated,
            "spec_file": _spec_of(e), "spec_line": e.line if e.source == "openapi" else e.spec_line,
            "code_file": e.file if e.source == "code" else None, "code_line": e.line if e.source == "code" else None,
            "handler": (g.nodes.get(handler, {}).get("name") or e.handler or None) if e.source == "code" else None,
            "success_status": e.success_status, "errors": errors, "drift": drift_items,
            "request_fields": sorted(x.split("#request:", 1)[1] for x in keep if "#request:" in x),
            "response_fields": sorted(x.split("#response:", 1)[1] for x in keep if "#response:" in x and ":example" not in x),
            "nodes": nodes, "edges": links}


def _label(nid: str, n: dict) -> str:
    t = n.get("type")
    if "#" in nid:
        part = nid.split("#", 1)[1]
        if t == "doc":
            return f"doc: {(n.get('summary') or 'documentation')[:40]}"
        if t == "error":
            return f"error {n.get('status') or part.split(':')[-1]}"
        if t == "field":
            return f"{part.split(':')[-1]} ({n.get('in') or 'field'})"
        return part.replace(":", " ")
    return n.get("name") or n.get("qualname") or nid.rsplit(":", 1)[-1]


def _plain(n: dict) -> dict:
    return {k: v for k, v in n.items() if k not in ("id", "label") and isinstance(v, (str, int, float, bool, list, type(None)))}
