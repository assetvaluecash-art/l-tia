"""The named graph queries (docs/plans/RETRIEVER-PLAN.md section 6 and appendix A): retrieval reads Neo4j only through these.

Each query has a fixed name, fixed Cypher, parameters passed as parameters, a row limit and a timeout. No text from a question is ever
placed into query text; the only values the catalogue formats in are relationship-type names from fixed lists. `ALIVE(x)` expands to the
alive-interval test at the version read (`$s`).

Tenancy (plan 12.1): every node pattern carries `{tenant: $t}` (or is bound from one that does); `lint()` parses every query of the
catalogue and returns the node patterns that do not, and a unit test fails on any.
"""
from __future__ import annotations

import re
import time
from typing import Optional

ALIVE = "({x}.from_seq <= $s AND ({x}.to_seq IS NULL OR {x}.to_seq > $s))"
TIMEOUT_S = 5.0
REACH_TIMEOUT_S = 20.0
DEFAULT_LIMIT, MAX_LIMIT = 200, 1000


def _alive(text: str) -> str:
    return re.sub(r"ALIVE\((\w+)\)", lambda m: ALIVE.format(x=m.group(1)), text)


READABLE = "($readable IS NULL OR {x}.repo IN $readable)"


def _r(x: str) -> str:
    return READABLE.format(x=x)


Q = {}

# ---- landscape (6.2) -------------------------------------------------------------------------------------------------------------
# Q1 to Q4 and Q5 walk with tia.graphdb.neograph (adjacency batches, one per depth) so the walk is the reference engine's own; these two
# queries are what it reads.
Q["adjacency"] = None            # tia.graphdb.neograph.Q_ADJ
Q["nodes_by_id"] = None          # tia.graphdb.neograph.Q_NODES

# Q6 find_nodes: the reference's rules (tia.graphquery.find), each a separate indexed lookup
Q["find_id"] = "MATCH (n:TiaNode {tenant: $t, id: $c}) WHERE ALIVE(n) AND " + _r("n") + " RETURN n.id AS id, n.type AS type, n.repo AS repo"
Q["find_endpoint"] = ("MATCH (n:TiaEndpoint {tenant: $t, method: $method}) WHERE ALIVE(n) AND (n.route = $path OR n.path = $norm) AND " + _r("n") +
                      " RETURN n.id AS id, n.type AS type, n.repo AS repo")
Q["find_service"] = ("MATCH (n:TiaNode {tenant: $t, type: 'service', service: $c}) WHERE ALIVE(n) AND " + _r("n") +
                     " RETURN n.id AS id, n.type AS type, n.repo AS repo")
Q["find_name"] = ("MATCH (n:TiaNode {tenant: $t}) WHERE (n.namek = $c2 OR n.short = $c2) AND ALIVE(n) AND NOT n:TiaTestCase AND " + _r("n") +
                  " AND NOT n.type IN $skip RETURN n.id AS id, n.type AS type, n.repo AS repo, n.name AS name")
# the retriever's case-insensitive lookup (tia.retriever.graphops.find)
Q["find_ci"] = ("MATCH (n:TiaNode {tenant: $t}) WHERE (n.lid = $low OR n.llabel = $low2 OR n.lname = $low2) AND ALIVE(n) AND NOT n:TiaTestCase AND "
                + _r("n") + " RETURN n.id AS id, n.type AS type, n.label_text AS label, n.name AS name")
Q["exposes"] = ("MATCH (s:TiaNode {tenant: $t, id: $id})-[x:EXPOSES]->(e:TiaNode {tenant: $t}) WHERE ALIVE(x) AND " + _r("e") +
                " RETURN e.id AS id ORDER BY id")

# Q7 endpoints_of
Q["endpoints_of"] = ("MATCH (e:TiaEndpoint {tenant: $t}) WHERE ALIVE(e) AND " + _r("e") +
                     " AND ($service IS NULL OR e.service = $service) AND ($repo IS NULL OR e.repo = $repo) "
                     "OPTIONAL MATCH (h:TiaNode {tenant: $t})-[hx:HANDLES]->(e) WHERE ALIVE(hx) AND " + _r("h") + " "
                     "WITH e, h ORDER BY h.id WITH e, collect(h.id)[0] AS handler "
                     "OPTIONAL MATCH (tn:TiaNode {tenant: $t})-[tx:TESTS]->(e) WHERE ALIVE(tx) AND " + _r("tn") + " "
                     "RETURN e.id AS id, handler, count(tx) AS tests LIMIT $lim")

