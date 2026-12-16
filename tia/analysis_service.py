"""Resolve -> execute an impact analysis. Shared by the synchronous API and the queue worker.

resolve():  turns user-facing refs (branch, PR number, defaults) into a concrete, reproducible request
            (exact commit shas for the target and every other repository in scope).
execute():  runs the analysis for such a concrete request.
job_key():  idempotency key: the same concrete request is the same job.
"""
from __future__ import annotations

import dataclasses
import hashlib
import json
import os
from datetime import datetime, timezone, timedelta
from typing import Optional

from .evidence import EvidenceStore
from . import CONFIG_VERSION, EXTRACTOR_VERSION, EXTRACTOR_VERSIONS, gitutil, metrics
from .extraction import extract_commit
from .graph import Graph
from .graphstore import LANDSCAPE, get_or_build, graph_id, graph_inputs
from .relationships import UNVERIFIABLE, reconcile
from .impact import AnalysisRequest, _extract, analyze
from .repos import IngestError, RepoService
from .access import AccessStore
from .githubapp import AppError, TokenSource, from_scm
from .publish import PublishError, audit_publication, comment_scope, publish_to_github
from .report import differences
from .store import Store
from .tenantconfig import DEFAULT, TenantConfig
from .secretstore import SecretStore
from .sources import CardsMissing
from .webhooks import ScmConfig, with_stored_token, with_tenant_config
from .worker import PermanentError


def resolve(svc: RepoService, p: dict, fetch_pr: bool = True, cfg: Optional[TenantConfig] = None) -> dict:
    """p keys: target, head|pr, base, token, repos, revisions, change_record, max_depth, max_results.
    cfg: the tenant's configuration: its limits are the defaults AND the ceilings (a caller may ask for less, never more), and its prefixes,
    test-naming choice and policy become part of the concrete request, so the analysis is identified by them."""
    cfg = cfg or DEFAULT
    target = p["target"]
    svc.get(target)
    if p.get("pr") is not None:
        if not fetch_pr:
            raise IngestError("pull-request refs are fetched by the connector before queueing; pass 'head' (commit or branch)")
        head_sha = svc.fetch_pull_request(target, p["pr"], p.get("token"))
    elif p.get("head"):
        head_sha = svc.resolve(target, p["head"])
    else:
        raise IngestError("provide 'head' (branch/sha) or 'pr' (number)")
    base_sha = svc.merge_base(target, svc.resolve(target, p.get("base")), head_sha)
    registry = {r.name: r for r in svc.list()}                   # one query for every repository record, not one per repository
    scope = list(p.get("repos") or list(registry))
    if target not in scope:
        scope.append(target)
    scope = sorted(set(scope))
    others = [n for n in scope if n != target]
    if len(others) > 4:                                          # one git process per repository: resolve them side by side
        import contextvars
        from concurrent.futures import ThreadPoolExecutor
        # each task runs in a copy of THIS request's context, so the per-request tenant (which `svc` is bound to) follows it into the thread
        with ThreadPoolExecutor(max_workers=min(16, len(others))) as pool:
            futs = [pool.submit(contextvars.copy_context().run, svc.resolve, n, (p.get("revisions") or {}).get(n), registry.get(n)) for n in others]
            revs = {n: f.result() for n, f in zip(others, futs)}
    else:
        revs = {n: svc.resolve(n, (p.get("revisions") or {}).get(n), registry.get(n)) for n in others}
    return {"target": target, "base": base_sha, "head": head_sha, "scope": scope, "revisions": revs,
            "pr": p.get("pr"), "change_record": p.get("change_record"),
            **({"target_branch": p["base"]} if p.get("base") and p.get("pr") is not None else {}),
            "max_depth": within_limit(p.get("max_depth"), cfg.max_depth),
            "max_results": within_limit(p.get("max_results"), cfg.max_results),
            "head_ref": p.get("head"), "strip_prefixes": list(cfg.strip_prefixes),
            "exclude_patterns": list(cfg.exclude_patterns), "test_naming": cfg.test_naming,
            "time_budget_s": cfg.time_budget_seconds, "config": cfg.to_dict(), "config_version": cfg.version, "config_digest": cfg.digest}


def within_limit(asked, configured) -> int:
    """A request's limit under the tenant's (0 = no limit): a request may lower the tenant's limit, never raise or remove it."""
    asked, configured = int(asked or 0), int(configured or 0)
    if not configured:
        return max(asked, 0)
    return min(asked, configured) if asked > 0 else configured


def job_key(c: dict) -> str:
    # extractor versions: after an extractor upgrade the same change must be re-analysed, not answered from the old job
    ident = {**{k: c[k] for k in ("target", "base", "head", "scope", "revisions", "max_depth", "max_results")},
             "extractors": EXTRACTOR_VERSIONS}
    return hashlib.sha256(json.dumps([ident, TenantConfig.from_stored(c["config"], c["config_version"], c["config_digest"]).ident(CONFIG_VERSION)
                                      if c.get("config") else CONFIG_VERSION], sort_keys=True).encode()).hexdigest()


def group_key(c: dict) -> str:
    """Submissions for the same pull request (or branch) supersede each other: newest wins."""
    return f"pr:{c['target']}:{c['pr']}" if c.get("pr") is not None else f"head:{c['target']}:{c.get('head_ref') or c['head']}"


def _iso(epoch: Optional[float]) -> Optional[str]:
    return datetime.fromtimestamp(epoch, timezone.utc).isoformat(timespec="seconds") if epoch else None


def freshness_of(svc: RepoService, scope: list, repos: Optional[dict] = None) -> dict:
    """Scan state of each repository in scope (FR-005): what the report must say about how current its evidence is."""
    out = {}
    for n in scope:
        r = repos[n] if repos is not None and n in repos else svc.get(n)
        out[n] = {"scan_status": r.scan_status, "scan_error": r.scan_error, "last_successful_scan": _iso(r.last_successful_scan),
                  "last_analysed_revision": r.analysed_commit}
    return out


def notify_owners(store: Store, rep: dict, secrets=None, link: Optional[str] = None, actor: Optional[str] = None) -> dict:
    """FR-045: notify each owning team of a materially affected component once per analysis (a team whose last notification failed is
    tried again) and record every attempt as evidence. -> coordination status."""
    from .coordination import channel_for, message, send, teams_to_notify
    from .itsm import ItsmError, client_for
    snap = store.get_snapshot(rep.get("evidence_snapshot_id", "")) or {}
    cfg = _snapshot_config(snap) if snap else store.effective_config()
    live = store.effective_config()                      # channels are delivery settings: the current ones apply
    owners = {**(rep.get("owners") or {}), **cfg.ownership}
    es = EvidenceStore(store.db, store.tenant_id)
    ch_ = rep["change"]
    previous = [r["data"] for r in es.list("notification", repo=ch_["repository"], limit=5000) if r["data"].get("analysis_id") == rep["analysis_id"]]
    itsm, itsm_error = None, None
    for team, fs in teams_to_notify(rep, owners).items():
        if any(n.get("team") == team and n.get("status") == "sent" for n in previous):
            continue                                       # once delivered, never sent again; only failed deliveries are retried
        ch = channel_for(live.coordination, team)
        subject, text = message(rep, team, fs, link)
        if ch is None:
            outcome = {"channel": None, "status": "failed", "detail": "no notification channel is configured for this team (coordination.channels)"}
        elif ch["type"] == "servicenow_task" and itsm_error is not None:
            outcome = {"channel": ch["type"], "status": "failed", "detail": itsm_error}
        else:
            if ch["type"] == "servicenow_task" and itsm is None:
                try:
                    itsm = client_for(live.itsm, secrets)
                except ItsmError as e:
                    itsm_error = str(e)
            outcome = ({"channel": ch["type"], "status": "failed", "detail": itsm_error} if ch["type"] == "servicenow_task" and itsm_error
                       else send(ch, team, subject, text, rep, fs, secrets, itsm))
        data = {"analysis_id": rep["analysis_id"], "team": team, "components": sorted({f["component"] for f in fs}), **outcome,
                "by": actor or "tia", "at": datetime.now(timezone.utc).isoformat(timespec="microseconds")}
        es.put("notification", outcome["channel"] or "none", data, repo=ch_["repository"], revision=ch_.get("proposed_revision"), actor=actor or "tia")
        store.audit("team_notified", analysis=rep["analysis_id"], team=team, channel=outcome["channel"], status=outcome["status"])
    return coordination_status(store, rep)


def coordination_status(store: Store, rep: dict) -> dict:
    from .coordination import status
    snap = store.get_snapshot(rep.get("evidence_snapshot_id", "")) or {}
    cfg = _snapshot_config(snap) if snap else store.effective_config()
    owners = {**(rep.get("owners") or {}), **cfg.ownership}
    es = EvidenceStore(store.db, store.tenant_id)
    repo = rep["change"]["repository"]
    pick = lambda kind: [{**r["data"], "evidence_id": r["id"]} for r in es.list(kind, repo=repo, limit=5000)        # noqa: E731
                         if r["data"].get("analysis_id") == rep["analysis_id"]]
    return status(rep, owners, pick("notification"), pick("acknowledgement"))


def execute(svc: RepoService, store: Store, c: dict, secrets=None) -> dict:
    repos = {r.name: r for r in svc.list()}                     # one query, not three per repository
    cfg0 = TenantConfig.from_stored(c["config"], c.get("config_version", 0), c.get("config_digest", "default")) if c.get("config") else DEFAULT
    strip0 = tuple(c.get("strip_prefixes", ()))
    excl0 = tuple(c.get("exclude_patterns", cfg0.exclude_patterns or ()))
    needed = {n: [c["revisions"].get(n)] for n in c["scope"] if n != c["target"] and c["revisions"].get(n)}
    needed[c["target"]] = [c["base"], c["head"]]
    svc.ensure_cards(needed, strip0, ((),) + ((excl0,) if excl0 else ()), repos)      # a commit not yet seen is scanned first
    paths = {n: svc.source(n, repos[n] if n in repos else None) for n in c["scope"]}
    scope = set(c["scope"])
    stale = [r for r in store.list_relationships("stale") if r["stale_reason"] in UNVERIFIABLE
             and r["consumer_repo"] in scope and r["provider_repo"] in scope]
    cfg = TenantConfig.from_stored(c["config"], c.get("config_version", 0), c.get("config_digest", "default")) if c.get("config") else DEFAULT
    rep = analyze(AnalysisRequest(repos=paths, target=c["target"], base=c["base"], head=c["head"],
                                  revisions=c["revisions"], pull_request=c.get("pr"), change_record=c.get("change_record"),
                                  pr_title=c.get("pr_title"), pr_branch=c.get("pr_branch"),
                                  max_depth=c["max_depth"], max_results=c["max_results"], time_budget_s=c.get("time_budget_s", 0.0) or 0.0,
                                  strip_prefixes=tuple(c.get("strip_prefixes", ())),
                                  exclude_patterns=tuple(c.get("exclude_patterns", cfg.exclude_patterns or ())),
                                  test_naming=c.get("test_naming", True),
                                  freshness=freshness_of(svc, c["scope"], repos), stale_relationships=stale, config=cfg,
                                  evidence=_current_evidence(store, paths, c)), store)
    if rep["status"] != "failed":
        pin_analysis(svc, rep, repos)
        try:
            after_analysis(svc, store, rep, c, paths)
        except Exception as e:                           # noqa: BLE001 - the pyramid and the PR record never fail the analysis itself
            store.audit("after_analysis_failed", analysis=rep["analysis_id"], error=str(e)[:200])
        if cfg.coordination.get("auto_notify") and rep.get("findings"):
            try:
                notify_owners(store, rep, secrets)
            except Exception as e:                       # noqa: BLE001 - a notification problem never fails the analysis
                store.audit("team_notification_failed", analysis=rep["analysis_id"], error=str(e)[:200])
    return rep


def pack_for(store: Store, rep: dict, sources: dict, strip: tuple, excl: tuple) -> Optional[dict]:
    """The tester pack of a finished report over every repository it analysed (no reader filter: the stored pyramid is complete and each
    reader is shown the part they may read). Nothing is analysed anew: extracts and graph come from the caches the analysis filled."""
    from .testerpack import build_pack
    cfg = store.effective_config()
    revs = {x["repo"]: x["commit"] for x in (rep.get("coverage") or {}).get("repositories_analysed", [])}
    target = rep["change"]["repository"]
    if target in revs:
        revs[target] = rep["change"]["proposed_revision"]
    ex, gone = {}, []
    for repo, sha in sorted(revs.items()):
        try:
            ex[repo] = sources[repo].extract(repo, sha, store, strip, excl)
        except (IngestError, gitutil.GitError, KeyError):
            gone.append(repo)
    g = get_or_build(store, ex, strip, cfg.test_naming)[0] if ex else None
    return build_pack(rep, ex, g, {r: e.commit for r, e in sorted(ex.items())}, gone)


def since_last_push(store: Store, src, rep: dict, prev: dict, strip: tuple, excl: tuple) -> dict:
    """What changed since the previous analysis of the same pull request (4.3): files and functions, findings added or resolved, pyramid
    items added, removed or now covered. Never mixes pull requests: `prev` is this pull request's own previous analysis."""
    from .testpyramid import diff
    target = rep["change"]["repository"]
    a, b = prev["change"]["proposed_revision"], rep["change"]["proposed_revision"]
    out = {"previous_analysis": prev["analysis_id"], "previous_head": a, "head": b, "files": [], "functions": [],
           "findings_added": [], "findings_resolved": []}
    # an analysis made by another TIA version reads the code differently: listing the difference as "since the last push" would show
    # TIA's own upgrade as changes in the pull request (plan section E, 10 Dec 2026). The comparison restarts with this analysis.
    if (prev.get("extractor_versions") or {}) != (rep.get("extractor_versions") or {}) and prev.get("extractor_versions"):
        out["restarted"] = True
        out["headline"] = "Since the last push: TIA was upgraded since the previous analysis, so the comparison restarts with this one."
        return out
    if a != b:
        try:
            out["files"] = [{"status": st, "path": pth} for st, pth in src.changed_files(a, b)]
            fa = {f.id: f.hash for f in src.extract(target, a, store, strip, excl).functions}
            fb = {f.id: f.hash for f in src.extract(target, b, store, strip, excl).functions}
            out["functions"] = ([{"function": i, "change": "added"} for i in sorted(set(fb) - set(fa))]
                                + [{"function": i, "change": "removed"} for i in sorted(set(fa) - set(fb))]
                                + [{"function": i, "change": "changed"} for i in sorted(set(fa) & set(fb)) if fa[i] != fb[i]])
        except (IngestError, gitutil.GitError) as e:
            out["unavailable"] = str(e)[:200]
    key = lambda f: (f.get("component"), f.get("node"), f.get("impact_type"))          # noqa: E731
    pk, ck = {key(f): f for f in prev.get("findings") or []}, {key(f): f for f in rep.get("findings") or []}
    out["findings_added"] = [{"component": k[0], "node": k[1], "severity": ck[k].get("severity")} for k in sorted(set(ck) - set(pk), key=str)]
    out["findings_resolved"] = [{"component": k[0], "node": k[1], "severity": pk[k].get("severity")} for k in sorted(set(pk) - set(ck), key=str)]
    out["pyramid"] = diff(prev.get("test_pyramid"), rep.get("test_pyramid") or {})
    ps, cs = (prev.get("test_pyramid") or {}).get("summary") or {}, (rep.get("test_pyramid") or {}).get("summary") or {}
    parts = []
    if out["functions"]:
        parts.append(f"{len(out['functions'])} function(s) changed")
    elif out["files"]:
        parts.append(f"{len(out['files'])} file(s) changed")
    nb = sum(1 for f in out["findings_added"] if f["severity"] in ("critical", "high"))
    if out["findings_added"]:
        parts.append(f"{len(out['findings_added'])} new finding(s)" + (f", {nb} critical or high" if nb else ""))
    if out["findings_resolved"]:
        parts.append(f"{len(out['findings_resolved'])} finding(s) resolved")
    if ps and cs and ps.get("to_write") != cs.get("to_write"):
        parts.append(f"{cs.get('to_write', 0)} test(s) to write instead of {ps.get('to_write', 0)}")
    out["headline"] = "Since the last push: " + (", ".join(parts) if parts else "no change to the analysis") + "."
    return out


