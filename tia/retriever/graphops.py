"""Landscape questions answered from the in-memory graph of what the caller may read (docs/plans/RETRIEVER-PLAN.md 6.2): rows, paths,
service-to-service links, data access, events, endpoints, owners and cards. These are the reference implementations the Neo4j named
queries must equal (plan 6.5); every function only reads.
"""
from __future__ import annotations

from collections import defaultdict, deque
from typing import Optional

from ..graphschema import CONFIDENCE_OF, EVIDENCE_RANK

LINK_KINDS = ("http", "grpc", "event", "table", "call", "runtime")


def confidence(status: Optional[str]) -> str:
    return CONFIDENCE_OF.get(status or "unknown", "heuristic")


def label(g, nid: str) -> str:
    n = g.nodes.get(nid) or {}
    if n.get("type") == "endpoint":
        return f"{n.get('method') or ''} {n.get('route') or n.get('path') or ''}".strip() or nid
    return n.get("name") or n.get("label") or nid.rsplit("::", 1)[-1]


def node_row(g, nid: str, **extra) -> dict:
    n = g.nodes.get(nid) or {}
    row = {"node": nid, "type": n.get("type"), "name": label(g, nid), "repo": n.get("repo"), "service": n.get("service"),
           "file": n.get("file"), "line": n.get("line")}
    if n.get("type") == "endpoint":
        row.update(method=n.get("method"), path=n.get("route") or n.get("path"), protocol=n.get("protocol") or "http")
        if n.get("routed_by"):
            row["routed_by"] = n["routed_by"]
    for k, v in extra.items():
        if v is not None:
            row[k] = v
    return row


def edge_step(e) -> dict:
    ev = e.evidence or {}
    return {"rel": e.rel, "evidence_status": e.status, "confidence": confidence(e.status), "file": ev.get("file"), "line": ev.get("line")}


def _index(g, key: str, build):
    cache = g.__dict__.setdefault("_retriever_cache", {})
    if key not in cache:
        cache[key] = build()
    return cache[key]


def edges_by_rel(g) -> dict:
    def build():
        out = defaultdict(list)
        for e in g.edges:
            out[e.rel].append(e)
        return out
    return _index(g, "by_rel", build)


def handlers(g) -> dict:
    """endpoint -> the functions that handle it, by node id (the first is the one named; the order does not depend on the graph's edge
    order, so the graph store gives the same)."""
    def build():
        out = defaultdict(set)
        for e in edges_by_rel(g).get("HANDLES", []):
            out[e.dst].add(e.src)
        return defaultdict(list, {k: sorted(v) for k, v in out.items()})
    return _index(g, "handlers", build)


def tests_of_node(g) -> dict:
    """node -> tests with a TESTS relationship to it (direct only)."""
    def build():
        out = defaultdict(list)
        for e in edges_by_rel(g).get("TESTS", []):
            out[e.dst].append(e.src)
        return out
    return _index(g, "tests", build)


# ---- paths --------------------------------------------------------------------------------------------------------------------------
def path(g, a: str, b: str, max_depth: int = 12) -> Optional[dict]:
    """The shortest path a change to `a` travels to reach `b` -> {"hops", "steps"} or None. Breadth first, ties broken by node id (the
    graph's own sorted impact lists), so the same graph gives the same path."""
    if a not in g.nodes or b not in g.nodes:
        return None
    parent = {a: None}
    q = deque([(a, 0)])
    while q:
        x, d = q.popleft()
        if x == b:
            break
        if d >= max_depth:
            continue
        for y, e in g.impacted_by(x):
            if y not in parent:
                parent[y] = (x, e)
                q.append((y, d + 1))
    if b not in parent:
        return None
    hops, steps, cur = [b], [], b
    while parent[cur] is not None:
        prev, e = parent[cur]
        steps.append(edge_step(e))
        hops.append(prev)
        cur = prev
    hops.reverse()
    steps.reverse()
    return {"hops": [node_row(g, h) for h in hops], "steps": steps}


def flow_paths(g, entry: str, max_paths: int = 20, max_depth: int = 8) -> list:
    """What an entry point runs, as call chains from the entry point to the code it ends in (depth first, in order of node id): each
    {"hops", "steps"} with steps in the direction of execution (the entry point's handler first)."""
    if entry not in g.nodes:
        return []
    out = []

    def walk(chain, edges):
        if len(out) >= max_paths:
            return
        nxt = [(y, e) for y, e in g.depends_on(chain[-1]) if y not in chain] if len(chain) <= max_depth else []
        if not nxt:
            if len(chain) > 1:
                out.append({"hops": [node_row(g, h) for h in chain], "steps": [edge_step(e) for e in edges]})
            return
        for y, e in nxt:
            walk(chain + [y], edges + [e])

    walk([entry], [])
    return out


