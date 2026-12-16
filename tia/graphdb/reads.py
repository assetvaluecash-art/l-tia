"""Landscape questions answered from Neo4j (docs/plans/RETRIEVER-PLAN.md 6.2): each function returns exactly the rows of its in-memory
reference (tia.graphquery, tia.retriever.graphops, tia.testscope.shared_components), which the parity harness (tia.graphdb.parity)
checks on every test landscape. Walks (Q1 to Q5, flows) run the reference's own walk over a NeoGraph; whole-landscape questions (Q7 to
Q14, Q16) are single named queries whose rows are put in the reference's order.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Optional

from ..graphschema import STRUCTURE_TYPES
from ..models import normalize_path
from . import queries
from .landscape import node_key
from .neograph import NeoGraph

LINK_KINDS = ("http", "grpc", "event", "table", "call", "runtime")


@dataclass
class Ctx:
    """One read of one landscape version for one caller."""
    drv: object
    tenant: str
    seq: int
    readable: Optional[list] = None          # repositories the caller may read; None: all
    database: Optional[str] = None
    unresolved: int = 0
    graph_version: Optional[str] = None

    def run(self, name: str, limit: int = queries.MAX_LIMIT * 100, **params) -> list:
        return queries.run(self.drv, name, self.tenant, self.seq, self.readable, self.database, limit=limit, **params)

    # the graph part of the endpoint card (tia.endpointcard) reads through these, so the engine layer does not import the store
    def find(self, component: str, repository: Optional[str] = None, only_tests: bool = False) -> list:
        return find(self, component, repository, only_tests)

    def graph_query(self, question: str, component: str, repository: Optional[str] = None, limit: int = 200) -> dict:
        return graph_query(self, question, component, repository, limit)

    def graph(self) -> NeoGraph:
        g = self.__dict__.get("_g")
        if g is None:
            g = self.__dict__["_g"] = NeoGraph(self.drv, self.tenant, self.seq, self.readable, self.database, self.unresolved,
                                               self.__dict__.get("commits"))
        return g


def context(drv, tenant: str, readable=None, database: Optional[str] = None, seq: Optional[int] = None) -> Optional[Ctx]:
    """A Ctx at the tenant's head (or at a kept version `seq`), or None when Neo4j holds no landscape for the tenant."""
    from .landscape import head
    h = head(drv, tenant, database)
    if not h or not h.get("seq"):
        return None
    ctx = Ctx(drv, tenant, int(seq or h["seq"]), sorted(readable) if readable is not None else None, database, int(h.get("unresolved") or 0),
              h.get("graph_version"))
    if not seq or int(seq) == h["seq"]:
        ctx.__dict__["commits"] = h.get("commits") or {}
    return ctx


# ---- Q6: finding nodes --------------------------------------------------------------------------------------------------------------
def find(ctx: Ctx, component: str, repository: Optional[str] = None, only_tests: bool = False) -> list:
    """tia.graphquery.find on the graph store."""
    import re
    c = (component or "").strip()
    if not c:
        return []
    ok = lambda r: (repository is None or r["repo"] == repository) and (not only_tests or r["type"] == "test")   # noqa: E731
    rows = ctx.run("find_id", c=c)
    if rows:
        return [rows[0]["id"]] if ok(rows[0]) else []
    m = re.match(r"^(GET|POST|PUT|PATCH|DELETE|HEAD|OPTIONS)\s+(\S+)$", c, re.I)
    if m:
        method, path = m.group(1).upper(), m.group(2)
        return sorted(r["id"] for r in ctx.run("find_endpoint", method=method, path=path, norm=normalize_path(path)) if ok(r))
    svc = [r["id"] for r in ctx.run("find_service", c=c) if ok(r)]
    if svc:
        return sorted(svc)
    # names are indexed up to 2,000 characters (tia.graphdb.landscape): the index narrows, the full name decides
    out = [r for r in ctx.run("find_name", c=c, c2=c[:2000], skip=["callsite", "service", *sorted(STRUCTURE_TYPES)]) if ok(r)
           and (r["name"] == c or str(r["name"] or "").split(".")[-1] == c)]
    code = [r["id"] for r in out if r["type"] != "test"]
    return sorted([r["id"] for r in out] if only_tests or not code else code)


