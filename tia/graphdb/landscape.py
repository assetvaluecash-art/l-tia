"""Writing a landscape version into Neo4j (docs/plans/RETRIEVER-PLAN.md 4.1 to 4.4).

A landscape component is ONE node for its whole life; what changes between versions is its alive interval:

  (:TiaNode:Tia<Type> {key: "<tenant>|<id>", id, tenant, type, name, repo, service, file, line, ..., attrs, h, from_seq, to_seq})
  -[:<REL> {rkey, tenant, tia: true, status, strategy, rule, file, line, ev, confidence, rank, ord, h, from_seq, to_seq}]->
  -[:IMPACTS {rkey, tenant, tia: true, via, status, ..., from_seq, to_seq}]->      (the direction a change travels; Knowledge Fabric reads it)
  (:TiaRepository {key: "<tenant>|repository:<name>", name, commit, service, functions, endpoints, ..., from_seq, to_seq})
  (:TiaService)-[:IN_REPOSITORY]->(:TiaRepository)
  (:TiaLandscape {key: "<tenant>", tenant, head_seq, head_graph_version, kept_from_seq, pending_seq})
  (:TiaLandscapeVersion {key: "<tenant>|<seq>", tenant, seq, graph_version, written_at, nodes, relationships, repositories, unresolved})

An element is alive at version s when from_seq <= s and (to_seq is null or to_seq > s). A write computes the delta against the elements
alive now, writes new elements with from_seq = S, closes removed ones with to_seq = S, updates changed properties in place, verifies the
counts alive at S against the graph, then flips the head (one write). A write that dies half way is undone by the next one. Readers read
at the head, so they see the previous version or the new one, never a mix of the two structures.

`attrs` is the node's full attribute dict as JSON (the in-memory graph's g.nodes[id]) and `ev` an edge's full evidence: a version read
back from Neo4j is the same Graph, which the parity harness and the subgraph path of the analysis engine (phase 6) rely on.
"""
from __future__ import annotations

import hashlib
import json
from collections import defaultdict
from datetime import datetime, timezone
from typing import Optional

from ..graphschema import EVIDENCE_RANK, NODE_TYPES, TRAVERSED_DST_TO_SRC, TRAVERSED_SRC_TO_DST, confidence_of
from ..kfontology import label_of
from ..neo4jgraph import NAME, SCOPE_PROPS, _scalar

BATCH = 2000
NODE_BASES = ("TiaNode", "TiaRepository")
TYPE_LABELS = sorted({label_of(t) for t in NODE_TYPES} | {"TiaTestCase", "TiaUnknown"})
_TRAV_FWD, _TRAV_REV = set(TRAVERSED_SRC_TO_DST), set(TRAVERSED_DST_TO_SRC)


def _json(v) -> str:
    return json.dumps(v, sort_keys=True, default=list, separators=(",", ":"))


def _h(*parts) -> str:
    return hashlib.sha1("\x1f".join(parts).encode()).hexdigest()[:20]


MAX_KEY_BYTES = 4000      # Neo4j range-index entries are limited to about 8 KB; TIA's node ids are not (a long route expression, SQL text)


def node_key(tenant: str, nid: str) -> str:
    """The node's identity in Neo4j: "<tenant>|<id>", or "<tenant>|#sha256:<hash of id>" when that would be too long to index (the full id
    stays in the node's `id` and `attrs`)."""
    k = f"{tenant}|{nid}"
    if len(k.encode("utf-8")) <= MAX_KEY_BYTES:
        return k
    return f"{tenant}|#sha256:{hashlib.sha256(nid.encode('utf-8')).hexdigest()}"


def strip_commit(ev: dict, commits: dict) -> tuple:
    """(evidence without its commit, True) when the commit is the version's commit of the evidence's repository, else (ev, False). The
    commit is a property of the version, not of the edge: kept on the edge it would make every edge "change" with every commit."""
    c, r = ev.get("commit"), ev.get("repo")
    if c and r and commits.get(r) == c:
        return {k: v for k, v in ev.items() if k != "commit"}, True
    return ev, False


def restore_ev(ev_json: Optional[str], evc, commits: dict) -> dict:
    ev = json.loads(ev_json or "{}")
    if evc and ev.get("repo") in commits:
        ev = {**ev, "commit": commits[ev["repo"]]}
        ev = dict(sorted(ev.items()))
    return ev


def display_label(nid: str, a: dict) -> str:
    """The name a person reads (tia.retriever.graphops.label)."""
    if a.get("type") == "endpoint":
        return f"{a.get('method') or ''} {a.get('route') or a.get('path') or ''}".strip() or nid
    return str(a.get("name") or a.get("label") or nid.rsplit("::", 1)[-1])


# ---- shared components: precomputed per node (plan 4.1 "precomputed entry_points") ------------------------------------------------
def entry_point_users(g) -> dict:
    """{node: sorted endpoint ids that depend on it through confirmed relationships} for functions and endpoints (tia.testscope.
    shared_components counts these; Q13 reads the count instead of walking every endpoint at question time)."""
    from ..testscope import dependencies
    users: dict = defaultdict(set)
    for e in sorted(n for n, a in g.nodes.items() if a.get("type") == "endpoint"):
        for n in dependencies(g, e):
            if n != e and g.nodes[n].get("type") in ("function", "endpoint"):
                users[n].add(e)
    return {n: sorted(es) for n, es in users.items()}


