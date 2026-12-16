"""Parity (docs/plans/RETRIEVER-PLAN.md 13.3): every landscape query on Neo4j against its in-memory reference on the same graph version,
row for row. A difference is reported with the query, its parameters and the first differing rows; the gate is 100% equal.
"""
from __future__ import annotations

import json
from typing import Optional

from . import reads
from .landscape import read_graph


def _norm(x):
    return json.loads(json.dumps(x, sort_keys=True, default=list))


def _diff(name: str, params: dict, want, got, out: list):
    w, g = _norm(want), _norm(got)
    if w == g:
        return
    first = None
    if isinstance(w, list) and isinstance(g, list):
        for i, (a, b) in enumerate(zip(w, g)):
            if a != b:
                first = {"index": i, "reference": a, "neo4j": b}
                break
        if first is None:
            first = {"lengths": [len(w), len(g)], "extra_reference": w[len(g):][:2], "extra_neo4j": g[len(w):][:2]}
    else:
        first = {"reference": w if not isinstance(w, dict) else {k: w[k] for k in list(w)[:6]},
                 "neo4j": g if not isinstance(g, dict) else {k: g[k] for k in list(g)[:6]}}
    out.append({"query": name, "params": params, "first_difference": first})


def check(g, ctx: reads.Ctx, extracts: Optional[dict] = None, max_components: int = 400, max_pairs: int = 200) -> dict:
    """Compare every landscape query of the catalogue on graph `g` (the in-memory reference of the version `ctx` reads)."""
    from ..graphquery import QUESTIONS, query
    from ..retriever import graphops as go
    from ..testscope import labels_of, shared_components
    diffs: list = []
    checked = 0
    ids = sorted(n for n, a in g.nodes.items() if a.get("type") not in ("callsite",))
    sample = ids if len(ids) <= max_components else ids[:: max(1, len(ids) // max_components)][:max_components]
    # Q1 to Q4, and Q6 through them (each component asked by id and by name)
    for nid in sample:
        a = g.nodes[nid]
        asks = [nid] + ([str(a.get("name"))] if a.get("name") else [])
        for comp in asks:
            for qn in QUESTIONS:
                _diff(f"graph_query:{qn}", {"component": comp}, query(g, qn, comp, None, 200), reads.graph_query(ctx, qn, comp, None, 200), diffs)
                checked += 1
        _diff("find_ci", {"name": nid}, go.find(g, nid), reads.find_ci(ctx, nid), diffs)
        if a.get("name"):
            _diff("find_ci", {"name": a["name"]}, go.find(g, str(a["name"])), reads.find_ci(ctx, str(a["name"])), diffs)
        checked += 2
    # Q5: paths from each sampled node to what it reaches
    pairs = 0
    for nid in sample:
        if pairs >= max_pairs:
            break
        reached = [b for b, _ in g.impacted_by(nid)][:3]
        for b in reached:
            for b2, _ in g.impacted_by(b)[:2]:
                _diff("path_between", {"from": nid, "to": b2}, go.path(g, nid, b2), reads.path(ctx, nid, b2), diffs)
                pairs += 1
                checked += 1
    # flows of entry points
    eps = sorted(n for n, a in g.nodes.items() if a.get("type") in ("endpoint", "listener"))[:60]
    for e in eps:
        _diff("flow_paths", {"entry": e}, go.flow_paths(g, e), reads.flow_paths(ctx, e), diffs)
        checked += 1
    # Q7 to Q10
    svcs = go.services(g)
    _diff("services", {}, svcs, reads.services(ctx), diffs)
    _diff("endpoints_of", {}, go.endpoints_of(g), reads.endpoints_of(ctx), diffs)
    _diff("all_links", {}, go.all_links(g), reads.all_links(ctx), diffs)
    checked += 3
    repos = sorted({a.get("repo") for a in g.nodes.values() if a.get("repo")})
    for s in svcs:
        _diff("endpoints_of", {"service": s}, go.endpoints_of(g, s), reads.endpoints_of(ctx, s), diffs)
        for d in ("uses", "used_by"):
            _diff("service_dependencies", {"service": s, "direction": d}, go.dependencies(g, s, d), reads.dependencies(ctx, s, d), diffs)
        for s2 in svcs:
            if s < s2:
                _diff("service_links", {"from": s, "to": s2}, go.service_links(g, s, s2), reads.service_links(ctx, s, s2), diffs)
                checked += 1
        checked += 3
    for r in repos:
        for d in ("uses", "used_by"):
            _diff("repository_dependencies", {"repo": r, "direction": d}, go.dependencies(g, r, d, "repository"),
                  reads.dependencies(ctx, r, d, "repository"), diffs)
            checked += 1
    # Q11, Q12
    for n, a in sorted(g.nodes.items()):
        if a.get("type") in ("table", "entity", "column"):
            _diff("data_access", {"target": n}, go.data_access(g, n), reads.data_access(ctx, n), diffs)
            checked += 1
        elif a.get("type") == "topic":
            _diff("event_flow", {"topic": n}, go.event_flow(g, n), reads.event_flow(ctx, n), diffs)
            checked += 1
    # Q13
    if extracts and ctx.readable is None:          # counted over the whole landscape; the route withholds rows per reader (12.2)
        labels = labels_of(extracts)
        _diff("shared_components", {"min_entry_points": 2}, shared_components(g, extracts, 2, 1000),
              reads.shared_components(ctx, 2, 1000, labels), diffs)
        checked += 1
    # versions: the version read back is the graph
    back = read_graph(ctx.drv, ctx.tenant, ctx.seq, ctx.database)
    if ctx.readable is None and back is not None:
        want = {"nodes": g.nodes, "edges": sorted([[e.src, e.rel, e.dst, e.status, e.strategy or "", e.rule or "", _norm(e.evidence or {})]
                                                    for e in g.edges if e.src in g.nodes and e.dst in g.nodes], key=json.dumps)}
        got = {"nodes": back.nodes, "edges": sorted([[e.src, e.rel, e.dst, e.status, e.strategy or "", e.rule or "", _norm(e.evidence or {})]
                                                     for e in back.edges], key=json.dumps)}
        _diff("version", {"seq": ctx.seq}, want, got, diffs)
        checked += 1
    return {"checked": checked, "differences": len(diffs), "equal": not diffs, "details": diffs[:50]}


__all__ = ["check"]