def after_analysis(svc: RepoService, store: Store, rep: dict, c: dict, sources: dict):
    """What every finished analysis gets before it is shown (CARDS-AND-PR-TESTING-PLAN 4.2, 4.3, 5.1): its test pyramid, and for a pull
    request "since the last push" and the pull request's record. Derived from the report, so a reproduction ignores them."""
    from .testpyramid import build
    strip, excl = tuple(c.get("strip_prefixes", ())), tuple(c.get("exclude_patterns", ()))
    try:
        pack = pack_for(store, rep, sources, strip, excl)
    except Exception as e:                                 # noqa: BLE001 - the pyramid is still built from the report alone
        store.audit("test_pyramid_pack_failed", analysis=rep["analysis_id"], error=str(e)[:200])
        pack = None
    rep["test_pyramid"] = build(rep, pack)
    pr = c.get("pr")
    if pr is not None:
        target = rep["change"]["repository"]
        cur = store.get_pull_request(target, pr)
        prev_id = (cur or {}).get("latest_analysis")
        if prev_id == rep["analysis_id"]:
            prev_id = (cur or {}).get("previous_analysis")
        prev = store.get_analysis(prev_id) if prev_id else None
        if prev and prev.get("status") != "failed":
            rep["since_last_push"] = since_last_push(store, sources[target], rep, prev, strip, excl)
        store.upsert_pull_request(target, pr, title=c.get("pr_title"), branch=c.get("pr_branch"), target_branch=c.get("target_branch"),
                                  head_commit=rep["change"]["proposed_revision"], state="open" if not cur else cur["state"],
                                  latest_analysis=rep["analysis_id"], draft=c.get("pr_draft"))
    store.put_analysis(rep)
    if pr is not None:                                     # docs/plans/RETRIEVER-PLAN.md 5.4: the report becomes the change's overlay
        from .graphdb import service as graphsvc
        if graphsvc.enabled():
            from .jobs import JobQueue
            try:
                graphsvc.queue_overlay(store, JobQueue(store.db), rep["change"]["repository"], pr, rep["analysis_id"])
            except Exception as e:                         # noqa: BLE001 - the report and the PR comment never depend on the graph
                store.audit("change_overlay_queue_failed", analysis=rep["analysis_id"], error=str(e)[:200])


def scanner_analysed(store: Store, scan_id: str):
    """The analysis a Code Scanner's scan asked for is done: its progress bar reaches "Complete"."""
    r = store.get_scan_record(scan_id)
    if not r:
        return
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    for st in r["stages"] or []:
        if st["name"] == "analysing":
            st.update(state="done", finished_at=now)
        if st["name"] == "complete":
            st.update(state="done", started_at=now)
    store.update_scan_record(scan_id, stages=r["stages"])


def pull_request_closed(store: Store, repo: str, pr) -> bool:
    """A merged or closed pull request is not analysed again (4.2)."""
    cur = store.get_pull_request(repo, pr) if pr is not None else None
    return bool(cur and cur["state"] != "open")


def _current_evidence(store: Store, paths: dict, c: dict) -> dict:
    """The evidence a NEW analysis pins. Knowledge Fabric context captured for a customer this tenant is no longer bound to is left out
    (hardening plan 1.1); a reproduction reads the records the original pinned, so it is not affected."""
    ev = EvidenceStore(store.db, store.tenant_id).for_analysis(paths, c["target"], c["head"])
    if ev.get("kf_context"):
        b = store.kf_binding()
        if b["state"] != "confirmed" or (ev["kf_context"][0].get("data") or {}).get("customer_id") != b["customer_id"]:
            ev["kf_context"] = []
    return ev


def pin_analysis(svc: RepoService, rep: dict, repos: Optional[dict] = None):
    """Keep every analysed commit (and the proposed head) reachable in TIA's clones."""
    commits = {r["repo"]: [r["commit"]] for r in rep["coverage"]["repositories_analysed"]}
    target = rep["change"]["repository"]
    commits.setdefault(target, []).extend([rep["change"]["base_revision"], rep["change"]["proposed_revision"]])
    for repo, shas in commits.items():
        try:
            svc.pin_commits(repo, shas, (repos or {}).get(repo))
        except IngestError:
            continue


def reproduce(svc: RepoService, store: Store, analysis_id: str) -> dict:
    """Re-run an analysis on its materialised evidence snapshot and say whether the result is identical (AC-015)."""
    orig = store.get_analysis(analysis_id)
    if not orig or orig.get("status") == "failed":
        raise IngestError("unknown analysis, or an analysis that failed has no evidence to reproduce")
    snap = store.get_snapshot(orig.get("evidence_snapshot_id", ""))
    if not snap:
        raise IngestError("this analysis has no materialised evidence snapshot")
    target = snap["target"]
    needed = {repo: [commit] for repo, commit in snap["revisions"].items()}
    needed[target] = sorted({snap["target_base"], snap["target_head"]})          # the proposed head is not in 'revisions'
    paths = {}
    excl = tuple(snap.get("exclude_patterns") or ())
    for repo, commits in needed.items():
        for commit in commits:
            try:
                r = svc.get(repo)
                if r.kind == "local":
                    gitutil.resolve_rev(r.path, commit)
                elif not svc.carded(repo, commit, snap["strip_prefixes"], ((),) + ((excl,) if excl else ())):
                    svc.ensure_cards({repo: [commit]}, snap["strip_prefixes"], ((),) + ((excl,) if excl else ()), trigger="rescan")
            except (IngestError, gitutil.GitError):
                raise IngestError(f"cannot reproduce: revision {commit[:7]} of repository '{repo}' is no longer available")
        paths[repo] = svc.source(repo, r)
    new = analyze(AnalysisRequest(
        repos=paths, target=target, base=snap["target_base"], head=snap["target_head"],
        revisions={r: c for r, c in snap["revisions"].items() if r != target}, pull_request=orig["change"].get("pull_request"),
        pr_title=orig["change"].get("pull_request_title"), pr_branch=orig["change"].get("branch"),
        change_record=orig["change"].get("change_record"), max_depth=snap["max_depth"], max_results=snap["max_results"],
        test_naming=snap["test_naming"], strip_prefixes=tuple(snap["strip_prefixes"]),
        exclude_patterns=tuple(snap.get("exclude_patterns") or ()), freshness=snap["freshness"],
        stale_relationships=snap["stale_relationships"], time_budget_s=snap.get("time_budget_s", 60.0),
        config=_snapshot_config(snap), evidence=EvidenceStore(store.db, store.tenant_id).pinned(snap.get("evidence_ids") or {})),
        store, persist=False)
    diff = differences(orig, new)
    versions_match = (snap["config_version"] == CONFIG_VERSION and snap["extractor_versions"] == EXTRACTOR_VERSIONS)
    store.audit("analysis_reproduced", analysis=analysis_id, snapshot=snap["id"], identical=not diff, versions_match=versions_match)
    return {"analysis_id": analysis_id, "evidence_snapshot_id": snap["id"], "identical": not diff, "differences": diff,
            "versions_match": versions_match, "report": new}


def _snapshot_config(snap: dict) -> TenantConfig:
    """The configuration an analysis ran under, as recorded in its snapshot: reproduction uses THAT, never the tenant's current one."""
    t = snap.get("tenant_config")
    return TenantConfig.from_stored(t["settings"], t["version"], t["digest"]) if t else DEFAULT


def landscape_extracts(svc: RepoService, store: Store, names: Optional[list] = None) -> dict:
    """Extracts of every registered repository at its default branch (incremental: unchanged files are not re-parsed), normalised with
    the tenant's gateway prefixes so the landscape graph and an analysis see the same paths."""
    strip = tuple(store.effective_config().strip_prefixes)
    out = {}
    for r in svc.list():
        if names and r.name not in names:
            continue
        if r.scan_status == "scanning" and r.kind == "remote" and not store.has_commit_card(r.name, r.last_commit or ""):
            continue                     # its first scan runs in the background (never inside this request): it joins when that finishes
        try:
            ex = svc.source(r.name, r).extract(r.name, svc.resolve(r.name, None, r), store, strip)
        except CardsMissing as e:
            if r.scan_status == "scanning":
                continue                 # its first scan is running in the background: it joins the graph when that finishes
            store.audit("graph_extract_failed", repo=r.name, error=str(e)[:200])
            svc.record_scan(r.name, error=str(e)[:300])
            continue
        except Exception as e:           # a broken repository must not blank the whole graph
            store.audit("graph_extract_failed", repo=r.name, error=str(e)[:200])
            svc.record_scan(r.name, error=str(e)[:300])
            continue
        out[r.name] = ex
        svc.record_scan(r.name, commit=ex.commit, files_failed=len(ex.files_failed))
    return out


def neo4j_auto_sync() -> bool:
    """On by default whenever Neo4j is configured (NEO4J_URI); TIA_NEO4J_AUTO_SYNC=false turns it off, =true demands it."""
    v = os.environ.get("TIA_NEO4J_AUTO_SYNC", "").strip().lower()
    if v in ("0", "false", "no", "off"):
        return False
    return v in ("1", "true", "yes", "on") or bool(os.environ.get("NEO4J_URI", "").strip())


def _install_graph_store():
    from .graphdb import service as graphsvc
    graphsvc.install_subgraph_provider()


_install_graph_store()


def mirror_landscape(store: Store, g, gid: str, ex: dict, svc: Optional[RepoService] = None) -> Optional[dict]:
    """Write the landscape head into the graph store (tia.graphdb: a versioned delta write, verified, then flipped; docs/plans/
    RETRIEVER-PLAN.md 4.3) when automatic sync is on (neo4j_auto_sync). Writing the version Neo4j already holds changes nothing. Never
    raises: a failure is audited, reads fall back to the in-memory engine (decision D4) and the next refresh writes again."""
    if not (gid and neo4j_auto_sync()):
        return None
    from .graphdb import service as graphsvc
    if not graphsvc.enabled():
        store.audit("neo4j_sync_failed", graph=gid, reason="TIA_NEO4J_AUTO_SYNC is on but NEO4J_URI is not set")
        return {"error": "TIA_NEO4J_AUTO_SYNC is on but NEO4J_URI is not set"}
    repos = None
    if svc is not None:
        try:
            repos = [{"name": r.name, "scan_status": r.scan_status, "last_scanned_at": getattr(r, "last_scanned_at", None)} for r in svc.list()]
        except Exception:
            repos = None
    return graphsvc.write_landscape(store, g, gid, ex, repos, svc)


def refresh_landscape(svc: RepoService, store: Store) -> dict:
    """Bring the persisted landscape graph and the relationship history up to date with the repositories' current
    default branches and scan outcomes."""
    cfg = store.effective_config()
    ex = landscape_extracts(svc, store)
    repos = svc.list()
    if ex:
        g, gid, built = get_or_build(store, ex, tuple(cfg.strip_prefixes), cfg.test_naming)
        moved = store.set_head(LANDSCAPE, gid)
        if moved:
            store.audit("graph_version_advanced", graph=gid, built=built, repos={r: e.commit for r, e in sorted(ex.items())})
    else:
        g, gid, built, moved = Graph(), None, False, False
    rel = reconcile(store, g, ex, repos, gid)
    neo4j = mirror_landscape(store, g, gid, ex, svc)
    return {"graph_id": gid, "built": built, "moved": moved, "relationships": rel, **({"neo4j": neo4j} if neo4j else {})}


def _norm(d) -> str:
    """Canonical JSON text: database round trips turn tuples into lists, which must not count as drift."""
    return json.dumps(d, sort_keys=True, default=list)


def rescan_landscape(svc: RepoService, store: Store) -> dict:
    """Full-rescan path: re-derive every repository's facts from source, ignoring all caches, compare with what the
    incremental path had produced, repair any drift, and rebuild the graph. Drift means a cache or extractor fault."""
    repos, rescanned = [], {}
    cfg = store.effective_config()
    strip = tuple(cfg.strip_prefixes)
    for r in svc.list():
        try:
            commit = svc.resolve(r.name, None, r)
            cached = store.get_extract(r.name, commit, EXTRACTOR_VERSION, strip)
            if r.kind == "local":
                incremental = cached or extract_commit(r.name, r.path, commit, store, strip)[0]
                full, stats = extract_commit(r.name, r.path, commit, store, strip, force=True)
            else:                                # the code is read again in a scan workspace, every cache ignored
                incremental = cached or svc.source(r.name, r).extract(r.name, commit, store, strip)
                out = svc.scan_commits(r.name, [commit], "rescan", repo=r, strip=strip, excludes=((),), force=True)
                full = out["extracts"][commit]
                st = (svc.last_run.files if svc.last_run else {})
                stats = {"files": sum(1 for _ in (store.get_commit_card(r.name, commit) or {}).get("tree", {})), "parsed": st.get("read", 0)}
        except Exception as e:
            repos.append({"repo": r.name, "error": str(e)[:200]})
            continue
        drift = _norm(incremental.to_dict()) != _norm(full.to_dict())
        store.put_extract(full)
        rescanned[r.name] = full
        repos.append({"repo": r.name, "commit": commit, "files": stats["files"], "parsed": stats["parsed"], "drift": drift})
    if not rescanned:
        return {"repositories": repos, "graph_id": None, "graph_drift": False}
    old_id = graph_id(graph_inputs(rescanned, strip, cfg.test_naming))
    old = store.get_graph(old_id)
    g, gid, _ = get_or_build(store, rescanned, strip, cfg.test_naming, rebuild=True)
    graph_drift = old is not None and _norm(old) != _norm(g.to_dict())
    moved = store.set_head(LANDSCAPE, gid)
    store.audit("graph_rescanned", graph=gid, drifted=[x["repo"] for x in repos if x.get("drift")], graph_drift=graph_drift,
                head_moved=moved)
    neo4j = mirror_landscape(store, g, gid, rescanned, svc)
    return {"repositories": repos, "graph_id": gid, "graph_drift": graph_drift, "head_moved": moved, **({"neo4j": neo4j} if neo4j else {})}


def pr_event_job_key(p: dict, cfg: Optional[TenantConfig] = None) -> str:
    ident = [p["provider"], p["repo"], p["pr"], p["head_sha"], p["base_ref"]]
    return hashlib.sha256(json.dumps([ident, (cfg or DEFAULT).ident(CONFIG_VERSION)]).encode()).hexdigest()


def pr_event_group_key(p: dict) -> str:
    return f"pr:{p['repo']}:{p['pr']}"          # same group as direct analyses of this PR: newest wins


def _transient(msg: str) -> bool:
    """A failure that may pass (the network, the git host): the job is retried. Anything else (no access, no such repository) is not."""
    from .scan.fetch import transient
    return transient(msg)