# ---- projection (pure) ------------------------------------------------------------------------------------------------------------
def project(g, tenant: str, extracts: Optional[dict] = None, owners: Optional[dict] = None, repos: Optional[list] = None) -> dict:
    """The elements of one landscape version:
    {"nodes": {key: {"base", "label", "id", "props", "h"}}, "rels": {rkey: {"type", "src", "dst", "props", "h"}}, "meta": {...}}."""
    k = lambda nid: node_key(tenant, nid)                                             # noqa: E731
    owners = owners or {}
    users = entry_point_users(g)
    nodes, rels = {}, {}
    for nid, a in g.nodes.items():
        attrs = _json(a)
        props = {p: s for p, v in a.items() if p not in ("key", "tenant", "id", "attrs", "h", "from_seq", "to_seq")
                 and (s := _scalar(v)) is not None}
        lab = display_label(nid, a)
        props.update(label_text=lab, llabel=lab.lower()[:2000], lname=str(a.get("name") or "").lower()[:2000], namek=str(a.get("name") or "")[:2000],
                     short=str(a.get("name") or "").split(".")[-1][:2000], lid=nid.lower())
        if a.get("type") in ("function", "endpoint"):
            es = users.get(nid, [])
            props.update(entry_points=len(es), entry_services=len({g.nodes[e].get("service") for e in es}), used_by=es[:20])
        if a.get("type") == "service":
            svc = a.get("service")
            if owners.get(svc):
                props["owner"] = str(owners[svc])
            crit = next((str((getattr(x, "service_map", None) or {}).get("criticality")) for x in (extracts or {}).values()
                         if getattr(x, "service", None) == svc and (getattr(x, "service_map", None) or {}).get("criticality")), None)
            if crit:
                props["criticality"] = crit
        props["attrs"] = attrs
        nodes[k(nid)] = {"base": "TiaNode", "label": label_of(a.get("type")), "id": nid, "props": props,
                         "h": _h(attrs, _json({x: props.get(x) for x in ("entry_points", "entry_services", "used_by", "owner", "criticality")}))}
    seen: dict = {}
    parallel: dict = {}
    impacts: dict = {}
    commits = {n: x.commit for n, x in (extracts or {}).items()}
    for i, e in enumerate(g.edges):
        if e.src not in g.nodes or e.dst not in g.nodes or not NAME.match(e.rel or ""):
            continue
        ev = e.evidence or {}
        base = f"{tenant}|{e.src}|{e.rel}|{e.dst}|{e.strategy or ''}|{e.status or ''}"
        n = seen[base] = seen.get(base, 0) + 1
        rkey = base if n == 1 else f"{base}#{n}"
        # pord: the edge's place among the parallel edges of its pair and type (the in-memory adjacency order among them); ord, its place in
        # the whole graph, is kept for reading a version back in order but is not part of the change check: one edge added early in a
        # graph would otherwise "change" every edge after it, and a delta write must cost in proportion to the change (plan 4.3)
        grp = (e.src, e.rel, e.dst)
        parallel[grp] = parallel.get(grp, -1) + 1
        stored, evc = strip_commit(ev, commits)
        props = {"status": e.status, "strategy": e.strategy, "rule": e.rule, "file": _scalar(ev.get("file")), "line": _scalar(ev.get("line")),
                 "ev": _json(stored), "evc": evc or None, "confidence": confidence_of(e.status, e.strategy), "rank": EVIDENCE_RANK.get(e.status, 0),
                 "pord": parallel[grp]}
        props = {p: v for p, v in props.items() if v is not None}
        h = _h(_json(props))
        props["ord"] = i
        rels[rkey] = {"type": e.rel, "src": k(e.src), "dst": k(e.dst), "props": props, "h": h}
        if e.rel in _TRAV_FWD:
            frm, to = e.src, e.dst
        elif e.rel in _TRAV_REV:
            frm, to = e.dst, e.src
        else:
            continue
        pair = (frm, to, e.rel)
        cand = {"via": e.rel, "status": e.status, "strategy": e.strategy, "file": props.get("file"), "line": props.get("line"),
                "confidence": props["confidence"], "rank": props["rank"]}
        cur = impacts.get(pair)
        if cur is None or (cand["rank"], cand["confidence"] == "exact") > (cur["rank"], cur["confidence"] == "exact"):
            impacts[pair] = cand
    for (frm, to, via), p in impacts.items():
        p = {x: v for x, v in p.items() if v is not None}
        rkey = f"{tenant}|{frm}|IMPACTS|{to}|{via}|{p.get('status') or ''}|{p.get('strategy') or ''}"
        rels[rkey] = {"type": "IMPACTS", "src": k(frm), "dst": k(to), "props": p, "h": _h(_json(p))}
    # written test cases and the endpoints and screens they cover (tia.neo4jgraph.project), versioned like everything else
    if extracts:
        from ..neo4jgraph import project as mirror_project
        m = mirror_project(type("G", (), {"nodes": g.nodes, "edges": []})(), tenant, "", extracts)
        for c in m["test_cases"]:
            props = {**{p: v for p, v in c["props"].items() if v is not None}, "lname": str(c["props"].get("title") or "").lower()[:2000]}
            props["attrs"] = _json(c["props"])
            nodes[k(c["id"])] = {"base": "TiaNode", "label": "TiaTestCase", "id": c["id"], "props": props, "h": _h(props["attrs"])}
        for x in m["covers"]:
            p = x["props"]
            rkey = f"{x['rkey']}|{p.get('status') or ''}"
            rels[rkey] = {"type": "COVERS", "src": k(x["src"].split("|", 1)[1]), "dst": k(x["dst"].split("|", 1)[1]), "props": p, "h": _h(_json(p))}
    # repositories (plan 4.1): what was scanned, at which commit, and the per-repository statistics GET /graph/stats shows
    unresolved: dict = defaultdict(int)
    for u in getattr(g, "unresolved", None) or []:
        unresolved[u.get("repo")] += 1
    rec = {r.get("name"): r for r in (repos or [])}
    for name, ex in sorted((extracts or {}).items()):
        r = rec.get(name) or {}
        props = {"name": name, "service": ex.service, "commit": ex.commit, "files_analysed": ex.files_analysed,
                 "files_failed": len(ex.files_failed), "unsupported_files": ex.non_python_files, "functions": len(ex.functions),
                 "endpoints": len(ex.endpoints), "schemas": len(ex.schemas), "callsites": len(ex.callsites), "tests": len(ex.tests),
                 "unresolved_calls": unresolved.get(name, 0), "scanned_at": r.get("last_scanned_at") or r.get("scanned_at"),
                 "scan_status": r.get("scan_status"), "type": "repository", "repo": name, "lname": name.lower()}
        props = {p: v for p, v in props.items() if v is not None}
        props["attrs"] = _json({x: v for x, v in props.items() if x != "attrs"})
        nodes[k(f"repository:{name}")] = {"base": "TiaRepository", "label": "TiaRepository", "id": f"repository:{name}", "props": props,
                                          "h": _h(props["attrs"])}
    for nid, a in g.nodes.items():
        if a.get("type") == "service" and a.get("repo") and k(f"repository:{a['repo']}") in nodes:
            rkey = f"{tenant}|{nid}|IN_REPOSITORY|repository:{a['repo']}"
            rels[rkey] = {"type": "IN_REPOSITORY", "src": k(nid), "dst": k(f"repository:{a['repo']}"), "props": {}, "h": _h("")}
    meta = {"unresolved": len(getattr(g, "unresolved", None) or []), "repositories": sorted((extracts or {}).keys()),
            "commits": {n: ex.commit for n, ex in sorted((extracts or {}).items())}}
    return {"nodes": nodes, "rels": rels, "meta": meta}


