"""The test pyramid of a change (docs/plans/CARDS-AND-PR-TESTING-PLAN.md phase 5): what to test, level by level, for testers and agents.

Five levels, bottom to top: unit, api, contract, integration_data, e2e_business. Every item says what to check, why (the change and
the path that reaches it), the tests that already address it and its status:
  run            an existing automated test addresses it: run it
  write          no test addresses it: write one
  written_case   a written (manual or Knowledge Fabric) test case covers it
  confirm_first  reached only through an inferred link: a person confirms the link before an agent writes a test for it
  covered / covered_passing / covered_failing   set from agent results (apply_results: the newest result decides)

Built by rules from what the analysis already computed (the report's changed components, test scope, configuration checks, rule gaps and
regression selection, and the tester pack's coverage aspects). No language model, no new analysis: the same change always gives the same
pyramid. Ids hold no commit, so an item keeps its id across pushes to the same pull request.
"""
from __future__ import annotations

import csv
import hashlib
import io
import json
from typing import Optional

from .testscope import cap_section, visible_tests

SCHEMA = "tia.test-pyramid/1"
LEVELS = ("unit", "api", "contract", "integration_data", "e2e_business")
LEVEL_TITLES = {"unit": "Unit", "api": "API", "contract": "Contract", "integration_data": "Integration and data",
                "e2e_business": "End-to-end and business"}
STATUSES = ("run", "write", "written_case", "confirm_first", "covered", "covered_passing", "covered_failing")
PRIORITIES = ("must", "should", "could")
SCREEN_LIMIT = 50
ASPECT_KINDS = {"missing_input": "A request without '{field}' is rejected", "invalid_value": "An invalid '{field}' is rejected",
                "allowed_values": "Each allowed value of '{field}' is accepted, and others are refused",
                "error_status": "The {status} error response is returned when it should be", "rule": "The rule `{expr}` holds",
                "call": "{title}"}


def item_id(level: str, kind: str, target: str, extra=None) -> str:
    return "tp-" + hashlib.sha256(json.dumps([level, kind, target, extra], sort_keys=True, default=str).encode()).hexdigest()[:16]


def _priority(effect: Optional[str], severity: Optional[str] = None, rule_gap: bool = False) -> str:
    if rule_gap or effect == "breaking" or severity in ("critical", "high"):
        return "must"
    if effect in ("behaviour_change", "unknown") or severity == "medium":
        return "should"
    return "could"


NAME_ONLY = "test-naming"     # a test linked by its file name alone (test_api.py -> api.py): a guess until someone confirms it


def _status(tests: list, evidence_status: Optional[str]) -> str:
    """run: a test reaches it by import, call or HTTP; confirm_first: the path is inferred, or its only tests are name matches;
    write: no test found (plan C2: a name-only test is not evidence enough to say "run")."""
    if evidence_status == "inferred":
        return "confirm_first"
    present = [t for t in tests or [] if t.get("exists", True)]
    if any(t.get("association") != NAME_ONLY for t in present):
        return "run"
    return "confirm_first" if present else "write"


def _tests(tests) -> list:
    out = []
    for t in tests or []:
        out.append({k: t.get(k) for k in ("name", "file", "repo", "result", "association") if t.get(k) is not None} | {"kind": "automated"})
    return sorted(out, key=lambda t: (t.get("association") == NAME_ONLY, t.get("repo") or "", t.get("file") or "", t.get("name") or ""))


def _target(x: dict, typ: Optional[str] = None) -> dict:
    t = {"type": typ or x.get("type"), "node": x.get("node"), "name": x.get("entry_point") or x.get("name"), "service": x.get("service"),
         "repo": x.get("repo"), "file": x.get("file"), "line": x.get("line")}
    return {k: v for k, v in t.items() if v is not None}


def _why(x: dict) -> dict:
    via = [v for v in (x.get("via") or []) if isinstance(v, dict)]
    return {k: v for k, v in {"change": "; ".join(sorted({str((c.get("detail") or c.get("name") or c) if isinstance(c, dict) else c) for c in (x.get("changes") or []) if c}))[:300] or None,
                              "path": [v.get("name") or v.get("node") for v in via][:8] or None, "reason": (x.get("why") or x.get("reason") or "")[:400] or None,
                              "evidence_status": x.get("evidence_status")}.items() if v}


