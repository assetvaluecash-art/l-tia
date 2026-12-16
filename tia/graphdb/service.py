"""The graph store as the API and the worker use it (docs/plans/RETRIEVER-PLAN.md 4.3, 5.1, 5.4, 5.5, decision D4).

  read_ctx            which store answers a read: Neo4j at its head when it holds the PostgreSQL head version, otherwise the in-memory
                      engine with the reason (Neo4j unreachable, behind, not written yet) said in every answer
  write_landscape     a new landscape version: delta write, verify, flip, then merged changes linked and retention applied
  change_state        live state of a pull request in the graph (queued, running, failed, open, merged, closed, new head)
  queue_overlay       after a pull-request analysis: an overlay job (newest wins per pull request)
  write_change_overlay the overlay job itself: the stored report projected into the graph
  backfill            overlays for every open pull request that has an analysis but no overlay

Every function here audits what it did; none of them makes a request fail because Neo4j failed (the report, the PR comment and the
in-memory answers do not depend on it).
"""
from __future__ import annotations

import json
from typing import Optional

from . import POOL, backend, config_from_env, fallback, keep_versions

OVERLAY_KIND = "change_overlay"
LANDSCAPE_SCOPE = "landscape"


def subgraph_for_analysis(store, gid: str, seeds: list, target: str):
    """tia.impact.SUBGRAPH_PROVIDER: the analysis graph read from the graph store when it holds exactly version `gid`, else None."""
    from .reads import context
    from .subgraph import analysis_graph
    drv, db = _drv()
    ctx = context(drv, store.tenant_id, None, db)
    if ctx is None or ctx.graph_version != gid:
        return None
    sub, info = analysis_graph(ctx.graph(), seeds, target)
    if info["truncated"]:
        return None
    store.audit("analysis_subgraph", graph=gid, nodes=info["nodes"], edges=info["edges"], reach=info["reach"])
    return sub


def install_subgraph_provider():
    from .. import impact
    impact.SUBGRAPH_PROVIDER = subgraph_for_analysis


def enabled() -> bool:
    try:
        return config_from_env() is not None
    except Exception:
        return True                                # configured but incomplete: reads report the error


def _drv():
    from . import driver
    return driver()


def _safe(e: Exception) -> str:
    return str(e).replace("\n", " ")[:300]


# ---- reads -----------------------------------------------------------------------------------------------------------------------
def read_ctx(store, readable=None, want_graph_version: Optional[str] = None):
    """(Ctx or None, info). info: {"store": "neo4j", "seq", "graph_version"} or {"store": "memory", "fallback": reason} (None reason when
    the backend is postgres or shadow on purpose)."""
    mode = backend()
    if mode == "postgres":
        return None, {"store": "memory", "backend": mode}
    ctx, info = _read_ctx(store, readable, want_graph_version, mode)
    if ctx is None and info.get("fallback") and fallback() == "closed":
        info = {**info, "store": "unavailable", "closed": True}
    return ctx, info


def _read_ctx(store, readable, want_graph_version, mode):
    try:
        drv, db = _drv()
        from .reads import context
        ctx = context(drv, store.tenant_id, readable, db)
    except Exception as e:                         # noqa: BLE001 - decision D4: answer from the in-memory engine, say so
        POOL.failed(e)
        st = POOL.status()
        return None, {"store": "memory", "backend": mode, "fallback": f"graph store unavailable: {_safe(e)}", "down_since": st.get("down_since")}
    if ctx is None:
        return None, {"store": "memory", "backend": mode, "fallback": "the graph store holds no landscape yet"}
    if want_graph_version and ctx.graph_version != want_graph_version:
        return None, {"store": "memory", "backend": mode, "fallback": f"the graph store is behind (holds {ctx.graph_version}, current is "
                                                                     f"{want_graph_version})", "seq": ctx.seq}
    info = {"store": "neo4j", "backend": mode, "seq": ctx.seq, "graph_version": ctx.graph_version}
    if mode == "shadow":
        return ctx, {**info, "store": "memory", "shadow": True}
    return ctx, info


