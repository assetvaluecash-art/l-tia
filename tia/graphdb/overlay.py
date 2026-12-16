"""Pull requests in the graph (docs/plans/RETRIEVER-PLAN.md section 5): one overlay per pull request for its newest analysed head, next to
the landscape, and the change's live state.

  (:TiaChange {key: "<tenant>|<repo>#<number>", tenant, repo, number, title, branch, target_branch, state, draft, head_commit, base_commit,
               merge_commit, analysis_id, analysis_status, failure, analysed_at, analysed_head, stale_head, change_type, risk, completeness,
               service, overlay_seq, merged_in_seq, reach_truncated, closed_at, updated_at})
  (:TiaChange)-[:CHANGES {overlay_seq, pos, row, change, effect, breaking, missing_in_landscape}]->(:TiaNode | :TiaPrNode)
  (:TiaChange)-[:ADDS {overlay_seq, pos, row}]->(:TiaPrNode {key: "<tenant>|<repo>#<number>|<id>", tenant, id, type, name, repo, service})
  (:TiaChange)-[:REACHES {overlay_seq, pos, row, depth, evidence_status, entry_point, effect, cross_repository}]->(:TiaNode | :TiaPrNode)
  (:TiaChange)-[:RECOMMENDS {overlay_seq, pos, row, priority}]->(:TiaNode:TiaTest | :TiaPrNode)
  (:TiaChange)-[:AFFECTS_SERVICE {overlay_seq, pos, row, entry_points, functions, breaking}]->(:TiaService | :TiaPrNode)
  (:TiaChange)-[:MERGED_IN]->(:TiaLandscapeVersion)

Every element is derived from the stored report (tia.retriever.changes computes the rows; `row` keeps each one whole), so the overlay is
rebuildable from reports and its rows equal the report's (overlay parity). Overlay nodes carry only TiaPrNode, overlay relationships only
overlay_seq: no landscape query can match them. A new overlay is written beside the current one with overlay_seq k + 1, verified, then the
change's overlay_seq moves in one write; readers follow the change's overlay_seq, so they see the old overlay or the new one, never a mix.
"""
from __future__ import annotations

import json
import os
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from typing import Optional

from ..retriever import changes as chg
from .landscape import node_key

KINDS = ("CHANGES", "ADDS", "REACHES", "RECOMMENDS", "AFFECTS_SERVICE")
ADDED = ("added", "endpoint_added", "table_added")
BATCH = 2000


def reach_max(env=None) -> int:
    env = os.environ if env is None else env
    try:
        return max(1, int(env.get("TIA_CHANGE_REACH_MAX") or 5000))
    except ValueError:
        return 5000


def retention_days(env=None) -> int:
    """Days a merged or closed pull request stays in the graph (decision D2a, 30 by default; TIA_CHANGE_RETENTION_DAYS)."""
    env = os.environ if env is None else env
    try:
        return max(0, int(env.get("TIA_CHANGE_RETENTION_DAYS") or 30))
    except ValueError:
        return 30


def _pr_key(change: str, tid: str) -> str:
    import hashlib
    k = f"{change}|{tid}"
    return k if len(k.encode("utf-8")) <= 4000 else f"{change}|#sha256:{hashlib.sha256(tid.encode('utf-8')).hexdigest()}"


def change_key(tenant: str, repo: str, number) -> str:
    return f"{tenant}|{repo}#{int(number)}"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _json(v) -> str:
    return json.dumps(v, sort_keys=True, default=str, separators=(",", ":"))


def _scalar(v):
    if isinstance(v, (str, int, float, bool)) or v is None:
        return v
    if isinstance(v, (list, tuple)) and all(isinstance(x, (str, int, float, bool)) for x in v):
        return list(v)
    return None


# ---- rows of a report (the reference) ----------------------------------------------------------------------------------------------
def rowset_from_report(rep: dict, g=None, owners: Optional[dict] = None, test_ids: Optional[dict] = None) -> dict:
    """The rows every change intent reads, computed from one report (tia.retriever.changes): changed, reached, tests, services
    (include_own), services_other (without the changed service), business."""
    owners = owners or {}
    return {"changed": chg.changed_rows(rep, g), "reached": chg.reached_rows(rep), "tests": chg.test_rows(rep, g, test_ids),
            "services": chg.service_rows(rep, owners, True), "services_other": chg.service_rows(rep, owners, False),
            "business": chg.business_rows(rep)}


