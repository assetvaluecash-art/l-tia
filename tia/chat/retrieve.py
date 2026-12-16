"""Asking TIA, one lane per kind of question. Every function returns a `Found`: answers (unsorted or already in TIA's own order),
totals, and the limits and notes that must travel with them. Facts come from TIA only; nothing is added here.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Optional

from .rank import score_rows
from .resolve import Candidate
from .settings import Settings
from .client import TiaError

MAX_ROWS = 500                                       # rows kept per answer: paged, shown in full or exported (CONSUMER-VALUE-PLAN A.4)
ROWS_OF = {"consumers": ("consumers",), "dependencies": ("dependencies",), "tests": ("tests",), "covers": ("attached_to", "also_exercises")}
KF_INTENT = {"tests": "regression_scope", "coverage": "test_coverage"}        # how a question about a change is put to POST /query/tia


@dataclass
class Found:
    answers: list = field(default_factory=list)
    totals: list = field(default_factory=list)       # one entry per component or report: what TIA counted in all
    limits: list = field(default_factory=list)
    notes: list = field(default_factory=list)
    ranked: bool = False                             # True: already in the order to show (TIA's own ranking)

    def add_limits(self, items) -> None:
        for x in items or []:
            if x and x not in self.limits:
                self.limits.append(x)


def _component(cand: Candidate, answer: Optional[dict] = None) -> dict:
    c = (answer or {}).get("component") or {}
    e = cand.entry
    return {"node": c.get("node") or e.id, "name": c.get("name") or e.label, "type": c.get("type") or e.type,
            "service": c.get("service") if c else e.service, "repo": c.get("repo") or e.repo, "file": c.get("file") or e.file,
            "line": c.get("line") or e.line}


def graph_question(client, intent: str, cand: Candidate, repository: Optional[str], limit: int) -> Optional[dict]:
    """TIA's answer for one component, asked by node id (exact); a view id TIA does not accept is retried by name. None when TIA
    does not know it under either."""
    for name in dict.fromkeys((cand.entry.id, cand.entry.label, cand.entry.qualname)):
        r = client.graph_query(intent, name, repository, limit)
        if r.get("status") == "ok":
            return r
    return None


_SAME_TYPE = {"endpoint": ("endpoint", "listener")}


def component_rows(client, intent: str, cands: list, settings: Settings, repository: Optional[str] = None,
                   focus: Optional[str] = None, only_type: Optional[str] = None) -> Found:
    """The four graph questions: one GET /api/v1/graph/query per resolved component, rows scored for ranking.
    only_type: the kind of row the question asked for ("which endpoints call ..."); the other rows are counted, not shown."""
    out = Found()
    for cand in cands:
        r = graph_question(client, intent, cand, repository, settings.row_limit)
        if r is None:
            out.notes.append(f"TIA's graph query does not know {cand.entry.label} ({cand.entry.id}): it is in the graph view but cannot "
                             "be asked about.")
            continue
        comp = _component(cand, r)
        rows = [row for key in ROWS_OF[intent] for row in (r.get("results") or {}).get(key) or []]
        if intent == "consumers":                   # which users have a test of their own (planner filter "untested", A.8)
            tested = {str(t.get("covers"))[len("through "):] for t in (r.get("results") or {}).get("tests") or []
                      if str(t.get("covers") or "").startswith("through ")}
            rows = [{**row, "tests_attached": row.get("name") in tested} for row in rows]
        if only_type:
            kept = [row for row in rows if row.get("type") in _SAME_TYPE.get(only_type, (only_type,))]
            if kept:
                if len(kept) < len(rows):
                    out.notes.append(f"Only rows of the kind asked for ({only_type}) are shown for {comp['name']}: {len(kept)} of {len(rows)}.")
                rows = kept
            elif rows:
                out.notes.append(f"None of the {len(rows)} rows for {comp['name']} is of the kind asked for ({only_type}): all kinds are shown.")
        out.answers += score_rows(intent, cand.score, rows, comp, settings, focus)
        out.totals.append({"component": comp["name"], "node": comp["node"], **(r.get("summary") or {})})
        out.add_limits(r.get("limits"))
    return out


# ---- flows ------------------------------------------------------------------------------------------------------------------------
def _declared_routes(client, index, repository: Optional[str]) -> dict:
    """{endpoint node id: the route as declared ("DELETE /jobs/{job_id}")}. The graph view shows routes without parameter names
    and GET /graph/flows wants them as declared, so the full list is read once per graph version."""
    key = ("declared_routes", repository or "")
    if key not in index.cache:
        index.cache[key] = {f["node"]: f["entry_point"] for f in client.flows(repos=repository).get("flows") or []}
    return index.cache[key]


def _flow_of(client, index, entry, repository: Optional[str]) -> Optional[tuple]:
    """-> (flow, text) of one endpoint node, or None."""
    def ask(name: str) -> Optional[tuple]:
        try:
            r = client.flows(endpoint=name, repos=repository)
        except TiaError as e:
            if e.status != 404:
                raise
            return None
        for flow, text in zip(r.get("flows") or [], r.get("text") or []):
            if flow.get("node") == entry.id:
                return flow, text
        return None

    got = ask(entry.label)                         # right when the route has no parameter
    if got is None:
        declared = _declared_routes(client, index, repository).get(entry.id)
        if declared and declared != entry.label:
            got = ask(declared)
    return got


def flows(client, index, cands: list, settings: Settings, repository: Optional[str] = None) -> Found:
    """What each resolved entry point runs. A resolved component that is not an entry point is answered through the entry points that
    reach it (TIA's `consumers`), and the answer says so."""
    out = Found()
    targets = []                                   # (entry, match score, why)
    for cand in cands:
        if cand.entry.type in ("endpoint", "listener"):
            targets.append((cand.entry, cand.score, f"the flow of {cand.entry.label}"))
            continue
        r = graph_question(client, "consumers", cand, repository, settings.row_limit)
        eps = [x for x in ((r or {}).get("results") or {}).get("entry_points") or [] if x.get("node") in index.by_id]
        if not eps:
            out.notes.append(f"{cand.entry.label} is not an entry point and TIA knows no entry point that reaches it: there is no flow to show.")
            continue
        out.notes.append(f"{cand.entry.label} is not an entry point: a flow starts at one. {len(eps)} entry point(s) reach it; the "
                         f"closest {min(len(eps), settings.max_resolved)} are shown.")
        out.add_limits(r.get("limits"))
        for x in sorted(eps, key=lambda x: (x.get("depth") or 1, x["node"]))[:settings.max_resolved]:
            targets.append((index.by_id[x["node"]], cand.score / max(int(x.get("depth") or 1), 1),
                            f"an entry point that reaches {cand.entry.label} in {x.get('depth')} step(s)"))
    seen = set()
    for entry, score, reason in targets:
        if entry.id in seen:
            continue
        seen.add(entry.id)
        got = _flow_of(client, index, entry, repository)
        if got is None:
            out.notes.append(f"TIA has no analysed flow for {entry.label}.")
            continue
        flow, text = got
        lines = text.splitlines()
        shown = lines[:settings.flow_lines]
        out.answers.append({"score": round(score, 4), "parts": {"match": round(score, 3)}, "name": flow.get("entry_point") or entry.label,
                            "type": entry.type, "node": entry.id, "repo": entry.repo, "service": entry.service, "file": flow.get("file"),
                            "line": flow.get("line"), "text": shown, "lines_total": len(lines), "why": reason,
                            **({"text_all": lines} if len(lines) > len(shown) else {})})
        out.totals.append({"component": flow.get("entry_point") or entry.label, "node": entry.id, "lines": len(lines)})
        if len(lines) > len(shown):
            out.notes.append(f"The flow of {flow.get('entry_point')} has {len(lines)} steps; the first {len(shown)} are shown. Ask \"show the whole flow\" for all of them.")
        if flow.get("truncated"):
            out.add_limits([f"TIA cut the flow of {flow.get('entry_point')} at its depth limit: deeper calls are not listed."])
        out.add_limits([flow.get("note")])
    return out


# ---- coverage ---------------------------------------------------------------------------------------------------------------------
_ASPECT_SCORE = {"missing": 1.0, "partial": 0.5, "covered": 0.0}


def coverage(client, cands: list, settings: Settings, repository: Optional[str] = None, only_api: bool = False) -> Optional[Found]:
    """Technical coverage. With resolved entry points: their aspects, the missing ones first. With none: the entry points with the
    largest gaps (only_api: API endpoints, without pages). None when a component was resolved but none of them is an entry point
    (coverage is kept per entry point)."""
    cov = client.coverage(repository)
    out = Found()
    out.add_limits([cov.get("basis")])
    eps = cov.get("entry_points") or []
    if only_api and not cands:
        pages = sum(1 for e in eps if e.get("kind") != "api")
        eps = [e for e in eps if e.get("kind") == "api"]
        if pages:
            out.notes.append(f"The question asks about endpoints: {pages} page(s) are left out of the list (the totals count them).")
    s = cov.get("summary") or {}
    if cands:
        by_node = {e.get("node"): e for e in eps}
        hits = [(c, by_node[c.entry.id]) for c in cands if c.entry.id in by_node]
        if not hits:
            return None
        for cand, ep in hits:
            for a in ep.get("aspects") or []:
                gap = _ASPECT_SCORE.get(a.get("status"), 0.0)
                tests = [t.get("name") for t in a.get("covered_by") or [] if t.get("name")]
                out.answers.append({
                    "score": round(0.5 * cand.score + 0.5 * gap, 4), "parts": {"match": round(cand.score, 3), "gap": gap},
                    "name": a.get("title"), "type": f"aspect:{a.get('kind')}", "node": a.get("id"), "repo": ep.get("repo"),
                    "file": ep.get("file"), "status": a.get("status"), "covered_by": tests, "component": ep.get("entry_point"),
                    "component_node": ep.get("node"),
                    "why": (f"{a.get('status')} aspect of {ep.get('entry_point')}" + (f", addressed by {', '.join(tests[:3])}" if tests else ""))})
            out.totals.append({"component": ep.get("entry_point"), "node": ep.get("node"),
                               **{k: ep.get(k) for k in ("covered", "partial", "missing", "total", "percent")}})
        return out
    most = max((e.get("missing") or 0 for e in eps), default=0) or 1
    for ep in eps:
        total, missing = ep.get("total") or 0, ep.get("missing") or 0
        if not total:
            continue
        share, size = missing / total, missing / most
        out.answers.append({
            "score": round(0.5 * share + 0.5 * size, 4), "parts": {"gap_share": round(share, 3), "gap_size": round(size, 3)},
            "name": ep.get("entry_point"), "type": "endpoint" if ep.get("kind") == "api" else ep.get("kind"), "node": ep.get("node"),
            "repo": ep.get("repo"), "service": ep.get("service"), "file": ep.get("file"),
            **{k: ep.get(k) for k in ("covered", "partial", "missing", "total", "percent")},
            "why": f"{missing} of {total} technical aspect(s) have no test ({ep.get('percent')}% covered)"})
    out.totals.append({"component": "all entry points", **{k: s.get(k) for k in ("entry_points", "aspects", "covered", "partial", "missing",
                                                                              "percent", "automated_tests", "written_tests")}})
    return out


# ---- hotspots ---------------------------------------------------------------------------------------------------------------------
def hotspots(client, settings: Settings) -> Found:
    """The components the most entry points depend on (TIA's shared components: confirmed relationships only)."""
    sc = client.shared_components(limit=MAX_ROWS)
    out = Found()
    out.add_limits([sc.get("basis")])
    rows = sc.get("shared_components") or []
    most = max((r.get("entry_points") or 0 for r in rows), default=0) or 1
    for r in rows:
        n = r.get("entry_points") or 0
        users = [u.get("entry_point") for u in r.get("used_by") or [] if u.get("entry_point")]
        more = f" (+{len(users) - 4} more)" if len(users) > 4 else ""
        out.answers.append({"score": round(n / most, 4), "parts": {"reach": round(n / most, 3)}, "name": r.get("name"), "type": r.get("type"),
                            "node": r.get("node"), "repo": r.get("repo"), "service": r.get("service"), "file": r.get("file"),
                            "line": r.get("line"), "entry_points": n, "services": r.get("services"), "evidence_status": "confirmed",
                            "why": f"{n} entry point(s) depend on it: {', '.join(users[:4])}{more}"})
    out.totals.append({"component": "the whole landscape", "shared_components": len(rows), "rule_gaps": len(sc.get("rule_gaps") or [])})
    if sc.get("withheld"):
        out.notes.append(f"{sc['withheld']} shared component(s) are in repositories you cannot read and are not shown.")
    if len(rows) >= MAX_ROWS:
        out.add_limits([f"Only the first {len(rows)} shared components were read from TIA."])
    return out


# ---- a named change: its finished report (CONSUMER-VALUE-PLAN A.7) ----------------------------------------------------------------------
SEVERITY_ORDER = {"critical": 0, "high": 1, "medium": 2, "low": 3, "unknown": 4}
EFFECT_WORDS = {"breaking": "breaking", "behaviour_change": "behaviour change", "compatible_change": "compatible change",
                "no_functional_change": "no functional change", "unknown": "unknown effect"}
STATUS_WORDS = {"complete": "complete", "complete_with_gaps": "finished with gaps", "partial": "incomplete", "failed": "failed",
                "running": "still running"}
_ASPECTS = (
    ("unknowns", re.compile(r"\bnot (?:fully |been )?(?:checked|verified|analy[sz]ed)\b|\bcould ?n[o']t\b|\bunknowns?\b"
                            r"|\bgaps?\b|\blimits?\b|\bblind spots?\b|\bconfidence\b")),
    ("tests", re.compile(r"\bre-?run\b|\bre-?test\b|\bregression\b|\btest ?cases?\b|\btests?\b|\bwhat (?:should|do|must|shall) (?:i|we) test\b")),
    ("entry_points", re.compile(r"\bendpoints?\b|\bentry ?points?\b|\bapis?\b|\bpages?\b|\bscreens?\b|\broutes?\b")),
    ("business", re.compile(r"\bbusiness\b|\bsystems?\b|\buser stor(?:y|ies)\b|\bstor(?:y|ies)\b|\brequirements?\b|\bproducts?\b"
                            r"|\bcapabilit(?:y|ies)\b|\bprocess(?:es)?\b")),
)


def change_aspect(question: str) -> Optional[str]:
    """What is asked about a change: tests (to rerun), entry_points, business, unknowns; None = its findings."""
    q = " ".join(str(question or "").lower().split())
    # "which endpoints ... have no tests": entry points, filtered (the planner's `untested`), not the tests to rerun
    if dict(_ASPECTS)["entry_points"].search(q) and re.search(r"\b(?:no|without|missing|not) (?:any )?(?:tests?|tested|covered)\b|\buntested\b", q):
        return "entry_points"
    for name, rx in _ASPECTS:
        if rx.search(q):
            return name
    return None


def _short(node: Optional[str]) -> str:
    n = str(node or "")
    return n.split("::", 1)[1] if "::" in n else n.split(":", 1)[-1]


_NAMED = ("function", "endpoint", "listener", "page", "entity", "table", "topic", "schema")


def _named(f: dict) -> str:
    """A finding in words: the function, endpoint or data it is about (a call site is named by the function that makes the call)."""
    node = f.get("node")
    if (f.get("node_type") or "") in _NAMED:
        return _short(node)
    if f.get("node_type") == "callsite":                  # the consumer's call (its function is not on the impact path)
        return f"call at {_short(node)}"
    for p in reversed(f.get("path") or []):
        if p.get("type") in _NAMED and p.get("repo") == f.get("repository"):
            where = f" (call at {_short(node)})" if f.get("node_type") == "callsite" else ""
            return _short(p.get("node")) + where
    return _short(node)


def _last_file(path: list) -> tuple:
    for p in reversed(path or []):
        if p.get("file"):
            return p["file"], p.get("line")
    return None, None


def change(client, question: str, analyses: list, aspect_: Optional[str], settings: Settings) -> Found:
    """The newest analysis the question's identifiers (or the conversation) name, read from its finished report as the caller may see it:
    findings in words (default), the tests to rerun, the entry points to test, the business impact, or what could not be fully checked."""
    out = Found(ranked=True)
    an = analyses[0]
    aid = an["analysis_id"]
    rep = client.report(aid)
    ch = rep.get("change") or {}
    status = rep.get("status") or an.get("status")
    total = {"component": aid, "analysis_id": aid, "repository": ch.get("repository") or an.get("repository"), "status": status,
             "status_words": STATUS_WORDS.get(status, status), "pull_request": ch.get("pull_request") or an.get("pull_request"),
             "revision": (ch.get("proposed_revision") or an.get("proposed_revision") or "")[:12] or None, "aspect": aspect_ or "findings",
             "findings": (rep.get("summary") or {}).get("findings", len(rep.get("findings") or [])),
             "need_attention": (rep.get("summary") or {}).get("material_findings", 0)}
    unknowns = rep.get("unknowns") or []
    out.add_limits([u.get("reason") for u in unknowns if u.get("affects_confidence")][:5])
    if aspect_ == "tests":
        _change_tests(rep, out, total)
    elif aspect_ == "entry_points":
        for e in (rep.get("test_scope") or {}).get("entry_points") or []:
            out.answers.append({"name": e.get("entry_point"), "type": f"entry point, {EFFECT_WORDS.get(e.get('change_effect'), e.get('change_effect'))}",
                                "node": e.get("node"), "repo": e.get("repo"), "file": e.get("file"), "line": e.get("line"),
                                "evidence_status": e.get("evidence_status"), "why": e.get("why"),
                                "tests": [t.get("name") for t in e.get("tests") or []][:10]})
        total["entry_points"] = len(out.answers)
    elif aspect_ == "business":
        _change_business(rep, out, total)
    elif aspect_ == "unknowns":
        for u in sorted(unknowns, key=lambda u: (not u.get("affects_confidence"), u.get("area") or "")):
            out.answers.append({"name": str(u.get("area") or "").replace("_", " "), "repo": None, "node": None,
                                "type": "limits this report" if u.get("affects_confidence") else "for information", "why": u.get("reason")})
        out.limits = []
        total["unknowns"] = len(out.answers)
    else:
        fs = sorted(rep.get("findings") or [], key=lambda f: (not f.get("material"), SEVERITY_ORDER.get(f.get("severity"), 9), f.get("depth") or 0))
        for f in fs:
            file, line = _last_file(f.get("path"))
            reason = str(f.get("reason") or "").split(". Change:")[0]
            out.answers.append({"name": f"{f.get('component')}: {_named(f)}", "type": f"{f.get('severity')} finding",
                                "node": f.get("node"), "repo": f.get("repository"), "file": file, "line": line, "severity": f.get("severity"),
                                "need_attention": bool(f.get("material")), "evidence_status": f.get("evidence_status"), "why": reason,
                                "tests": [t.get("name") for t in f.get("tests") or []][:10]})
        withheld = (rep.get("redacted") or {}).get("findings")
        if withheld:
            out.notes.append(f"{withheld} finding(s) in repositories you cannot read are not shown.")
    out.totals.append(total)
    if len(analyses) > 1:
        out.notes.append(f"{len(analyses)} analyses match; the newest is answered. The others: " + ", ".join(a["analysis_id"] for a in analyses[1:6]))
    return out


def _change_tests(rep: dict, out: Found, total: dict) -> None:
    reg = (rep.get("test_scope") or {}).get("regression")
    if reg and (reg.get("selected") or reg.get("unmapped") or reg.get("not_selected")):
        for c in reg.get("selected") or []:
            out.answers.append({"name": f"{c.get('id')} {c.get('title') or ''}".strip(), "type": "test case to rerun", "node": None,
                                "repo": c.get("repo"), "file": c.get("file") or None, "line": c.get("line") or None, "why": c.get("reason"),
                                "priority": c.get("priority") or None})
        for c in reg.get("unmapped") or []:
            out.answers.append({"name": f"{c.get('id')} {c.get('title') or ''}".strip(), "type": "test case to check by hand", "node": None,
                                "repo": c.get("repo"), "file": c.get("file") or None, "line": c.get("line") or None, "why": c.get("reason")})
        total.update(selected=len(reg.get("selected") or []), unmapped=len(reg.get("unmapped") or []),
                     not_selected=len(reg.get("not_selected") or []), written_tests=True)
        return
    seen = set()
    for e in (rep.get("test_scope") or {}).get("entry_points") or []:
        for t in e.get("tests") or []:
            k = (t.get("repo"), t.get("file"), t.get("name"))
            if k in seen:
                continue
            seen.add(k)
            out.answers.append({"name": t.get("name"), "type": "automated test", "node": None, "repo": t.get("repo"), "file": t.get("file"),
                                "evidence_status": t.get("evidence_status"), "why": f"exercises {e.get('entry_point')}, which this change reaches"})
    for f in rep.get("findings") or []:
        for t in f.get("tests") or []:
            k = (t.get("repo"), t.get("file"), t.get("name"))
            if k not in seen:
                seen.add(k)
                out.answers.append({"name": t.get("name"), "type": "automated test", "node": None, "repo": t.get("repo"), "file": t.get("file"),
                                    "why": f"exercises {f.get('component')}, which this change affects"})
    total.update(automated=len(out.answers), written_tests=False)
    out.notes.append("No written test cases were found in the analysed repositories: these are the automated tests that exercise what the "
                     "change reaches.")


def _change_business(rep: dict, out: Found, total: dict) -> None:
    bi = rep.get("business_impact") or {}
    if not bi:
        out.notes.append("This report has no business impact: the Knowledge Fabric bridge is not on, or had not run when the change was analysed.")
        total["business"] = 0
        return
    for p in bi.get("paths") or []:
        out.answers.append({"name": p.get("title") or p.get("system"), "type": "business path", "node": p.get("code_node"), "repo": p.get("repo"),
                            "why": p.get("text"), "evidence_status": p.get("evidence_status")})
    if not out.answers:
        for s in bi.get("systems") or []:
            out.answers.append({"name": s.get("system"), "type": "business system", "node": None, "repo": s.get("repo"),
                                "why": f"{s.get('service')} realises it ({(s.get('link') or {}).get('status', 'linked')})"
                                       + (f"; requirements: {', '.join(map(str, s.get('requirements')[:3]))}" if s.get("requirements") else "")})
        for tc in bi.get("test_cases") or []:
            via = (tc.get("via") or [{}])[0]
            out.answers.append({"name": tc.get("id"), "type": "business test case" + (" (in your suite)" if tc.get("also_in_repository_suite") else ""),
                                "node": None, "repo": via.get("repo"), "why": f"covers {via.get('system')}" + (f" through {via['through']}" if via.get("through") else "")})
    total["business"] = len(out.answers)