def make_handlers(db, allow_local: bool = False, allowed_hosts: Optional[list] = None, audit_key: Optional[bytes] = None,
                  workspace: str = ".tia-data/repos", scm: Optional[ScmConfig] = None, keywrapper=None, ado_cfg=None):
    """Job handlers for the worker. Each job runs bound to its own tenant."""
    from .jobs import JobQueue
    queue = JobQueue(db)
    base_scm = scm or ScmConfig()
    app = from_scm(base_scm)                                      # one App object: its installation tokens are cached across jobs
    if ado_cfg is None:
        from .ado import AdoConfig
        ado_cfg = AdoConfig.from_env()

    def cancelled(job) -> bool:
        state = queue.get(job.tenant_id, job.id)
        return bool(state and state["cancel_requested"])

    def github_pull_request(job):
        """A GitHub pull_request webhook: sync, fetch the PR, analyse against its real base, upsert the PR comment."""
        p = job.payload
        if cancelled(job):
            return {"skipped": "superseded by a newer push"}
        if pull_request_closed(Store(db, job.tenant_id, audit_key), p["repo"], p["pr"]):
            return {"skipped": "the pull request was merged or closed"}
        scm = with_stored_token(base_scm, SecretStore(db, job.tenant_id, keywrapper) if keywrapper else None)
        tokens = TokenSource(scm, db, app)
        if tokens.uses_app:
            try:
                scm = dataclasses.replace(scm, github_token=tokens.token_for(job.tenant_id, full_name=p["full_name"], hint=p.get("installation_id")))
            except AppError as e:
                if e.code in ("not_installed", "installation_gone", "no_access", "not_configured", "bad_key"):
                    raise PermanentError(str(e))
                raise                                              # unreachable: transient, retried
        if not scm.github_token:
            raise PermanentError("no GitHub token is configured on the worker (TIA_GITHUB_TOKEN or the tenant's stored github/token)")
        store = Store(db, job.tenant_id, audit_key)
        svc = RepoService(store, workspace, allow_local=allow_local, allowed_hosts=allowed_hosts, token_provider=lambda r, _t=job.tenant_id: sync_token(_t, r, {}))
        svc.analysis_follows = True
        try:
            svc.sync(p["repo"], scm.github_token)
            refresh_landscape(svc, store)
            cfg = store.effective_config()
            concrete = resolve(svc, {"target": p["repo"], "pr": p["pr"], "base": p["base_ref"], "token": scm.github_token}, cfg=cfg)
            concrete.update({k: p[f] for k, f in (("pr_title", "title"), ("pr_branch", "head_ref"), ("pr_draft", "draft")) if p.get(f)})
            rep = execute(svc, store, concrete, SecretStore(db, job.tenant_id, keywrapper) if keywrapper else None)
            if svc.last_run is not None:
                svc.last_run.analysed()
        except IngestError as e:
            refresh_landscape(svc, store)          # a failed fetch makes this repository's relationships stale
            if _transient(str(e)):
                raise
            raise PermanentError(str(e))
        if cancelled(job):
            return {"analysis_id": rep["analysis_id"], "skipped_publish": "superseded by a newer push"}
        try:
            scm_t = with_tenant_config(scm, cfg)
            res = publish_to_github(rep, target_repo=p["repo"], full_name=p["full_name"], pr=p["pr"], head_sha=p["head_sha"], scm=scm_t,
                                    comment_repos=comment_scope(AccessStore(db, job.tenant_id), svc, scm_t, p["repo"],
                                                                os.environ.get("TIA_AUTH_REQUIRED", "").lower() in ("1", "true", "yes")))
        except PublishError as e:
            if e.permanent:
                raise PermanentError(str(e))
            raise
        audit_publication(store, provider="github", full_name=p["full_name"], pr=p["pr"], analysis_id=rep["analysis_id"], result=res)
        return {"analysis_id": rep["analysis_id"], "status": rep["status"], "comment": res["comment"], "check_run": res["check_run"]}

    def impact_analysis(job):
        store = Store(db, job.tenant_id, audit_key)
        state = queue.get(job.tenant_id, job.id)
        if state and state["cancel_requested"]:
            return {"skipped": "superseded by a newer submission"}      # newest wins: do not do stale work
        svc = RepoService(store, workspace, allow_local=allow_local, allowed_hosts=allowed_hosts, token_provider=lambda r, _t=job.tenant_id: sync_token(_t, r, {}))
        svc.analysis_follows = True
        try:
            rep = execute(svc, store, job.payload, SecretStore(db, job.tenant_id, keywrapper) if keywrapper else None)
            if svc.last_run is not None:
                svc.last_run.analysed()
            if (job.payload or {}).get("scan_id"):
                scanner_analysed(store, job.payload["scan_id"])
        except IngestError as e:
            raise PermanentError(str(e))
        return {"analysis_id": rep["analysis_id"], "status": rep["status"]}

    def ado_pull_request(job):
        """An Azure DevOps pull-request service hook: sync, fetch the PR, analyse against its target branch, upsert the thread and status."""
        from . import ado
        from .publish import audience_view
        p = job.payload
        if cancelled(job):
            return {"skipped": "superseded by a newer push"}
        if pull_request_closed(Store(db, job.tenant_id, audit_key), p["repo"], p["pr"]):
            return {"skipped": "the pull request was merged or closed"}
        token = ado_cfg.token or (SecretStore(db, job.tenant_id, keywrapper).get_text("ado/token") if keywrapper else None)
        if not token:
            raise PermanentError("no Azure DevOps token is configured on the worker (TIA_ADO_TOKEN or the tenant's stored ado/token)")
        if not ado.allowed_host(ado_cfg, p["ado"]["base_url"]):
            raise PermanentError("the organisation is not on an Azure DevOps host this server will call")
        store = Store(db, job.tenant_id, audit_key)
        svc = RepoService(store, workspace, allow_local=allow_local, allowed_hosts=allowed_hosts, token_provider=lambda r, _t=job.tenant_id: sync_token(_t, r, {}))
        svc.analysis_follows = True
        try:
            svc.sync(p["repo"], token)
            merged = svc.fetch_pull_request(p["repo"], p["pr"], token)
            head = p.get("head_sha") or merged
            try:
                svc.resolve(p["repo"], head)                               # the source commit itself (scanned when it is not yet)
            except IngestError:
                head = merged
            refresh_landscape(svc, store)
            cfg = store.effective_config()
            concrete = resolve(svc, {"target": p["repo"], "head": head, "base": p["base_ref"]}, cfg=cfg)
            concrete["pr"] = p["pr"]
            rep = execute(svc, store, concrete, SecretStore(db, job.tenant_id, keywrapper) if keywrapper else None)
            if svc.last_run is not None:
                svc.last_run.analysed()
        except IngestError as e:
            refresh_landscape(svc, store)
            if _transient(str(e)):
                raise
            raise PermanentError(str(e))
        if cancelled(job):
            return {"analysis_id": rep["analysis_id"], "skipped_publish": "superseded by a newer push"}
        scm_t = with_tenant_config(base_scm, store.effective_config())
        view = audience_view(rep, p["repo"], scm_t, [p["repo"]] if os.environ.get("TIA_AUTH_REQUIRED", "").lower() in ("1", "true", "yes") else None)
        try:
            res = ado.publish(ado_cfg, token, rep, view, {**p["ado"], "pr": p["pr"]}, scm_t.public_url)
        except ado.AdoError as e:
            if e.permanent:
                raise PermanentError(str(e))
            raise
        audit_publication(store, provider="ado", full_name=f"{p['ado']['project']}/{p['ado']['repository']}", pr=p["pr"], analysis_id=rep["analysis_id"],
                          result={"comment": res["comment"], "check_run": res["status"]})
        return {"analysis_id": rep["analysis_id"], "status": rep["status"], "comment": res["comment"], "pr_status": res["status"]}

    def scm_pull_request(job):
        """A GitLab merge request or Bitbucket pull request event: sync, fetch it, analyse against its target branch, upsert comment and status."""
        from . import scmhosts
        from .publish import audience_view
        p = job.payload
        if cancelled(job):
            return {"skipped": "superseded by a newer push"}
        if pull_request_closed(Store(db, job.tenant_id, audit_key), p["repo"], p["pr"]):
            return {"skipped": "the pull request was merged or closed"}
        hcfg = scmhosts.HostConfig.from_env(p["provider"])
        secrets = SecretStore(db, job.tenant_id, keywrapper) if keywrapper else None
        token = hcfg.token or (secrets.get_text(f"{p['provider']}/token") if secrets else None)
        if not token:
            raise PermanentError(f"no {p['provider']} token is configured on the worker (TIA_{p['provider'].upper()}_TOKEN or the tenant's stored {p['provider']}/token)")
        store = Store(db, job.tenant_id, audit_key)
        svc = RepoService(store, workspace, allow_local=allow_local, allowed_hosts=allowed_hosts, token_provider=lambda r, _t=job.tenant_id: sync_token(_t, r, {}))
        svc.analysis_follows = True
        try:
            svc.sync(p["repo"], token)
            head = p.get("head_sha")
            try:
                merged = svc.fetch_pull_request(p["repo"], p["pr"], token)
            except IngestError:
                merged = None                                      # Bitbucket Cloud has no pull-request refs: the source branch was synced
            try:
                if not head:
                    raise IngestError("no head commit in the event")
                svc.resolve(p["repo"], head)
            except IngestError:
                head = merged or svc.resolve(p["repo"], p["host"].get("source_ref"))
            refresh_landscape(svc, store)
            cfg = store.effective_config()
            concrete = resolve(svc, {"target": p["repo"], "head": head, "base": p["base_ref"]}, cfg=cfg)
            concrete["pr"] = p["pr"]
            rep = execute(svc, store, concrete, secrets)
            if svc.last_run is not None:
                svc.last_run.analysed()
        except IngestError as e:
            refresh_landscape(svc, store)
            if _transient(str(e)):
                raise
            raise PermanentError(str(e))
        if cancelled(job):
            return {"analysis_id": rep["analysis_id"], "skipped_publish": "superseded by a newer push"}
        scm_t = with_tenant_config(base_scm, store.effective_config())
        view = audience_view(rep, p["repo"], scm_t, [p["repo"]] if os.environ.get("TIA_AUTH_REQUIRED", "").lower() in ("1", "true", "yes") else None)
        try:
            res = scmhosts.publish(hcfg, token, rep, view, p["host"]["full_name"], p["pr"], head, scm_t.public_url, p["host"].get("project_id"))
        except scmhosts.ScmHostError as e:
            if e.permanent:
                raise PermanentError(str(e))
            raise
        audit_publication(store, provider=p["provider"], full_name=p["host"]["full_name"], pr=p["pr"], analysis_id=rep["analysis_id"], result=res)
        return {"analysis_id": rep["analysis_id"], "status": rep["status"], "comment": res["comment"], "commit_status": res["status"]}

    def _kf_driver():
        from . import neo4jgraph
        cfg4j = neo4jgraph.config_from_env()
        if cfg4j is None:
            raise PermanentError("Neo4j is not configured on the worker (NEO4J_URI, NEO4J_USER, NEO4J_PASSWORD): the Knowledge Fabric bridge cannot run")
        try:
            return neo4jgraph.connect(cfg4j), cfg4j["database"]
        except neo4jgraph.Neo4jUnavailable as e:
            raise RuntimeError(str(e))                            # unreachable: retried with backoff

    def kf_bridge(job):
        """Link the tenant's software graph to its Knowledge Fabric customer and capture the business context (docs/KF-BRIDGE.md). One run
        per tenant at a time; the next poll is scheduled whatever happens (hardening plan 2.1, 2.3)."""
        if cancelled(job):
            return {"skipped": "superseded by a newer run"}
        store = Store(db, job.tenant_id, audit_key)
        svc = RepoService(store, workspace, allow_local=allow_local, allowed_hosts=allowed_hosts, token_provider=lambda r, _t=job.tenant_id: sync_token(_t, r, {}))
        ok = False
        try:
            drv, database = _kf_driver()
            try:
                out = kf_bridge_run(store, svc, drv, database, reason=(job.payload or {}).get("reason", "job"))
            finally:
                drv.close()
            ok = True
        except KfBridgeBusy:
            kf_enqueue(queue, store.tenant_id, "kf_bridge", (job.payload or {}).get("reason", "job"), delay_s=60)
            return {"skipped": "another bridge run of this organisation is in progress: queued again in 60 s"}
        except KfBridgeError as e:
            store.audit("kf_bridge_failed", reason=safe_reason(e))
            raise PermanentError(str(e))
        except Exception as e:
            store.audit("kf_bridge_failed", reason=safe_reason(e))
            raise                                                  # retried with backoff
        finally:
            kf_next_poll(queue, store, failures=0 if ok else 1)
        inbox = kf_inbox_run(store)
        return {"links": out["links_total"], "added": out["written"]["added"], "removed": out["written"]["removed"], "gaps": out["summary"]["gaps"],
                "review": out["review_sync"], **({"inbox": inbox} if inbox else {})}

    def kf_poll(job):
        """Run the bridge when either graph moved: Knowledge Fabric's customer graph (fingerprint), TIA's landscape (the graph version of
        the current configuration), or a mirror wiped by Knowledge Fabric's reset script. Then schedule the next poll, ALWAYS: a failure
        backs off (up to 4x the period) but never ends the chain; the chain ends only when the bridge or automatic relink is turned off."""
        from . import neo4jgraph
        store = Store(db, job.tenant_id, audit_key)
        s = kf_settings(store)
        if not (s["enabled"] and s["auto_relink"] and s["customer_id"]):
            return {"skipped": "the Knowledge Fabric bridge, its automatic relink or its customer binding is off"}
        failures = int((job.payload or {}).get("failures") or 0)
        why, out, failed = None, {}, False
        try:
            last = kf_last_run(store) or {}
            drv, database = _kf_driver()
            try:
                svc = RepoService(store, workspace, allow_local=allow_local, allowed_hosts=allowed_hosts, token_provider=lambda r, _t=job.tenant_id: sync_token(_t, r, {}))
                head = kf_current_graph_version(store, svc)
                mirrored = neo4jgraph.mirror_version(drv, store.tenant_id, database)
                cust = neo4jgraph.kf_customer(drv, s["customer_id"], database)
                fp = neo4jgraph.kf_fingerprint(drv, s["customer_id"], s["kf_tenant_id"] or (cust or {}).get("tenant_id"), database) if cust else None
                why = ("mirror missing" if mirrored is None else "TIA graph changed" if head and head != last.get("graph_version")
                       else "Knowledge Fabric changed" if fp and fp != last.get("kf_fingerprint") else None)
                if why:
                    try:
                        out = kf_bridge_run(store, svc, drv, database, reason=f"poll: {why}")
                    except KfBridgeBusy:
                        out = {"skipped": "another bridge run of this organisation is in progress"}
                    except KfBridgeError as e:
                        store.audit("kf_bridge_failed", reason=safe_reason(e))
                        out, failed = {"error": str(e)}, True
            finally:
                drv.close()
        except Exception as e:                                     # Neo4j down, a database error: recorded, and the chain goes on
            store.audit("kf_bridge_failed", reason=safe_reason(e))
            out, failed = {"error": safe_reason(e)}, True
        finally:
            kf_next_poll(queue, store, failures=failures + 1 if failed else 0)
        inbox = kf_inbox_run(store)
        return {"ran": bool(why), "why": why, **({"links": out.get("links_total"), "error": out.get("error"), "skipped": out.get("skipped")}
                                                 if why or failed else {}), **({"inbox": inbox} if inbox else {})}

    def sync_token(tenant: str, repo, payload: dict) -> Optional[str]:
        """The token a worker fetches this repository with: the GitHub App's installation token, or the provider's configured or
        stored token; None for a public remote, a local or an uploaded repository."""
        secrets = SecretStore(db, tenant, keywrapper) if keywrapper else None
        if repo.provider == "github":
            scm = with_stored_token(base_scm, secrets)
            tokens = TokenSource(scm, db, app)
            if tokens.uses_app:
                try:
                    return tokens.token_for(tenant, repo_url=repo.url, hint=payload.get("installation_id"))
                except AppError:
                    return registration_token(secrets, repo.name)
            return scm.github_token or registration_token(secrets, repo.name)
        if repo.provider == "ado":
            return ado_cfg.token or (secrets.get_text("ado/token") if secrets else None) or registration_token(secrets, repo.name)
        if repo.provider in ("gitlab", "bitbucket"):
            from . import scmhosts
            tok = scmhosts.HostConfig.from_env(repo.provider).token or (secrets.get_text(f"{repo.provider}/token") if secrets else None)
            return tok or registration_token(secrets, repo.name)
        return registration_token(secrets, repo.name)

    def repo_sync(job):
        """A push to the tracked branch, a sweep that saw the branch move, or a sync asked for in the web UI: fetch and rescan one
        repository, then let the Knowledge Fabric bridge follow (CONSUMER-VALUE-PLAN C.1)."""
        p = job.payload or {}
        if cancelled(job):
            return {"skipped": "superseded by a newer push"}
        store = Store(db, job.tenant_id, audit_key)
        svc = RepoService(store, workspace, allow_local=allow_local, allowed_hosts=allowed_hosts, token_provider=lambda r, _t=job.tenant_id: sync_token(_t, r, {}))
        try:
            repo = svc.get(p["repo"])
        except IngestError:
            return {"skipped": f"repository '{p['repo']}' is no longer registered"}
        if repo.scan_status in ("failed", "never") and p.get("trigger") in ("baseline", "retry"):
            repo.scan_status = "scanning"                         # the first scan (or its retry) is under way
            store.put_repo(repo)
        try:
            out = sync_repository(svc, store, repo.name, sync_token(job.tenant_id, repo, p), p.get("trigger") or "job")
        except IngestError as e:
            metrics.REPO_SYNCS.labels(trigger=p.get("trigger") or "job", outcome="failed").inc()
            if _transient(str(e)):
                retrying(store, repo.name, job, str(e))
                raise
            raise PermanentError(str(e))
        except Exception as e:                                     # a crash, a stopped scan: retried, continuing from its saved batches
            metrics.REPO_SYNCS.labels(trigger=p.get("trigger") or "job", outcome="failed").inc()
            retrying(store, repo.name, job, f"{type(e).__name__}: {e}")
            raise
        if out["graph_moved"]:
            s = kf_settings(store)
            if s["enabled"] and s["auto_relink"]:
                kf_enqueue(queue, store.tenant_id, "kf_bridge", f"repository {repo.name} moved")
        sweep_next(queue, store)                                   # keeps the scheduled sweep chain alive
        try:
            poll_next(queue, store)                                # and the pull-request poll chain (WP3.5)
        except Exception:                                          # noqa: BLE001
            pass
        return out

    def repo_sweep(job):
        """The scheduled sweep (configuration scan.schedule_minutes): ask each remote repository where its tracked branch is (git ls-remote,
        nothing fetched) and queue a sync only for those that moved. Schedules the next sweep whatever happens (C.2)."""
        store = Store(db, job.tenant_id, audit_key)
        svc = RepoService(store, workspace, allow_local=allow_local, allowed_hosts=allowed_hosts, token_provider=lambda r, _t=job.tenant_id: sync_token(_t, r, {}))
        moved, checked, failed = [], 0, []
        try:
            for repo in svc.list():
                if repo.kind != "remote":
                    continue
                checked += 1
                try:
                    head = svc.remote_head(repo.name, sync_token(job.tenant_id, repo, {}))
                except (IngestError, gitutil.GitError) as e:
                    failed.append({"repo": repo.name, "error": str(e)[:200]})
                    continue
                if head:
                    svc.note_remote(repo.name, head)
                if head and head != repo.analysed_commit:
                    sync_enqueue(queue, job.tenant_id, repo.name, "sweep", commit=head)
                    moved.append(repo.name)
        finally:
            sweep_next(queue, store)
        return {"checked": checked, "moved": moved, "failed": failed}

    def graph_rescan(job):
        """POST /api/v1/graph/rescan?async=true: the full rescan of every repository, as a job."""
        store = Store(db, job.tenant_id, audit_key)
        svc = RepoService(store, workspace, allow_local=allow_local, allowed_hosts=allowed_hosts, token_provider=lambda r, _t=job.tenant_id: sync_token(_t, r, {}))
        out = rescan_landscape(svc, store)
        return {"graph_id": out.get("graph_id"), "graph_drift": out.get("graph_drift"), "repositories": len(out.get("repositories") or [])}

    def change_overlay(job):
        """docs/plans/RETRIEVER-PLAN.md 5.4: the pull request's newest report projected into the graph store (retried without
        re-analysing the pull request)."""
        from .graphdb import service as graphsvc
        p = job.payload
        store = Store(db, job.tenant_id, audit_key)
        if cancelled(job):
            return {"skipped": "superseded by a newer analysis"}
        try:
            return graphsvc.write_change_overlay(store, p["repo"], p["pr"], p.get("analysis_id"))
        except Exception as e:
            graphsvc.overlay_failed(store, p["repo"], p["pr"], str(e))
            raise

    def pr_poll(job):
        """WP3.5: list every remote repository's open pull requests; queue an analysis for each new head (the job key a webhook would
        use), record merged and closed ones. The next poll is scheduled whatever happens."""
        from . import prpoll
        store = Store(db, job.tenant_id, audit_key)
        try:
            quiet = prpoll.webhook_quiet_s()
            recent = recent_webhooks(store, quiet) if quiet else set()
            repos = [r for r in store.list_repos() if r.kind == "remote" and r.name not in recent]

            def token_for(repo):
                try:
                    return sync_token(job.tenant_id, repo, {})
                except Exception:                                            # noqa: BLE001 - a public repository needs none
                    return None
            out = poll_once(store, queue, repos, token_for)
        finally:
            poll_next(queue, store)
        return out

    def polled_pull_request(job):
        """An analysis the poller queued: as a webhook's, without publishing to the pull request unless TIA_PR_POLL_PUBLISH is on."""
        from . import prpoll
        p = job.payload
        if cancelled(job):
            return {"skipped": "superseded by a newer push"}
        store = Store(db, job.tenant_id, audit_key)
        if pull_request_closed(store, p["repo"], p["pr"]):
            return {"skipped": "the pull request was merged or closed"}
        svc = RepoService(store, workspace, allow_local=allow_local, allowed_hosts=allowed_hosts, token_provider=lambda r, _t=job.tenant_id: sync_token(_t, r, {}))
        svc.analysis_follows = True
        repo = svc.get(p["repo"])
        token = sync_token(job.tenant_id, repo, {})
        try:
            svc.sync(p["repo"], token)
            refresh_landscape(svc, store)
            cfg = store.effective_config()
            concrete = resolve(svc, {"target": p["repo"], "pr": p["pr"], "base": p["base_ref"], "token": token}, cfg=cfg)
            concrete.update({k: p[f] for k, f in (("pr_title", "title"), ("pr_branch", "head_ref"), ("pr_draft", "draft")) if p.get(f) is not None})
            rep = execute(svc, store, concrete, SecretStore(db, job.tenant_id, keywrapper) if keywrapper else None)
            if svc.last_run is not None:
                svc.last_run.analysed()
        except IngestError as e:
            if _transient(str(e)):
                raise
            raise PermanentError(str(e))
        out = {"analysis_id": rep["analysis_id"], "status": rep["status"], "published": False}
        if prpoll.publish_polled() and p["provider"] == "github" and token and not cancelled(job):
            scm_t = with_tenant_config(dataclasses.replace(base_scm, github_token=token), store.effective_config())
            res = publish_to_github(rep, target_repo=p["repo"], full_name=p["full_name"], pr=p["pr"], head_sha=p["head_sha"], scm=scm_t)
            audit_publication(store, provider="github", full_name=p["full_name"], pr=p["pr"], analysis_id=rep["analysis_id"], result=res)
            out["published"] = True
        return out

    def graph_rebuild(job):
        """tia graph rebuild / POST /api/v1/graph/store/rebuild: the landscape rewritten from facts and, with changes, the overlays of open
        and retained pull requests from their reports (docs/plans/RETRIEVER-PLAN.md 4.4)."""
        from .graphdb import service as graphsvc
        store = Store(db, job.tenant_id, audit_key)
        svc = RepoService(store, workspace, allow_local=allow_local, allowed_hosts=allowed_hosts, token_provider=lambda r, _t=job.tenant_id: sync_token(_t, r, {}))
        return graphsvc.rebuild(store, svc, bool((job.payload or {}).get("changes", True)))

    def live(kind, fn):
        """The change's live state in the graph store follows its analysis job: running when it starts, failed with the reason when it
        fails (docs/plans/RETRIEVER-PLAN.md 5.1)."""
        def run(job):
            from .graphdb import service as graphsvc
            p = job.payload or {}
            repo, pr = p.get("repo") or p.get("target"), p.get("pr")
            store = Store(db, job.tenant_id, audit_key) if repo and pr is not None else None
            if store is not None:
                graphsvc.change_state(store, repo, pr, analysis_status="running", **({"head_commit": p["head_sha"]} if p.get("head_sha") else {}))
            try:
                out = fn(job)
            except Exception as e:
                if store is not None:
                    graphsvc.change_state(store, repo, pr, analysis_status="failed", failure=str(e)[:300])
                raise
            if store is not None and isinstance(out, dict) and out.get("skipped"):
                graphsvc.change_state(store, repo, pr, analysis_status="done" if store.get_pull_request(repo, pr) else "queued")
            return out
        run.__name__ = kind
        return run

    return {"impact_analysis": live("impact_analysis", impact_analysis), "github_pull_request": live("github_pull_request", github_pull_request),
            "ado_pull_request": live("ado_pull_request", ado_pull_request), "kf_bridge": kf_bridge, "kf_poll": kf_poll, "repo_sync": repo_sync,
            "repo_sweep": repo_sweep, "graph_rescan": graph_rescan, "scm_pull_request": live("scm_pull_request", scm_pull_request),
            "change_overlay": change_overlay, "pr_poll": pr_poll, "polled_pull_request": live("polled_pull_request", polled_pull_request),
            "graph_rebuild": graph_rebuild}