# ---- writing -------------------------------------------------------------------------------------------------------------------------
def _batches(rows: list, size: int = BATCH):
    for i in range(0, len(rows), size):
        yield rows[i:i + size]


def ensure_schema(session):
    for q in ("CREATE CONSTRAINT tia_node_key IF NOT EXISTS FOR (n:TiaNode) REQUIRE n.key IS UNIQUE",
              "CREATE CONSTRAINT tia_repository_key IF NOT EXISTS FOR (n:TiaRepository) REQUIRE n.key IS UNIQUE",
              "CREATE CONSTRAINT tia_graph_version_key IF NOT EXISTS FOR (n:TiaGraphVersion) REQUIRE n.key IS UNIQUE",
              "CREATE CONSTRAINT tia_landscape_key IF NOT EXISTS FOR (l:TiaLandscape) REQUIRE l.key IS UNIQUE",
              "CREATE CONSTRAINT tia_landscape_version_key IF NOT EXISTS FOR (v:TiaLandscapeVersion) REQUIRE v.key IS UNIQUE",
              "CREATE CONSTRAINT tia_change_key IF NOT EXISTS FOR (c:TiaChange) REQUIRE c.key IS UNIQUE",
              "CREATE CONSTRAINT tia_prnode_key IF NOT EXISTS FOR (n:TiaPrNode) REQUIRE n.key IS UNIQUE",
              "CREATE INDEX tia_node_tenant IF NOT EXISTS FOR (n:TiaNode) ON (n.tenant)",
              # ids and names can be longer than a range index takes (about 8 KB): TEXT indexes serve their equality lookups
              "DROP INDEX tia_node_id IF EXISTS", "DROP INDEX tia_node_name IF EXISTS", "DROP INDEX tia_node_short IF EXISTS",
              "DROP INDEX tia_node_label IF EXISTS",
              "CREATE TEXT INDEX tia_node_id_text IF NOT EXISTS FOR (n:TiaNode) ON (n.id)",
              "CREATE TEXT INDEX tia_node_lid_text IF NOT EXISTS FOR (n:TiaNode) ON (n.lid)",
              "CREATE TEXT INDEX tia_node_name_text IF NOT EXISTS FOR (n:TiaNode) ON (n.lname)",
              "CREATE TEXT INDEX tia_node_short_text IF NOT EXISTS FOR (n:TiaNode) ON (n.short)",
              "CREATE TEXT INDEX tia_node_namek_text IF NOT EXISTS FOR (n:TiaNode) ON (n.namek)",
              "CREATE TEXT INDEX tia_node_label_text IF NOT EXISTS FOR (n:TiaNode) ON (n.llabel)",
              "CREATE TEXT INDEX tia_prnode_id_text IF NOT EXISTS FOR (n:TiaPrNode) ON (n.id)",
              "CREATE INDEX tia_node_type IF NOT EXISTS FOR (n:TiaNode) ON (n.tenant, n.type)",
              "CREATE INDEX tia_node_service IF NOT EXISTS FOR (n:TiaNode) ON (n.tenant, n.service)",
              "CREATE INDEX tia_node_repo IF NOT EXISTS FOR (n:TiaNode) ON (n.tenant, n.repo)",
              "CREATE INDEX tia_repository_tenant IF NOT EXISTS FOR (n:TiaRepository) ON (n.tenant)",
              "CREATE INDEX tia_change_state IF NOT EXISTS FOR (c:TiaChange) ON (c.tenant, c.state)",
              "CREATE INDEX tia_change_repo IF NOT EXISTS FOR (c:TiaChange) ON (c.tenant, c.repo, c.number)",
              "CREATE INDEX tia_prnode_tenant IF NOT EXISTS FOR (n:TiaPrNode) ON (n.tenant)",
              "CREATE INDEX tia_node_from_seq IF NOT EXISTS FOR (n:TiaNode) ON (n.tenant, n.from_seq)",
              "CREATE INDEX tia_node_to_seq IF NOT EXISTS FOR (n:TiaNode) ON (n.tenant, n.to_seq)",
              "CREATE INDEX tia_repository_from_seq IF NOT EXISTS FOR (n:TiaRepository) ON (n.tenant, n.from_seq)",
              "CREATE INDEX tia_repository_to_seq IF NOT EXISTS FOR (n:TiaRepository) ON (n.tenant, n.to_seq)"):
        if q not in _ENSURED:
            session.run(q).consume()
            _ENSURED.add(q)