# Q8 service_links (and the raw rows Q9 / Q10 group): every link between two different services
Q["links_api"] = ("MATCH (a:TiaNode {tenant: $t})-[x:CONSUMES_API]->(b:TiaNode {tenant: $t}) WHERE ALIVE(x) AND " + _r("a") + " AND " + _r("b") +
                  " AND a.service IS NOT NULL AND b.service IS NOT NULL AND a.service <> b.service "
                  "AND ($svc IS NULL OR a.service = $svc OR b.service = $svc) "
                  "RETURN 0 AS grp, coalesce(x.pord, 0) AS o1, 0 AS o2, a.id AS src, b.id AS dst, a.type AS src_type, b.protocol AS protocol, "
                  "b.label_text AS what, x.status AS status, x.file AS file, x.line AS line")
Q["links_event"] = ("MATCH (a:TiaNode {tenant: $t})-[p:PUBLISHES]->(tp:TiaNode {tenant: $t})<-[c:CONSUMES_EVENT]-(b:TiaNode {tenant: $t}) "
                    "WHERE ALIVE(p) AND ALIVE(c) AND " + _r("a") + " AND " + _r("b") + " AND " + _r("tp") +
                    " AND a.service IS NOT NULL AND b.service IS NOT NULL AND a.service <> b.service "
                    "AND ($svc IS NULL OR a.service = $svc OR b.service = $svc) "
                    "RETURN 1 AS grp, coalesce(p.pord, 0) AS o1, coalesce(c.pord, 0) AS o2, a.id AS src, b.id AS dst, tp.label_text AS what, "
                    "CASE WHEN p.rank <= c.rank THEN p.status ELSE c.status END AS status, "
                    "CASE WHEN p.rank <= c.rank THEN p.file ELSE c.file END AS file, CASE WHEN p.rank <= c.rank THEN p.line ELSE c.line END AS line")
Q["links_table"] = ("MATCH (a:TiaNode {tenant: $t})-[w:WRITES]->(tb:TiaNode {tenant: $t})<-[r:READS]-(b:TiaNode {tenant: $t}) "
                    "WHERE ALIVE(w) AND ALIVE(r) AND " + _r("a") + " AND " + _r("b") + " AND " + _r("tb") +
                    " AND a.service IS NOT NULL AND b.service IS NOT NULL AND a.service <> b.service "
                    "AND ($svc IS NULL OR a.service = $svc OR b.service = $svc) "
                    "RETURN 2 AS grp, coalesce(w.pord, 0) AS o1, coalesce(r.pord, 0) AS o2, a.id AS src, b.id AS dst, tb.label_text AS what, "
                    "CASE WHEN w.rank <= r.rank THEN w.status ELSE r.status END AS status, "
                    "CASE WHEN w.rank <= r.rank THEN w.file ELSE r.file END AS file, CASE WHEN w.rank <= r.rank THEN w.line ELSE r.line END AS line")
Q["links_call"] = ("MATCH (a:TiaNode {tenant: $t})-[x:CALLS]->(b:TiaNode {tenant: $t}) WHERE ALIVE(x) AND " + _r("a") + " AND " + _r("b") +
                   " AND a.service IS NOT NULL AND b.service IS NOT NULL AND a.service <> b.service "
                   "AND ($svc IS NULL OR a.service = $svc OR b.service = $svc) "
                   "RETURN 3 AS grp, coalesce(x.pord, 0) AS o1, 0 AS o2, a.id AS src, b.id AS dst, b.label_text AS what, x.status AS status, "
                   "x.file AS file, x.line AS line")
Q["link_ends"] = ("UNWIND $keys AS k MATCH (n:TiaNode {key: k}) WHERE n.tenant = $t AND ALIVE(n) RETURN n.id AS id, n.service AS service, n.repo AS repo")

# Q11 data_access
Q["data_targets"] = ("MATCH (e:TiaNode {tenant: $t})-[x:MAPS_TO|MAPS_COLUMN]->(tb:TiaNode {tenant: $t, id: $id}) WHERE ALIVE(x) AND " + _r("e") +
                     " AND " + _r("tb") + " RETURN DISTINCT e.id AS id")