# ---- the Knowledge Fabric bridge (docs/KF-BRIDGE.md) -----------------------------------------------------------------
_ADDRESS = __import__("re").compile(r"(bolt|neo4j|bolt\+s|neo4j\+s|bolt\+ssc|neo4j\+ssc|https?)://[^\s'\")]+", 0)


def safe_reason(e: BaseException) -> str:
    """An error as recorded for people to read (audit, job error, status): its type and message, without connection addresses
    (hardening plan, review finding L1)."""
    msg = f"{type(e).__name__}: {e}" if not isinstance(e, (KfBridgeError,)) else str(e)
    return _ADDRESS.sub("<address withheld>", msg)[:300]


def kf_current_graph_version(store: Store, svc: RepoService) -> Optional[str]:
    """The landscape graph version for the CURRENT configuration (strip prefixes, test naming): what a bridge run would link. Comparing
    the stored head instead re-ran the bridge on every poll when only the configuration changed (hardening plan 4.5)."""
    head = (store.get_head(LANDSCAPE) or {}).get("graph_id")
    ex = landscape_extracts(svc, store)
    if not ex:
        return head
    cfg = store.effective_config()
    return graph_id(graph_inputs(ex, tuple(cfg.strip_prefixes), cfg.test_naming))


class KfBridgeError(Exception):
    """The bridge cannot run: disabled, misconfigured, or Knowledge Fabric has no such customer. Not retried."""


class KfBridgeBusy(Exception):
    """Another bridge run of this tenant is in progress (hardening plan 2.1): runs never overlap, so this one waits its turn."""


KF_SOURCE = "tia-kf-bridge"


def kf_settings(store: Store) -> dict:
    """The effective knowledge_fabric setting: the tenant's configuration, with the Knowledge Fabric customer and tenant id taken from the
    operator's binding (tia.tenants kf-bind), never from the configuration (docs/plans/KF-PRODUCTION-HARDENING-PLAN.md 1.1). Without a
    confirmed binding there is no customer, so the bridge cannot run."""
    from .kfsettings import canonical
    s = canonical(store.effective_config().knowledge_fabric)
    b = store.kf_binding()
    ok = b["state"] == "confirmed"
    s["customer_id"], s["kf_tenant_id"] = (b["customer_id"], b["kf_tenant_id"]) if ok else (None, None)
    s["binding"] = b["state"]
    return s


def kf_items(tenant: str, ex: dict, g) -> tuple[dict, list]:
    """TIA's side of the phase 7 links, from the graph: screens, ORM entities and tables (with the business names their repositories declare
    in tia-services.yaml under business_screens / business_data), and the rules found in code."""
    service_of_repo = {repo: e.service for repo, e in ex.items()}

    def declared(repo, key):
        d = (ex[repo].service_map or {}).get(key) if repo in ex else None
        if not isinstance(d, dict):
            return {}
        return {str(k): [str(x) for x in (v if isinstance(v, list) else [v]) if isinstance(x, (str, int))] for k, v in d.items()}
    items: dict = {"screen": [], "entity": [], "table": []}
    rules = []
    for nid, a in g.nodes.items():
        t, repo = a.get("type"), a.get("repo")
        base = {"key": f"{tenant}|{nid}", "id": nid, "name": a.get("name"), "repo": repo, "service": a.get("service") or service_of_repo.get(repo)}
        if t == "screen":
            items["screen"].append({**base, "route": a.get("route"), "component": a.get("component"), "declared": declared(repo, "business_screens")})
        elif t in ("entity", "table"):
            items[t].append({**base, **({"table": a.get("table")} if t == "entity" else {}), "declared": declared(repo, "business_data")})
        elif t == "rule":
            rules.append({**base, "expr": a.get("expr") or a.get("name"), "fields": list(a.get("fields") or []), "function": a.get("function")})
    return items, rules


def kf_link(driver, database: Optional[str], tenant: str, ex: dict, g, gid: str, s: dict, decisions: Optional[dict] = None,
            recent_keys: Optional[dict] = None, hot: Optional[set] = None, scopes: Optional[dict] = None) -> dict:
    """The bridge without TIA's database (also used by the command line): make sure the tenant's mirror is current (re-sync it when it is
    missing, e.g. after Knowledge Fabric's reset script), resolve the customer, domains and product places, plan and write the links, capture
    the business context, and turn what is uncertain into review items. s: the canonical knowledge_fabric setting; decisions: the review
    decisions (kf_decisions); recent_keys: issue keys recent analyses named ({key: [{analysis_id, repo, service}]}); hot: services a recent
    change touched; scopes: every repository's ingestion scope (store.kf_repo_scopes()).
    With knowledge_fabric.scope_policy "required" (the default; hardening plan step 5) only repositories with a selected domain and product
    line are linked, only to Knowledge Fabric nodes ingested under that product line, and a QE-assets repository contributes test cases only.
    "legacy" keeps the older linking in every domain of the customer, for moving existing tenants."""
    from . import kfbridge, kfreview, neo4jgraph
    from .kfsettings import place as normal_place
    if not s["customer_id"]:
        raise KfBridgeError("this organisation is not bound to a Knowledge Fabric customer: the operator binds it with "
                            "python -m tia.tenants kf-bind" + (" (a binding copied from the configuration waits for confirmation: kf-confirm)"
                                                              if s.get("binding") == "unconfirmed" else ""))
    decisions = decisions or {}
    mirrored = neo4jgraph.mirror_version(driver, tenant, database)
    restored = mirrored is None
    if mirrored != gid:
        from .graphdb import landscape as glandscape
        glandscape.write(driver, tenant, glandscape.project(g, tenant, ex), gid, database)
    cust = neo4jgraph.kf_customer(driver, s["customer_id"], database)
    if cust is None:
        raise KfBridgeError(f"Knowledge Fabric has no customer {s['customer_id']!r} (no CustomerRoot node): choose one from GET /api/v1/kf/customers")
    if cust.get("ambiguous_tenant") and not s["kf_tenant_id"]:
        raise KfBridgeError(f"customer {s['customer_id']!r} has several tenant ids in Knowledge Fabric ({', '.join(cust['tenant_ids'])}): set "
                            "knowledge_fabric.kf_tenant_id")
    kf_tenant = s["kf_tenant_id"] or cust.get("tenant_id")
    warnings = []
    if s["kf_tenant_id"] and cust.get("tenant_id") and s["kf_tenant_id"] != cust["tenant_id"] and not cust.get("ambiguous_tenant"):
        warnings.append(f"knowledge_fabric.kf_tenant_id {s['kf_tenant_id']!r} differs from the customer's CustomerRoot tenant {cust['tenant_id']!r}")
    available = neo4jgraph.kf_domains(driver, s["customer_id"], kf_tenant, database)
    catalog = neo4jgraph.kf_catalog(driver, s["customer_id"], kf_tenant, database)
    strict = s.get("scope_policy", "required") == "required"
    scopes = {r: v for r, v in (scopes or {}).items() if r in ex and v.get("scope")}
    all_ex = ex
    if strict:
        # the scope a person selected for each repository, as Knowledge Fabric ingestion does: an unscoped repository is not linked
        pl_name = {p["product_line_id"]: p["name"] for d in catalog.get("domains") or [] for p in d.get("product_lines") or []
                   if p.get("product_line_id")}
        s = {**s, "repository_products": {r: [{"domain": e["domain"], "product_line": pl_name.get(e["product_line_id"], e["product_line"]),
                                               **({"function": e["function"]} if e.get("function") else {})} for e in v["scope"]]
                                          for r, v in scopes.items()}}
        ex = {r: e for r, e in all_ex.items() if r in scopes}
        domains = sorted({e["domain"] for v in scopes.values() for e in v["scope"]} & set(available))
        unknown = sorted({e["domain"] for v in scopes.values() for e in v["scope"]} - set(available))
        missing_pl = [{"repo": r, "domain": e["domain"], "product_line_id": e["product_line_id"], "product_line": e["product_line"]}
                      for r, v in sorted(scopes.items()) for e in v["scope"] if e["product_line_id"] not in pl_name]
    else:
        domains, unknown = kfbridge.resolve_domains(s["domains"], available)
        missing_pl = []
    qe = {r for r, v in scopes.items() if v.get("nature") == "qe_assets"}

    def declared(e):
        b = (e.service_map or {}).get("business_systems")
        return [str(x) for x in b if isinstance(x, (str, int))] if isinstance(b, list) else [b] if isinstance(b, str) else []

    def declared_products(e):
        b = (e.service_map or {}).get("business_products")
        b = [b] if isinstance(b, dict) else b
        return [p for p in (normal_place(x) for x in b) if p] if isinstance(b, list) else []
    services = [{"key": f"{tenant}|svc:{e.service}", "service": e.service, "repo": repo, "declared": declared(e),
                 "declared_products": [] if strict else declared_products(e)} for repo, e in sorted(ex.items())]
    if strict:                                    # a QE-assets repository holds test cases, not services, screens, data or rules:
        qe_svc = [x for x in services if x["repo"] in qe]       # its service only carries the places that scope its test cases
        services = [x for x in services if x["repo"] not in qe] + [{**x, "tests_only": True} for x in qe_svc]
    products, pgaps = kfbridge.resolve_products(services, s, catalog, decisions)
    mapped = sorted({p["domain"] for ps in products.values() for p in ps} & set(available))
    index = neo4jgraph.kf_index(driver, s["customer_id"], kf_tenant, sorted(set(domains) | set(mapped)),
                                labels=("System", "TestCase", "FormCapture", "DataEntity", "Rule"), database=database)
    cases = [{"key": f"{tenant}|testcase:{repo}:{tc['id']}", "id": tc["id"], "repo": repo}
             for repo, e in sorted(ex.items()) for tc in e.manual_tests if tc.get("id")]
    items, rules = kf_items(tenant, ex, g)
    if strict:
        items = {k: [x for x in v if x.get("repo") in ex and x.get("repo") not in qe] for k, v in items.items()}
        rules = [x for x in rules if x.get("repo") in ex and x.get("repo") not in qe]

    loaded = {r["entity_id"] for rows in index.values() for r in rows}
    decided_elsewhere = {t for (_, t), d in decisions.items() if d.get("kind", "link") in ("link", "rule") and t and t not in loaded}
    existing = neo4jgraph.kf_existing(driver, s["customer_id"], decided_elsewhere, database) if decided_elsewhere else set()
    planned = kfbridge.plan(services, cases, index, s, kf_tenant, domains, items=items, rules=rules, decisions=decisions, products=products,
                            existing_ids=existing)
    planned["gaps"]["unknown_domains"] = [{"domain": d} for d in sorted(set(unknown) | set(pgaps["unknown_domains"]))]
    planned["gaps"]["product_not_found"] = pgaps["product_not_found"]
    in_use = bool(products or pgaps["product_not_found"] or s["repository_products"] or s["service_products"]
                  or any(x["declared_products"] for x in services))
    planned["gaps"]["unmapped_repositories"] = pgaps["unmapped_repositories"] if in_use and not strict else []
    planned["gaps"]["unscoped_repositories"] = ([{"repo": r, "reason": "select the domain and product line this repository serves "
                                                  "(PUT /api/v1/repositories/{name}/kf-scope): it is not linked until then"}
                                                 for r in sorted(set(all_ex) - set(ex))] if strict else [])
    planned["gaps"]["scope_not_found"] = missing_pl
    if strict:
        planned["product_suggestions"] = []       # places come only from a person's selection, never inherited from linked systems
    fp = neo4jgraph.kf_fingerprint(driver, s["customer_id"], kf_tenant, database)
    written = neo4jgraph.write_bridge(driver, tenant, s["customer_id"], kf_tenant, planned["links"], {"tia_graph_version": gid, "kf_fingerprint": fp},
                                      database)
    if strict:                                    # TIA's nodes carry the same scope properties as Knowledge Fabric's own (plan 5.5)
        neo4jgraph.stamp_scope(driver, tenant, s["customer_id"], kf_tenant, scopes, database)
    ctx = neo4jgraph.read_context(driver, tenant, s["customer_id"], s["max_context_items"], database)
    item_ctx = neo4jgraph.read_item_context(driver, tenant, s["customer_id"], {repo: e.service for repo, e in ex.items()}, s["max_context_items"],
                                            database)
    stories, story_gaps = {}, []
    if s["link_issue_keys"]:
        stories = neo4jgraph.read_stories(driver, tenant, s["customer_id"], kf_tenant, sorted(set(domains) | set(mapped)), s["max_context_items"],
                                          database=database)
        chosen = {t[len("issue:"):]: e for (t, e), d in decisions.items() if d.get("kind") == "story" and d.get("decision") == "choose"}
        ignored = {t[len("issue:"):] for (t, e), d in decisions.items() if d.get("kind") == "story" and d.get("decision") == "reject"}
        for key, eid in chosen.items():
            if len(stories.get(key) or []) > 1:
                stories[key] = [x for x in stories[key] if x["entity_id"] == eid] or stories[key]
        for key, refs in sorted((recent_keys or {}).items()):
            found = stories.get(key) or []
            if key in ignored or len(found) == 1:
                continue
            story_gaps.append({"key": key, "analyses": refs, "service": refs[0].get("service") if refs else None,
                               "repo": refs[0].get("repo") if refs else None,
                               "options": [{"entity_id": x["entity_id"], "name": x["name"], "domain": x["domain"]} for x in found]})
    # the places analyses roll up to: the declared ones, and for a service without one the places of its Systems (inferred)
    context_products = {svc: [{k: p.get(k) for k in ("domain", "product_line", "product_line_id", "function", "sub_function", "level", "source",
                                                      "status") if p.get(k) is not None} for p in ps] for svc, ps in products.items()}
    for sg in planned["product_suggestions"]:
        r, _ = kfbridge.resolve_place(catalog, sg["place"])
        if r is not None and sg["service"] not in products:
            context_products.setdefault(sg["service"], []).append(
                {**{k: r[k] for k in ("domain", "product_line", "product_line_id", "level") if k in r},
                 **({"function": r["function"]} if r.get("function") else {}), "source": "inherited", "status": kfbridge.NAME_MATCH,
                 "via": [v["system"] for v in sg["via"]]})

    def node_info(tid: str) -> dict:
        a = g.nodes.get(tid) or {}
        return {k: a.get(k) for k in ("type", "name", "file", "line", "route", "component", "expr")}
    review_items = kfreview.build_items({**planned, "repo_of": {e.service: r for r, e in ex.items()}}, products, story_gaps, hot or set(), node_info)
    return {"customer_id": s["customer_id"], "kf_tenant_id": kf_tenant, "domains": domains, "available_domains": available,
            "domain_mode": "auto" if s["domains"] == "auto" else "restricted", "graph_version": gid, "kf_fingerprint": fp,
            "mirror_restored": restored, "mirror_synced": mirrored != gid, "planned": planned, "summary": kfbridge.summary(planned),
            "written": written, "context": ctx, "items": item_ctx, "stories": stories, "warnings": warnings, "catalog": catalog,
            "products": context_products, "story_gaps": story_gaps, "review_items": review_items}