# ---- services and repositories ----------------------------------------------------------------------------------------------------
def all_links(g) -> list:
    """Every link between two different services (both directions are separate links): HTTP and gRPC calls (CONSUMES_API, from code
    or runtime evidence), events through a topic (PUBLISHES + CONSUMES_EVENT), shared tables (WRITES + READS) and direct calls between
    services' functions (CALLS, as in a monorepo)."""
    def build():
        nodes, rel = g.nodes, edges_by_rel(g)
        out = []

        def svc(n):
            return (nodes.get(n) or {}).get("service")

        def repo(n):
            return (nodes.get(n) or {}).get("repo")

        def add(kind, src, dst, what, status, ev_edge):
            s1, s2 = svc(src), svc(dst)
            if s1 and s2 and s1 != s2:
                ev = ev_edge.evidence or {}
                out.append({"kind": kind, "from_service": s1, "to_service": s2, "from_repo": repo(src), "to_repo": repo(dst),
                            "from_node": src, "to_node": dst, "what": what, "evidence_status": status, "confidence": confidence(status),
                            "file": ev.get("file"), "line": ev.get("line")})

        for e in rel.get("CONSUMES_API", []):
            n = nodes.get(e.dst) or {}
            kind = "runtime" if (nodes.get(e.src) or {}).get("type") == "runtime_ref" else ("grpc" if n.get("protocol") == "grpc" else "http")
            add(kind, e.src, e.dst, label(g, e.dst), e.status, e)
        consumers = defaultdict(list)
        for e in rel.get("CONSUMES_EVENT", []):
            consumers[e.dst].append(e)
        for p in rel.get("PUBLISHES", []):
            for c in consumers.get(p.dst, []):
                weaker = p if EVIDENCE_RANK.get(p.status, 0) <= EVIDENCE_RANK.get(c.status, 0) else c
                add("event", p.src, c.src, label(g, p.dst), weaker.status, weaker)
        readers = defaultdict(list)
        for e in rel.get("READS", []):
            readers[e.dst].append(e)
        for w in rel.get("WRITES", []):
            for r in readers.get(w.dst, []):
                weaker = w if EVIDENCE_RANK.get(w.status, 0) <= EVIDENCE_RANK.get(r.status, 0) else r
                add("table", w.src, r.src, label(g, w.dst), weaker.status, weaker)
        for e in rel.get("CALLS", []):
            add("call", e.src, e.dst, label(g, e.dst), e.status, e)
        out.sort(key=lambda r: (r["from_service"], r["to_service"], LINK_KINDS.index(r["kind"]), r["what"] or "", r["from_node"], r["to_node"]))
        return out
    return _index(g, "links", build)


def service_links(g, a: str, b: str) -> list:
    return [r for r in all_links(g) if {r["from_service"], r["to_service"]} == {a, b}]


def dependencies(g, name: str, direction: str, level: str = "service", links: Optional[list] = None) -> list:
    """Per other service (or repository): how many links of each kind and the strongest evidence. direction: uses | used_by. `links`:
    all_links() rows already read (the graph store passes its own)."""
    f, t = ("from_service", "to_service") if level == "service" else ("from_repo", "to_repo")
    groups: dict = {}
    for r in (all_links(g) if links is None else links):
        if r[f] == r[t]:
            continue
        if direction == "uses" and r[f] == name:
            other = r[t]
        elif direction == "used_by" and r[t] == name:
            other = r[f]
        else:
            continue
        gr = groups.setdefault(other, {"other": other, "other_kind": level, "direction": direction, "links": {}, "strongest": None})
        gr["links"][r["kind"]] = gr["links"].get(r["kind"], 0) + 1
        if gr["strongest"] is None or EVIDENCE_RANK.get(r["evidence_status"], 0) > EVIDENCE_RANK.get(gr["strongest"], 0):
            gr["strongest"] = r["evidence_status"]
    rows = sorted(groups.values(), key=lambda x: (-sum(x["links"].values()), x["other"] or ""))
    for x in rows:
        x["confidence"] = confidence(x["strongest"])
    return rows


def services(g) -> list:
    return sorted({n.get("service") for n in g.nodes.values() if n.get("service")})