def ensure_rel_indexes(session, types) -> None:
    """Per relationship type, indexes on (tenant, from_seq) and (tenant, to_seq): verification counts what a version added and closed, and
    pruning finds what no kept version sees, without scanning the whole graph (plan 4.3: a write costs in proportion to the change)."""
    for t in sorted(types):
        assert NAME.match(t)
        for f in ("from_seq", "to_seq"):
            q = f"CREATE INDEX tia_rel_{t.lower()}_{f} IF NOT EXISTS FOR ()-[x:{t}]-() ON (x.tenant, x.{f})"
            if q not in _ENSURED:
                session.run(q).consume()
                _ENSURED.add(q)


# what each process last wrote per tenant (element keys and hashes, counts per type): the next delta is computed against it instead of
# reading every alive element back from Neo4j; used only when Neo4j's head is that version, dropped on any failure
_MANIFEST: dict = {}
_ENSURED: set = set()


def manifest_max(env=None) -> int:
    import os
    env = os.environ if env is None else env
    try:
        return max(0, int(env.get("TIA_GRAPH_MANIFEST_MAX") or 10_000_000))
    except ValueError:
        return 10_000_000


def head(drv, tenant: str, database: Optional[str] = None) -> Optional[dict]:
    """{"seq", "graph_version", "kept_from_seq", "pending_seq", "written_at"} of the tenant's landscape in Neo4j, or None."""
    from . import read_rows
    rows = read_rows(drv, "MATCH (l:TiaLandscape {key: $t}) OPTIONAL MATCH (v:TiaLandscapeVersion {key: $t + '|' + toString(l.head_seq)}) "
                     "RETURN l.head_seq AS seq, l.head_graph_version AS graph_version, l.kept_from_seq AS kept_from_seq, "
                     "l.pending_seq AS pending_seq, v.written_at AS written_at, v.unresolved AS unresolved, v.nodes AS nodes, "
                     "v.relationships AS relationships, v.commits AS commits", {"t": tenant}, database)
    r = rows[0] if rows else None
    if r is None or r["seq"] is None and r["pending_seq"] is None:
        return None
    out = dict(r)
    out["commits"] = json.loads(out.get("commits") or "{}")
    return out


def version_commits(drv, tenant: str, seq: int, database: Optional[str] = None) -> dict:
    """{repository: commit} of one kept version (evidence commits are restored from it)."""
    from . import read_rows
    rows = read_rows(drv, "MATCH (v:TiaLandscapeVersion {key: $t + '|' + toString($s)}) RETURN v.commits AS c", {"t": tenant, "s": int(seq)},
                     database)
    return json.loads(rows[0].get("c") or "{}") if rows else {}


def _read_alive(s, tenant: str) -> tuple[dict, dict]:
    nodes = {}
    for base in NODE_BASES:
        q = (f"MATCH (n:{base} {{tenant: $t}}) WHERE n.from_seq IS NOT NULL AND n.to_seq IS NULL RETURN n.key AS k, n.h AS h")
        for r in s.execute_read(lambda tx, q=q: list(tx.run(q, t=tenant))):
            nodes[r["k"]] = r["h"]
    rels = {}
    q = ("MATCH (a:TiaNode {tenant: $t})-[x]->() WHERE x.tia = true AND x.from_seq IS NOT NULL AND x.to_seq IS NULL "
         "RETURN x.rkey AS k, x.h AS h, type(x) AS type, a.key AS src")
    for r in s.execute_read(lambda tx: list(tx.run(q, t=tenant))):
        rels[r["k"]] = (r["h"], r["type"], r["src"])
    return nodes, rels


def _undo(s, tenant: str, seq: int) -> dict:
    """Remove what an unfinished version `seq` wrote and reopen what it closed (plan 4.3 "failure half way")."""
    out = {"seq": seq}
    def drain(q, **kw):
        total = 0
        while True:
            n = s.execute_write(lambda tx: tx.run(q, t=tenant, s=seq, lim=BATCH * 5, **kw).single()["n"])
            total += n
            if n == 0:
                return total
    out["relationships_removed"] = drain("MATCH (:TiaNode {tenant: $t})-[x]->() WHERE x.tia = true AND x.from_seq = $s "
                                         "WITH x LIMIT $lim DELETE x RETURN count(*) AS n")
    out["relationships_reopened"] = drain("MATCH (:TiaNode {tenant: $t})-[x]->() WHERE x.tia = true AND x.to_seq = $s "
                                          "WITH x LIMIT $lim SET x.to_seq = null RETURN count(*) AS n")
    for base in NODE_BASES:
        # a node an overlay points at is never deleted by an undo: it is closed at birth instead (never alive at any version)
        out[f"{base}_removed"] = drain(f"MATCH (n:{base} {{tenant: $t}}) WHERE n.from_seq = $s AND n.to_seq IS NULL "
                                       f"AND NOT (n)<-[:CHANGES|REACHES|RECOMMENDS|AFFECTS_SERVICE]-(:TiaChange) "
                                       f"WITH n LIMIT $lim DETACH DELETE n RETURN count(*) AS n")
        drain(f"MATCH (n:{base} {{tenant: $t}}) WHERE n.from_seq = $s AND n.to_seq IS NULL WITH n LIMIT $lim SET n.to_seq = $s RETURN count(*) AS n")
        out[f"{base}_reopened"] = drain(f"MATCH (n:{base} {{tenant: $t}}) WHERE n.to_seq = $s AND n.from_seq < $s "
                                        f"WITH n LIMIT $lim SET n.to_seq = null RETURN count(*) AS n")
    s.execute_write(lambda tx: tx.run("MATCH (l:TiaLandscape {key: $t}) SET l.pending_seq = null", t=tenant).consume())
    return out