def change_props(rep: Optional[dict], pr: dict) -> dict:
    """The TiaChange properties from the pull_requests row and its newest report."""
    ch = (rep or {}).get("change") or {}
    risk = (rep or {}).get("risk") or {}
    props = {"repo": pr.get("repo") or ch.get("repository"), "number": int(pr.get("number") or ch.get("pull_request") or 0),
             "title": pr.get("title"), "branch": pr.get("branch") or pr.get("source_branch"), "target_branch": pr.get("target_branch") or pr.get("base_ref"),
             "state": pr.get("state") or "open", "draft": bool(pr.get("draft")), "head_commit": pr.get("head_commit") or ch.get("proposed_revision"),
             "base_commit": ch.get("base_revision"), "merge_commit": pr.get("merge_commit"), "service": ch.get("service"),
             "change_type": (rep or {}).get("change_type") or ch.get("change_type"),
             "risk": risk.get("level") if isinstance(risk, dict) else (risk if isinstance(risk, str) else None),
             "completeness": ((rep or {}).get("completeness") or {}).get("level") if isinstance((rep or {}).get("completeness"), dict)
             else (rep or {}).get("completeness")}
    return {k: _scalar(v) for k, v in props.items() if _scalar(v) is not None}


# ---- writing ------------------------------------------------------------------------------------------------------------------------
def _landscape_ids(s, tenant: str, ids: list) -> dict:
    """{id: (label set)} of the ids that exist as landscape nodes (any version: identities are stable, plan 5.3)."""
    out = {}
    for i in range(0, len(ids), BATCH):
        for r in s.execute_read(lambda tx, b=ids[i:i + BATCH]: list(tx.run(
                "UNWIND $keys AS k MATCH (n:TiaNode {key: k}) WHERE n.tenant = $t RETURN n.id AS id, n.to_seq AS to_seq", t=tenant,
                keys=[node_key(tenant, x) for x in b]))):
            out[r["id"]] = r["to_seq"]
    return out


def _service_nodes(s, tenant: str, names: list) -> dict:
    rows = s.execute_read(lambda tx: list(tx.run(
        "UNWIND $names AS nm MATCH (n:TiaService {tenant: $t, service: nm}) WHERE n.to_seq IS NULL RETURN nm, min(n.id) AS id",
        t=tenant, names=names)))
    return {r["nm"]: r["id"] for r in rows}


def plan_overlay(rows: dict, cap: Optional[int] = None) -> dict:
    """The relationships to write, per kind: [{"target": id, "props": {...}, "pr_node": {...} or None}] (pure; targets resolved by the
    writer). Reached functions beyond `cap` (nearest first) are cut and `reach_truncated` set."""
    cap = cap or reach_max()
    out = {k: [] for k in KINDS}
    for pos, r in enumerate(rows.get("changed") or []):
        kind = "ADDS" if r.get("change") in ADDED else "CHANGES"
        out[kind].append({"target": r["node"], "pos": pos, "row": r,
                          "props": {"change": r.get("change"), "effect": r.get("effect"), "breaking": bool(r.get("breaking")),
                                    "detail": _scalar(r.get("detail")), "file": r.get("file"), "line": r.get("line")}})
    functions = 0
    truncated = False
    for pos, r in enumerate(rows.get("reached") or []):
        if not r.get("entry_point") and r.get("type") == "function":
            functions += 1
            if functions > cap:
                truncated = True
                continue
        out["REACHES"].append({"target": r.get("node"), "pos": pos, "row": r,
                               "props": {"depth": r.get("depth"), "evidence_status": r.get("evidence_status"), "confidence": r.get("confidence"),
                                         "entry_point": bool(r.get("entry_point")), "effect": r.get("effect"),
                                         "cross_repository": bool(r.get("cross_repository")), "via": _scalar(r.get("via"))}})
    for pos, r in enumerate(rows.get("tests") or []):
        out["RECOMMENDS"].append({"target": r["node"], "pos": pos, "row": r, "props": {"priority": r.get("priority")}})
    own = {r["name"] for r in rows.get("services_other") or []}
    for pos, r in enumerate(rows.get("services") or []):
        out["AFFECTS_SERVICE"].append({"target": f"service:{r['name']}", "service": r["name"], "pos": pos, "row": r,
                                       "props": {"entry_points": r.get("entry_points"), "functions": r.get("functions"),
                                                 "breaking": bool(r.get("breaking")), "changed_here": bool(r.get("changed_here")),
                                                 "other_service": r["name"] in own}})
    return {"rels": out, "reach_truncated": truncated, "business": rows.get("business") or []}