# ---- data and events --------------------------------------------------------------------------------------------------------------
def data_access(g, target: str) -> list:
    rel = edges_by_rel(g)
    targets = {target}
    for e in rel.get("MAPS_TO", []) + rel.get("MAPS_COLUMN", []):     # a table's entities are the same data
        if e.dst == target:
            targets.add(e.src)
    rows = []
    for kind in ("WRITES", "READS"):
        for e in rel.get(kind, []):
            if e.dst in targets:
                rows.append(node_row(g, e.src, access=kind.lower(), via=label(g, e.dst), relationship=kind, evidence_status=e.status,
                                     confidence=confidence(e.status), depth=1))
    return sorted(rows, key=lambda r: (r["access"] != "writes", r["service"] or "", r["node"], r["via"] or ""))


def event_flow(g, topic: str) -> list:
    rel = edges_by_rel(g)
    rows = []
    for kind, role in (("PUBLISHES", "publishes"), ("CONSUMES_EVENT", "consumes")):
        for e in rel.get(kind, []):
            if e.dst == topic:
                rows.append(node_row(g, e.src, role=role, relationship=kind, evidence_status=e.status, confidence=confidence(e.status), depth=1))
    for e in rel.get("USES_SCHEMA", []):
        if e.src == topic:
            rows.append(node_row(g, e.dst, role="schema", relationship="USES_SCHEMA", evidence_status=e.status, confidence=confidence(e.status),
                                 depth=1))
    return sorted(rows, key=lambda r: (["publishes", "consumes", "schema"].index(r["role"]), r["node"]))


def endpoints_of(g, service: Optional[str] = None, repo: Optional[str] = None) -> list:
    hs = handlers(g)
    ts = tests_of_node(g)
    rows = []
    for nid, n in g.nodes.items():
        if n.get("type") != "endpoint" or (service and n.get("service") != service) or (repo and n.get("repo") != repo):
            continue
        h = hs.get(nid) or []
        rows.append(node_row(g, nid, handler=label(g, h[0]) if h else None, handler_node=h[0] if h else None,
                             tests=len(ts.get(nid, [])), evidence_status="source_confirmed", confidence="exact"))
    return sorted(rows, key=lambda r: (r.get("path") or "", r.get("method") or "", r["node"]))


# ---- cards -------------------------------------------------------------------------------------------------------------------------
def component_card(g, nid: str, owners: dict) -> dict:
    n = g.nodes.get(nid) or {}
    card = node_row(g, nid)
    facts = {k: v for k, v in n.items() if k not in card and isinstance(v, (str, int, float, bool)) and k not in ("label",)}
    card.update(facts={k: facts[k] for k in sorted(facts)[:20]}, owner=owners.get(n.get("service")),
                direct_consumers=len(g.impacted_by(nid)), direct_dependencies=len(g.depends_on(nid)), direct_tests=len(tests_of_node(g).get(nid, [])))
    if n.get("type") == "endpoint":
        h = handlers(g).get(nid) or []
        card["handler"] = label(g, h[0]) if h else None
    return card


def test_card(g, nid: str, extracts: dict) -> dict:
    from ..testrunners import command_for
    n = g.nodes.get(nid) or {}
    card = node_row(g, nid)
    ex = extracts.get(n.get("repo"))
    run = command_for(n.get("file") or "", n.get("name") or label(g, nid), n.get("qualname") or n.get("name"),
                      getattr(ex, "test_runners", None) or {}) if n.get("file") else None
    covers = [e.dst for e in edges_by_rel(g).get("TESTS", []) if e.src == nid]
    card.update(run=run, runner=(run or {}).get("runner"), command=(run or {}).get("command"), working_directory=(run or {}).get("cwd"),
                exercises=len(covers))
    return card


def service_card(g, name: str, owners: dict, extracts: dict) -> dict:
    repos = sorted({n.get("repo") for n in g.nodes.values() if n.get("service") == name and n.get("repo")})
    return {"name": name, "repositories": repos, "owner": owners.get(name),
            "criticality": next((str((getattr(e, "service_map", None) or {}).get("criticality")) for e in extracts.values()
                                 if getattr(e, "service", None) == name and (getattr(e, "service_map", None) or {}).get("criticality")), None),
            "endpoints": sum(1 for n in g.nodes.values() if n.get("type") == "endpoint" and n.get("service") == name),
            "uses": [d["other"] for d in dependencies(g, name, "uses")], "used_by": [d["other"] for d in dependencies(g, name, "used_by")]}


def find(g, name: str, types: tuple = ()) -> list:
    """Nodes whose id, label or name equals `name` (case-insensitive), optionally of these types."""
    low = name.lower().strip()
    out = []
    for nid, n in g.nodes.items():
        if types and n.get("type") not in types:
            continue
        if nid.lower() == low or label(g, nid).lower() == low or str(n.get("name") or "").lower() == low:
            out.append(nid)
    return sorted(out)