def build(rep: dict, pack: Optional[dict] = None) -> dict:
    """The pyramid of a finished report (and its tester pack, for the API aspects of each entry point)."""
    if not rep or rep.get("status") == "failed":
        return {"schema": SCHEMA, "analysis_id": (rep or {}).get("analysis_id"), "levels": {lv: [] for lv in LEVELS}, "summary": _summary({lv: [] for lv in LEVELS}),
                "warnings": ["the analysis failed: there is nothing to test from it"]}
    ch = rep.get("change") or {}
    target_repo = ch.get("repository")
    ts = rep.get("test_scope") or {}
    sev_by_component: dict = {}
    for f in rep.get("findings") or []:
        cur = sev_by_component.get(f.get("component"))
        order = ["critical", "high", "medium", "low", "unknown"]
        if cur is None or order.index(f.get("severity", "unknown")) < order.index(cur):
            sev_by_component[f.get("component")] = f.get("severity", "unknown")
    items: dict = {lv: {} for lv in LEVELS}

    def add(level, kind, target_key, item):
        iid = item_id(level, kind, target_key, item.pop("_extra", None))
        if iid in items[level]:
            return
        items[level][iid] = {"id": iid, "level": level, "kind": kind, **item}

    # ---- unit: the functions the change touched ----------------------------------------------------------------------------
    tests_in_target = rep.get("change", {}).get("tests_in_changed_repository") or []
    for c in ch.get("changed_components") or []:
        typ = c.get("type")
        if typ == "function":
            name = c.get("name") or ""
            qual = (c.get("detail") or name).split(":")[0]
            added = c.get("change") == "added"
            related = [t for t in tests_in_target if qual.split(".")[-1] and qual.split(".")[-1].lower() in (t.get("name") or "").lower()]
            add("unit", "new_function" if added else "changed_function", name, {
                "priority": _priority(c.get("effect")),
                "check": (f"{qual} is new: a unit test shows what it does" if added else f"{qual} still does what its callers expect ({c.get('detail') or c.get('change')})"),
                "target": {"type": "function", "node": name, "name": qual, "repo": target_repo, **({"file": c["file"]} if c.get("file") else {})},
                "why": {"change": c.get("detail") or c.get("change"), "effect": c.get("effect")},
                "existing_tests": _tests(related), "status": _status(related, None), "source": "change.changed_components"})
        elif typ in ("module_value", "class_field", "class") and c.get("effect") != "no_functional_change":
            # a changed constant, field or class declaration: the code that reads it is what to check (its readers are in the findings)
            add("unit", "changed_value", c.get("name"), {
                "priority": _priority(c.get("effect")),
                "check": f"The code that reads {c.get('name', '').split('::')[-1]} still does what its callers expect ({c.get('detail') or c.get('change')})",
                "target": {"type": typ, "name": c.get("name"), "repo": target_repo, **({"file": c["file"]} if c.get("file") else {})},
                "why": {"change": c.get("detail") or c.get("change"), "effect": c.get("effect")},
                "existing_tests": [], "status": "write", "source": "change.changed_components"})
        elif typ == "db_procedure":
            add("integration_data", "procedure_changed", c.get("name"), {
                "priority": "must" if c.get("breaking") else "should",
                "check": f"Callers of the stored procedure {c.get('name')} still get what they expect ({c.get('detail') or c.get('change')})",
                "target": {"type": "db_procedure", "name": c.get("name"), "repo": target_repo}, "why": {"change": c.get("detail") or c.get("change")},
                "existing_tests": [], "status": "write", "source": "change.changed_components"})
        elif typ in ("db_column", "db_table"):
            add("integration_data", "data_change", c.get("name"), {
                "priority": "must" if c.get("breaking") else "should",
                "check": f"Every reader and writer of {c.get('name')} handles the change ({c.get('detail') or c.get('change')})",
                "target": {"type": typ, "name": c.get("name"), "repo": target_repo, **({"file": c["file"]} if c.get("file") else {})},
                "why": {"change": c.get("detail") or c.get("change")}, "existing_tests": [], "status": "write", "source": "change.changed_components"})
        elif typ in ("event_schema", "event_topic"):
            add("contract", "event_change", c.get("name"), {
                "priority": "must" if c.get("breaking") else "should",
                "check": f"Consumers of {c.get('name')} still read the event ({c.get('detail') or c.get('change')})",
                "target": {"type": typ, "name": c.get("name"), "repo": target_repo}, "why": {"change": c.get("detail") or c.get("change")},
                "existing_tests": [], "status": "write", "source": "change.changed_components"})
        elif typ == "api_call":
            # the changed repository's own call to another service: a call that reaches nothing must be fixed; a new target is retested
            add("contract", "consumer_call", c.get("name"), {
                "priority": "must" if c.get("effect") in ("breaking", "unknown") else "should",
                "check": (f"{c.get('detail')}: point it at an endpoint that exists" if c.get("change") in ("call_broken", "call_unresolved")
                          else f"{c.get('detail')}: name the service (a base URL) so the call reaches one of them, or test it against each"
                          if c.get("change") == "call_ambiguous"
                          else f"{c.get('detail')}: that endpoint gives what the caller expects" if c.get("change") == "call_added"
                          else f"{c.get('detail')}: nothing else relied on that call"),
                "target": {"type": "api_call", "name": c.get("name"), "repo": target_repo, **({"file": c["file"], "line": c.get("line")} if c.get("file") else {}),
                           **({"provider_endpoint": c["provider_endpoint"]} if c.get("provider_endpoint") else {})},
                "why": {"change": c.get("detail") or c.get("change"), "effect": c.get("effect")}, "existing_tests": [], "status": "write",
                "source": "change.changed_components"})
        elif typ == "api_endpoint" and c.get("change") == "endpoint_added":
            # a new endpoint: nothing reaches it and nothing tests it yet, so it is the first thing to cover (API level, not contract level)
            add("api", "new_endpoint", c.get("name"), {
                "priority": "must", "check": f"{c.get('detail')}: a valid request answers as intended, an invalid one is refused, each error it returns is tested",
                "target": {"type": "endpoint", "node": c.get("name"), "name": (c.get("detail") or "").replace(" added", ""), "repo": target_repo,
                           **({"file": c["file"], "line": c.get("line")} if c.get("file") else {})},
                "why": {"change": c.get("detail"), "effect": c.get("effect")}, "existing_tests": [], "status": "write",
                "source": "change.changed_components"})
        elif typ in ("api_schema", "api_endpoint"):
            add("contract", "provider_contract", c.get("name"), {
                "priority": "must" if c.get("breaking") else "could",
                "check": f"The provider's contract matches the change: {c.get('detail') or c.get('change')}",
                "target": {"type": typ, "name": c.get("name"), "repo": target_repo, **({"file": c["file"], "line": c.get("line")} if c.get("file") else {})},
                "why": {"change": c.get("detail") or c.get("change"), "effect": c.get("effect")}, "existing_tests": [], "status": "write",
                "source": "change.changed_components"})

    # ---- api and contract: the entry points the change reaches ---------------------------------------------------------------
    for e in ts.get("entry_points") or []:
        cross = e.get("cross_repository") or (e.get("repo") != target_repo)
        level = "contract" if cross else "api"
        if e.get("type") not in (None, "endpoint"):
            level = "e2e_business" if e.get("type") in ("page", "screen", "journey") else "integration_data"
        tests = e.get("tests") or []
        add(level, "consumer_reads" if cross else "endpoint_behaviour", e.get("node") or e.get("entry_point"), {
            "priority": _priority(e.get("change_effect"), sev_by_component.get(e.get("service"))),
            "check": (f"{e.get('entry_point')} ({e.get('service')}) still works with the changed provider" if cross
                      else f"{e.get('entry_point')} behaves as intended after the change"),
            "target": _target(e, e.get("type") or "endpoint"), "why": _why(e), "existing_tests": _tests(tests),
            **({"existing_tests_by_repo": e["tests_by_repo"]} if e.get("tests_by_repo") else {}),
            "status": _status(tests, e.get("evidence_status")), "source": "test_scope.entry_points"})
    for e in ts.get("code_without_entry_point") or []:
        level = "contract" if e.get("type") in ("contract_ref", "callsite", "client") else "integration_data"
        tests = e.get("tests") or []
        add(level, "declared_contract" if e.get("type") == "contract_ref" else "reached_code", e.get("node") or e.get("entry_point"), {
            "priority": _priority(e.get("change_effect"), sev_by_component.get(e.get("service"))),
            "check": f"{e.get('entry_point')} ({e.get('service')}) agrees with the change",
            "target": _target(e), "why": _why(e), "existing_tests": _tests(tests), "status": _status(tests, e.get("evidence_status")),
            **({"existing_tests_by_repo": e["tests_by_repo"]} if e.get("tests_by_repo") else {}),
            "source": "test_scope.code_without_entry_point"})

    # ---- api aspects from the tester pack: input checks, error statuses, rules -------------------------------------------------
    for row in ((pack or {}).get("coverage") or {}).get("entry_points") or []:
        level = "api" if row.get("repo") == target_repo else "contract"
        for a in row.get("aspects") or []:
            kind = a.get("kind") or "aspect"
            fmt = ASPECT_KINDS.get(kind)
            a = dict(a)
            if kind == "error_status" and "#status:" in str(a.get("id") or ""):
                # coverage overwrites "status" with its verdict (covered / missing): the HTTP status is the one in the aspect id
                st = str(a["id"]).rsplit("#status:", 1)[1]
                a["status"] = int(st) if st.isdigit() else st
            try:
                text = fmt.format(**{k: (", ".join(str(x) for x in v) if isinstance(v, list) else v) for k, v in a.items()}) if fmt else a.get("title")
            except (KeyError, IndexError):
                text = a.get("title")
            covered_by = a.get("covered_by") or []
            add(level, kind, a.get("id") or f"{row.get('node')}#{kind}", {
                "priority": "should" if kind != "rule" else "must",
                "check": f"{row.get('entry_point')}: {text or a.get('title')}",
                "target": _target(row, "endpoint" if row.get("kind") in (None, "api", "endpoint") else row.get("kind")),
                "inputs": {k: a[k] for k in ("field", "in", "values", "status", "fields", "expr", "rules") if k in a},
                "why": {"reason": a.get("title")},
                "existing_tests": sorted([{"name": x.get("name") or x.get("id"), "file": x.get("file"), "repo": x.get("repo"), "kind": x.get("type", "automated")}
                                          for x in covered_by], key=lambda t: (t.get("repo") or "", t.get("file") or "", t.get("name") or "")),
                "status": ("written_case" if covered_by and all(x.get("type") == "written" for x in covered_by) else "run" if covered_by else "write"),
                "source": "tester_pack.coverage"})

    # ---- integration and data: configuration checks ------------------------------------------------------------------------------
    for c in ts.get("config_checks") or []:
        key = c.get("key") or c.get("name")
        add("integration_data", "config_key", f"{key}|{c.get('file') or ''}", {
            "priority": "should", "check": c.get("check") or c.get("reason") or f"The configuration key {key} is set and read as expected",
            "target": {"type": "config_key", "name": key, **({"file": c["file"]} if c.get("file") else {}), **({"repo": c["repo"]} if c.get("repo") else {})},
            "why": {"reason": (c.get("reason") or "")[:400]}, "existing_tests": [], "status": "write", "source": "test_scope.config_checks"})
    for c in ts.get("consistency_checks") or []:
        add("contract", "consistency", c.get("node") or json.dumps(c, sort_keys=True, default=str)[:200], {
            "priority": "should", "check": c.get("reason") or "The consumers stay consistent with each other",
            "target": _target(c), "why": {"reason": (c.get("reason") or "")[:400]}, "existing_tests": [], "status": "write",
            "source": "test_scope.consistency_checks"})

    # ---- end-to-end and business: rule gaps between channels, written test cases, pages ----------------------------------------
    for g in ts.get("rule_gaps") or []:
        add("e2e_business", "rule_gap", f"{g.get('shared_endpoint')}|{','.join((g.get('rule') or {}).get('fields') or [])}", {
            "priority": "must", "check": f"Every channel applies the rule `{(g.get('rule') or {}).get('expr')}` on {g.get('shared_entry_point')}, or the difference is intended",
            "target": {"type": "endpoint", "node": g.get("shared_endpoint"), "name": g.get("shared_entry_point"), "service": g.get("service"), "repo": g.get("repo")},
            "inputs": {"fields": (g.get("rule") or {}).get("fields"), "expr": (g.get("rule") or {}).get("expr")},
            "why": {"reason": (g.get("reason") or "")[:400], "evidence_status": g.get("evidence_status")}, "existing_tests": [], "status": "write",
            "source": "test_scope.rule_gaps"})
    for t in ((ts.get("regression") or {}).get("selected") or []):
        name = t.get("id") or t.get("name") or t.get("title")
        add("e2e_business", "written_test_case", str(name), {
            "priority": "should", "check": f"Run the written test case {t.get('id') or ''} {t.get('title') or t.get('name') or ''}".strip(),
            "target": {"type": "test_case", "name": t.get("title") or t.get("name") or name, **({"repo": t["repo"]} if t.get("repo") else {}),
                       **({"file": t["file"]} if t.get("file") else {})},
            "why": {"reason": "; ".join(str(m) for m in (t.get("matched") or t.get("why") or []))[:300] or None},
            "existing_tests": [{"name": t.get("title") or t.get("name") or name, "kind": "written"}], "status": "written_case",
            "source": "test_scope.regression"})
    # ---- generated from graph facts (tia.testdesign): security candidates, CRUD life cycles, idempotency, decision tables -------------
    for d in (pack or {}).get("test_design") or []:
        d = dict(d)
        add(d.pop("level"), d.pop("kind"), d.pop("_key"), d)
    for p in (((pack or {}).get("ui") or {}).get("pages") or []):
        add("e2e_business", "page", f"{p.get('repo')}|{p.get('page')}", {
            "priority": "should", "check": f"Page {p.get('page')} still works end to end with the changed API",
            "target": {"type": "page", "name": p.get("page"), "repo": p.get("repo"), **({"file": p["file"]} if p.get("file") else {})},
            "why": {"reason": "the page calls an endpoint the change reaches"}, "existing_tests": [], "status": "write", "source": "tester_pack.ui"})

    levels = {lv: sorted(items[lv].values(), key=lambda i: (PRIORITIES.index(i["priority"]), i["kind"], i["id"])) for lv in LEVELS}
    cap_section([i for lv in LEVELS for i in levels[lv]], "existing_tests")      # long lists name some and count all (testscope)
    out = {"schema": SCHEMA, "analysis_id": rep.get("analysis_id"),
           "change": {k: ch.get(k) for k in ("repository", "pull_request", "base_revision", "proposed_revision")},
           "levels": levels, "summary": _summary(levels), "warnings": _warnings(levels),
           "note": "Built by rules from the analysis: a check list for people and agents, not a runnable test suite."}
    return out