Q["data_access"] = ("UNWIND $keys AS k MATCH (tb:TiaNode {key: k}) WHERE tb.tenant = $t MATCH (f:TiaNode {tenant: $t})-[x:WRITES|READS]->(tb) "
                    "WHERE ALIVE(x) AND " + _r("f") + " AND " + _r("tb") +
                    " RETURN f.id AS node, type(x) AS rel, x.status AS status, tb.id AS via, coalesce(x.pord, 0) AS ord")

# Q12 event_flow
Q["event_flow"] = ("MATCH (f:TiaNode {tenant: $t})-[x:PUBLISHES|CONSUMES_EVENT]->(tp:TiaNode {tenant: $t, id: $id}) WHERE ALIVE(x) AND " + _r("f") +
                   " AND " + _r("tp") + " RETURN f.id AS node, type(x) AS rel, x.status AS status, coalesce(x.pord, 0) AS ord "
                   "UNION ALL MATCH (tp:TiaNode {tenant: $t, id: $id})-[x:USES_SCHEMA]->(sc:TiaNode {tenant: $t}) WHERE ALIVE(x) AND " + _r("sc") +
                   " AND " + _r("tp") + " RETURN sc.id AS node, type(x) AS rel, x.status AS status, coalesce(x.pord, 0) AS ord")

# Q13 shared_components (entry_points precomputed by the writer)
Q["shared_components"] = ("MATCH (n:TiaNode {tenant: $t}) WHERE n.type IN ['function', 'endpoint'] AND ALIVE(n) AND n.entry_points >= $min "
                          "RETURN n.id AS id, n.entry_points AS entry_points, n.entry_services AS services, n.used_by AS used_by, n.repo AS repo "
                          "ORDER BY entry_points DESC, services DESC, id")

# Q14 owners_of
Q["owners_of"] = ("UNWIND $keys AS k MATCH (n:TiaNode {key: k}) WHERE n.tenant = $t AND ALIVE(n) AND " + _r("n") +
                  " OPTIONAL MATCH (s:TiaService {tenant: $t, service: n.service}) WHERE ALIVE(s) "
                  "RETURN n.id AS id, n.service AS service, head(collect(s.owner)) AS owner, head(collect(s.criticality)) AS criticality")
Q["service_owners"] = ("MATCH (s:TiaService {tenant: $t}) WHERE ALIVE(s) AND s.owner IS NOT NULL AND " + _r("s") +
                       " RETURN s.service AS service, s.owner AS owner ORDER BY service")
Q["services"] = ("MATCH (n:TiaNode {tenant: $t}) WHERE n.service IS NOT NULL AND ALIVE(n) AND NOT n:TiaTestCase AND " + _r("n") +
                 " RETURN DISTINCT n.service AS service ORDER BY service")
Q["service_repos"] = ("MATCH (n:TiaNode {tenant: $t, service: $svc}) WHERE ALIVE(n) AND n.repo IS NOT NULL AND " + _r("n") +
                      " RETURN DISTINCT n.repo AS repo ORDER BY repo")
Q["service_endpoints"] = ("MATCH (n:TiaEndpoint {tenant: $t, service: $svc}) WHERE ALIVE(n) AND " + _r("n") + " RETURN count(n) AS n")
Q["tests_of_node"] = ("MATCH (tn:TiaNode {tenant: $t})-[x:TESTS]->(n:TiaNode {tenant: $t, id: $id}) WHERE ALIVE(x) AND " + _r("tn") +
                      " RETURN tn.id AS id ORDER BY id")
Q["handlers_of"] = ("MATCH (h:TiaNode {tenant: $t})-[x:HANDLES]->(e:TiaNode {tenant: $t, id: $id}) WHERE ALIVE(x) AND " + _r("h") +
                    " RETURN h.id AS id ORDER BY id")
Q["tests_by_test"] = ("MATCH (tn:TiaNode {tenant: $t, id: $id})-[x:TESTS]->(n:TiaNode {tenant: $t}) WHERE ALIVE(x) AND " + _r("n") +
                      " RETURN n.id AS id ORDER BY id")
Q["tests_by_key"] = ("MATCH (n:TiaTest {tenant: $t}) WHERE ALIVE(n) AND " + _r("n") +
                     " RETURN n.id AS id, n.repo AS repo, n.file AS file, n.name AS name ORDER BY id")

