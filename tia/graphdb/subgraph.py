"""Q15 change_reach and the analysis engine on a subgraph (docs/plans/RETRIEVER-PLAN.md phase 6).

What the engine reads from its graph (WP6.0, from tia.impact.analyze):

  read                                                    enough from the subgraph?
  traversal from the seeds (impacted_by, both passes)     yes: the closure of the seeds over traversed relationships
  tests of reached nodes (TESTS into them)               yes: one step around the closure (tests are reached, not walked through)
  topics, schemas, mapped entities of the seeds          yes: one step around the seeds
  consumer_call_changes: every CONSUMES_API edge          no: read with a named query (all CONSUMES_API edges and their ends)
  structural risk and communities of the target repo      no: the target repository's whole graph (its nodes and edges)
  rules whose expression a consumer misses                no: every rule node (a named query)
  len(g.edges) as a cache key                             only a key: a subgraph gets its own key

So the analysis graph = closure of the seeds + one step around it + the target repository + every CONSUMES_API edge + every rule node,
read from the landscape version at the graph store's head. It is used only when the analysis's graph IS that version (the same graph
id), so the subgraph answers exactly what the whole graph would; `equal_reach` and the engine test compare both on every seed.
"""
from __future__ import annotations

import json
from collections import deque
from typing import Optional

from .neograph import ALIVE, TRAVERSED, NeoGraph

Q_REPO = ("MATCH (n:TiaNode {tenant: $t, repo: $repo}) WHERE " + ALIVE.format(x="n") + " AND NOT n:TiaTestCase RETURN n.id AS id, n.attrs AS attrs")
Q_REPO_EDGES = ("MATCH (a:TiaNode {tenant: $t, repo: $repo})-[x]->(b:TiaNode {tenant: $t}) WHERE x.tia = true AND x.ord IS NOT NULL AND " +
                ALIVE.format(x="x") + " RETURN x.ord AS ord, a.id AS src, type(x) AS rel, b.id AS dst, x.status AS status, x.strategy AS strategy, "
                "x.rule AS rule, x.ev AS ev, x.evc AS evc, b.attrs AS battrs "
                "UNION MATCH (a:TiaNode {tenant: $t})-[x]->(b:TiaNode {tenant: $t, repo: $repo}) WHERE x.tia = true AND x.ord IS NOT NULL AND " +
                ALIVE.format(x="x") + " RETURN x.ord AS ord, a.id AS src, type(x) AS rel, b.id AS dst, x.status AS status, x.strategy AS strategy, "
                "x.rule AS rule, x.ev AS ev, x.evc AS evc, a.attrs AS battrs")
Q_API = ("MATCH (a:TiaNode {tenant: $t})-[x:CONSUMES_API]->(b:TiaNode {tenant: $t}) WHERE " + ALIVE.format(x="x") +
         " RETURN x.ord AS ord, a.id AS src, type(x) AS rel, b.id AS dst, x.status AS status, x.strategy AS strategy, x.rule AS rule, x.ev AS ev, x.evc AS evc, "
         "a.attrs AS aattrs, b.attrs AS battrs")
Q_RULES = ("MATCH (n:TiaNode {tenant: $t, type: 'rule'}) WHERE " + ALIVE.format(x="n") + " RETURN n.id AS id, n.attrs AS attrs")


def change_reach(ng: NeoGraph, seeds: list, max_nodes: int = 200000) -> tuple[set, bool]:
    """The closure of `seeds` over traversed relationships (what a change to them can reach), breadth first, capped. -> (nodes, truncated)."""
    seen = {s for s in seeds if s in ng.nodes}
    dq = deque(sorted(seen))
    truncated = False
    while dq:
        ng.prefetch(list(dq)[:5000])
        n = dq.popleft()
        for nxt, _ in ng.impacted_by(n):
            if nxt not in seen:
                if len(seen) >= max_nodes:
                    truncated = True
                    break
                seen.add(nxt)
                dq.append(nxt)
    return seen, truncated


def analysis_graph(ng: NeoGraph, seeds: list, target_repo: Optional[str], max_nodes: int = 200000):
    """The Graph the analysis engine needs for these seeds (module docstring), built from the graph store. -> (Graph, info)."""
    from ..graph import Graph
    ng.full_evidence = True                                  # the analysis engine reads relationships' whole evidence
    reach, truncated = change_reach(ng, seeds, max_nodes)
    ng.prefetch(sorted(reach))
    nodes: dict = {}
    edges: dict = {}

    def add_edge(e):
        o = e.__dict__.get("_ord")
        edges[o if o is not None else (e.src, e.rel, e.dst, e.strategy, e.status)] = e

    for n in reach:
        for nb, e in list(ng.impacted_by(n)) + list(ng.depends_on(n)):        # one step around: tests, topics, mapped entities, handlers
            add_edge(e)
    want = set(reach) | {x for e in edges.values() for x in (e.src, e.dst)}
    ng.load_nodes(sorted(want))                                                # whole attributes, in batches
    for x in want:
        if x in ng._attrs:
            nodes[x] = ng._attrs[x]
    from ..models import Edge
    extra = []
    if target_repo:
        for r in ng._run(Q_REPO, repo=target_repo):
            nodes.setdefault(r["id"], json.loads(r["attrs"]))
        extra += ng._run(Q_REPO_EDGES, repo=target_repo)
    extra += ng._run(Q_API)
    for r in ng._run(Q_RULES):
        nodes.setdefault(r["id"], json.loads(r["attrs"]))
    for r in extra:
        if r.get("aattrs"):
            nodes.setdefault(r["src"], json.loads(r["aattrs"]))
        if r.get("battrs"):
            other = r["dst"] if r["dst"] not in nodes else r["src"]
            nodes.setdefault(other, json.loads(r["battrs"]))
        e = Edge(r["src"], r["rel"], r["dst"], r["status"], r.get("strategy"), r.get("rule"), ng._evidence(r.get("ev"), r.get("evc")))
        e.__dict__["_ord"] = r["ord"]
        add_edge(e)
    ordered = sorted(edges.values(), key=lambda e: e.__dict__.get("_ord", 0))
    g = Graph.from_dict({"nodes": nodes, "edges": [{"src": e.src, "rel": e.rel, "dst": e.dst, "status": e.status, "strategy": e.strategy,
                                                    "rule": e.rule, "evidence": e.evidence} for e in ordered if e.src in nodes and e.dst in nodes],
                         "unresolved": list(ng.unresolved), "resolution_stats": {}, "ambiguous_calls": 0})
    return g, {"nodes": len(g.nodes), "edges": len(g.edges), "reach": len(reach), "truncated": truncated, "queries": ng.queries}


def equal_reach(full, ng: NeoGraph, seeds: list) -> Optional[dict]:
    """None when the engine's traversal from `seeds` gives the same reached nodes, depths, statuses and parents on the whole graph and on
    the subgraph; else the first difference (WP6.1 equality)."""
    from ..graphquery import _reach
    sub, _ = analysis_graph(ng, seeds, None)
    a, _ = _reach(full, [s for s in seeds if s in full.nodes], full.impacted_by, 10 ** 9)
    b, _ = _reach(sub, [s for s in seeds if s in sub.nodes], sub.impacted_by, 10 ** 9)
    if a == b:
        return None
    diff = sorted(set(a) ^ set(b))[:5] or [k for k in a if a[k] != b.get(k)][:5]
    return {"seeds": seeds, "differing_nodes": diff}


__all__ = ["analysis_graph", "change_reach", "equal_reach", "TRAVERSED"]