def shadow_compare(store, name: str, params: dict, reference, neo) -> bool:
    """Shadow mode (WP2.4): the in-memory answer is served; a difference with Neo4j's is audited with its first rows."""
    a = json.dumps(reference, sort_keys=True, default=str)
    b = json.dumps(neo, sort_keys=True, default=str)
    if a == b:
        return True
    store.audit("graph_shadow_difference", query=name, params={k: str(v)[:200] for k, v in params.items()},
                reference_sha=__import__("hashlib").sha256(a.encode()).hexdigest()[:16], neo4j_sha=__import__("hashlib").sha256(b.encode()).hexdigest()[:16])
    return False


# ---- landscape -------------------------------------------------------------------------------------------------------------------
def owners_of(store, ex: dict) -> dict:
    return {**{e.service: str(e.service_map["owner"]) for e in ex.values() if (e.service_map or {}).get("owner")},
            **dict(store.effective_config().ownership or {})}


def write_landscape(store, g, gid: str, ex: dict, repos: Optional[list] = None, svc=None) -> Optional[dict]:
    """Write landscape version `gid` to Neo4j (plan 4.3) under the tenant's graph lock; merged changes whose merge commit the new version
    contains are linked (5.5) and retention runs (D2a). Never raises: a failure is audited and the next refresh writes again."""
    if not gid or not enabled():
        return None
    from . import landscape, overlay
    try:
        drv, db = _drv()
        with store.db.session_lock(f"kf_bridge:{store.tenant_id}") as got:        # one graph writer per tenant (bridge runs too)
            if not got:
                return {"skipped": "another writer holds the tenant's graph"}
            proj = landscape.project(g, store.tenant_id, ex, owners_of(store, ex), repos)
            out = landscape.write(drv, store.tenant_id, proj, gid, db, keep=keep_versions())
            # the counts POST /api/v1/graph/neo4j-sync has always answered with, also when the version was already written
            out.setdefault("nodes", len(proj["nodes"]))
            out.setdefault("relationships", len(proj["rels"]))
            out["test_cases"] = sum(1 for n in proj["nodes"].values() if n["label"] == "TiaTestCase")
            out["covers"] = sum(1 for r in proj["rels"].values() if r["type"] == "COVERS")
            if not out.get("current"):
                def contains(repo, head, merge):
                    if head == merge or head.startswith(merge) or merge.startswith(head):
                        return True
                    if svc is None:
                        return False
                    try:
                        return svc.merge_base(repo, merge, head) == merge
                    except Exception:
                        return False
                out["merged_linked"] = overlay.link_merged(drv, store.tenant_id, out["seq"], proj["meta"]["commits"], contains, db)
                out["retention_removed"] = overlay.retention(drv, store.tenant_id, None, db)
        if not out.get("current"):
            store.audit("neo4j_synced", graph=gid, reason="landscape", seq=out.get("seq"), delta=out.get("delta"))
        return out
    except Exception as e:                                                        # noqa: BLE001
        POOL.failed(e)
        store.audit("neo4j_sync_failed", graph=gid, reason=_safe(e))
        return {"error": _safe(e)}


# ---- pull requests -------------------------------------------------------------------------------------------------------------
def change_state(store, repo: str, number: int, **props) -> Optional[dict]:
    """A live-state write to the change (never raises)."""
    if not enabled() or not repo or number is None:
        return None
    from . import overlay
    try:
        drv, db = _drv()
        out = overlay.set_state(drv, store.tenant_id, repo, int(number), db, **props)
        try:                                                                      # PostgreSQL keeps the same state (plan 5.6)
            store.set_pull_request_graph(repo, int(number), analysis_status=props.get("analysis_status"), failure=props.get("failure"))
        except Exception:
            pass
        return out
    except Exception as e:                                                        # noqa: BLE001
        POOL.failed(e)
        store.audit("change_state_failed", repo=repo, pr=int(number), reason=_safe(e))
        return None