def find_ci(ctx: Ctx, name: str, types: tuple = ()) -> list:
    """tia.retriever.graphops.find on the graph store."""
    low = name.lower().strip()
    rows = ctx.run("find_ci", low=low, low2=low[:2000])
    return sorted(r["id"] for r in rows if (not types or r["type"] in types)
                  and (r["id"].lower() == low or str(r["label"] or "").lower() == low or str(r["name"] or "").lower() == low))


def starts(ctx: Ctx, nid: str) -> list:
    g = ctx.graph()
    if (g.nodes.get(nid) or {}).get("type") != "service":
        return [nid]
    return [r["id"] for r in ctx.run("exposes", id=nid)] or [nid]


# ---- Q1 to Q4 ------------------------------------------------------------------------------------------------------------------------
def graph_query(ctx: Ctx, question: str, component: str, repository: Optional[str] = None, limit: int = 200) -> dict:
    """GET /api/v1/graph/query on the graph store: the reference's walk (tia.graphquery.query) over a NeoGraph."""
    from ..graphquery import query
    g = ctx.graph()
    out = query(g, question, component, repository, limit, finder=lambda c, r, only_tests: find(ctx, c, r, only_tests),
                starts=lambda nid: starts(ctx, nid))
    return out


# ---- Q5 and flows --------------------------------------------------------------------------------------------------------------------
def path(ctx: Ctx, a: str, b: str, max_depth: int = 12) -> Optional[dict]:
    from ..retriever.graphops import path as ref_path
    return ref_path(ctx.graph(), a, b, max_depth)


def flow_paths(ctx: Ctx, entry: str, max_paths: int = 20, max_depth: int = 8) -> list:
    from ..retriever.graphops import flow_paths as ref
    return ref(ctx.graph(), entry, max_paths, max_depth)


# ---- rows ---------------------------------------------------------------------------------------------------------------------------
def node_row(ctx: Ctx, nid: str, **extra) -> dict:
    from ..retriever.graphops import node_row as ref
    return ref(ctx.graph(), nid, **extra)


def label(ctx: Ctx, nid: str) -> str:
    from ..retriever.graphops import label as ref
    return ref(ctx.graph(), nid)


def _conf(status):
    from ..retriever.graphops import confidence
    return confidence(status)


# ---- Q7 ------------------------------------------------------------------------------------------------------------------------------
def endpoints_of(ctx: Ctx, service: Optional[str] = None, repo: Optional[str] = None) -> list:
    rows = ctx.run("endpoints_of", service=service, repo=repo)
    g = ctx.graph()
    g.load_nodes([r["id"] for r in rows] + [r["handler"] for r in rows if r["handler"]])
    out = [node_row(ctx, r["id"], handler=label(ctx, r["handler"]) if r["handler"] else None, handler_node=r["handler"], tests=r["tests"],
                    evidence_status="source_confirmed", confidence="exact") for r in rows]
    return sorted(out, key=lambda r: (r.get("path") or "", r.get("method") or "", r["node"]))


# ---- Q8 to Q10 -----------------------------------------------------------------------------------------------------------------------
def all_links(ctx: Ctx, service: Optional[str] = None) -> list:
    """tia.retriever.graphops.all_links (optionally only the links touching one service)."""
    raw = []
    for name in ("links_api", "links_event", "links_table", "links_call"):
        raw += ctx.run(name, svc=service)
    g = ctx.graph()
    g.load_nodes({r["src"] for r in raw} | {r["dst"] for r in raw})
    out = []
    for r in sorted(raw, key=lambda r: (r["grp"], r["o1"] or 0, r["o2"] or 0)):
        a, b = g.nodes.get(r["src"]) or {}, g.nodes.get(r["dst"]) or {}
        if r["grp"] == 0:
            kind = "runtime" if r.get("src_type") == "runtime_ref" else ("grpc" if r.get("protocol") == "grpc" else "http")
        else:
            kind = ("http", "event", "table", "call")[r["grp"]]
        out.append({"kind": kind, "from_service": a.get("service"), "to_service": b.get("service"), "from_repo": a.get("repo"),
                    "to_repo": b.get("repo"), "from_node": r["src"], "to_node": r["dst"], "what": r["what"], "evidence_status": r["status"],
                    "confidence": _conf(r["status"]), "file": r.get("file"), "line": r.get("line")})
    out.sort(key=lambda r: (r["from_service"], r["to_service"], LINK_KINDS.index(r["kind"]), r["what"] or "", r["from_node"], r["to_node"]))
    return out