def kf_bridge_run(store: Store, svc: RepoService, driver, database: Optional[str] = None, reason: str = "manual",
                  ex: Optional[dict] = None) -> dict:
    """One bridge run for a tenant (kf_link), recorded as evidence: the run (links, gaps, fingerprints, the business tree) and the business
    context that analyses pin (docs/KF-BRIDGE.md); then the review queue is brought up to date. One run per tenant at a time: a run that
    finds another in progress raises KfBridgeBusy (overlapping runs would delete each other's links and parts of the mirror)."""
    with store.db.session_lock(f"kf_bridge:{store.tenant_id}") as got:
        if not got:
            raise KfBridgeBusy("a Knowledge Fabric bridge run of this organisation is in progress")
        return _kf_bridge_run(store, svc, driver, database, reason, ex)


def _kf_bridge_run(store: Store, svc: RepoService, driver, database: Optional[str], reason: str, ex: Optional[dict]) -> dict:
    import time
    from .kfontology import BRIDGE_VERSION
    t0 = time.monotonic()
    s = kf_settings(store)
    if not s["enabled"]:
        raise KfBridgeError("the Knowledge Fabric bridge is disabled for this tenant (knowledge_fabric.enabled)")
    cfg = store.effective_config()
    ex = ex if ex is not None else landscape_extracts(svc, store)
    if not ex:
        raise KfBridgeError("no repositories are registered: there is nothing to link")
    g, gid, _ = get_or_build(store, ex, tuple(cfg.strip_prefixes), cfg.test_naming)
    es = EvidenceStore(store.db, store.tenant_id)
    out = kf_link(driver, database, store.tenant_id, ex, g, gid, s, kf_decisions(store),
                  recent_keys=store.recent_issue_keys() if s["link_issue_keys"] else {}, hot=store.recent_services(),
                  scopes=store.kf_repo_scopes())
    if out["mirror_synced"]:
        store.audit("kf_mirror_restored" if out["mirror_restored"] else "neo4j_synced", graph=gid, reason="kf_bridge")
    now = datetime.now(timezone.utc)
    ctx_data = {"customer_id": out["customer_id"], "tenant_id": out["kf_tenant_id"], "fingerprint": out["kf_fingerprint"],
                "pulled_at": now.isoformat(timespec="seconds"), "bridge_version": BRIDGE_VERSION, "graph_version": gid, "domains": out["domains"],
                "services": out["context"], "items": out["items"], "stories": out["stories"], "products": out["products"]}
    planned, written = out["planned"], out["written"]
    items = out["review_items"]
    repo_of = {e.service: r for r, e in sorted(ex.items())}
    run = {"reason": reason, "at": now.isoformat(timespec="seconds"), "customer_id": out["customer_id"], "kf_tenant_id": out["kf_tenant_id"],
           "domains": out["domains"], "domain_mode": out["domain_mode"], "available_domains": out["available_domains"],
           "graph_version": gid, "kf_fingerprint": out["kf_fingerprint"], "bridge_version": BRIDGE_VERSION, "mirror_restored": out["mirror_restored"],
           "summary": out["summary"], "written": {k: v for k, v in written.items() if k != "not_written"}, "not_written": written["not_written"][:200],
           "links": planned["links"][:5000], "links_total": len(planned["links"]), "gaps": {k: v[:500] for k, v in planned["gaps"].items()},
           "rule_proposals": planned["proposals"][:2000], "products": out["products"], "catalog": out["catalog"],
           "service_repos": repo_of,
           "product_suggestions": planned["product_suggestions"][:2000], "link_suggestions": planned["link_suggestions"][:2000],
           "review": {"items": len(items), "by_kind": {k: sum(1 for i in items if i["kind"] == k) for k in sorted({i["kind"] for i in items})}},
           "warnings": out["warnings"]}
    # a run that found exactly what the previous one found records nothing new (hardening plan 4.2): 15-minute polls no longer add
    # several MB of evidence each; the check time is in the audit log
    digest = hashlib.sha256(json.dumps({"run": {k: v for k, v in run.items() if k not in ("reason", "at", "written", "not_written")},
                                        "links": planned["links"], "context": {k: v for k, v in ctx_data.items() if k != "pulled_at"},
                                        "items": items}, sort_keys=True, default=str).encode()).hexdigest()
    last = kf_last_run(store)
    if last and last.get("content_digest") == digest and not out["mirror_synced"]:
        store.audit("kf_bridge_completed", reason=reason, unchanged=True, links=len(planned["links"]), customer=out["customer_id"], graph=gid,
                    fingerprint=out["kf_fingerprint"])
        return {**last, "unchanged": True, "checked_at": now.isoformat(timespec="seconds"),
                "review_sync": {"unchanged": True, "open": sum((kf_status_counts(store) or {}).values())}}
    run["content_digest"] = digest
    with store.db.tx(store.tenant_id) as c:                      # context, run and every link: together or not at all
        ctx_rec = es.put("kf_context", KF_SOURCE, ctx_data, observed_to=now, conn=c)
        run["context_evidence_id"] = ctx_rec["id"]
        run["duration_s"] = round(time.monotonic() - t0, 3)
        rec = es.put("kf_bridge_run", KF_SOURCE, run, observed_to=now, conn=c)
        _store_run_links(c, store.tenant_id, rec["id"], planned["links"], repo_of)
        _prune_runs(c)
    synced = kf_review_sync(store, items, rec["id"], inbox=s["review_inbox"] == "tia_and_kf")
    store.audit("kf_bridge_completed", reason=reason, links=len(planned["links"]), added=written["added"], removed=written["removed"],
                customer=out["customer_id"], graph=gid, fingerprint=out["kf_fingerprint"], review_open=synced["open"])
    return {**run, "run_evidence_id": rec["id"], "review_sync": synced}


KF_RUNS_KEPT = 50


def _store_run_links(c, tenant: str, run_id, links: list, repo_of: dict) -> None:
    """Every link of the run as a row of kf_bridge_links (no 5,000 cap); the previous run's rows go (hardening plan 4.3)."""
    from psycopg.types.json import Jsonb
    c.execute("delete from kf_bridge_links")
    rows = []
    for i, ln in enumerate(links):
        tid = ln["from"].split("|", 1)[-1]
        repo = repo_of.get(ln["service"]) if ln.get("service") else (tid.split(":", 2)[1] if tid.startswith("testcase:") else None)
        rows.append((tenant, run_id, i, ln["from"], tid, ln["rel"], ln["to"], ln["to_label"], ln.get("to_name"), ln.get("domain"), ln["status"],
                     ln.get("source"), ln.get("strategy"), ln.get("service"), repo, Jsonb(ln)))
    with c.cursor() as cur:
        cur.executemany("insert into kf_bridge_links (tenant_id, run_id, seq, from_key, tia_id, rel, to_id, to_label, to_name, domain, status, "
                        "source, strategy, service, repo, link) values (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)", rows)


def _prune_runs(c) -> None:
    """Keep the newest KF_RUNS_KEPT bridge runs and contexts, and every context an analysis pinned (its reproduction reads it)."""
    c.execute("delete from evidence_records where kind = 'kf_bridge_run' and id not in "
              "(select id from evidence_records where kind = 'kf_bridge_run' order by id desc limit %s)", (KF_RUNS_KEPT,))
    c.execute("delete from evidence_records where kind = 'kf_context' and id not in "
              "(select id from evidence_records where kind = 'kf_context' order by id desc limit %s) and id not in "
              "(select (jsonb_array_elements_text(coalesce(data -> 'evidence_ids' -> 'kf_context', '[]'::jsonb)))::bigint "
              " from evidence_snapshots)", (KF_RUNS_KEPT,))


def kf_status_counts(store: Store) -> dict:
    with store.db.tx(store.tenant_id) as c:
        return dict(c.execute("select kind, count(*) from kf_review_items where status in ('open', 'awaiting_second') group by kind").fetchall())


def kf_run_links(store: Store, last: Optional[dict] = None, readable: Optional[set] = None, rels: Optional[tuple] = None,
                 tia_id: Optional[str] = None, limit: int = 5000, offset: int = 0) -> tuple:
    """The latest run's links -> (links with their repository, total): from kf_bridge_links (every link), or, for a run recorded before
    that table existed, from the run record's own list. readable: only links whose code is in these repositories (None: all)."""
    last = last if last is not None else (kf_last_run(store) or {})
    with store.db.tx(store.tenant_id) as c:
        in_table = c.execute("select 1 from kf_bridge_links where run_id = %s limit 1", (last.get("run_evidence_id"),)).fetchone()
    if not in_table:
        rows = []
        for ln in last.get("links") or []:
            repo = kf_link_repo(last, ln)
            if (readable is not None and repo not in readable) or (rels and ln["rel"] not in rels) or \
                    (tia_id and ln["from"].split("|", 1)[-1] != tia_id):
                continue
            rows.append({**ln, "repo": repo})
        return rows[offset: offset + limit], len(rows)
    where, args = ["run_id = %s"], [last.get("run_evidence_id")]
    if readable is not None:
        where.append("repo = any(%s)")
        args.append(sorted(readable))
    if rels:
        where.append("rel = any(%s)")
        args.append(list(rels))
    if tia_id:
        where.append("tia_id = %s")
        args.append(tia_id)
    w = (" where " + " and ".join(where)) if where else ""
    with store.db.tx(store.tenant_id) as c:
        total = c.execute("select count(*) from kf_bridge_links" + w, args).fetchone()[0]
        rows = c.execute("select link, repo from kf_bridge_links" + w + " order by seq limit %s offset %s", (*args, limit, offset)).fetchall()
    return [{**r[0], "repo": r[1]} for r in rows], total


def kf_decisions(store: Store) -> dict:
    """The review decisions, the current one per pair (links, rules, products, stories), from kf_decisions_current (every decision ever
    made counts, not only the newest 20,000 records: hardening plan 2.6). With knowledge_fabric.review_policy two_person a positive decision
    counts only once two different people made it (until then: awaiting_second)."""
    from .kfbridge import POSITIVE_ANY
    _kf_decisions_backfill(store)
    two = kf_settings(store)["review_policy"] == "two_person"
    with store.db.tx(store.tenant_id) as c:
        rows = c.execute("select tia_id, target, kind, decision, approvals, by_actor, at, comment, label, kf_name, rel, place, item_id, expr "
                         "from kf_decisions_current").fetchall()
    out = {}
    for tid, target, kind, dec, approvals, by, at, comment, label, kf_name, rel, place, item_id, expr in rows:
        approvals = list(approvals or [])
        decision = "awaiting_second" if two and dec in POSITIVE_ANY and len(approvals) < 2 else dec
        out[(tid, target)] = {"decision": decision, "by": by, "at": at, "comment": comment, "kind": kind,
                              "label": label or ("Rule" if kind == "rule" else None), "kf_name": kf_name, "rel": rel, "approvals": approvals,
                              **({"place": place} if place else {}), **({"item_id": item_id} if item_id else {}),
                              **({"expr": expr} if expr else {})}
    return out


def _decision_apply(conn, tenant: str, d: dict, record_id) -> None:
    """Fold one kf_link_decision record into kf_decisions_current (same rules as kfbridge.latest_decisions: the newest decision on a pair
    wins; reset and defer leave no decision; repeated positive decisions collect approvals from different people)."""
    from .kfbridge import decision_target
    t, target, kind = decision_target(d)
    if t is None or target is None:
        return
    dec = d.get("decision")
    if dec in ("reset", "defer", None):
        conn.execute("delete from kf_decisions_current where tia_id = %s and target = %s", (t, target))
        return
    cur = conn.execute("select decision, approvals from kf_decisions_current where tia_id = %s and target = %s for update", (t, target)).fetchone()
    approvals = (list(dict.fromkeys(d["approvals"])) if d.get("approvals") else
                 list(dict.fromkeys(((cur[1] or []) if cur and cur[0] == dec else []) + ([d["actor"]] if d.get("actor") else []))))
    from psycopg.types.json import Jsonb
    conn.execute(
        "insert into kf_decisions_current (tenant_id, tia_id, target, kind, decision, approvals, by_actor, at, comment, label, kf_name, rel, "
        "place, item_id, record_id, expr, updated_at) values (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, now()) "
        "on conflict (tenant_id, tia_id, target) do update set kind = excluded.kind, decision = excluded.decision, "
        "approvals = excluded.approvals, by_actor = excluded.by_actor, at = excluded.at, comment = excluded.comment, label = excluded.label, "
        "kf_name = excluded.kf_name, rel = excluded.rel, place = excluded.place, item_id = excluded.item_id, record_id = excluded.record_id, "
        "expr = coalesce(excluded.expr, kf_decisions_current.expr), updated_at = now()",
        (tenant, t, target, kind, dec, Jsonb(approvals), d.get("actor"), d.get("at"), d.get("comment"), d.get("label"),
         d.get("kf_name") or d.get("kf_rule"), d.get("rel"), Jsonb(d["place"]) if d.get("place") else None, d.get("item_id"), record_id,
         d.get("expr")))


def kf_decisions_record(conn, records: list, actor, at, comment, source, ids: list, approvals: Optional[list] = None) -> None:
    """The decision records just written (ids), folded into kf_decisions_current in the same transaction. approvals: the people who approved
    a two-person decision (all of them)."""
    tenant = conn.execute("select current_setting('tia.tenant_id')").fetchone()[0]
    for rec, rid in zip(records, ids):
        _decision_apply(conn, tenant, {**rec, "actor": actor, "at": at, "comment": (comment or "")[:1000] or None, "source": source,
                                       **({"approvals": approvals} if approvals else {})}, rid)


def _kf_decisions_backfill(store: Store) -> None:
    """Once per tenant: fold every existing decision record (oldest first) into kf_decisions_current."""
    with store.db.tx(store.tenant_id) as c:
        if c.execute("select 1 from kf_decisions_backfill").fetchone():
            return
        c.execute("select pg_advisory_xact_lock(hashtextextended(%s, 25))", (store.tenant_id,))
        if c.execute("select 1 from kf_decisions_backfill").fetchone():
            return
        recs = c.execute("select id, data from evidence_records where kind = 'kf_link_decision' "
                         "order by observed_to asc nulls first, id asc").fetchall()
        for rid, data in recs:
            _decision_apply(c, store.tenant_id, data or {}, rid)
        c.execute("insert into kf_decisions_backfill (tenant_id, records) values (%s, %s)", (store.tenant_id, len(recs)))