Q["screens_calling"] = ("MATCH (sc:TiaNode {tenant: $t})-[x:CALLS_API]->(e:TiaNode {tenant: $t, id: $id}) WHERE ALIVE(x) AND " + _r("sc") +
                        " RETURN sc.name AS name, sc.route AS route, sc.file AS file, x.status AS status")

# Q15 change_reach (phase 6): tia.graphdb.subgraph walks with neograph and returns the subgraph

# Q16 repository_status
Q["repository_status"] = ("MATCH (r:TiaRepository {tenant: $t}) WHERE ALIVE(r) AND " + _r("r") +
                          " RETURN r.name AS repo, r.service AS service, r.commit AS commit, r.scanned_at AS scanned_at, "
                          "r.scan_status AS scan_status, r.files_analysed AS files_analysed, r.files_failed AS files_failed, "
                          "r.unsupported_files AS unsupported_files, r.functions AS functions, r.endpoints AS endpoints, r.schemas AS schemas, "
                          "r.callsites AS callsites, r.tests AS tests, r.unresolved_calls AS unresolved_calls ORDER BY repo")
Q["stats"] = ("MATCH (n:TiaNode {tenant: $t}) WHERE ALIVE(n) AND NOT n:TiaTestCase AND " + _r("n") +
              " RETURN n.type AS type, count(*) AS n ORDER BY type")

# ---- pull-request overlays (6.3) -------------------------------------------------------------------------------------------------
_CUR = "r.overlay_seq = c.overlay_seq"
Q["change_overlay"] = ("MATCH (c:TiaChange {tenant: $t, key: $change}) MATCH (c)-[r:CHANGES|ADDS|REACHES|RECOMMENDS|AFFECTS_SERVICE]->(n) "
                       "WHERE " + _CUR + " AND n.tenant = $t AND ($kinds IS NULL OR type(r) IN $kinds) "
                       "RETURN type(r) AS kind, n.id AS node, r.row AS row, r.pos AS pos ORDER BY kind, pos LIMIT $lim")
Q["changes_by_analysis"] = ("MATCH (c:TiaChange {tenant: $t}) WHERE c.analysis_id IN $aids AND c.overlay_seq > 0 RETURN c {.*} AS change")
Q["change_rows_many"] = ("MATCH (c:TiaChange {tenant: $t}) WHERE c.key IN $keys MATCH (c)-[r:CHANGES|ADDS|REACHES|RECOMMENDS|AFFECTS_SERVICE]->(n) "
                         "WHERE " + _CUR + " AND n.tenant = $t RETURN c.key AS change, type(r) AS kind, r.row AS row, r.pos AS pos")
Q["change_status"] = ("MATCH (c:TiaChange {tenant: $t, key: $change}) RETURN c {.*} AS change")
Q["change_find"] = ("MATCH (c:TiaChange {tenant: $t, number: $number}) WHERE ($repo IS NULL OR c.repo = $repo) AND " + _r("c") +
                    " RETURN c {.*} AS change ORDER BY c.repo")
Q["changes_affecting_node"] = ("CALL { MATCH (n:TiaNode {tenant: $t, id: $node}) RETURN n UNION MATCH (n:TiaPrNode {tenant: $t, id: $node}) RETURN n } "
                               "MATCH (c:TiaChange {tenant: $t})-[r:CHANGES|REACHES|ADDS]->(n) WHERE " + _CUR +
                               " AND ($state IS NULL OR c.state = $state) AND " + _r("c") +
                               " RETURN c.key AS change, c.repo AS repo, c.number AS pull_request, c.title AS title, type(r) AS how, "
                               "r.effect AS effect, r.depth AS depth, c.risk AS risk, c.analysis_status AS analysis_status, c.analysed_at AS analysed_at, "
                               "c.state AS state, c.draft AS draft ORDER BY how, depth, repo, pull_request LIMIT $lim")
Q["changes_affecting_service"] = ("MATCH (c:TiaChange {tenant: $t})-[r:AFFECTS_SERVICE]->(s {tenant: $t}) WHERE " + _CUR +
                                  " AND (s:TiaNode OR s:TiaPrNode) AND s.service = $service AND ($state IS NULL OR c.state = $state) AND " + _r("c") +
                                  " RETURN c.key AS change, c.repo AS repo, c.number AS pull_request, c.title AS title, 'AFFECTS_SERVICE' AS how, "
                                  "CASE WHEN r.breaking THEN 'breaking' ELSE null END AS effect, null AS depth, c.risk AS risk, "
                                  "c.analysis_status AS analysis_status, c.analysed_at AS analysed_at, c.state AS state, c.draft AS draft, "
                                  "r.entry_points AS entry_points, r.functions AS functions ORDER BY repo, pull_request LIMIT $lim")