def service_links(ctx: Ctx, a: str, b: str) -> list:
    return [r for r in all_links(ctx, a) if {r["from_service"], r["to_service"]} == {a, b}]


def dependencies(ctx: Ctx, name: str, direction: str, level: str = "service") -> list:
    from ..retriever.graphops import dependencies as ref
    links = all_links(ctx, name if level == "service" else None)
    return ref(None, name, direction, level, links=links)


def services(ctx: Ctx) -> list:
    return [r["service"] for r in ctx.run("services")]


# ---- Q11, Q12 ------------------------------------------------------------------------------------------------------------------------
def data_access(ctx: Ctx, target: str) -> list:
    targets = [target] + [r["id"] for r in ctx.run("data_targets", id=target)]
    rows = ctx.run("data_access", keys=[node_key(ctx.tenant, x) for x in sorted(set(targets))])
    g = ctx.graph()
    g.load_nodes([r["node"] for r in rows] + [r["via"] for r in rows])
    rows.sort(key=lambda r: (0 if r["rel"] == "WRITES" else 1, r["ord"]))
    out = [node_row(ctx, r["node"], access=r["rel"].lower(), via=label(ctx, r["via"]), relationship=r["rel"], evidence_status=r["status"],
                    confidence=_conf(r["status"]), depth=1) for r in rows]
    return sorted(out, key=lambda r: (r["access"] != "writes", r["service"] or "", r["node"], r["via"] or ""))


def event_flow(ctx: Ctx, topic: str) -> list:
    rows = ctx.run("event_flow", id=topic)
    ctx.graph().load_nodes([r["node"] for r in rows])
    role = {"PUBLISHES": "publishes", "CONSUMES_EVENT": "consumes", "USES_SCHEMA": "schema"}
    order = {"PUBLISHES": 0, "CONSUMES_EVENT": 1, "USES_SCHEMA": 2}
    rows.sort(key=lambda r: (order[r["rel"]], r["ord"]))
    out = [node_row(ctx, r["node"], role=role[r["rel"]], relationship=r["rel"], evidence_status=r["status"], confidence=_conf(r["status"]),
                    depth=1) for r in rows]
    return sorted(out, key=lambda r: (["publishes", "consumes", "schema"].index(r["role"]), r["node"]))


# ---- Q13 ---------------------------------------------------------------------------------------------------------------------------
def shared_components(ctx: Ctx, min_entry_points: int = 2, limit: int = 100, labels: Optional[dict] = None) -> list:
    """tia.testscope.shared_components on the graph store (counts precomputed by the writer over the whole landscape)."""
    from ..testscope import entry_name
    rows = ctx.run("shared_components", min=max(int(min_entry_points), 1))
    g = ctx.graph()
    g.load_nodes([r["id"] for r in rows] + [u for r in rows for u in (r["used_by"] or [])])
    labels = labels or {}
    out = []
    for r in rows:
        a = g.nodes.get(r["id"])
        if a is None:
            continue
        refs = []
        for e in r["used_by"] or []:
            n = g.nodes.get(e)
            if n is None:
                continue
            refs.append({"entry_point": entry_name(g, e), "node": e, "service": n["service"], "repo": n["repo"], "file": n.get("file"),
                         "line": n.get("line"), **({"label": labels[e]} if e in labels else {})})
        out.append({"node": r["id"], "type": a["type"], "name": entry_name(g, r["id"]), "service": a["service"], "repo": a["repo"],
                    "file": a.get("file"), "line": a.get("line"), "entry_points": r["entry_points"], "services": r["services"], "used_by": refs})
    out.sort(key=lambda r: (-r["entry_points"], -r["services"], r["node"]))
    return out[:limit]


# ---- Q14 ---------------------------------------------------------------------------------------------------------------------------
def owners_of(ctx: Ctx, ids: list) -> dict:
    return {r["id"]: {"service": r["service"], "owner": r["owner"], "criticality": r["criticality"]}
            for r in ctx.run("owners_of", keys=[node_key(ctx.tenant, x) for x in ids])}


def service_owners(ctx: Ctx) -> dict:
    return {r["service"]: r["owner"] for r in ctx.run("service_owners")}