def change_remove(store, repo: str, number: int) -> None:
    """A number that is not a pull request: its record leaves PostgreSQL and the graph (never raises)."""
    try:
        store.delete_pull_request(repo, int(number))
    except Exception:                                                         # noqa: BLE001
        pass
    if not enabled():
        return
    from . import overlay
    try:
        drv, db = _drv()
        overlay.remove_change(drv, store.tenant_id, repo, int(number), db)
    except Exception as e:                                                    # noqa: BLE001
        POOL.failed(e)
        store.audit("change_state_failed", repo=repo, pr=int(number), reason=_safe(e))


def queue_overlay(store, queue, repo: str, number: int, analysis_id: str) -> Optional[dict]:
    """An overlay job for this analysis (newest wins per pull request), priority 1."""
    if not enabled():
        return None
    return queue.enqueue(store.tenant_id, OVERLAY_KIND, {"repo": repo, "pr": int(number), "analysis_id": analysis_id},
                         f"overlay:{repo}#{int(number)}:{analysis_id}", f"overlay:{repo}:{int(number)}", max_attempts=6)


def write_change_overlay(store, repo: str, number: int, analysis_id: Optional[str] = None) -> dict:
    """Project the pull request's newest report into the graph and make it the change's overlay (plan 5.4). Raises on failure (the job
    is retried without re-analysing the pull request)."""
    from . import overlay
    from .reads import context
    pr = store.get_pull_request(repo, number) or {"repo": repo, "number": int(number), "state": "open"}
    aid = analysis_id or pr.get("latest_analysis")
    if pr.get("latest_analysis") and aid != pr["latest_analysis"]:
        return {"skipped": f"analysis {aid} is no longer the pull request's newest ({pr['latest_analysis']})"}
    rep = store.get_analysis(aid) if aid else None
    if not rep:
        return {"skipped": "no analysis to project"}
    drv, db = _drv()
    ctx = context(drv, store.tenant_id, None, db)
    g = ctx.graph() if ctx else None
    rows = overlay.rowset_from_report(rep, g, {}, g._test_ids() if g is not None else None)
    if rep.get("status") == "failed":
        overlay.set_state(drv, store.tenant_id, repo, number, db, analysis_status="failed",
                          failure=(rep.get("error") or "the analysis failed")[:300], head_commit=pr.get("head_commit"))
        return {"failed_analysis": aid}
    props = overlay.change_props(rep, pr)
    behind = base_behind(store, repo, (rep.get("change") or {}).get("base_revision"))
    if behind is not None:
        props["base_behind"] = behind
    with store.db.session_lock(f"kf_bridge:{store.tenant_id}") as got:
        if not got:
            raise RuntimeError("another writer holds the tenant's graph: retried")
        out = overlay.write_overlay(drv, store.tenant_id, repo, int(number), rows, props, aid,
                                    (rep.get("change") or {}).get("proposed_revision"), rep.get("generated_at"), db)
    try:
        store.set_pull_request_graph(repo, int(number), overlay_seq=out["overlay_seq"], overlay_written=True, analysis_status="done")
    except Exception:
        pass
    store.audit("change_overlay_written", repo=repo, pr=int(number), analysis=aid, overlay_seq=out["overlay_seq"], counts=out["counts"])
    return out


def base_behind(store, repo: str, base: Optional[str], limit: int = 500) -> Optional[int]:
    """Plan 5.3 "base drift": how many commits the pull request's base is behind the landscape's commit of its repository, walking first
    parents through the commit cards; None when it cannot be told (no card on the way within `limit`)."""
    if not base:
        return None
    try:
        r = next((x for x in store.list_repos() if x.name == repo), None)
        cur = getattr(r, "analysed_commit", None) or getattr(r, "last_commit", None)
    except Exception:
        return None
    n = 0
    while cur and n <= limit:
        if cur == base or cur.startswith(base) or base.startswith(cur):
            return n
        card = store.get_commit_card(repo, cur)
        if not card:
            return None
        cur = (card.get("parents") or [None])[0]
        n += 1
    return None


def overlay_failed(store, repo: str, number: int, error: str):
    try:
        store.set_pull_request_graph(repo, int(number), overlay_error=error[:300])
    except Exception:
        pass