Q["change_overlap"] = ("MATCH (x:TiaChange {tenant: $t}) WHERE x.key IN $changes MATCH (x)-[r:CHANGES|ADDS|REACHES|RECOMMENDS]->(n) "
                       "WHERE r.overlay_seq = x.overlay_seq AND n.tenant = $t "
                       "RETURN x.key AS change, type(r) AS kind, n.id AS node, r.row AS row, r.pos AS pos ORDER BY change, kind, pos")
Q["change_conflicts"] = ("MATCH (x:TiaChange {tenant: $t}) WHERE x.key IN $changes MATCH (x)-[r:CHANGES|ADDS]->(n) "
                         "WHERE r.overlay_seq = x.overlay_seq AND n.tenant = $t "
                         "WITH n.id AS node, collect({change: x.key, how: type(r), row: r.row, pos: r.pos}) AS by_change "
                         "WHERE size(by_change) > 1 RETURN node, by_change ORDER BY node")
Q["open_changes"] = ("MATCH (c:TiaChange {tenant: $t}) WHERE ($state IS NULL OR c.state = $state) AND ($repo IS NULL OR c.repo = $repo) AND " + _r("c") +
                     " OPTIONAL MATCH (c)-[a:AFFECTS_SERVICE]->(s {tenant: $t}) WHERE a.overlay_seq = c.overlay_seq "
                     "WITH c, [x IN collect(s.service) WHERE x IS NOT NULL] AS services "
                     "WHERE $service IS NULL OR $service IN services "
                     "RETURN c {.*} AS change, services ORDER BY c.updated_at DESC, c.repo, c.number LIMIT $lim")
Q["combined_tests"] = ("MATCH (c:TiaChange {tenant: $t}) WHERE c.key IN $changes MATCH (c)-[r:RECOMMENDS]->(test) "
                       "WHERE r.overlay_seq = c.overlay_seq AND test.tenant = $t "
                       "RETURN c.key AS change, test.id AS node, r.row AS row, r.priority AS priority, r.pos AS pos ORDER BY change, pos")

# history (phase 7)
Q["versions"] = ("MATCH (v:TiaLandscapeVersion {tenant: $t}) RETURN v.seq AS seq, v.graph_version AS graph_version, v.written_at AS written_at, "
                 "v.nodes AS nodes, v.relationships AS relationships, v.repositories AS repositories, v.commits AS commits ORDER BY seq DESC")
Q["diff_nodes"] = ("MATCH (n:TiaNode {tenant: $t}) WHERE ((n.from_seq > $a AND n.from_seq <= $b) OR (n.to_seq > $a AND n.to_seq <= $b)) "
                   "AND NOT (n.from_seq > $a AND n.to_seq IS NOT NULL AND n.to_seq <= $b) AND NOT n:TiaTestCase AND " + _r("n") +
                   " RETURN n.id AS id, n.type AS type, n.label_text AS name, n.repo AS repo, n.service AS service, n.file AS file, n.line AS line, "
                   "CASE WHEN n.from_seq > $a AND n.from_seq <= $b THEN 'added' ELSE 'removed' END AS change ORDER BY change, type, id LIMIT $lim")
Q["diff_rels"] = ("MATCH (a:TiaNode {tenant: $t})-[x]->(b:TiaNode {tenant: $t}) WHERE x.tia = true AND x.ord IS NOT NULL "
                  "AND ((x.from_seq > $a AND x.from_seq <= $b) OR (x.to_seq > $a AND x.to_seq <= $b)) "
                  "AND NOT (x.from_seq > $a AND x.to_seq IS NOT NULL AND x.to_seq <= $b) AND " + _r("a") + " AND " + _r("b") +
                  " RETURN a.id AS src, type(x) AS rel, b.id AS dst, x.status AS status, "
                  "CASE WHEN x.from_seq > $a AND x.from_seq <= $b THEN 'added' ELSE 'removed' END AS change ORDER BY change, rel, src, dst LIMIT $lim")

CATALOGUE = {k: _alive(v) for k, v in Q.items() if v}