def kf_decide(store: Store, proposal: dict, decision: str, actor: Optional[str], comment: Optional[str] = None) -> dict:
    """Record a person's decision on a proposed rule pair (POST /api/v1/kf/rule-proposals/{id}): the review item of the pair when the queue
    has it, else directly as evidence. A confirmed pair becomes an ENFORCES link on the next bridge run, a rejected one is not proposed again."""
    if decision not in ("confirm", "reject", "reset"):
        raise ValueError("decision must be confirm, reject or reset")
    from . import kfreview
    iid = kfreview.item_id("rule_pair", proposal["tia_rule"], [proposal["kf_entity_id"]])
    if kf_review_get(store, iid) is not None:
        out = kf_review_decide(store, iid, decision, actor, comment)
        return {**out, "proposal": proposal["id"], "tia_rule": proposal["tia_rule"], "kf_entity_id": proposal["kf_entity_id"],   # the shape this
                "kf_rule": proposal.get("kf_rule"), "decision": decision, "actor": actor,                                         # route always had
                "comment": (comment or "")[:1000] or None, "evidence_id": (out["evidence_ids"] or [None])[0]}
    now = datetime.now(timezone.utc)
    data = {"kind": "rule", "proposal": proposal["id"], "tia_id": proposal["tia_rule"], "tia_rule": proposal["tia_rule"], "expr": proposal.get("expr"),
            "service": proposal.get("service"), "kf_entity_id": proposal["kf_entity_id"], "kf_rule": proposal.get("kf_rule"),
            "kf_name": proposal.get("kf_rule"), "label": "Rule", "rel": "ENFORCES", "domain": proposal.get("domain"),
            "decision": decision, "actor": actor, "comment": (comment or "")[:1000] or None, "at": now.isoformat(timespec="seconds")}
    _kf_decisions_backfill(store)
    with store.db.tx(store.tenant_id) as c:
        rec = EvidenceStore(store.db, store.tenant_id).put("kf_link_decision", KF_SOURCE, data, repo=proposal.get("repo"), observed_to=now,
                                                            conn=c)
        _decision_apply(c, store.tenant_id, data, rec["id"])
    store.audit("kf_rule_link_decided", proposal=proposal["id"], decision=decision, tia_rule=proposal["tia_rule"], kf_rule=proposal.get("kf_rule"),
                actor=actor)
    return {**data, "evidence_id": rec["id"]}


# ---- the review queue (docs/KF-BRIDGE.md section 12) --------------------------------------------------------------------------------
INBOX_KINDS = ("guessed_link", "ambiguous", "suggested_link", "rule_pair", "stale_decision")   # candidates are Knowledge Fabric nodes
_ITEM_COLS = ("item_id", "kind", "status", "priority", "tia_id", "service", "repo", "domain", "product_line_id", "item", "decision",
              "first_seen_run", "last_seen_run", "first_seen_at", "last_seen_at", "deferred_at", "decided_at", "kf_review_id", "kf_sync",
              "kf_sync_error", "kf_sync_at", "updated_at")


def _row(r) -> dict:
    d = dict(zip(_ITEM_COLS, r))
    for k in ("first_seen_at", "last_seen_at", "deferred_at", "decided_at", "kf_sync_at", "updated_at"):
        d[k] = d[k].isoformat(timespec="seconds") if d[k] else None
    return d


def kf_review_sync(store: Store, items: list, run_id, inbox: bool = False) -> dict:
    """Bring the queue up to date with one bridge run: new items are opened, items asked again are refreshed (a deferred or superseded one
    opens again), open items no longer asked are superseded, decided items keep their decision. With the Knowledge Fabric inbox on, a new
    item of a mapped service whose candidates are Knowledge Fabric nodes is queued for Knowledge Fabric's review screen; a superseded one
    that is there is queued to be closed."""
    from psycopg.types.json import Jsonb
    now = datetime.now(timezone.utc)
    counts = {"new": 0, "refreshed": 0, "reopened": 0, "superseded": 0}
    with store.db.tx(store.tenant_id) as c:
        # FOR UPDATE: a decision made while this run syncs waits for it (or this sync sees the decision), so a decided item is never
        # reopened or superseded by a run that read it before the decision (hardening plan 2.4)
        have = {r[0]: {"status": r[1], "kf_review_id": r[2]} for r in c.execute("select item_id, status, kf_review_id from kf_review_items "
                                                                                 "for update")}
        seen = set()
        for it in items:
            iid = it["item_id"]
            seen.add(iid)
            cols = (it["kind"], it["priority"], it["tia_id"], it.get("service"), it.get("repo"), it.get("domain"), it.get("product_line_id"), Jsonb(it))
            if iid in have:
                st = have[iid]["status"]
                new = "open" if st in ("deferred", "superseded") else st
                counts["reopened" if new != st else "refreshed"] += 1
                c.execute("update kf_review_items set kind = %s, priority = %s, tia_id = %s, service = %s, repo = %s, domain = %s, "
                          "product_line_id = %s, item = %s, status = %s, last_seen_run = %s, last_seen_at = %s, updated_at = %s, "
                          "deferred_at = case when %s = 'open' then null else deferred_at end where item_id = %s",
                          (*cols, new, run_id, now, now, new, iid))
            else:
                counts["new"] += 1
                pending = inbox and it["kind"] in INBOX_KINDS and it.get("product_line_id")
                c.execute("insert into kf_review_items (tenant_id, item_id, kind, priority, tia_id, service, repo, domain, product_line_id, item, "
                          "status, first_seen_run, last_seen_run, first_seen_at, last_seen_at, updated_at, kf_sync) "
                          "values (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, 'open', %s, %s, %s, %s, %s, %s)",
                          (store.tenant_id, iid, *cols, run_id, run_id, now, now, now, "pending" if pending else "none"))
        gone = [i for i, h in have.items() if i not in seen and h["status"] in ("open", "deferred", "awaiting_second")]
        for iid in gone:
            counts["superseded"] += 1
            c.execute("update kf_review_items set status = 'superseded', updated_at = %s, "
                      "kf_sync = case when kf_review_id is not null and kf_sync in ('sent', 'error') then 'closing' "
                      "when kf_sync = 'pending' then 'none' else kf_sync end where item_id = %s", (now, iid))
        n_open = c.execute("select count(*) from kf_review_items where status in ('open', 'awaiting_second')").fetchone()[0]
    return {**counts, "open": n_open}


def kf_reviews(store: Store, status: Optional[str] = "open", kind: Optional[str] = None, domain: Optional[str] = None,
               product_line: Optional[str] = None, repo: Optional[str] = None, readable: Optional[set] = None, limit: int = 100,
               offset: int = 0, unscoped_ok: bool = True) -> dict:
    """The queue, filtered (status `all` for every status; product_line matches the id or the name). Items of a repository the caller
    cannot read are left out; items without a repository (an issue key, a decision whose node is gone) are shown."""
    where, args = [], []
    if status and status != "all":
        where.append("status = %s")
        args.append(status)
    for col, v in (("kind", kind), ("domain", domain), ("repo", repo)):
        if v:
            where.append(f"{col} = %s")
            args.append(v)
    if product_line:
        where.append("(product_line_id = %s or product_line_id like %s)")
        args += [product_line, f"%|PRODUCT_LINE:{product_line}"]
    sql = "select " + ", ".join(_ITEM_COLS) + " from kf_review_items" + (" where " + " and ".join(where) if where else "")
    with store.db.tx(store.tenant_id) as c:
        rows = [_row(r) for r in c.execute(sql + " order by (priority = 'high') desc, (status = 'awaiting_second') desc, kind, item_id", args)]
        counts = dict(c.execute("select status, count(*) from kf_review_items group by status").fetchall())
    if readable is not None:                        # an item naming no repository only for a caller who may read every repository
        rows = [kf_item_for(r, readable) for r in rows if (r["repo"] in readable if r["repo"] else unscoped_ok)]
    return {"total": len(rows), "items": rows[offset: offset + limit], "limit": limit, "offset": offset, "by_status": counts}


def kf_item_for(row: dict, readable: Optional[set]) -> dict:
    """A review item as a reader may see it: the analyses an issue-key item lists are only those of readable repositories (hardening
    plan 1.4). readable None = every repository."""
    ev = (row.get("item") or {}).get("evidence") or {}
    if readable is None or not isinstance(ev.get("analyses"), list):
        return row
    kept = [a for a in ev["analyses"] if isinstance(a, dict) and a.get("repo") in readable]
    if len(kept) == len(ev["analyses"]):
        return row
    item = {**row["item"], "evidence": {**ev, "analyses": kept, "analyses_withheld": len(ev["analyses"]) - len(kept)}}
    return {**row, "item": item}


def kf_review_get(store: Store, iid: str) -> Optional[dict]:
    with store.db.tx(store.tenant_id) as c:
        r = c.execute("select " + ", ".join(_ITEM_COLS) + " from kf_review_items where item_id = %s", (iid,)).fetchone()
    return _row(r) if r else None


def kf_review_history(store: Store, iid: str) -> list:
    """Every decision recorded on the item (evidence kf_link_decision), newest first."""
    rows = EvidenceStore(store.db, store.tenant_id)._rows("kind = 'kf_link_decision' and data ->> 'item_id' = %s", (iid,), 1000)
    return [{"evidence_id": r["id"], **r["data"]} for r in rows]


class ReviewConflict(Exception):
    """The item cannot take this decision now: already decided (the first decision wins), or a second approval by the same person."""


def kf_review_decide(store: Store, iid: str, action: str, actor: Optional[str], comment: Optional[str] = None,
                     kf_entity_id: Optional[str] = None, place: Optional[dict] = None, source: str = "tia",
                     can_change_config: bool = True) -> dict:
    """A person's decision on one review item: recorded as evidence (kf_link_decision, append-only) and on the item; applied by the next
    bridge run (relinked when auto_relink is on). With review_policy two_person a positive decision waits for a second, different person;
    a decision that changes the tenant setting (confirm_with_alias, a new product place for a conflict) is saved as a new configuration
    version when it takes effect. source: `tia` (this API) or `kf` (Knowledge Fabric's review screen). Raises LookupError (no such item),
    ReviewConflict, kfreview.ReviewError (an action that does not fit), PermissionError (a configuration change without config_write)."""
    from psycopg.types.json import Jsonb
    from . import kfreview
    s = kf_settings(store)
    now = datetime.now(timezone.utc)
    at = now.isoformat(timespec="seconds")
    with store.db.tx(store.tenant_id) as c:
        r = c.execute("select " + ", ".join(_ITEM_COLS) + " from kf_review_items where item_id = %s for update", (iid,)).fetchone()
        if r is None:
            raise LookupError(iid)
        row = _row(r)
        if action == "reset":
            if row["status"] != "decided":
                raise ReviewConflict(f"only a decided item can be reset (this one is {row['status']})")
        elif row["status"] not in ("open", "deferred", "awaiting_second"):
            prior = row["decision"] or {}
            raise ReviewConflict(f"the item is {row['status']}" + (f": {prior.get('action')} by {prior.get('by')} at {prior.get('at')} "
                                                                    f"(in {prior.get('source', 'tia')}); the first decision wins" if prior else ""))
        item = {**row["item"], "decision": row["decision"]}
        out = kfreview.decide(item, action, kf_entity_id, place)
        if out["config"] and not can_change_config:
            raise PermissionError("this decision changes the tenant setting (an alias or a product place): it needs the config_write permission")
        positive = action in kfreview.POSITIVE and row["item"]["kind"] != "product_conflict"
        status, approvals = "decided", [actor]
        if action == "defer":
            status = "deferred"
        elif action == "reset":
            status = "open"
        elif s["review_policy"] == "two_person" and positive:
            prev = row["decision"] or {}
            same = (row["status"] == "awaiting_second" and prev.get("action") == action and prev.get("kf_entity_id") == kf_entity_id
                    and prev.get("place") == place)
            if same and actor in (prev.get("approvals") or []):
                raise ReviewConflict("the second approval must come from another person (review_policy two_person)")
            if same and str(actor).startswith("kf:") and any(str(a).startswith("kf:") for a in prev.get("approvals") or []):
                # TIA cannot verify Knowledge Fabric's reviewer ids: Knowledge Fabric's screen counts as one approval at most
                raise ReviewConflict("the second approval must come from a person in TIA (review_policy two_person): Knowledge Fabric's "
                                     "review screen counts as one approval")
            approvals = (prev.get("approvals") or []) + [actor] if same else [actor]
            status = "decided" if len(set(approvals)) >= 2 else "awaiting_second"
        decision = None if action == "reset" else {"action": action, "kf_entity_id": kf_entity_id, "place": place, "by": actor, "at": at,
                                                   "comment": (comment or "")[:1000] or None, "approvals": approvals, "source": source,
                                                   "targets": kfreview.targets_of(out["records"]) or (row["decision"] or {}).get("targets") or [],
                                                   **({"config": out["config"]} if out["config"] else {})}
        kf_sync = row["kf_sync"]
        if row["kf_review_id"] and status == "decided":
            kf_sync = "closed" if source == "kf" else "closing"
        c.execute("update kf_review_items set status = %s, decision = %s, decided_at = %s, deferred_at = %s, kf_sync = %s, updated_at = %s "
                  "where item_id = %s", (status, Jsonb(decision) if decision is not None else None, now if status == "decided" else None,
                                         now if status == "deferred" else None, kf_sync, now, iid))
        # in the SAME transaction: every decision record and the configuration change. Either all of it is saved or none of it
        # (hardening plan 2.4: a failure used to leave half the records, a crash a decided item with no record)
        # Under two_person, a first approval is kept on the item only: nothing reaches the bridge until the second, different person
        # approves, and then the records carry both approvals (one source of truth, hardening plan 3.7)
        es = EvidenceStore(store.db, store.tenant_id)
        ids = []
        config_version, cfg_result = None, None
        if status != "awaiting_second":
            final = approvals if positive and status == "decided" else None
            for rec in out["records"]:
                data = {**rec, "actor": actor, "comment": (comment or "")[:1000] or None, "at": at, "source": source,
                        **({"approvals": final} if final else {})}
                ids.append(es.put("kf_link_decision", KF_SOURCE, data, repo=row["repo"], observed_to=now, conn=c)["id"])
            if out["config"] and (status == "decided" or action == "reset"):
                cfg_result = _kf_config_merge(store, out["config"], actor, f"review {iid}: {action}" + (f" ({comment})" if comment else ""), conn=c)
                config_version = cfg_result["version"] if cfg_result and cfg_result["created"] else None
            kf_decisions_record(c, out["records"], actor, at, comment, source, ids, approvals=final)
    if cfg_result and cfg_result["created"]:
        store.audit("tenant_config_changed", version=cfg_result["version"], id=cfg_result["id"], actor=actor,
                    comment=f"review {iid}: {action}", changes=[x["path"] for x in cfg_result["changes"]])
    store.audit("kf_review_decided", item=iid, kind=row["kind"], action=action, status=status, actor=actor, source=source,
                evidence=ids, config_version=config_version)
    return {"item_id": iid, "kind": row["kind"], "action": action, "status": status, "approvals": approvals if status != "open" else [],
            "evidence_ids": ids, "config_version": config_version, "applies": "on the next bridge run" if status == "decided" else None}


def kf_inbox_push(store: Store, client, limit: int = 200) -> dict:
    """Knowledge Fabric's review screen (knowledge_fabric.review_inbox tia_and_kf; tia.kfinbox): send the new items of mapped services, and
    close the ones decided or no longer asked in TIA. A failure is kept on the item (kf_sync error) and retried on the next poll."""
    from . import kfreview
    from .kfinbox import KfInboxError
    s = kf_settings(store)
    last = kf_last_run(store) or {}
    now = datetime.now(timezone.utc)
    counts = {"created": 0, "closed": 0, "errors": 0}
    with store.db.tx(store.tenant_id) as c:
        rows = [_row(r) for r in c.execute("select " + ", ".join(_ITEM_COLS) + " from kf_review_items where kf_sync in ('pending', 'closing', 'error') "
                                           "order by updated_at limit %s", (limit,))]

    def mark(iid, sync, rid=None, err=None):
        with store.db.tx(store.tenant_id) as c:
            c.execute("update kf_review_items set kf_review_id = coalesce(%s, kf_review_id), kf_sync_error = %s, kf_sync_at = %s, "
                      "kf_sync = case when %s = 'sent' and status not in ('open', 'deferred', 'awaiting_second') then 'closing' else %s end "
                      "where item_id = %s", (rid, err, now, sync, sync, iid))
    for row in rows:
        it, iid = row["item"], row["item_id"]
        scope = {"ingestion_batch_id": f"tia-links:{store.tenant_id}:{row['product_line_id']}", "domain_id": it.get("scope_domain"),
                 "product_line_id": row["product_line_id"]}
        try:
            if row["kf_review_id"] is None:
                if row["status"] not in ("open", "deferred", "awaiting_second"):
                    mark(iid, "none")
                    continue
                rid = client.create(kfreview.inbox_payload(it, store.tenant_id, s["customer_id"], last.get("kf_tenant_id"), s["review_inbox_detail"]))
                mark(iid, "sent", rid)
                counts["created"] += 1
            elif row["status"] in ("decided", "superseded"):
                d = row["decision"] or {}
                action = "WITHDRAWN" if row["status"] == "superseded" else kfreview.KF_ACTION.get(d.get("action"), "WITHDRAWN")
                client.close(row["kf_review_id"], scope, {"action": action, "selected_entity_id": d.get("kf_entity_id"),
                                                          "reviewer_id": f"tia:{d.get('by')}", "notes": d.get("comment"), "decided_at": d.get("at")})
                mark(iid, "closed")
                counts["closed"] += 1
            else:
                mark(iid, "sent")
        except KfInboxError as e:
            mark(iid, "error", err=str(e)[:300])
            counts["errors"] += 1
    if any(counts.values()):
        store.audit("kf_inbox_synced", **counts)
    return counts