def _reset(s, tenant: str) -> int:
    """The tenant's landscape bookkeeping and whatever is left of its elements, removed before a full rewrite (overlays stay; their links
    to landscape nodes that were wiped are gone with those nodes and come back with the next overlay write or `tia graph rebuild`)."""
    total = 0
    for lab in ("TiaNode", "TiaRepository", "TiaLandscapeVersion"):
        total += _delete_label(s, lab, tenant)
    s.execute_write(lambda tx: tx.run("MATCH (l:TiaLandscape {key: $t}) DETACH DELETE l", t=tenant).consume())
    return total


def _drop_legacy(s, tenant: str) -> int:
    """Elements of the earlier one-version mirror (no alive interval): removed once, before the tenant's first versioned write."""
    total = 0
    while True:
        n = s.execute_write(lambda tx: tx.run("MATCH (n:TiaNode {tenant: $t}) WHERE n.from_seq IS NULL WITH n LIMIT 2000 DETACH DELETE n "
                                              "RETURN count(*) AS n", t=tenant).single()["n"])
        total += n
        if n == 0:
            return total


class VerifyFailed(Exception):
    pass


FLIP = ("MERGE (v:TiaLandscapeVersion {key: $t + '|' + toString($s)}) SET v.tenant = $t, v.seq = $s, v.graph_version = $v, "
        "v.written_at = $at, v.nodes = $n, v.relationships = $r, v.repositories = $repos, v.unresolved = $u, v.commits = $commits "
        "WITH v MATCH (l:TiaLandscape {key: $t}) SET l.head_seq = $s, l.head_graph_version = $v, l.kept_from_seq = $kf, "
        "l.pending_seq = null, l.updated_at = $at "
        "MERGE (g:TiaGraphVersion {key: $t}) SET g.tenant = $t, g.graph_version = $v, g.synced_at = $at, g.nodes = $n, g.relationships = $r, "
        "g.tia_nodes = $tn")


def write(drv, tenant: str, proj: dict, graph_version: str, database: Optional[str] = None, keep: int = 2,
          fail_after: Optional[str] = None) -> dict:
    """Write one landscape version as a delta, verify it, flip the head, prune. -> what was done. Idempotent: writing the version the
    head already holds changes nothing. `fail_after` (tests only) raises after the named step to simulate a crash."""
    if not tenant or "|" in tenant:
        raise ValueError("a tenant id without '|' is required")
    for key in proj["nodes"]:
        if not key.startswith(tenant + "|"):
            raise ValueError(f"node {key!r} does not belong to tenant {tenant!r}")
    for r in proj["rels"].values():
        if not (r["src"].startswith(tenant + "|") and r["dst"].startswith(tenant + "|")):
            raise ValueError("a relationship between two tenants is refused")
    key = (database or "", tenant)
    try:
        return _write(drv, tenant, proj, graph_version, database, keep, fail_after, key)
    except BaseException:
        _MANIFEST.pop(key, None)                 # after a failure the next write reads what Neo4j really holds
        raise