def write_overlay(drv, tenant: str, repo: str, number: int, rows: dict, props: dict, analysis_id: Optional[str],
                  analysed_head: Optional[str], analysed_at: Optional[str], database: Optional[str] = None, fail_after: Optional[str] = None) -> dict:
    """Write the overlay of one pull request's newest analysis and make it current (plan 5.4). -> {"key", "overlay_seq", "counts"}."""
    from .landscape import ensure_schema
    if not tenant or "|" in tenant:
        raise ValueError("a tenant id without '|' is required")
    key = change_key(tenant, repo, number)
    plan = plan_overlay(rows)
    with drv.session(database=database) as s:
        ensure_schema(s)
        cur = s.execute_write(lambda tx: tx.run(
            "MERGE (c:TiaChange {key: $k}) ON CREATE SET c.tenant = $t, c.repo = $repo, c.number = $n, c.overlay_seq = 0, c.created_at = $at, "
            "c.state = 'open' RETURN c.overlay_seq AS seq", k=key, t=tenant, repo=repo, n=int(number), at=_now()).single()["seq"]) or 0
        new = cur + 1
        # what a write that died left behind (relationships beyond the current overlay) is removed first: readers never saw it
        s.execute_write(lambda tx: tx.run("MATCH (c:TiaChange {key: $k})-[x]->() WHERE x.overlay_seq IS NOT NULL AND x.overlay_seq > $cur DELETE x",
                                          k=key, cur=cur).consume())
        targets = sorted({x["target"] for k in KINDS for x in plan["rels"][k] if x.get("target")})
        in_landscape = _landscape_ids(s, tenant, targets)
        svc_ids = _service_nodes(s, tenant, sorted({x["service"] for x in plan["rels"]["AFFECTS_SERVICE"]}))
        pr_nodes: dict = {}
        by_kind: dict = defaultdict(list)
        for kind in KINDS:
            for x in plan["rels"][kind]:
                tid = x.get("target")
                if not tid:
                    continue
                if kind == "AFFECTS_SERVICE":
                    tid = svc_ids.get(x["service"]) or tid
                row = x["row"]
                p = {k: v for k, v in x["props"].items() if _scalar(v) is not None}
                p.update(pos=x["pos"], row=_json(row), overlay_seq=new, tenant=tenant)
                if kind == "ADDS" or tid not in in_landscape and not (kind == "AFFECTS_SERVICE" and x["service"] in svc_ids):
                    # a component only the pull request has, or one the landscape does not (base older than the landscape, renamed on main)
                    if kind != "ADDS":
                        p["missing_in_landscape"] = True
                    pk = _pr_key(key, tid)
                    pr_nodes[pk] = {"key": pk, "props": {"id": tid, "tenant": tenant, "change": key,
                                                         **{f: _scalar(row.get(f)) for f in ("type", "name", "repo", "service", "file", "line", "method", "path")
                                                            if _scalar(row.get(f)) is not None}}}
                    by_kind[kind].append({"pr": pk, "props": p})
                else:
                    by_kind[kind].append({"node": node_key(tenant, tid), "props": p})
        if pr_nodes:
            rows_ = list(pr_nodes.values())
            for i in range(0, len(rows_), BATCH):
                s.execute_write(lambda tx, b=rows_[i:i + BATCH]: tx.run(
                    "UNWIND $rows AS r MERGE (n:TiaPrNode {key: r.key}) SET n = r.props SET n.key = r.key", rows=b).consume())
        for kind, rels in sorted(by_kind.items()):
            land = [r for r in rels if "node" in r]
            prn = [r for r in rels if "pr" in r]
            for i in range(0, len(land), BATCH):
                s.execute_write(lambda tx, b=land[i:i + BATCH], kind=kind: tx.run(
                    f"MATCH (c:TiaChange {{key: $k}}) UNWIND $rows AS r MATCH (n:TiaNode {{key: r.node}}) WHERE n.tenant = $t "
                    f"CREATE (c)-[x:{kind}]->(n) SET x = r.props", k=key, rows=b, t=tenant).consume())
            for i in range(0, len(prn), BATCH):
                s.execute_write(lambda tx, b=prn[i:i + BATCH], kind=kind: tx.run(
                    f"MATCH (c:TiaChange {{key: $k}}) UNWIND $rows AS r MATCH (n:TiaPrNode {{key: r.pr}}) WHERE n.tenant = $t "
                    f"CREATE (c)-[x:{kind}]->(n) SET x = r.props", k=key, rows=b, t=tenant).consume())
        if fail_after == "relationships":
            raise RuntimeError("simulated failure after the overlay relationships")
        want = {k: len(v) for k, v in by_kind.items()}
        got = {r["kind"]: r["n"] for r in s.execute_read(lambda tx: list(tx.run(
            "MATCH (c:TiaChange {key: $k})-[x]->() WHERE x.overlay_seq = $s RETURN type(x) AS kind, count(*) AS n", k=key, s=new)))}
        if got != want:
            s.execute_write(lambda tx: tx.run("MATCH (c:TiaChange {key: $k})-[x]->() WHERE x.overlay_seq = $s DELETE x", k=key, s=new).consume())
            raise RuntimeError(f"overlay verification failed for {key}: wrote {got}, expected {want}")
        now = _now()
        cprops = {**props, "analysis_id": analysis_id, "analysed_head": analysed_head, "analysed_at": analysed_at,
                  "reach_truncated": plan["reach_truncated"], "business": _json(plan["business"]) if plan["business"] else None}
        cprops = {k: v for k, v in cprops.items() if v is not None}
        s.execute_write(lambda tx: tx.run(
            "MATCH (c:TiaChange {key: $k}) SET c += $p SET c.overlay_seq = $s, c.analysis_status = 'done', c.failure = null, c.stale_head = false, "
            "c.overlay_written_at = $at, c.updated_at = $at", k=key, p=cprops, s=new, at=now).consume())
        removed = s.execute_write(lambda tx: tx.run(
            "MATCH (c:TiaChange {key: $k})-[x]->() WHERE x.overlay_seq IS NOT NULL AND x.overlay_seq < $s DELETE x RETURN count(*) AS n",
            k=key, s=new).single()["n"])
        s.execute_write(lambda tx: tx.run("MATCH (n:TiaPrNode {change: $k}) WHERE NOT (n)<-[]-(:TiaChange) DETACH DELETE n", k=key).consume())
    return {"key": key, "overlay_seq": new, "counts": want, "removed_previous": removed, "reach_truncated": plan["reach_truncated"],
            "written_at": now}