# ---- cards (component, test, service) -------------------------------------------------------------------------------------------
def tests_of_node(ctx: Ctx, nid: str) -> list:
    return [r["id"] for r in ctx.run("tests_of_node", id=nid)]


def handlers_of(ctx: Ctx, nid: str) -> list:
    return [r["id"] for r in ctx.run("handlers_of", id=nid)]


def component_card(ctx: Ctx, nid: str, owners: dict) -> dict:
    g = ctx.graph()
    n = g.nodes.get(nid) or {}
    card = node_row(ctx, nid)
    facts = {k: v for k, v in n.items() if k not in card and isinstance(v, (str, int, float, bool)) and k not in ("label",)}
    card.update(facts={k: facts[k] for k in sorted(facts)[:20]}, owner=owners.get(n.get("service")),
                direct_consumers=len(g.impacted_by(nid)), direct_dependencies=len(g.depends_on(nid)), direct_tests=len(tests_of_node(ctx, nid)))
    if n.get("type") == "endpoint":
        h = handlers_of(ctx, nid)
        card["handler"] = label(ctx, h[0]) if h else None
    return card


def test_card(ctx: Ctx, nid: str, extracts: dict) -> dict:
    from ..testrunners import command_for
    g = ctx.graph()
    n = g.nodes.get(nid) or {}
    card = node_row(ctx, nid)
    ex = extracts.get(n.get("repo"))
    run = command_for(n.get("file") or "", n.get("name") or label(ctx, nid), n.get("qualname") or n.get("name"),
                      getattr(ex, "test_runners", None) or {}) if n.get("file") else None
    covers = [r["id"] for r in ctx.run("tests_by_test", id=nid)]
    card.update(run=run, runner=(run or {}).get("runner"), command=(run or {}).get("command"), working_directory=(run or {}).get("cwd"),
                exercises=len(covers))
    return card


def service_card(ctx: Ctx, name: str, owners: dict, extracts: dict) -> dict:
    repos = [r["repo"] for r in ctx.run("service_repos", svc=name)]
    links = all_links(ctx, name)
    from ..retriever.graphops import dependencies as ref
    return {"name": name, "repositories": repos, "owner": owners.get(name),
            "criticality": next((str((getattr(e, "service_map", None) or {}).get("criticality")) for e in extracts.values()
                                 if getattr(e, "service", None) == name and (getattr(e, "service_map", None) or {}).get("criticality")), None),
            "endpoints": ctx.run("service_endpoints", svc=name)[0]["n"],
            "uses": [d["other"] for d in ref(None, name, "uses", links=links)], "used_by": [d["other"] for d in ref(None, name, "used_by", links=links)]}


def test_ids_by_key(ctx: Ctx) -> dict:
    """{(repo, file, name): test node id} (tia.retriever.changes.test_rows matches recommendations to test nodes with it)."""
    out = {}
    for r in ctx.run("tests_by_key"):
        out.setdefault((r["repo"], r["file"], r["name"]), r["id"])
    return out


# ---- Q16 and statistics ------------------------------------------------------------------------------------------------------------
def repository_status(ctx: Ctx) -> list:
    return ctx.run("repository_status")


def stats(ctx: Ctx) -> list:
    """GET /api/v1/graph/stats rows from the repository nodes the writer keeps."""
    return [{"repo": r["repo"], "service": r["service"], "commit": r["commit"], "files_analysed": r["files_analysed"],
             "files_failed": r["files_failed"], "unsupported_files": r["unsupported_files"], "functions": r["functions"],
             "endpoints": r["endpoints"], "schemas": r["schemas"], "callsites": r["callsites"], "tests": r["tests"],
             "unresolved_calls": r["unresolved_calls"]} for r in repository_status(ctx)]


def type_counts(ctx: Ctx) -> dict:
    return {r["type"]: r["n"] for r in ctx.run("stats")}


__all__ = ["Ctx", "all_links", "component_card", "context", "data_access", "dependencies", "endpoints_of", "event_flow", "find", "find_ci",
           "flow_paths", "graph_query", "handlers_of", "label", "node_row", "owners_of", "path", "repository_status", "service_card",
           "service_links", "service_owners", "services", "shared_components", "starts", "stats", "test_card", "test_ids_by_key",
           "tests_of_node", "type_counts"]