def _write(drv, tenant: str, proj: dict, graph_version: str, database: Optional[str], keep: int, fail_after: Optional[str], key) -> dict:
    out: dict = {"tenant": tenant, "graph_version": graph_version}
    with drv.session(database=database) as s:
        ensure_schema(s)
        cur = head(drv, tenant, database)
        if cur and cur.get("pending_seq"):
            out["undone"] = _undo(s, tenant, cur["pending_seq"])
            cur = head(drv, tenant, database)
        if cur is not None and cur.get("seq") is not None and cur.get("graph_version") == graph_version:
            # current, unless something removed the elements without the bookkeeping (Knowledge Fabric's reset script deletes TiaNode
            # and TiaGraphVersion): then the landscape is written again from its first version
            alive = s.execute_read(lambda tx: tx.run("MATCH (n:TiaNode {tenant: $t}) WHERE n.from_seq IS NOT NULL AND n.to_seq IS NULL "
                                                     "RETURN count(n) AS n", t=tenant).single()["n"])
            if alive == sum(1 for n in proj["nodes"].values() if n["base"] == "TiaNode"):
                return {**out, "seq": cur["seq"], "current": True}
            out["restored"] = _reset(s, tenant)
            cur = None
        if cur is None or cur.get("seq") is None:
            out["legacy_removed"] = _drop_legacy(s, tenant)
        seq = (cur or {}).get("seq") or 0
        S = seq + 1
        s.execute_write(lambda tx: tx.run("MERGE (l:TiaLandscape {key: $t}) SET l.tenant = $t, l.pending_seq = $s", t=tenant, s=S).consume())
        man = _MANIFEST.get(key)
        cached = bool(man and cur and man["graph_version"] == cur.get("graph_version") and man["seq"] == cur.get("seq"))
        if cached:                               # nothing removed elements behind TIA's back (Knowledge Fabric's reset script does)
            n_alive = sum(_counts(s, [(base, f"MATCH (n:{base} {{tenant: $t}}) WHERE n.from_seq IS NOT NULL AND n.to_seq IS NULL")
                                      for base in NODE_BASES], t=tenant).values())
            cached = n_alive == (man.get("counts") or {}).get("nodes")
        alive_nodes, alive_rels = (man["nodes"], man["rels"]) if cached else _read_alive(s, tenant)
        out["delta_from"] = "the last write" if cached else "Neo4j"
        types = {r["type"] for r in proj["rels"].values()} | {v[1] for v in alive_rels.values()}
        ensure_rel_indexes(s, types)
        new_nodes = [k for k in proj["nodes"] if k not in alive_nodes]
        changed_nodes = [k for k in proj["nodes"] if k in alive_nodes and alive_nodes[k] != proj["nodes"][k]["h"]]
        removed_nodes = [k for k in alive_nodes if k not in proj["nodes"]]
        new_rels = [k for k in proj["rels"] if k not in alive_rels]
        changed_rels = [k for k in proj["rels"] if k in alive_rels and alive_rels[k][0] != proj["rels"][k]["h"]]
        removed_rels = [k for k in alive_rels if k not in proj["rels"]]
        out["delta"] = {"nodes_added": len(new_nodes), "nodes_changed": len(changed_nodes), "nodes_removed": len(removed_nodes),
                        "relationships_added": len(new_rels), "relationships_changed": len(changed_rels),
                        "relationships_removed": len(removed_rels)}
        keep_props = ", ".join("." + p for p in SCOPE_PROPS)
        drop_labels = ":".join(TYPE_LABELS)
        # 1. new and changed nodes, grouped by base and type label
        # changed nodes and relationships are updated in the same transaction as the flip (step 5): a reader at the old head never sees
        # a new property value, and a write that dies leaves nothing but elements no reader can see (from_seq = S, to_seq = S)
        groups: dict = defaultdict(list)
        for k in new_nodes:
            n = proj["nodes"][k]
            groups[(n["base"], n["label"])].append({"key": k, "id": n["id"], "props": n["props"], "h": n["h"]})
        for (base, lab), rows in sorted(groups.items()):
            assert base in NODE_BASES and NAME.match(lab)
            q = (f"UNWIND $rows AS r MERGE (n:{base} {{key: r.key}}) WITH n, r, n {{{keep_props}}} AS keep "
                 f"SET n = r.props SET n += keep REMOVE n:{drop_labels} SET n:{lab} "
                 "SET n.key = r.key, n.id = r.id, n.tenant = $t, n.h = r.h, n.from_seq = $s, n.to_seq = null")
            for b in _batches(rows):
                s.execute_write(lambda tx, b=b, q=q: tx.run(q, rows=b, t=tenant, s=S).consume())
        changed_groups: dict = defaultdict(list)
        for k in changed_nodes:
            n = proj["nodes"][k]
            changed_groups[(n["base"], n["label"])].append({"key": k, "id": n["id"], "props": n["props"], "h": n["h"]})
        if fail_after == "nodes":
            raise RuntimeError("simulated failure after the nodes")
        # 2. relationships: closed, changed, then new
        by_type: dict = defaultdict(list)
        for k in removed_rels:
            by_type[alive_rels[k][1]].append({"rkey": k, "src": alive_rels[k][2]})
        for rel, rows in sorted(by_type.items()):
            assert NAME.match(rel)
            q = f"UNWIND $rows AS r MATCH (a:TiaNode {{key: r.src}})-[x:{rel} {{rkey: r.rkey}}]->() WHERE x.to_seq IS NULL SET x.to_seq = $s"
            for b in _batches(rows):
                s.execute_write(lambda tx, b=b, q=q: tx.run(q, rows=b, s=S).consume())
        changed_rel_groups: dict = defaultdict(list)
        for k in changed_rels:
            r = proj["rels"][k]
            changed_rel_groups[r["type"]].append({"rkey": k, "src": r["src"], "props": r["props"], "h": r["h"]})
        by_type = defaultdict(list)
        for k in new_rels:
            r = proj["rels"][k]
            by_type[r["type"]].append({"rkey": k, "src": r["src"], "dst": r["dst"], "props": r["props"], "h": r["h"]})
        for rel, rows in sorted(by_type.items()):
            assert NAME.match(rel)
            dst = "TiaRepository" if rel == "IN_REPOSITORY" else "TiaNode"
            q = (f"UNWIND $rows AS r MATCH (a:TiaNode {{key: r.src}}) MATCH (b:{dst} {{key: r.dst}}) "
                 f"CREATE (a)-[x:{rel}]->(b) SET x = r.props SET x.rkey = r.rkey, x.tia = true, x.tenant = $t, x.h = r.h, x.from_seq = $s")
            for b in _batches(rows):
                s.execute_write(lambda tx, b=b, q=q: tx.run(q, rows=b, t=tenant, s=S).consume())
        if fail_after == "relationships":
            raise RuntimeError("simulated failure after the relationships")
        # 3. close removed nodes (their relationships were closed above: the writer keeps the invariant of plan 4.1)
        by_base: dict = defaultdict(list)
        for k in removed_nodes:
            by_base["TiaRepository" if "|repository:" in k else "TiaNode"].append(k)
        for base, keys in by_base.items():
            for b in _batches(keys):
                s.execute_write(lambda tx, b=b, base=base: tx.run(
                    f"UNWIND $keys AS k MATCH (n:{base} {{key: k}}) WHERE n.to_seq IS NULL SET n.to_seq = $s", keys=b, s=S).consume())
        # 4. verify: the elements alive at S are exactly the projection (from the previous counts and what this version added and
        # closed when the delta came from the last write; by counting everything otherwise)
        want_nodes = len(proj["nodes"])
        want_rels: dict = defaultdict(int)
        for r in proj["rels"].values():
            want_rels[r["type"]] += 1
        if cached and man.get("counts"):
            got = verify_delta(s, tenant, S, man["counts"], types)
        else:
            got = verify(s, tenant, S)
        got["relationships"] = {t: n for t, n in got["relationships"].items() if n}
        if fail_after == "verify" or got["nodes"] != want_nodes or got["relationships"] != dict(want_rels) or got["dangling"]:
            out["undone"] = _undo(s, tenant, S)
            raise VerifyFailed(f"verification of version {S} failed: nodes {got['nodes']} (want {want_nodes}), dangling {got['dangling']}, "
                               f"relationship types differing: {sorted(t for t in set(got['relationships']) | set(want_rels) if got['relationships'].get(t) != want_rels.get(t))[:10]}")
        # 5. flip
        now = datetime.now(timezone.utc).isoformat()
        kept_from = max(1, S - keep + 1)
        meta = proj.get("meta") or {}
        def flip(tx):
            for (base, lab), rows in sorted(changed_groups.items()):
                assert base in NODE_BASES and NAME.match(lab)
                tx.run(f"UNWIND $rows AS r MATCH (n:{base} {{key: r.key}}) WITH n, r, n {{{keep_props}}} AS keep, n.from_seq AS f "
                       f"SET n = r.props SET n += keep REMOVE n:{drop_labels} SET n:{lab} "
                       "SET n.key = r.key, n.id = r.id, n.tenant = $t, n.h = r.h, n.from_seq = f, n.to_seq = null", rows=rows, t=tenant).consume()
            for rel, rows in sorted(changed_rel_groups.items()):
                assert NAME.match(rel)
                tx.run(f"UNWIND $rows AS r MATCH (a:TiaNode {{key: r.src}})-[x:{rel} {{rkey: r.rkey}}]->() WHERE x.to_seq IS NULL "
                       "WITH x, r, x.from_seq AS f SET x = r.props SET x.rkey = r.rkey, x.tia = true, x.tenant = $t, x.h = r.h, x.from_seq = f",
                       rows=rows, t=tenant).consume()
            tx.run(FLIP, t=tenant, s=S, v=graph_version, at=now, n=got["nodes"], r=sum(got["relationships"].values()),
                   tn=sum(1 for n in proj["nodes"].values() if n["base"] == "TiaNode"),
                   repos=meta.get("repositories") or [], u=meta.get("unresolved") or 0, commits=_json(meta.get("commits") or {}),
                   kf=kept_from).consume()
        s.execute_write(flip)
        out.update(seq=S, nodes=got["nodes"], relationships=sum(got["relationships"].values()), written_at=now)
        # 6. prune what no kept version can see
        out["pruned"] = prune(s, tenant, kept_from, types)
    n_elements = len(proj["nodes"]) + len(proj["rels"])
    if n_elements <= manifest_max():
        _MANIFEST[key] = {"graph_version": graph_version, "seq": S, "nodes": {k: n["h"] for k, n in proj["nodes"].items()},
                          "rels": {k: (r["h"], r["type"], r["src"]) for k, r in proj["rels"].items()},
                          "counts": {"nodes": want_nodes, "relationships": dict(want_rels)}}
    else:
        _MANIFEST.pop(key, None)
    return out