def backfill(store, queue) -> dict:
    """Plan 5.9: an overlay job for every open pull request that has an analysis; the ones without an analysis are listed (the poller or
    a webhook queues their analysis)."""
    queued, without = [], []
    for pr in store.list_pull_requests(state="open", limit=5000):
        if pr.get("latest_analysis"):
            queue_overlay(store, queue, pr["repo"], pr["number"], pr["latest_analysis"])
            queued.append(f"{pr['repo']}#{pr['number']}")
        else:
            without.append(f"{pr['repo']}#{pr['number']}")
    store.audit("change_overlay_backfill", queued=len(queued), without_analysis=len(without))
    return {"queued": queued, "without_analysis": without}


def rebuild(store, svc, changes: bool = True) -> dict:
    """Plan 4.4: the tenant's graph rebuilt without reading any repository: the landscape from per-file facts (the extract cache) and,
    with `changes`, the overlays of open pull requests and of merged or closed ones still within retention, from their reports, with their
    states. Used after a lost database, a graph schema change (GRAPH_SCHEMA_VERSION) or a builder change."""
    from datetime import datetime, timedelta, timezone

    from ..analysis_service import landscape_extracts
    from ..graphstore import LANDSCAPE, get_or_build
    from . import landscape, overlay
    drv, db = _drv()
    cfg = store.effective_config()
    ex = landscape_extracts(svc, store)
    out: dict = {"removed": landscape.delete_tenant(drv, store.tenant_id, db)}
    if not ex:
        return {**out, "landscape": None, "overlays": []}
    g, gid, _ = get_or_build(store, ex, tuple(cfg.strip_prefixes), cfg.test_naming)
    repos = [{"name": r.name, "scan_status": r.scan_status, "last_scanned_at": getattr(r, "last_scanned_at", None)} for r in svc.list()]
    out["landscape"] = write_landscape(store, g, gid, ex, repos, svc)
    store.set_head(LANDSCAPE, gid)
    out["overlays"], out["overlay_errors"] = [], []
    if changes:
        cutoff = datetime.now(timezone.utc) - timedelta(days=overlay.retention_days())
        for pr in store.list_pull_requests(limit=5000):
            if pr["state"] != "open" and datetime.fromisoformat(pr["last_event_at"]) < cutoff:
                continue
            try:
                if pr.get("latest_analysis"):
                    write_change_overlay(store, pr["repo"], pr["number"], pr["latest_analysis"])
                overlay.set_state(drv, store.tenant_id, pr["repo"], pr["number"], db, state=pr["state"], merge_commit=pr.get("merge_commit"),
                                  title=pr.get("title"), draft=pr.get("draft"), head_commit=pr.get("head_commit"),
                                  **({"analysis_status": pr["analysis_status"]} if pr.get("analysis_status") else {}))
                out["overlays"].append(f"{pr['repo']}#{pr['number']}")
            except Exception as e:                                               # noqa: BLE001 - one bad report never stops the rebuild
                out["overlay_errors"].append({"change": f"{pr['repo']}#{pr['number']}", "error": _safe(e)})
    store.audit("graph_store_rebuilt", graph=gid, overlays=len(out["overlays"]), errors=len(out["overlay_errors"]))
    return out


def status(store) -> dict:
    """For the UI and GET /api/v1/graph/store: backend, connection, head, counts."""
    out = {"backend": backend(), "configured": enabled(), **POOL.status()}
    if not enabled():
        return out
    try:
        from .landscape import head
        drv, db = _drv()
        out["head"] = head(drv, store.tenant_id, db)
        with drv.session(database=db) as s:
            out["changes"] = s.execute_read(lambda tx: {r["state"]: r["n"] for r in tx.run(
                "MATCH (c:TiaChange {tenant: $t}) RETURN c.state AS state, count(*) AS n", t=store.tenant_id)})
        out["available"] = True
    except Exception as e:                                                        # noqa: BLE001
        out.update(available=False, error=_safe(e))
    return out


__all__ = ["OVERLAY_KIND", "backfill", "change_state", "enabled", "overlay_failed", "queue_overlay", "read_ctx", "shadow_compare", "status",
           "write_change_overlay", "write_landscape"]