def _summary(levels: dict) -> dict:
    per = {lv: {"total": len(v), **{s: sum(1 for i in v if i["status"] == s) for s in STATUSES},
                "must": sum(1 for i in v if i["priority"] == "must")} for lv, v in levels.items()}
    return {"levels": per, "total": sum(p["total"] for p in per.values()),
            "to_run": sum(p["run"] for p in per.values()), "to_write": sum(p["write"] for p in per.values()),
            "confirm_first": sum(p["confirm_first"] for p in per.values()),
            "covered": sum(p["covered"] + p["covered_passing"] + p["covered_failing"] for p in per.values()),
            "failing": sum(p["covered_failing"] for p in per.values()),
            "written_cases": sum(p["written_case"] for p in per.values())}


def _warnings(levels: dict) -> list:
    w = []
    if len(levels["e2e_business"]) > len(levels["unit"]) + len(levels["api"]) and levels["e2e_business"]:
        w.append("inverted pyramid: more end-to-end items than unit and API items together - push checks down where you can")
    for lv, v in levels.items():
        if len(v) > SCREEN_LIMIT:
            w.append(f"{LEVEL_TITLES[lv]}: {len(v)} items; the first {SCREEN_LIMIT} are shown, every export has all of them")
    return w


def line(pyr: Optional[dict]) -> Optional[str]:
    """The one pyramid line of a report, a PR comment and the PR list: to run / to write per level."""
    if not pyr or not pyr.get("summary"):
        return None
    s = pyr["summary"]
    parts = [f"{LEVEL_TITLES[lv]} {p['run']}/{p['write']}" for lv, p in s["levels"].items() if p["total"]]
    return (f"Test pyramid: {s['to_run']} to run, {s['to_write']} to write" + (f", {s['confirm_first']} to confirm first" if s["confirm_first"] else "")
            + (f", {s['failing']} failing" if s.get("failing") else "")
            + (f" ({'; '.join(parts)}: run/write)" if parts else ""))