def set_state(drv, tenant: str, repo: str, number: int, database: Optional[str] = None, **props) -> dict:
    """A small write to the change node: state (open, merged, closed), analysis_status (queued, running, failed), failure, head_commit,
    merge_commit, title, draft. A new head while an overlay exists marks it stale until the new overlay replaces it."""
    from .landscape import ensure_schema
    key = change_key(tenant, repo, number)
    p = {k: _scalar(v) for k, v in props.items() if _scalar(v) is not None or k in ("failure",)}
    if p.get("state") in ("merged", "closed"):
        p.setdefault("closed_at", _now())
    with drv.session(database=database) as s:
        ensure_schema(s)
        r = s.execute_write(lambda tx: tx.run(
            "MERGE (c:TiaChange {key: $k}) ON CREATE SET c.tenant = $t, c.repo = $repo, c.number = $n, c.overlay_seq = 0, c.created_at = $at, "
            "c.state = 'open' "
            "SET c += $p, c.updated_at = $at "
            "SET c.stale_head = CASE WHEN c.analysed_head IS NOT NULL AND c.head_commit IS NOT NULL AND c.head_commit <> c.analysed_head "
            "THEN true ELSE false END "
            "RETURN c {.*} AS c", k=key, t=tenant, repo=repo, n=int(number), p=p, at=_now()).single()["c"])
    return r