def kf_inbox_run(store: Store) -> Optional[dict]:
    """The inbox step of a bridge or poll job: nothing unless review_inbox is tia_and_kf and TIA_KF_REVIEW_URL is set. Never raises."""
    from .kfinbox import KfInboxError, KfReviewClient, config_from_env
    s = kf_settings(store)
    cfg = config_from_env()
    if s["review_inbox"] != "tia_and_kf" or cfg is None:
        return None
    try:
        return kf_inbox_push(store, KfReviewClient(cfg["url"], cfg["token"], cfg["private_ok"]))
    except KfInboxError as e:
        store.audit("kf_inbox_failed", reason=str(e)[:300])
        return {"error": str(e)}


def kf_inbox_receive(store: Store, ev: dict) -> dict:
    """A decision made in Knowledge Fabric's review screen (a signed callback, tia.kfinbox.parse_callback): the item's decision, recorded
    with the actor `kf:<reviewer>`. An alias approved there is recorded as a confirmation: the alias itself changes TIA's configuration, so
    only TIA adds it. Raises LookupError (no such item for this tenant and customer), ReviewConflict, kfreview.ReviewError."""
    from . import kfreview
    s = kf_settings(store)
    if s["review_inbox"] != "tia_and_kf":
        raise ReviewConflict("this tenant does not use Knowledge Fabric's review screen (knowledge_fabric.review_inbox is tia)")
    if not s["customer_id"] or ev.get("customer_id") != s["customer_id"]:
        raise LookupError("the decision names another Knowledge Fabric customer")
    with store.db.tx(store.tenant_id) as c:
        c.execute("delete from kf_webhook_events where received_at < now() - interval '7 days'")
        seen = c.execute("select 1 from kf_webhook_events where event_id = %s", (ev["event_id"],)).fetchone()
    row = kf_review_get(store, ev["plan_id"])
    # only an item TIA itself sent to Knowledge Fabric, under the same review id, can be decided there (never product items, which stay
    # in TIA, and never an item TIA did not send)
    if row is None or row["kind"] not in INBOX_KINDS or not row["kf_review_id"] or row["kf_review_id"] != ev["review_id"]:
        raise LookupError(ev["plan_id"])
    if seen:
        return {"item_id": row["item_id"], "kind": row["kind"], "status": row["status"], "already_applied": True,
                "kf_review_id": ev["review_id"], "event_id": ev["event_id"]}
    action, eid = kfreview.kf_to_tia(row["item"], ev["action"], ev.get("selected_entity_id"))
    if action == "confirm_with_alias":
        action, eid = ("confirm", None) if "confirm" in row["item"]["actions"] else ("choose", eid)
    out = kf_review_decide(store, row["item_id"], action, f"kf:{ev['reviewer_id']}", ev.get("notes"), kf_entity_id=eid, source="kf",
                           can_change_config=False)
    with store.db.tx(store.tenant_id) as c:
        c.execute("insert into kf_webhook_events (tenant_id, event_id) values (%s, %s) on conflict do nothing", (store.tenant_id, ev["event_id"]))
    return {**out, "kf_review_id": ev["review_id"], "event_id": ev["event_id"]}


def _kf_config_merge(store: Store, change: dict, actor: Optional[str], comment: str, conn=None):
    """A review decision's change to the knowledge_fabric setting (aliases added or removed, a service's product places replaced), saved as
    a new configuration version. With conn: read and written under the configuration lock in the caller's transaction, so a settings save
    at the same moment is never lost (hardening plan 2.4) -> the put_version result. Without: its own transaction -> the version or None."""
    from . import tenantconfig
    if conn is None:
        with store.db.tx(store.tenant_id) as c:
            r = _kf_config_merge(store, change, actor, comment, conn=c)
        if r["created"]:
            store.audit("tenant_config_changed", version=r["version"], id=r["id"], actor=actor, comment=comment[:500],
                        changes=[x["path"] for x in r["changes"]])
            return r["version"]
        return None
    tenantconfig.lock(conn, store.tenant_id)
    _, stored = tenantconfig.latest_raw(conn, store.tenant_id)
    cfg = dict(stored or {})
    kf = cfg.setdefault("knowledge_fabric", {})
    for setting, entries in change.items():
        cur = dict(kf.get(setting) or {})
        for name, vals in entries.items():
            if setting.endswith("_aliases"):
                if isinstance(vals, dict) and "remove" in vals:          # an undo removes exactly the alias the decision added
                    left = [v for v in (cur.get(name) or []) if v not in vals["remove"]]
                    if left:
                        cur[name] = left
                    else:
                        cur.pop(name, None)
                else:
                    cur[name] = sorted(set(cur.get(name) or []) | set(vals))
            else:
                if vals is None:
                    cur.pop(name, None)
                elif isinstance(vals, dict):                        # places added by a decision, or removed by its undo
                    have = list(cur.get(name) or [])
                    for p in vals.get("add") or []:
                        if p not in have:
                            have.append(p)
                    have = [p for p in have if p not in (vals.get("remove") or [])]
                    if have:
                        cur[name] = have
                    else:
                        cur.pop(name, None)
                else:
                    cur[name] = vals
        kf[setting] = cur
    return store.put_config(cfg, comment[:500], actor, conn=conn)


def kf_last_run(store: Store) -> Optional[dict]:
    rows = EvidenceStore(store.db, store.tenant_id).list("kf_bridge_run", limit=1)
    return {**rows[0]["data"], "run_evidence_id": rows[0]["id"]} if rows else None


def kf_enqueue(queue, tenant: str, kind: str, reason: str, delay_s: float = 0, bucket: Optional[str] = None,
               extra: Optional[dict] = None) -> dict:
    """Queue a bridge job. kf_bridge: newest wins per tenant; kf_poll: one per time bucket, so several workers keep one chain."""
    key = f"{kind}:{tenant}:{bucket or datetime.now(timezone.utc).isoformat(timespec='microseconds')}"
    return queue.enqueue(tenant, kind, {"reason": reason, **(extra or {})}, hashlib.sha256(key.encode()).hexdigest(),
                         group_key=f"{kind}:{tenant}", delay_s=delay_s)


def kf_next_poll(queue, store: Store, failures: int = 0) -> Optional[dict]:
    """Schedule the next poll (one per period bucket). After failures the period doubles each time, up to 4x (hardening plan 2.3)."""
    s = kf_settings(store)
    if not (s["enabled"] and s["auto_relink"] and s["customer_id"]):
        return None
    period = s["poll_minutes"] * 60
    factor = min(4, 2 ** max(0, failures)) if failures else 1
    bucket = f"{int(datetime.now(timezone.utc).timestamp() // period) + factor}"
    return kf_enqueue(queue, store.tenant_id, "kf_poll", "poll", delay_s=period * factor, bucket=bucket,
                      extra={"failures": failures} if failures else None)


def kf_watchdog(db, queue, audit_key: Optional[bytes] = None) -> int:
    """Re-create a missing poll chain (hardening plan 2.3): every tenant that used the bridge, whose bridge and automatic relink are on and
    which is bound to a customer, gets a poll queued when none is queued or running. Run by the worker every 10 minutes. -> polls created."""
    with db.pool.connection() as conn:
        tenants = [str(r[0]) for r in conn.execute(
            "select distinct tenant_id from jobs where kind in ('kf_bridge', 'kf_poll') and created_at > now() - interval '30 days'")]
        busy = {str(r[0]) for r in conn.execute(
            "select distinct tenant_id from jobs where kind in ('kf_bridge', 'kf_poll') and status in ('queued', 'running')")}
        try:                                                       # finished bridge and poll jobs are not kept for ever (plan 4.6)
            with conn.transaction():
                conn.execute("delete from jobs where kind in ('kf_bridge', 'kf_poll') and status in ('succeeded', 'failed', 'cancelled', "
                             "'superseded') and updated_at < now() - interval '30 days'")
        except Exception:                                          # noqa: BLE001 - a role without delete keeps them; never fatal
            pass
    made = 0
    for tid in tenants:
        if tid in busy:
            continue
        try:
            if kf_next_poll(queue, Store(db, tid, audit_key)):
                made += 1
        except Exception:                                          # noqa: BLE001 - one tenant's problem never stops the others
            continue
    return made


# ---- a graph that stays current (docs/plans/CONSUMER-VALUE-PLAN.md part C) ----------------------------------------------------------
SYNC_KINDS = ("repo_sync", "repo_sweep")
SCAN_MAX_ATTEMPTS = 5                # a scan's attempts; an attempt that saved progress does not use one (jobs.py, "Resumable")


def registration_secret(name: str) -> str:
    """The secret a token given at registration is kept under, for the worker that scans the repository in the background."""
    return "repo/" + hashlib.sha256(name.encode()).hexdigest()[:32] + "/token"


def registration_token(secrets, name: str) -> Optional[str]:
    if secrets is None:
        return None
    try:
        return secrets.get_text(registration_secret(name))
    except Exception:                                              # noqa: BLE001 - no stored token: a public repository still works
        return None


def retrying(store: Store, name: str, job, error: str) -> None:
    """A scan job failed and will be tried again: the repository says so instead of "failed" (the last attempt's failure stays)."""
    if job.attempts >= job.max_attempts:
        return
    try:
        r = store.get_repo(name)
        if r is not None and r.scan_status in ("failed", "scanning", "never") and r.analysed_commit is None:
            r.scan_status, r.scan_error = "scanning", f"attempt {job.attempts} failed ({error[:200]}); trying again"
            store.put_repo(r)
    except Exception:                                              # noqa: BLE001 - a status line never stops the retry
        pass
PUSH_DELAY_S = 60                                   # a burst of pushes to one repository is one sync: the newest queued job wins


def sync_enqueue(queue, tenant: str, repo: str, trigger: str, commit: Optional[str] = None, extra: Optional[dict] = None,
                 delay_s: Optional[float] = None) -> dict:
    """Queue a sync + rescan of one repository. Jobs of one repository share a group, so a newer one supersedes a queued older one."""
    stamp = commit or datetime.now(timezone.utc).isoformat(timespec="microseconds")
    key = hashlib.sha256(f"repo_sync:{tenant}:{repo}:{trigger}:{stamp}".encode()).hexdigest()
    return queue.enqueue(tenant, "repo_sync", {"repo": repo, "trigger": trigger, **({"commit": commit} if commit else {}), **(extra or {})},
                         key, group_key=f"repo_sync:{tenant}:{repo}", delay_s=PUSH_DELAY_S if delay_s is None and trigger == "push" else (delay_s or 0),
                         max_attempts=SCAN_MAX_ATTEMPTS)


def poll_once(store: Store, queue, repos: list, token_for, get_for=None) -> dict:
    """One poll of these repositories (WP3.5): a new pull request or a new head queues the analysis a webhook would (same job and group
    key: a head seen by both is analysed once); one no longer open is read again to record merged or closed and its merge commit.
    get_for(where) -> GetJson (tests pass a fake host)."""
    from . import prpoll
    from .graphdb import service as graphsvc
    cfg = store.effective_config()
    out = {"repositories": 0, "queued": [], "closed": [], "errors": []}
    for repo in repos:
        where = prpoll.locate(repo.url, repo.provider)
        if where is None:
            continue
        out["repositories"] += 1
        token = token_for(repo)
        get = get_for(where) if get_for else prpoll.http_get(prpoll.same_host(where))
        try:
            open_prs = prpoll.list_open(where, token, get)
        except Exception as e:                                               # noqa: BLE001 - one host's outage never stops the others
            out["errors"].append({"repo": repo.name, "error": str(e)[:200]})
            continue
        seen = set()
        for x in open_prs:
            seen.add(x["pr"])
            cur = store.get_pull_request(repo.name, x["pr"])
            if cur and cur["state"] != "open":
                continue
            payload = prpoll.job_payload(repo.name, where, x)
            store.upsert_pull_request(repo.name, x["pr"], title=x.get("title"), branch=x.get("head_ref"), target_branch=x["base_ref"],
                                      head_commit=x["head_sha"], draft=x.get("draft"))
            j = queue.enqueue(store.tenant_id, "polled_pull_request", payload, pr_event_job_key(payload, cfg), pr_event_group_key(payload))
            if not j["deduplicated"]:
                out["queued"].append(f"{repo.name}#{x['pr']}")
                graphsvc.change_state(store, repo.name, x["pr"], analysis_status="queued", head_commit=x["head_sha"], title=x.get("title"),
                                      draft=bool(x.get("draft")), target_branch=x["base_ref"], branch=x.get("head_ref"))
        for pr in store.list_pull_requests(state="open", repo=repo.name, limit=1000):
            if pr["number"] in seen:
                continue
            try:
                st = prpoll.state_of(where, token, pr["number"], get)
            except Exception as e:                                           # noqa: BLE001
                if "HTTP 404" in str(e) and not pr.get("latest_analysis"):
                    # the host has no such pull request (an issue's number was asked about) and TIA never analysed it: the record goes
                    graphsvc.change_remove(store, repo.name, pr["number"])
                    store.audit("pull_request_removed", repo=repo.name, pr=pr["number"], reason="the Git host has no such pull request")
                    out.setdefault("removed", []).append(f"{repo.name}#{pr['number']}")
                    continue
                out["errors"].append({"repo": repo.name, "pr": pr["number"], "error": str(e)[:200]})
                continue
            if st["state"] != "open":
                store.upsert_pull_request(repo.name, pr["number"], state=st["state"], merge_commit=st.get("merge_commit"))
                store.audit("pull_request_state", provider=where["provider"], repo=repo.name, pr=pr["number"], state=st["state"],
                            merge_commit=st.get("merge_commit"), source="poller")
                graphsvc.change_state(store, repo.name, pr["number"], state=st["state"], merge_commit=st.get("merge_commit"))
                out["closed"].append(f"{repo.name}#{pr['number']}")
    if out["queued"] or out["closed"]:
        store.audit("pull_requests_polled", queued=len(out["queued"]), closed=len(out["closed"]), errors=len(out["errors"]))
    return out