def visible(pyr: dict, readable: Optional[set]) -> dict:
    """Only the items whose repositories the reader may read (the tester pack's rule)."""
    if readable is None:
        return pyr
    levels = {lv: [visible_tests(dict(i), set(readable), "existing_tests") for i in v if (i.get("target") or {}).get("repo") in (None, *readable)]
              for lv, v in pyr["levels"].items()}
    hidden = sum(len(v) for v in pyr["levels"].values()) - sum(len(v) for v in levels.values())
    return {**pyr, "levels": levels, "summary": _summary(levels), **({"redacted": {"items_hidden": hidden}} if hidden else {})}


def apply_results(pyr: dict, results: list) -> dict:
    """Agent results ([{item_id, status: written|passed|failed|skipped, test_name, file, run_url}], newest last): an item with a written test
    is covered; with a passing run, covered and passing."""
    by_item: dict = {}
    for r in results or []:
        by_item.setdefault(r.get("item_id"), []).append(r)
    levels = {}
    for lv, v in pyr["levels"].items():
        out = []
        for i in v:
            rs = by_item.get(i["id"]) or []
            if rs:
                last = rs[-1].get("status")
                i = {**i, "agent_results": rs[-5:]}
                # the newest result decides: a failure after an earlier pass is a failure; a skipped test covers nothing
                if last == "passed":
                    i["status"] = "covered_passing"
                elif last == "failed":
                    i["status"] = "covered_failing"
                elif last == "written" or (last == "skipped" and any(x.get("status") in ("passed", "written") for x in rs)):
                    i["status"] = "covered"
            out.append(i)
        levels[lv] = out
    return {**pyr, "levels": levels, "summary": _summary(levels)}