def remove_change(drv, tenant: str, repo: str, number: int, database: Optional[str] = None) -> bool:
    """Delete one change and its overlay (a number that is not a pull request)."""
    key = change_key(tenant, repo, number)
    with drv.session(database=database) as s:
        s.execute_write(lambda tx: tx.run("MATCH (n:TiaPrNode {change: $k}) DETACH DELETE n", k=key).consume())
        return s.execute_write(lambda tx: tx.run("MATCH (c:TiaChange {key: $k}) DETACH DELETE c RETURN count(*) AS n", k=key).single()["n"]) > 0


def link_merged(drv, tenant: str, seq: int, commits: dict, contains, database: Optional[str] = None) -> list:
    """After landscape version `seq` (repository -> commit): every merged change whose merge commit that commit contains gets
    merged_in_seq and (:TiaChange)-[:MERGED_IN]->(:TiaLandscapeVersion) (plan 5.5). contains(repo, landscape_commit, merge_commit) -> bool."""
    linked = []
    with drv.session(database=database) as s:
        rows = s.execute_read(lambda tx: [r.data() for r in tx.run(
            "MATCH (c:TiaChange {tenant: $t, state: 'merged'}) WHERE c.merged_in_seq IS NULL AND c.merge_commit IS NOT NULL "
            "RETURN c.key AS key, c.repo AS repo, c.merge_commit AS merge_commit", t=tenant)])
        for r in rows:
            head = commits.get(r["repo"])
            if head and contains(r["repo"], head, r["merge_commit"]):
                s.execute_write(lambda tx, k=r["key"]: tx.run(
                    "MATCH (c:TiaChange {key: $k}) MATCH (v:TiaLandscapeVersion {key: $t + '|' + toString($s)}) "
                    "SET c.merged_in_seq = $s MERGE (c)-[:MERGED_IN]->(v)", k=k, t=tenant, s=seq).consume())
                linked.append(r["key"])
    return linked


def retention(drv, tenant: str, days: Optional[int] = None, database: Optional[str] = None, now: Optional[datetime] = None) -> int:
    """Delete the overlays of changes merged or closed longer ago than the retention (their reports stay in PostgreSQL)."""
    days = retention_days() if days is None else days
    cutoff = ((now or datetime.now(timezone.utc)) - timedelta(days=days)).isoformat()
    with drv.session(database=database) as s:
        keys = s.execute_read(lambda tx: [r["k"] for r in tx.run(
            "MATCH (c:TiaChange {tenant: $t}) WHERE c.state IN ['merged', 'closed'] AND c.closed_at IS NOT NULL AND c.closed_at < $cut "
            "RETURN c.key AS k", t=tenant, cut=cutoff)])
        for k in keys:
            s.execute_write(lambda tx, k=k: tx.run("MATCH (n:TiaPrNode {change: $k}) DETACH DELETE n", k=k).consume())
            s.execute_write(lambda tx, k=k: tx.run("MATCH (c:TiaChange {key: $k}) DETACH DELETE c", k=k).consume())
    return len(keys)


# ---- reading (Q17 to Q23) -----------------------------------------------------------------------------------------------------------
def _rows(rows: list) -> list:
    return [json.loads(r["row"]) for r in sorted(rows, key=lambda r: r["pos"])]


def change(drv, tenant: str, key: str, database: Optional[str] = None) -> Optional[dict]:
    from . import queries
    got = queries.run(drv, "change_status", tenant, change=key, database=database)
    return got[0]["change"] if got else None


def find_changes(drv, tenant: str, number: int, repo: Optional[str] = None, readable=None, database: Optional[str] = None) -> list:
    from . import queries
    return [r["change"] for r in queries.run(drv, "change_find", tenant, readable=readable, database=database, number=int(number), repo=repo)]