def verify(s, tenant: str, S: int) -> dict:
    alive = "x.from_seq <= $s AND (x.to_seq IS NULL OR x.to_seq > $s)"
    n = 0
    for base in NODE_BASES:
        n += s.execute_read(lambda tx, base=base: tx.run(
            f"MATCH (x:{base} {{tenant: $t}}) WHERE {alive} RETURN count(x) AS n", t=tenant, s=S).single()["n"])
    rels = {r["type"]: r["n"] for r in s.execute_read(lambda tx: list(tx.run(
        f"MATCH (:TiaNode {{tenant: $t}})-[x]->() WHERE x.tia = true AND {alive} RETURN type(x) AS type, count(*) AS n", t=tenant, s=S)))}
    dangling = s.execute_read(lambda tx: tx.run(
        f"MATCH (a:TiaNode {{tenant: $t}})-[x]->(b) WHERE x.tia = true AND {alive} "
        "AND NOT (a.from_seq <= $s AND (a.to_seq IS NULL OR a.to_seq > $s) AND b.from_seq <= $s AND (b.to_seq IS NULL OR b.to_seq > $s) "
        "AND b.tenant = $t) RETURN count(x) AS n", t=tenant, s=S).single()["n"])
    return {"nodes": n, "relationships": rels, "dangling": dangling}


def _counts(session, parts: list, **params) -> dict:
    """Several counts in ONE read (UNION ALL): parts = [(name, "MATCH ... WHERE ...")] -> {name: n}. One transaction instead of one per
    count: on Aura a transaction costs about 140 ms whatever it reads, and a delta counts two things per relationship type."""
    if not parts:
        return {}
    q = " UNION ALL ".join(f"{m} WITH count(*) AS n RETURN '{name}' AS k, n" for name, m in parts)   # no grouping key: a row even at 0
    return {r["k"]: r["n"] for r in session.execute_read(lambda tx: [r.data() for r in tx.run(q, **params)])}


def verify_delta(s, tenant: str, S: int, prev: dict, types) -> dict:
    """The counts alive at S from the previous version's counts plus what S added minus what S closed (indexed counts), and the closed
    nodes that still have an alive relationship (must be none); all in one read."""
    parts = []
    for base in NODE_BASES:
        parts += [(f"na_{base}", f"MATCH (x:{base} {{tenant: $t}}) WHERE x.from_seq = $s AND (x.to_seq IS NULL OR x.to_seq > $s)"),
                  (f"nc_{base}", f"MATCH (x:{base} {{tenant: $t}}) WHERE x.to_seq = $s AND x.from_seq < $s")]
    ts = sorted(t for t in types if NAME.match(t))
    for t in ts:
        parts += [(f"ra_{t}", f"MATCH ()-[x:{t}]->() WHERE x.tenant = $t AND x.from_seq = $s AND x.tia = true AND (x.to_seq IS NULL OR x.to_seq > $s)"),
                  (f"rc_{t}", f"MATCH ()-[x:{t}]->() WHERE x.tenant = $t AND x.to_seq = $s AND x.from_seq < $s AND x.tia = true")]
    parts.append(("dangling", "MATCH (n:TiaNode {tenant: $t}) WHERE n.to_seq = $s MATCH (n)-[x]-() "
                              "WHERE x.tia = true AND (x.to_seq IS NULL OR x.to_seq > $s)"))
    c = _counts(s, parts, t=tenant, s=S)
    added = sum(c[f"na_{b}"] for b in NODE_BASES)
    closed = sum(c[f"nc_{b}"] for b in NODE_BASES)
    rels = {t: (prev.get("relationships") or {}).get(t, 0) + c[f"ra_{t}"] - c[f"rc_{t}"] for t in ts}
    return {"nodes": (prev.get("nodes") or 0) + added - closed, "relationships": rels, "dangling": c["dangling"], "incremental": True}