def diff(prev: Optional[dict], cur: dict) -> dict:
    """Pyramid items added, removed and newly covered since a previous pyramid of the same pull request."""
    if not prev:
        return {"added": [], "removed": [], "now_covered": []}
    p = {i["id"]: i for v in prev.get("levels", {}).values() for i in v}
    c = {i["id"]: i for v in cur.get("levels", {}).values() for i in v}
    return {"added": sorted(set(c) - set(p)), "removed": sorted(set(p) - set(c)),
            "now_covered": sorted(i for i in set(c) & set(p) if c[i]["status"] in ("run", "covered", "covered_passing", "written_case")
                                  and p[i]["status"] in ("write", "confirm_first"))}


# ---- exports -------------------------------------------------------------------------------------------------------------------------
CSV_COLS = ("id", "level", "priority", "status", "kind", "check", "target_type", "target", "service", "repo", "file", "line", "existing_tests", "source")


def to_csv(pyr: dict) -> str:
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(CSV_COLS)
    for lv in LEVELS:
        for i in pyr["levels"].get(lv, []):
            t = i.get("target") or {}
            row = [i["id"], lv, i["priority"], i["status"], i["kind"], i["check"], t.get("type"), t.get("name") or t.get("node"), t.get("service"),
                   t.get("repo"), t.get("file"), t.get("line"), "; ".join(x.get("name") or "" for x in i.get("existing_tests") or []), i.get("source")]
            w.writerow([_csv_safe(x) for x in row])
    return buf.getvalue()