# the plan's numbering, for documentation and the tests
NUMBERED = {"Q1": "consumers_of", "Q2": "dependencies_of", "Q3": "tests_of", "Q4": "covered_by_test", "Q5": "path_between", "Q6": "find_nodes",
            "Q7": "endpoints_of", "Q8": "service_links", "Q9": "service_dependencies", "Q10": "repository_dependencies", "Q11": "data_access",
            "Q12": "event_flow", "Q13": "shared_components", "Q14": "owners_of", "Q15": "change_reach", "Q16": "repository_status",
            "Q17": "change_overlay", "Q18": "changes_affecting", "Q19": "change_overlap", "Q20": "change_conflicts", "Q21": "open_changes",
            "Q22": "change_status", "Q23": "combined_tests"}


# ---- tenancy lint (plan 12.1) ------------------------------------------------------------------------------------------------------
_NODE = re.compile(r"\((\w*)((?::\w+)*)\s*(\{[^}]*\})?\)")


def lint(catalogue: Optional[dict] = None) -> list:
    """Node patterns that start a match without the tenant constraint: [(query, pattern)]. A pattern is accepted when it carries
    `tenant: $t`, or names a variable already bound by an earlier pattern of the same query, or is constrained by `x.tenant = $t` in a WHERE."""
    from .neograph import Q_ADJ, Q_ADJ_FULL, Q_NODES
    cat = dict(catalogue if catalogue is not None else CATALOGUE)
    if catalogue is None:
        cat.update(adjacency=Q_ADJ, adjacency_full=Q_ADJ_FULL, nodes_by_id=Q_NODES)
    bad = []
    for name, text in cat.items():
        bound: set = set()
        for part in re.split(r"\bUNION ALL\b|\bUNION\b", text):
            bound = set()
            for m in _NODE.finditer(part):
                if m.start() > 0 and (part[m.start() - 1].isalnum() or part[m.start() - 1] == "_"):
                    continue                                    # a function call's argument (collect({...})), not a node pattern
                var, labels, props = m.group(1), m.group(2), m.group(3) or ""
                if not labels and not props and (var in bound or not var):
                    continue
                if "tenant: $t" in props or "key: $t" in props:
                    bound.add(var)
                    continue
                if var and (var in bound or re.search(rf"\b{var}\.tenant = \$t\b", part)):
                    bound.add(var)
                    continue
                if not labels and not props:
                    continue
                bad.append((name, m.group(0)))
    return bad


# ---- running -----------------------------------------------------------------------------------------------------------------------
class QueryLog:
    """Latency and errors per named query (parameters' names only, never their values or the rows)."""

    def __init__(self):
        self.calls: dict = {}

    def add(self, name: str, ms: float, ok: bool):
        c = self.calls.setdefault(name, {"calls": 0, "errors": 0, "ms": []})
        c["calls"] += 1
        c["errors"] += 0 if ok else 1
        c["ms"] = (c["ms"] + [round(ms, 1)])[-500:]

    def summary(self) -> dict:
        out = {}
        for k, v in self.calls.items():
            ms = sorted(v["ms"])
            out[k] = {"calls": v["calls"], "errors": v["errors"], "p50_ms": ms[len(ms) // 2] if ms else None,
                      "p95_ms": ms[min(len(ms) - 1, int(len(ms) * 0.95))] if ms else None}
        return out


LOG = QueryLog()


def run(drv, name: str, tenant: str, seq: Optional[int] = None, readable=None, database: Optional[str] = None, limit: int = DEFAULT_LIMIT,
        timeout: Optional[float] = None, **params) -> list:
    """Run one named query as a read with a timeout (one round trip: tia.graphdb.read_rows). -> rows as dicts."""
    if name not in CATALOGUE:
        raise KeyError(f"no named query {name!r}")
    from . import read_rows
    lim = max(1, min(int(limit or DEFAULT_LIMIT), MAX_LIMIT * 100))
    t0 = time.perf_counter()
    ok = False
    try:
        rows = read_rows(drv, CATALOGUE[name], {"t": tenant, "s": seq, "readable": sorted(readable) if readable is not None else None,
                                                "lim": lim, **params}, database, timeout or TIMEOUT_S)
        ok = True
        return rows
    finally:
        LOG.add(name, (time.perf_counter() - t0) * 1000, ok)


__all__ = ["ALIVE", "CATALOGUE", "LOG", "NUMBERED", "lint", "run"]