def prune(s, tenant: str, kept_from: int, types=None) -> dict:
    """Delete elements no kept version can see (to_seq <= kept_from), in bounded transactions; a landscape node an overlay points at stays
    (plan 5.3: "a landscape node removed later stays reachable through its closed interval")."""
    lim = BATCH * 5

    def drain(branches: list) -> int:
        """Deletes in bounded transactions; several branches (one per relationship type or node base) in one statement, so a delta's
        pruning is one transaction per kind, not one per type. Done when no branch can have hit its limit (the sum is under it)."""
        q = branches[0] if len(branches) == 1 else "CALL { " + " UNION ALL ".join(branches) + " } RETURN sum(n) AS n"
        total = 0
        while True:
            n = s.execute_write(lambda tx: tx.run(q, t=tenant, kf=kept_from, lim=lim).single()["n"]) or 0
            total += n
            if n < lim:
                return total
    ts = sorted(t for t in (types or ()) if NAME.match(t))
    if ts:
        out = {"relationships": drain([f"MATCH ()-[x:{t}]->() WHERE x.tenant = $t AND x.to_seq <= $kf AND x.tia = true "
                                       "WITH x LIMIT $lim DELETE x RETURN count(*) AS n" for t in ts])}
    else:
        out = {"relationships": drain(["MATCH (:TiaNode {tenant: $t})-[x]->() WHERE x.tia = true AND x.to_seq IS NOT NULL AND x.to_seq <= $kf "
                                       "WITH x LIMIT $lim DELETE x RETURN count(*) AS n"])}
    out["nodes"] = drain([f"MATCH (n:{base} {{tenant: $t}}) WHERE n.to_seq <= $kf "
                          "AND NOT (n)<-[:CHANGES|REACHES|RECOMMENDS|AFFECTS_SERVICE]-(:TiaChange) "
                          "WITH n LIMIT $lim DETACH DELETE n RETURN count(*) AS n" for base in NODE_BASES])
    out["versions"] = drain(["MATCH (v:TiaLandscapeVersion {tenant: $t}) WHERE v.seq < $kf WITH v LIMIT $lim DETACH DELETE v RETURN count(*) AS n"])
    return out


def read_graph(drv, tenant: str, seq: Optional[int] = None, database: Optional[str] = None):
    """The whole landscape version `seq` (default: the head) read back from Neo4j as a Graph: nodes from `attrs`, edges in their original
    order (`ord`) with their full evidence. Used by `tia graph verify`, the parity harness and the version tests."""
    from ..graph import Graph
    h = head(drv, tenant, database)
    if not h or not h.get("seq"):
        return None
    seq = seq or h["seq"]
    alive = "x.from_seq <= $s AND (x.to_seq IS NULL OR x.to_seq > $s)"
    with drv.session(database=database) as s:
        nodes = {r["id"]: json.loads(r["attrs"]) for r in s.execute_read(lambda tx: list(tx.run(
            f"MATCH (x:TiaNode {{tenant: $t}}) WHERE {alive} AND NOT x:TiaTestCase RETURN x.id AS id, x.attrs AS attrs", t=tenant, s=seq)))}
        edges = s.execute_read(lambda tx: [r.data() for r in tx.run(
            f"MATCH (a:TiaNode {{tenant: $t}})-[x]->(b:TiaNode) WHERE x.tia = true AND {alive} AND x.ord IS NOT NULL "
            "RETURN a.id AS src, type(x) AS rel, b.id AS dst, x.status AS status, x.strategy AS strategy, x.rule AS rule, x.ev AS ev, x.evc AS evc, "
            "x.ord AS ord ORDER BY ord", t=tenant, s=seq)])
    commits = version_commits(drv, tenant, seq, database)
    g = Graph.from_dict({"nodes": nodes, "edges": [{"src": e["src"], "rel": e["rel"], "dst": e["dst"], "status": e["status"],
                                                    "strategy": e["strategy"], "rule": e["rule"], "evidence": restore_ev(e["ev"], e["evc"], commits)}
                                                   for e in edges],
                         "unresolved": [], "resolution_stats": {}, "ambiguous_calls": 0})
    return g


def _delete_label(s, lab: str, tenant: str, prop: str = "tenant") -> int:
    """Delete one label's nodes of a tenant in bounded transactions: relationships first (a hub has thousands), then the nodes."""
    assert NAME.match(lab) and prop in ("tenant", "key")
    while s.execute_write(lambda tx: tx.run(f"MATCH (n:{lab} {{{prop}: $t}})-[x]-() WITH DISTINCT x LIMIT 20000 DELETE x RETURN count(*) AS n",
                                            t=tenant).single()["n"]):
        pass
    total = 0
    while True:
        n = s.execute_write(lambda tx: tx.run(f"MATCH (n:{lab} {{{prop}: $t}}) WITH n LIMIT 5000 DETACH DELETE n RETURN count(*) AS n",
                                              t=tenant).single()["n"])
        total += n
        if n == 0:
            return total


def delete_tenant(drv, tenant: str, database: Optional[str] = None) -> int:
    """Everything of one tenant (landscape, versions, overlays): used by tests and by tenant deletion."""
    total = 0
    with drv.session(database=database) as s:
        for lab in ("TiaNode", "TiaRepository", "TiaPrNode", "TiaChange", "TiaLandscapeVersion"):
            total += _delete_label(s, lab, tenant)
        for lab in ("TiaLandscape", "TiaGraphVersion"):
            total += _delete_label(s, lab, tenant, "key")
    return total


def alive_counts(drv, tenant: str, database: Optional[str] = None) -> dict:
    h = head(drv, tenant, database)
    if not h or not h.get("seq"):
        return {"nodes": 0, "relationships": {}}
    with drv.session(database=database) as s:
        return verify(s, tenant, h["seq"])


__all__ = ["VerifyFailed", "alive_counts", "delete_tenant", "display_label", "ensure_schema", "entry_point_users", "head", "project",
           "prune", "read_graph", "verify", "write"]