def poll_next(queue, store: Store) -> Optional[dict]:
    """Schedule the tenant's next pull-request poll (decision D8: every TIA_PR_POLL_SECONDS, on by default; one job per period bucket so
    several workers keep one chain). None when polling is off or no remote repository is registered."""
    from . import prpoll
    if not prpoll.enabled() or not any(r.kind == "remote" for r in store.list_repos()):
        return None
    period = prpoll.interval_s()
    bucket = int(datetime.now(timezone.utc).timestamp() // period) + 1
    key = hashlib.sha256(f"pr_poll:{store.tenant_id}:{bucket}:{period}".encode()).hexdigest()
    return queue.enqueue(store.tenant_id, "pr_poll", {"bucket": bucket}, key,
                         delay_s=max(1.0, bucket * period - datetime.now(timezone.utc).timestamp()))


def recent_webhooks(store: Store, seconds: int) -> set:
    """Repositories whose Git host sent TIA a pull-request webhook within `seconds`: the poller leaves them to their events."""
    try:
        since = (datetime.now(timezone.utc) - timedelta(seconds=int(seconds))).isoformat()
        with store.db.tx(store.tenant_id) as c:
            rows = c.execute("select payload from audit_log where event = 'webhook_accepted' and ts > %s order by seq desc limit 5000",
                             (since,)).fetchall()
    except Exception:                                    # noqa: BLE001 - no audit table access: poll everything
        return set()
    names = set()
    for (payload,) in rows:
        try:
            names.add(json.loads(payload).get("repo"))
        except (ValueError, AttributeError):
            pass
    out = set()
    for r in store.list_repos():
        full = "/".join([p for p in (r.url or "").rstrip("/").removesuffix(".git").split("/") if p][-2:])
        if r.name in names or full in names:
            out.add(r.name)
    return out


def sweep_next(queue, store: Store) -> Optional[dict]:
    """Schedule the organisation's next sweep (configuration scan.schedule_minutes; one job per period bucket, so several workers keep one
    chain). None when the schedule is off or there is nothing to sweep."""
    minutes = store.effective_config().scan_schedule_minutes
    if not minutes or not any(r.kind == "remote" for r in store.list_repos()):
        return None
    period = minutes * 60
    bucket = int(datetime.now(timezone.utc).timestamp() // period) + 1
    key = hashlib.sha256(f"repo_sweep:{store.tenant_id}:{bucket}:{minutes}".encode()).hexdigest()
    # no group: a sweep started by hand must not supersede the scheduled one (the key already makes it one job per period)
    return queue.enqueue(store.tenant_id, "repo_sweep", {"bucket": bucket}, key,
                         delay_s=max(1.0, bucket * period - datetime.now(timezone.utc).timestamp()))


def scan_watchdog(db, queue, audit_key: Optional[bytes] = None) -> int:
    """Start (or re-create) the sweep chain of every active organisation that has a remote repository (sweep_next checks that under the
    organisation's own row-level security). Run by the worker every 10 minutes with the Knowledge Fabric watchdog, so registering a
    repository queues nothing by itself. -> chains created."""
    with db.pool.connection() as conn:
        tenants = [str(r[0]) for r in conn.execute("select * from tia_active_tenants()")]
        busy = {str(r[0]) for r in conn.execute(
            "select distinct tenant_id from jobs where kind = 'repo_sweep' and status in ('queued', 'running')")}
    made = 0
    for tid in tenants:
        try:                                                       # scan records a dead worker left "running" (docs/ADMIN-GUIDE.md 18j)
            Store(db, tid, audit_key).close_interrupted_scans()
        except Exception:                                          # noqa: BLE001
            pass
        if tid in busy:
            continue
        try:
            if sweep_next(queue, Store(db, tid, audit_key)):
                made += 1
        except Exception:                                          # noqa: BLE001 - one tenant's problem never stops the others
            continue
    for tid in tenants:                                            # the pull-request poll chain of every tenant (WP3.5)
        try:
            if poll_next(queue, Store(db, tid, audit_key)):
                made += 1
        except Exception:                                          # noqa: BLE001
            continue
    return made


def sync_repository(svc: RepoService, store: Store, name: str, token: Optional[str], trigger: str) -> dict:
    """Fetch the tracked branch and bring the landscape graph up to date (what POST /repositories/{name}/sync does, as a job)."""
    before = svc.get(name).analysed_commit
    try:
        svc.sync(name, token, trigger=trigger)
    except IngestError as e:
        refresh_landscape(svc, store)                              # records the failed scan: relationships touching it become stale
        raise
    out = refresh_landscape(svc, store)
    after = svc.get(name)
    metrics.REPO_SYNCS.labels(trigger=trigger, outcome="moved" if after.analysed_commit != before else "unchanged").inc()
    return {"repo": name, "commit": after.analysed_commit, "moved": after.analysed_commit != before, "graph_id": out.get("graph_id"),
            "graph_moved": out.get("moved")}


# ---- the Knowledge Fabric section of the web UI (docs/plans/KF-UI-PLAN.md section 7) ------------------------------------------------
KF_JOB_KINDS = ("kf_bridge", "kf_poll")
OVERLAY_RELS = ("REALIZES", "STORES", "ENFORCES", "SAME_AS")


class VersionConflict(Exception):
    """Someone saved the configuration after the version the caller edited."""

    def __init__(self, version: int):
        super().__init__("the configuration changed since you read it: reload and apply your change again")
        self.version = version


def _when(iso: Optional[str]) -> Optional[datetime]:
    try:
        d = datetime.fromisoformat(iso) if iso else None
    except ValueError:
        return None
    return d.replace(tzinfo=timezone.utc) if d and d.tzinfo is None else d


def kf_link_repo(run: dict, ln: dict) -> Optional[str]:
    """The repository a bridge link's code side belongs to: the service's repository, or the one a test case key names."""
    tid = ln["from"].split("|", 1)[-1]
    if ln.get("service"):
        return (run.get("service_repos") or {}).get(ln["service"])
    if tid.startswith("testcase:"):
        return tid.split(":", 2)[1]
    return None


def kf_status(store: Store, queue, all_readable: bool, neo4j_configured: bool) -> dict:
    """GET /api/v1/kf/status: the state of the bridge for the status strip. state: off | never_run | running | failed | connected.
    Counts for every reader; names, warnings and the failure text only for a principal who may read every repository."""
    s = kf_settings(store)
    cfg = store.effective_config()
    last = kf_last_run(store)
    bridge = queue.latest(store.tenant_id, ("kf_bridge",))
    poll = queue.latest(store.tenant_id, ("kf_poll",))
    job = bridge["job"]
    if poll["job"] and poll["job"]["status"] == "running":
        job = poll["job"]
    failure = store.last_audit(("kf_bridge_failed",))
    if job and job["status"] == "failed":                      # the newest failure wins: an audit entry or a failed job
        jf = {"at": job["updated_at"], "reason": job["error"]}
        if failure is None or (_when(jf["at"]) or datetime.min.replace(tzinfo=timezone.utc)) > (_when(failure["at"]) or datetime.min.replace(tzinfo=timezone.utc)):
            failure = jf
    last_at = _when((last or {}).get("at"))
    failed_after = failure is not None and (last_at is None or (_when(failure["at"]) or last_at) > last_at)
    if not s["enabled"]:
        state = "off"
    elif not s["customer_id"]:
        state = "unbound"
    elif job and job["status"] in ("queued", "running") and (job["kind"] == "kf_bridge" or job["status"] == "running"):
        state = "running"
    elif failed_after:
        state = "failed"
    elif last is None:
        state = "never_run"
    else:
        state = "connected"
    with store.db.tx(store.tenant_id) as c:
        review = dict(c.execute("select kind, count(*) from kf_review_items where status in ('open', 'awaiting_second') group by kind").fetchall())
    gaps = {k: len(v or []) for k, v in ((last or {}).get("gaps") or {}).items()}
    settings = s if all_readable else {k: v for k, v in s.items() if not k.endswith("_aliases") and not k.endswith("_products")}
    out = {"state": state, "enabled": s["enabled"], "neo4j_configured": neo4j_configured, "settings": settings,
           "config_version": cfg.version or 0, "to_review": {"total": sum(review.values()), "by_kind": review}, "gaps": gaps,
           "job": job and {k: job[k] for k in ("id", "kind", "status", "created_at", "updated_at")} | {"error": job["error"] if all_readable else None},
           "next_poll_at": poll["next_run_at"] if s["enabled"] and s["auto_relink"] else None, "last_run": None, "last_failure": None,
           "poll_scheduled": bool(poll["next_run_at"]) or bool(job and job["status"] in ("queued", "running")),
           "details_withheld": not all_readable, "binding": s["binding"],
           **({"message": "this organisation is not bound to a Knowledge Fabric customer yet: the operator binds it (python -m tia.tenants "
                          "kf-bind)" + (" - a binding copied from the configuration waits for confirmation" if s["binding"] == "unconfirmed" else "")}
              if s["enabled"] and not s["customer_id"] else {})}
    if last:
        out["last_run"] = {k: last.get(k) for k in ("at", "reason", "duration_s", "customer_id", "kf_tenant_id", "domains", "domain_mode",
                                                     "available_domains", "graph_version", "kf_fingerprint", "bridge_version", "mirror_restored",
                                                     "summary", "written", "links_total", "run_evidence_id", "review")}
        out["last_run"]["warnings"] = (last.get("warnings") or []) if all_readable else len(last.get("warnings") or [])
    if failure and failed_after:
        out["last_failure"] = {"at": failure["at"], "reason": failure.get("reason") if all_readable else None}
    return out


def _overlay_row(ln: dict) -> dict:
    return {"tia_id": ln["from"].split("|", 1)[-1], "rel": ln["rel"], "kf_label": ln["to_label"], "kf_name": ln.get("to_name"),
            "entity_id": ln["to"], "domain": ln.get("domain"), "status": ln["status"], "source": ln.get("source"),
            "strategy": ln.get("strategy"), "repo": ln.get("repo")}


def kf_overlay(store: Store, last: dict, readable: Optional[set], limit: int = 20000) -> dict:
    """GET /api/v1/kf/overlay: the latest run's links as the graph view draws them (tia_id = the graph's node id), only those whose code is
    in a repository the caller may read (every link, not only the first 5,000)."""
    links, total = kf_run_links(store, last, readable, OVERLAY_RELS, limit=limit)
    return {"run_evidence_id": last.get("run_evidence_id"), "at": last.get("at"), "links": [_overlay_row(ln) for ln in links],
            "links_total": total, "truncated": total > len(links)}


def kf_node(store: Store, last: dict, node_id: str, readable: Optional[set]) -> Optional[dict]:
    """GET /api/v1/kf/node: one graph node's links and the business context the run captured for it (the System entry for a service, the
    item entry for a screen, entity, table or rule). None when it has none or its repository is not readable."""
    links = [_overlay_row(ln) for ln in kf_run_links(store, last, readable, OVERLAY_RELS, tia_id=node_id)[0]]
    if not links:
        return None
    ctx = EvidenceStore(store.db, store.tenant_id).get_many([last["context_evidence_id"]]) if last.get("context_evidence_id") else []
    data = (ctx[0]["data"] if ctx else {}) or {}
    eids = {x["entity_id"] for x in links}
    context = []
    if node_id.startswith("svc:"):
        context = [{"kind": "service", **e} for e in (data.get("services") or {}).get(node_id[len("svc:"):]) or [] if e.get("entity_id") in eids]
    else:
        context = [e for items in (data.get("items") or {}).values() for e in items if e.get("tia_id") == node_id and e.get("entity_id") in eids]
    return {"node": node_id, "repo": links[0]["repo"], "at": last.get("at"), "links": links, "context": context,
            "context_at": data.get("pulled_at")}


def kf_settings_patch(store: Store, set_: dict, add_aliases: list, remove_aliases: list, actor: Optional[str], comment: Optional[str],
                      expected_version: Optional[int]) -> dict:
    """PATCH /api/v1/kf/settings: merge a partial change into knowledge_fabric and save it as a new configuration version.
    Raises VersionConflict (the configuration changed since expected_version), ConfigError (invalid)."""
    from .kfsettings import merge
    from .tenantconfig import ConfigError
    from .tenantconfig import ConfigConflict
    cfg = store.effective_config()
    raw = cfg.to_dict()
    new, problems = merge(raw.get("knowledge_fabric") or {}, set_, add_aliases, remove_aliases)
    if problems:
        raise ConfigError(problems)
    raw["knowledge_fabric"] = new
    try:
        r = store.put_config(raw, (comment or "Knowledge Fabric settings")[:500], actor,
                             expected_version=expected_version if expected_version is not None else (cfg.version or 0))
    except ConfigConflict as e:
        raise VersionConflict(e.version)
    if r["created"]:
        store.audit("tenant_config_changed", version=r["version"], id=r["id"], actor=actor, comment=comment, changes=[c["path"] for c in r["changes"]])
        store.audit("kf_settings_changed", version=r["version"], actor=actor, set=sorted(set_ or {}),
                    aliases_added=len(add_aliases or []), aliases_removed=len(remove_aliases or []))
    return {"version": r["version"], "created": r["created"], "changes": r["changes"], "settings": kf_settings(store)}


def kf_unlink(store: Store, driver, database: Optional[str] = None) -> dict:
    """DELETE /api/v1/kf/links: remove this tenant's bridge edges to its Knowledge Fabric customer (turning the bridge off). Knowledge Fabric's
    own nodes and TIA's mirror stay; only the edges TIA wrote go."""
    s = kf_settings(store)
    last = kf_last_run(store) or {}
    customer = s["customer_id"] or last.get("customer_id")
    if not customer:
        raise KfBridgeError("no Knowledge Fabric customer is set and the bridge never ran: there are no links to remove")
    from . import neo4jgraph
    out = neo4jgraph.write_bridge(driver, store.tenant_id, customer, s["kf_tenant_id"] or last.get("kf_tenant_id"), [],
                                  {"tia_graph_version": None, "kf_fingerprint": None}, database)      # no links: every edge of ours goes
    store.audit("kf_links_removed", customer=customer, removed=out["removed"])
    return {"customer_id": customer, "removed": out["removed"]}


def kf_review_measures(store: Store, readable: Optional[set] = None) -> dict:
    """The review measures (docs/plans/KF-PRODUCTS-RETRIEVAL-REVIEW-PLAN.md C.9): open items by kind and age, the time to a decision, the
    share of links confirmed versus guessed in the latest run, and how often people reject links found by name (when that is high, name
    matching is better switched off for the tenant)."""
    now = datetime.now(timezone.utc)
    with store.db.tx(store.tenant_id) as c:
        rows = c.execute("select kind, status, repo, first_seen_at, decided_at, decision from kf_review_items").fetchall()
    rows = [r for r in rows if readable is None or not r[2] or r[2] in readable]
    ages = ("under_1_day", "1_to_7_days", "over_7_days")
    open_by: dict = {}
    for kind, status, _, first, _, _ in rows:
        if status in ("open", "awaiting_second", "deferred"):
            days = (now - first).total_seconds() / 86400 if first else 0
            b = open_by.setdefault(kind, dict.fromkeys(ages, 0))
            b[ages[0] if days < 1 else ages[1] if days <= 7 else ages[2]] += 1
    waits = sorted((d - f).total_seconds() / 3600 for _, s, _, f, d, _ in rows if s == "decided" and f and d)

    def pct(p):
        return round(waits[min(len(waits) - 1, int(p * len(waits)))], 2) if waits else None
    named = [(dec or {}).get("action") for kind, s, _, _, _, dec in rows if kind == "guessed_link" and s == "decided"]
    rejected, confirmed = named.count("reject"), sum(1 for a in named if a in ("confirm", "confirm_with_alias", "choose"))
    rate = round(rejected / (rejected + confirmed), 3) if rejected + confirmed else None
    last = kf_last_run(store) or {}
    by_status: dict = {}
    for ln in kf_run_links(store, last, readable, limit=10 ** 7)[0]:
        by_status[ln["status"]] = by_status.get(ln["status"], 0) + 1
    total = sum(by_status.values())
    guessed = by_status.get("inferred", 0)
    return {"open_by_kind_and_age": open_by, "open_total": sum(sum(v.values()) for v in open_by.values()),
            "hours_to_decision": {"decided": len(waits), "median": pct(0.5), "p90": pct(0.9)},
            "links": {"total": total, "confirmed": total - guessed, "guessed": guessed, "by_status": by_status,
                      "confirmed_share": round((total - guessed) / total, 3) if total else None},
            "name_matches": {"decided": rejected + confirmed, "rejected": rejected, "confirmed": confirmed, "rejection_rate": rate,
                             "advice": ("Most links found by name are rejected: consider switching knowledge_fabric.link_name_matches off "
                                        "for this tenant.") if rate is not None and rate >= 0.5 and rejected + confirmed >= 5 else None},
            "at": now.isoformat(timespec="seconds"), "run_at": last.get("at")}


def kf_decision_list(store: Store, readable: Optional[set], kind: Optional[str] = None, limit: int = 200) -> list:
    """GET /api/v1/kf/decisions: every recorded decision (links, rules, products, stories), newest first, with who, when and why; only those
    whose code is in a readable repository (or that name none)."""
    out = []
    where, args = "kind = 'kf_link_decision'", []
    if kind:
        where += " and coalesce(data ->> 'kind', case when data ? 'tia_rule' then 'rule' else 'link' end) = %s"
        args.append(kind)
    if readable is not None:
        where += " and (repo is null or repo = any(%s))"
        args.append(sorted(readable))
    for r in EvidenceStore(store.db, store.tenant_id)._rows(where, tuple(args), limit):
        d = r.get("data") or {}
        k = d.get("kind") or ("rule" if d.get("tia_rule") else "link")
        out.append({"evidence_id": r["id"], "kind": k, "decision": d.get("decision"), "tia_id": d.get("tia_id") or d.get("tia_rule"),
                    "kf_entity_id": d.get("kf_entity_id"), "kf_name": d.get("kf_name") or d.get("kf_rule"), "label": d.get("label"),
                    "rel": d.get("rel"), "domain": d.get("domain"), "place": d.get("place"), "item_id": d.get("item_id"),
                    "actor": d.get("actor"), "at": d.get("at"), "comment": d.get("comment"), "source": d.get("source", "tia"), "repo": r.get("repo")})
        if len(out) >= limit:
            break
    return out


def kf_scope_migrate(store: Store, repos: list, catalog: dict, dry_run: bool = True, actor: str = "operator") -> dict:
    """Move a tenant from product mapping to ingestion scopes (hardening plan 5.8): each repository's scope from its repository_products
    entry, else the places of its services (service_products). A product line is matched to Knowledge Fabric's business tree by name
    (Knowledge Fabric's normalisation) within its domain and stored by id; anything not matched is reported, never guessed. dry_run: report
    only. -> {"migrated": [...], "unmatched": [...], "unscoped": [...], "already": [...]}."""
    from . import kfidentity as kid
    s = kf_settings(store)
    have = store.kf_repo_scopes()
    repo_of = (kf_last_run(store) or {}).get("service_repos") or {}
    by_name = {(d["domain"], kid.key("ProductLine", p["name"] or "")): p for d in (catalog or {}).get("domains") or []
               for p in d.get("product_lines") or [] if p.get("product_line_id")}
    out = {"migrated": [], "unmatched": [], "unscoped": [], "already": [], "dry_run": dry_run}
    for repo in sorted(repos):
        if (have.get(repo) or {}).get("scope"):
            out["already"].append(repo)
            continue
        places = list(s["repository_products"].get(repo) or [])
        places += [p for sv, ps in s["service_products"].items() if repo_of.get(sv) == repo for p in ps]
        scope, missing = [], []
        for p in places:
            hit = by_name.get((p["domain"], kid.key("ProductLine", p["product_line"])))
            if hit is None:
                missing.append(p)
                continue
            e = {"domain": p["domain"], "product_line_id": hit["product_line_id"], "product_line": hit["name"],
                 **({"function": p["function"]} if p.get("function") else {})}
            if e not in scope:
                scope.append(e)
        if missing:
            out["unmatched"].append({"repo": repo, "places": missing})
        if scope:
            out["migrated"].append({"repo": repo, "scope": scope[:5]})
            if not dry_run:
                store.kf_set_repo_scope(repo, scope[:5], "technology_artifacts", True, actor)
        elif not missing:
            out["unscoped"].append(repo)
    return out