def _csv_safe(v) -> str:
    s = "" if v is None else str(v)
    return "'" + s if s[:1] in ("=", "+", "-", "@", "\t", "\r") else s          # no formula injection in a spreadsheet


def to_gherkin(pyr: dict) -> str:
    """One Feature per target (endpoint, function, page, ...) and one Scenario per item. An outline for people to complete, not a
    runnable test."""
    L = ["# Outline generated by TIA from the impact analysis " + str(pyr.get("analysis_id")) + ".",
         "# It is not a runnable test: each scenario names a check to write or run.", ""]
    by_target: dict = {}
    for lv in LEVELS:
        for i in pyr["levels"].get(lv, []):
            t = i.get("target") or {}
            by_target.setdefault((t.get("repo") or "", t.get("name") or t.get("node") or "?"), []).append(i)
    for (repo, name), its in sorted(by_target.items()):
        L.append(f"Feature: {name}" + (f" ({repo})" if repo else ""))
        for i in its:
            L.append(f"  @{i['level']} @{i['priority']} @{i['status']} @{i['id']}")
            L.append(f"  Scenario: {i['check']}")
            why = (i.get("why") or {}).get("change") or (i.get("why") or {}).get("reason")
            L.append(f"    Given the change {pyr.get('change', {}).get('proposed_revision', '')[:12]} to {pyr.get('change', {}).get('repository')}".rstrip())
            if why:
                L.append(f"    # why: {str(why)[:200]}")
            L.append(f"    Then {i['check'][0].lower() + i['check'][1:] if i['check'] else 'the check holds'}")
            L.append("")
    return "\n".join(L).rstrip() + "\n"
