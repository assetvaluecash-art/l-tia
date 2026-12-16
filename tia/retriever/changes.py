"""Changes: a pull request or commit named in a question -> its live state and its analysis, and the sets the plan's change intents and
cross-PR intents read (docs/plans/RETRIEVER-PLAN.md 5.3, 7.3, 9.4). Every set comes from the stored analysis report: the overlay the plan
writes to Neo4j holds the same facts (plan 5.3 "derived from the report"), so these functions are its reference.
"""
from __future__ import annotations

import statistics
from datetime import datetime
from typing import Optional

from ..graphschema import CONFIDENCE_OF

DEFAULT_READY_S = 60


def _conf(status):
    return CONFIDENCE_OF.get(status or "unknown", "heuristic")


def _ts(s: Optional[str]):
    try:
        return datetime.fromisoformat(str(s).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None


def _expected(jobs: list) -> int:
    """Seconds an analysis of this pull request usually takes: the median of its finished analyses, else a minute."""
    took = []
    for j in jobs:
        a, b = _ts(j.get("created_at")), _ts(j.get("updated_at"))
        if j.get("status") == "succeeded" and a and b:
            took.append(max(int((b - a).total_seconds()), 1))
    return int(statistics.median(took)) if took else DEFAULT_READY_S


def resolve(src, mention: dict, repo_hint: Optional[str]) -> dict:
    """-> {"status": ok | needs_choice | not_tracked | not_found, "change": {...}, "options": [...], "report": report or None}."""
    if mention["kind"] == "commit":
        repos = [repo_hint] if repo_hint else [r["name"] for r in src.repositories()]
        found = []
        for r in repos:
            found += src.find_analyses(r, None, mention["revision"])
        if not found:
            return {"status": "not_found", "change": None, "options": [], "report": None}
        a = found[0]
        rep = src.report(a["analysis_id"])
        ch = rep.get("change") or {}
        info = {"change": f"{ch.get('repository')}@{(ch.get('proposed_revision') or mention['revision'])[:12]}", "kind": "commit",
                "repo": ch.get("repository"), "number": ch.get("pull_request"), "title": None, "state": None,
                "head_commit": ch.get("proposed_revision"), "analysis_id": rep.get("analysis_id"), "analysis_status": _report_status(rep),
                "analysed_head": ch.get("proposed_revision"), "stale_head": False, "analysed_at": rep.get("generated_at"), "failure": None}
        return {"status": "ok", "change": info, "options": [], "report": rep}
    n = mention["number"]
    prs = [p for p in src.pull_requests(repo_hint) if p.get("number") == n]
    if not prs:                                        # analysed directly (POST /impact-analyses with a pull request), not seen by a webhook
        repos = [repo_hint] if repo_hint else [r["name"] for r in src.repositories()]
        for r in repos:
            got = src.find_analyses(r, n, None)
            if got:
                prs.append({"repo": r, "number": n, "state": None, "title": None, "head_commit": got[0].get("proposed_revision"),
                            "latest_analysis": got[0]["analysis_id"]})
    repos = sorted({p["repo"] for p in prs})
    if len(repos) > 1:
        return {"status": "needs_choice", "change": None, "report": None,
                "options": [{"label": f"{r} PR {n}", "value": f"{r}#{n}"} for r in repos]}
    if not prs:
        return {"status": "not_tracked", "change": {"change": f"{repo_hint}#{n}" if repo_hint else f"#{n}", "repo": repo_hint, "number": n},
                "options": [], "report": None}
    pr = prs[0]
    jobs = src.jobs(pr["repo"], n)
    newest = jobs[0] if jobs else None
    aid = pr.get("latest_analysis")
    rep = src.report(aid) if aid else None
    analysed_head = ((rep or {}).get("change") or {}).get("proposed_revision")
    status = _report_status(rep) if rep else "none"
    failure = None
    if newest and newest["status"] in ("queued", "running"):
        status = newest["status"]
    elif newest and newest["status"] == "failed":
        made, failed_at = _ts((rep or {}).get("generated_at")), _ts(newest.get("updated_at"))
        if rep is None or (made and failed_at and failed_at > made):        # the newest attempt failed after the report we have
            status, failure = "failed", newest.get("error") or "the analysis failed"
    if status == "none" and not rep:
        status = "queued" if jobs else "none"
    head = pr.get("head_commit") or (newest or {}).get("head") or analysed_head
    info = {"change": f"{pr['repo']}#{n}", "kind": "pull_request", "repo": pr["repo"], "number": n, "title": pr.get("title"),
            "state": pr.get("state"), "draft": pr.get("draft"), "head_commit": head, "analysis_id": aid, "analysis_status": status,
            "analysed_head": analysed_head, "stale_head": bool(rep and head and analysed_head and not str(head).startswith(str(analysed_head)[:7])
                                                                 and not str(analysed_head).startswith(str(head)[:7])),
            "analysed_at": (rep or {}).get("generated_at"), "failure": failure}
    if status in ("queued", "running"):
        info["expected_ready_s"] = _expected(jobs)
        if rep:
            info["stale_head"] = True
    return {"status": "ok", "change": info, "options": [], "report": rep}


def _report_status(rep: Optional[dict]) -> str:
    if not rep:
        return "none"
    return "failed" if rep.get("status") == "failed" else "done"


# ---- rows from one report ----------------------------------------------------------------------------------------------------------
def _repo_prefixed(name: str, repo: Optional[str]) -> str:
    if not name or not repo:
        return name
    return name if name.startswith(repo + ":") else f"{repo}:{name}"


def _endpoint_bits(name: Optional[str]) -> dict:
    parts = str(name or "").split(" ", 1)
    if len(parts) == 2 and parts[0].upper() in ("GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS") and parts[1].startswith("/"):
        return {"method": parts[0].upper(), "path": parts[1]}
    return {}


def changed_rows(rep: dict, g=None) -> list:
    ch = rep.get("change") or {}
    repo = ch.get("repository")
    rows = []
    for c in ch.get("changed_components") or []:
        nid = _repo_prefixed(c.get("name") or "", repo)
        node = (g.nodes.get(nid) if g is not None else None) or {}
        typ = node.get("type") or {"api_endpoint": "endpoint", "api_schema": "schema", "db_table": "table", "db_column": "column"}.get(
            c.get("type"), c.get("type"))
        row = {"node": nid, "type": typ, "name": node.get("name") or (c.get("detail") if typ == "endpoint" else None) or
               (c.get("name") or "").rsplit("::", 1)[-1].rsplit(":", 1)[-1], "repo": node.get("repo") or repo,
               "service": node.get("service") or ch.get("service"), "file": c.get("file") or node.get("file"), "line": c.get("line") or node.get("line"),
               "change": c.get("change"), "effect": c.get("effect") or ("breaking" if c.get("breaking") else None), "breaking": bool(c.get("breaking")),
               "detail": c.get("detail"), "evidence_status": "source_confirmed", "confidence": "exact", "depth": 0}
        if typ == "endpoint":
            bits = _endpoint_bits(node.get("method") and f"{node.get('method')} {node.get('route') or node.get('path')}") or \
                _endpoint_bits((c.get("detail") or "").replace(" added", "").replace(" removed", ""))
            row.update(method=bits.get("method"), path=bits.get("path"))
            if bits:
                row["name"] = f"{bits['method']} {bits['path']}"
        rows.append(row)
    return rows


def reached_rows(rep: dict) -> list:
    """Entry points first (nearest first), then code with no entry point, each once."""
    ts = rep.get("test_scope") or {}
    rows, seen = [], set()
    for kind, entry in (("entry_points", True), ("code_without_entry_point", False)):
        for e in sorted(ts.get(kind) or [], key=lambda x: (x.get("depth") or 0, x.get("node") or "")):
            if e.get("node") in seen:
                continue
            seen.add(e.get("node"))
            tests = [t.get("name") for t in e.get("tests") or [] if t.get("name")]
            row = {"node": e.get("node"), "type": e.get("type"), "name": e.get("entry_point") or e.get("label") or e.get("node"),
                   "repo": e.get("repo"), "service": e.get("service"), "file": e.get("file"), "line": e.get("line"), "depth": e.get("depth"),
                   "relationship": ((e.get("path_edges") or [{}])[-1] or {}).get("rel"), "evidence_status": e.get("evidence_status"),
                   "confidence": _conf(e.get("evidence_status")), "entry_point": entry, "effect": e.get("change_effect"),
                   "change_effect": e.get("change_effect"), "cross_repository": e.get("cross_repository"), "tests": tests,
                   "tested": bool(tests), "label": e.get("label"),
                   "via": [v.get("name") for v in e.get("via") or []]}
            if e.get("type") == "endpoint":
                row.update(_endpoint_bits(e.get("entry_point")))
                row.setdefault("method", None)
                row.setdefault("path", None)
            rows.append(row)
    return rows


def test_rows(rep: dict, g=None, by_key: Optional[dict] = None) -> list:
    """by_key: {(repo, file, name): test node id} when already known (the graph store reads it with one query instead of a scan)."""
    rec = (rep.get("test_recommendations") or {}).get("tests") or []
    if by_key is None and hasattr(g, "_test_ids"):
        by_key = g._test_ids()
    if by_key is None:
        by_key = {}
        for nid, n in (sorted(g.nodes.items()) if g is not None else ()):     # lowest id first, as the graph store
            if n.get("type") == "test":
                by_key.setdefault((n.get("repo"), n.get("file"), n.get("name")), nid)
    rows = []
    for t in rec:
        nid = by_key.get((t.get("repo"), t.get("file"), t.get("test"))) or f"{t.get('repo')}:{t.get('file')}::{t.get('test')}"
        status = "corroborated" if t.get("priority") == 1 else ("inferred" if t.get("priority") == 3 else "source_confirmed")
        rows.append({"node": nid, "type": "test", "name": t.get("test"), "repo": t.get("repo"),
                     "service": ((g.nodes.get(nid) or {}).get("service") if g is not None else None) or t.get("repo"),
                     "file": t.get("file"), "line": ((g.nodes.get(nid) or {}).get("line") if g is not None else None),
                     "priority": t.get("priority"), "why": "; ".join(t.get("why") or [])[:400], "states": t.get("states"),
                     "last_result": t.get("last_result"), "evidence_status": status, "confidence": _conf(status)})
    return sorted(rows, key=lambda r: (r["priority"] or 9, r["repo"] or "", r["file"] or "", r["name"] or ""))


def service_rows(rep: dict, owners: dict, include_own: bool) -> list:
    own = (rep.get("change") or {}).get("service")
    groups: dict = {}
    for r in reached_rows(rep):
        s = r.get("service")
        if not s or (s == own and not include_own):
            continue
        gr = groups.setdefault(s, {"node": f"service:{s}", "type": "service", "name": s, "repo": r.get("repo"), "service": s, "file": None,
                                   "line": None, "entry_points": 0, "functions": 0, "breaking": False, "owner": owners.get(s),
                                   "evidence_status": r.get("evidence_status"), "confidence": r.get("confidence"), "depth": r.get("depth")})
        gr["entry_points" if r["entry_point"] else "functions"] += 1
        gr["breaking"] = gr["breaking"] or r.get("effect") == "breaking"
    if include_own and own and own not in groups:
        groups[own] = {"node": f"service:{own}", "type": "service", "name": own, "repo": (rep.get("change") or {}).get("repository"),
                       "service": own, "file": None, "line": None, "entry_points": 0, "functions": 0, "breaking": False,
                       "owner": owners.get(own), "evidence_status": "source_confirmed", "confidence": "exact", "depth": 0, "changed_here": True}
    return sorted(groups.values(), key=lambda x: (not x.get("changed_here"), -(x["entry_points"] + x["functions"]), x["name"]))


def business_rows(rep: dict) -> list:
    sec = rep.get("business_impact") or {}
    rows = []
    for key, kind in (("user_stories", "story"), ("requirements", "requirement"), ("test_cases", "test case"), ("systems", "system")):
        for it in sec.get(key) or []:
            if isinstance(it, dict):
                rows.append({"kind": kind, "entity_id": it.get("entity_id") or it.get("key") or it.get("id"),
                             "name": it.get("name") or it.get("title") or it.get("key") or it.get("id"), "domain": it.get("domain"),
                             "via": it.get("service") or it.get("system")})
    return rows


def why_path(rep: dict, node: str, g=None) -> Optional[dict]:
    """The path the report recorded from the change to `node` -> {"hops", "steps"} or None."""
    ts = rep.get("test_scope") or {}
    for e in list(ts.get("entry_points") or []) + list(ts.get("code_without_entry_point") or []) + list(rep.get("findings") or []):
        p = e.get("path") or []
        ids = [x.get("node") or x.get("id") for x in p if isinstance(x, dict)]
        if node in ids:
            cut = ids.index(node) + 1
            hops = [{"node": x.get("node") or x.get("id"), "type": x.get("type"), "name": _hop_name(x, g),
                     "repo": x.get("repo"), "service": ((g.nodes.get(x.get("node") or x.get("id")) or {}).get("service") if g is not None else None),
                     "file": x.get("file"), "line": x.get("line")} for x in p[:cut]]
            edges = (e.get("path_edges") or [])[:cut - 1]
            steps = [{"rel": x.get("rel"), "evidence_status": x.get("status"), "confidence": _conf(x.get("status")), "file": None, "line": None}
                     for x in edges]
            if len(steps) == len(hops) - 1:
                return {"hops": hops, "steps": steps}
    return None


def _hop_name(x: dict, g) -> str:
    nid = x.get("node") or x.get("id") or ""
    if g is not None and nid in g.nodes:
        from .graphops import label
        return label(g, nid)
    tail = nid.split(":", 1)[-1]
    return tail.rsplit("::", 1)[-1] if "::" in tail else tail


# ---- several changes (9.4) ------------------------------------------------------------------------------------------------------
def rows_of(rep: dict, g=None) -> dict:
    """The rows the cross-PR functions read, from one report (the graph store's overlay holds the same rows: tia.graphdb.overlay)."""
    return {"changed": changed_rows(rep, g), "reached": reached_rows(rep), "tests": test_rows(rep, g)}


def sets_from_rows(rs: dict) -> dict:
    reached, changed = rs.get("reached") or [], rs.get("changed") or []
    data_types = ("table", "column", "entity", "topic")
    return {"changed": {r["node"]: r for r in changed},
            "entry_points": {r["node"]: r for r in reached if r["entry_point"]},
            "functions": {r["node"]: r for r in reached if not r["entry_point"] and r.get("type") == "function"},
            "data": {r["node"]: r for r in reached + changed if r.get("type") in data_types},
            "tests": {r["node"]: r for r in rs.get("tests") or []},
            "services": {r["service"]: {"node": f"service:{r['service']}", "type": "service", "name": r["service"], "service": r["service"]}
                         for r in reached + changed if r.get("service")}}


def sets_of(rep: dict, g=None) -> dict:
    return sets_from_rows(rows_of(rep, g))


def _member(r: dict) -> dict:
    return {k: r.get(k) for k in ("node", "type", "name", "service")}


def compare_rows(items: list, rowsets: list) -> dict:
    sets = [sets_from_rows(r) for r in rowsets]
    out = {}
    for name in ("changed", "entry_points", "functions", "data", "tests", "services"):
        keys = [set(s[name]) for s in sets]
        every = set.intersection(*keys) if keys else set()
        anyk = set.union(*keys) if keys else set()
        rows_by = {}
        for s in sets:
            rows_by.update(s[name])
        some = sorted(k for k in anyk - every if sum(k in x for x in keys) > 1)
        out[name] = {"in_all": [_member(rows_by[k]) for k in sorted(every)],
                     "in_some": [{"member": _member(rows_by[k]), "in": [items[i] for i, x in enumerate(keys) if k in x]} for k in some]
                     if len(items) > 2 else [],
                     "only": {items[i]: [_member(rows_by[k]) for k in sorted(x - set().union(*(keys[:i] + keys[i + 1:])))]
                              for i, x in enumerate(keys)}}
    return out


def compare(items: list, reps: list, g=None) -> dict:
    return compare_rows(items, [rows_of(r, g) for r in reps])


def conflicts_rows(items: list, rowsets: list) -> list:
    by_node: dict = {}
    for item, rs in zip(items, rowsets):
        for r in rs.get("changed") or []:
            by_node.setdefault(r["node"], {"row": r, "by": []})["by"].append(
                {"change": item, "how": "adds" if r.get("change") in ("added", "endpoint_added", "table_added") else "changes",
                 "detail": r.get("change"), "effect": r.get("effect")})
    rows = []
    for nid, x in sorted(by_node.items()):
        if len({b["change"] for b in x["by"]}) > 1:
            r = x["row"]
            rows.append({"node": nid, "type": r.get("type"), "name": r.get("name"), "repo": r.get("repo"), "service": r.get("service"),
                         "file": r.get("file"), "line": r.get("line"), "by_change": x["by"], "evidence_status": "source_confirmed",
                         "confidence": "exact"})
    return rows


def conflicts(items: list, reps: list, g=None) -> list:
    return conflicts_rows(items, [rows_of(r, g) for r in reps])


def combined_tests_rows(items: list, rowsets: list, mode: str = "union") -> list:
    acc: dict = {}
    for item, rs in zip(items, rowsets):
        for r in rs.get("tests") or []:
            cur = acc.setdefault(r["node"], {**r, "changes": []})
            cur["changes"].append(item)
            if (r.get("priority") or 9) < (cur.get("priority") or 9):
                cur.update(priority=r["priority"], why=r["why"], evidence_status=r["evidence_status"], confidence=r["confidence"])
    rows = list(acc.values())
    if mode == "intersection":
        rows = [r for r in rows if len(set(r["changes"])) == len(items)]
    return sorted(rows, key=lambda r: (r["priority"] or 9, r["repo"] or "", r["file"] or "", r["name"] or ""))


def combined_tests(items: list, reps: list, g=None, mode: str = "union") -> list:
    return combined_tests_rows(items, [rows_of(r, g) for r in reps], mode)