def by_analysis(drv, tenant: str, analysis_id: str, database: Optional[str] = None) -> Optional[dict]:
    from . import read_rows
    rows = read_rows(drv, "MATCH (c:TiaChange {tenant: $t}) WHERE c.analysis_id = $a AND c.overlay_seq > 0 RETURN c {.*} AS c LIMIT 1",
                     {"t": tenant, "a": analysis_id}, database)
    return rows[0]["c"] if rows else None


def rowset(drv, tenant: str, key: str, database: Optional[str] = None) -> Optional[dict]:
    """Q17: the rows of the change's current overlay, in the report's order, or None when it has none."""
    from . import queries
    c = change(drv, tenant, key, database)
    if not c or not c.get("overlay_seq"):
        return None
    rows = queries.run(drv, "change_overlay", tenant, change=key, kinds=None, database=database, limit=queries.MAX_LIMIT * 1000)
    return _rowset(c, rows)


def rowsets_by_analysis(drv, tenant: str, analysis_ids: list, database: Optional[str] = None) -> dict:
    """{analysis id: rowset} of the changes whose current overlay is one of these analyses, in two queries (a list of pull requests)."""
    from . import queries
    ids = sorted({a for a in analysis_ids if a})
    if not ids:
        return {}
    cs = {r["change"]["key"]: r["change"] for r in queries.run(drv, "changes_by_analysis", tenant, database=database, aids=ids, limit=10 ** 6)}
    if not cs:
        return {}
    per = defaultdict(list)
    for r in queries.run(drv, "change_rows_many", tenant, database=database, keys=sorted(cs), limit=10 ** 8):
        per[r["change"]].append(r)
    return {c["analysis_id"]: _rowset(c, per.get(k, [])) for k, c in cs.items()}


def _rowset(c: dict, rows: list) -> dict:
    by = defaultdict(list)
    for r in rows:
        by[r["kind"]].append(r)
    changed = _rows(by["CHANGES"] + by["ADDS"])
    services = _rows(by["AFFECTS_SERVICE"])
    return {"change": c, "changed": changed, "reached": _rows(by["REACHES"]), "tests": _rows(by["RECOMMENDS"]), "services": services,
            "services_other": [r for r in services if r.get("name") != c.get("service")],
            "business": json.loads(c["business"]) if c.get("business") else []}


def changes_affecting(drv, tenant: str, node: Optional[str] = None, service: Optional[str] = None, state: Optional[str] = "open",
                      readable=None, database: Optional[str] = None) -> list:
    """Q18."""
    from . import queries
    if service:
        return queries.run(drv, "changes_affecting_service", tenant, readable=readable, database=database, service=service, state=state)
    return queries.run(drv, "changes_affecting_node", tenant, readable=readable, database=database, node=node, state=state)


def open_changes(drv, tenant: str, repo: Optional[str] = None, service: Optional[str] = None, state: Optional[str] = "open",
                 readable=None, database: Optional[str] = None, limit: int = 500) -> list:
    """Q21."""
    from . import queries
    return [{**r["change"], "services": r["services"]} for r in queries.run(drv, "open_changes", tenant, readable=readable, database=database,
                                                                             repo=repo, service=service, state=state, limit=limit)]


def overlap_sets(drv, tenant: str, keys: list, database: Optional[str] = None) -> dict:
    """Q19 rows grouped back into per-change rowsets (the cross-PR functions of tia.retriever.changes compute the sets of plan 9.4)."""
    from . import queries
    rows = queries.run(drv, "change_overlap", tenant, changes=list(keys), database=database, limit=queries.MAX_LIMIT * 1000)
    per = {k: defaultdict(list) for k in keys}
    for r in rows:
        per[r["change"]][r["kind"]].append(r)
    return {k: {"changed": _rows(v["CHANGES"] + v["ADDS"]), "reached": _rows(v["REACHES"]), "tests": _rows(v["RECOMMENDS"])} for k, v in per.items()}


__all__ = ["KINDS", "by_analysis", "change", "change_key", "change_props", "changes_affecting", "find_changes", "link_merged", "open_changes",
           "overlap_sets", "plan_overlay", "reach_max", "retention", "retention_days", "rowset", "rowset_from_report", "set_state", "write_overlay"]
