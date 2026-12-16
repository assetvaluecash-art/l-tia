"""Change-impact engine.

Reads only from TIA's own extracts/graph (pinned to an evidence snapshot). Never calls
external systems during traversal, never writes the graph, never invents consumers.
"""
from __future__ import annotations

import hashlib
import re
import time
from collections import deque
import dataclasses
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Optional

from . import CONFIG_VERSION, EXTRACTOR_VERSION, EXTRACTOR_VERSIONS
from . import gitutil
from .contracts import NOT_EVALUATED, diff_contracts
from .events import diff_events
from .policy import evaluate as evaluate_policy
from .data import data_summary, database_declared, database_of, diff_data, proc_id
from .extraction import extract_commit
from .graph import Graph
from .graphstore import get_or_build
from .models import (CONFIRMED, COMPLETE, COMPLETE_WITH_GAPS, CONTRACT_CONFIRMED, CORROBORATED, FAILED,
                     INFERRED, PARTIAL, RUNTIME_OBSERVED, SEVERITY_ORDER, SOURCE_CONFIRMED, STALE, RepoExtract)
from .pymodules import NAMING_MAX, import_matches, nearest
from .resolve import merged_service_map
from .severity import apply_override, compute, compute_data, compute_no_known_consumer, is_material
from . import telemetry, tracing
from .scrub import scrub_json
from .tenantconfig import DEFAULT, TenantConfig, diff as config_diff
from .store import Store
from .sources import as_source
from .testscope import cap_section, classify_function, test_scope
from . import configkeys
from . import specdrift
from . import regression
from .reach import SeedSet, bits_of, reach_all
from .testcases import is_testcase_file
from .enrich import (TestEvidence, apply_runtime, build_view, deployment_limitations, deployment_view, enrich_tests, failure_signatures,
                     runtime_of)
from . import communities as communities_mod
from . import diagram as diagram_mod
from . import structure as structure_mod
from .findings_catalog import enrich_all
from .kfbridge import business_impact as kf_business_impact, business_paths as kf_business_paths, issue_keys as kf_issue_keys
from .kfsettings import canonical as kf_canonical


@dataclass
class AnalysisRequest:
    repos: dict                      # repo name -> local path
    target: str
    base: str
    head: str
    revisions: dict = field(default_factory=dict)   # other repo -> rev (default HEAD)
    pull_request: Optional[int] = None
    change_record: Optional[str] = None
    pr_title: Optional[str] = None                            # the pull request's title and source branch, when the host sent them: issue
    pr_branch: Optional[str] = None                           # keys in them (PAY-4521) are recorded with those of the commit messages
    max_depth: int = 0                                        # 0: no limit (the default: the whole impact, whatever the repository's
    max_results: int = 0                                      # size); a tenant may set limits, and then a reached limit makes the
    time_budget_s: float = 0.0                                # analysis partial (AC-012)
    test_naming: bool = True
    strip_prefixes: tuple = ()
    exclude_patterns: tuple = ()                              # path globs skipped during extraction (default: the tenant's)
    freshness: dict = field(default_factory=dict)             # repo -> scan state at analysis time (FR-005)
    config: Optional[TenantConfig] = None                     # the tenant's configuration the analysis runs under (None = defaults)
    stale_relationships: list = field(default_factory=list)   # unverifiable stale relationships (relationships.UNVERIFIABLE)
    evidence: dict = field(default_factory=dict)              # ingested evidence by kind (tia.evidence): test runs, coverage, runtime, deployments


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _extract(repo: str, path: str, rev: str, store: Optional[Store], strip: tuple, exclude: tuple = ()) -> RepoExtract:
    if store and len(rev) == 40 and all(c in "0123456789abcdef" for c in rev):
        cached = store.get_extract(repo, rev, EXTRACTOR_VERSION, strip, exclude)  # an extract exists only for a commit git already confirmed
        if cached:
            return cached
    if path is None:                                 # no readable repository: cards only (CARDS-AND-PR-TESTING-PLAN 1.5)
        from .sources import CardsMissing
        raise CardsMissing(repo, rev, "facts")
    commit = gitutil.resolve_rev(path, rev)
    if store:
        cached = store.get_extract(repo, commit, EXTRACTOR_VERSION, strip, exclude)
        if cached:
            return cached
    ex, _ = extract_commit(repo, path, commit, store, strip, exclude=exclude)
    if store:
        store.put_extract(ex)
    return ex


def consumer_call_changes(g, target: str, base_ex: RepoExtract, head_ex: RepoExtract, extracts: dict, strip: tuple) -> list:
    """What the change does to the changed repository's OWN outbound HTTP calls (a front end calling a back end, a service calling another).
    A consumer's change alters no provider, but a call that no longer reaches anything fails at run time, and a call that now reaches another
    endpoint makes that endpoint worth retesting with this consumer. Per function: the endpoints its calls reached at the base (the base
    graph) and at the proposed revision (the same resolution rules over the head's calls).
    -> [{"kind": broken | unresolved | reaches | no_longer_reaches, "function", "endpoint"?, "lost"?, "callsite", "edge"?}]"""
    from .resolve import resolve_consumers
    head_edges = resolve_consumers({**extracts, target: head_ex}, strip)[0]
    base_links = {e.src: e for e in g.edges if e.rel == "CONSUMES_API"}
    head_links = {e.src: e for e in head_edges if e.rel == "CONSUMES_API"}

    def calls(ex, links) -> dict:
        out: dict = {}
        for cs in ex.callsites:
            if cs.function_id and cs.norm_path is not None:
                out.setdefault(cs.function_id, []).append((cs, links.get(cs.id)))
        return out
    before, after = calls(base_ex, base_links), calls(head_ex, head_links)
    key = lambda cs: (cs.method or "GET", cs.norm_path)                                  # noqa: E731
    providers: dict = {}                    # who provides each route at the proposed revision: two or more, and the call names no service
    for ex_ in {**extracts, target: head_ex}.values():
        for e_ in ex_.endpoints:
            providers.setdefault((e_.method, e_.norm_path), []).append(e_.id)
    out = []
    for fid in sorted(set(before) | set(after)):
        b, h = before.get(fid, []), after.get(fid, [])
        b_eps = {e.dst: e for _, e in b if e is not None}
        h_eps = {e.dst: e for _, e in h if e is not None}
        b_by_key = {key(cs): e for cs, e in b}
        h_keys = {key(cs) for cs, _ in h}
        lost = sorted(set(b_eps) - set(h_eps))
        broken_lost: set = set()
        for cs, e in h:
            if e is not None:
                continue
            was = b_by_key.get(key(cs), "absent")
            cands = sorted(set(providers.get(key(cs), [])))
            if len(cands) >= 2 and was is not None:
                # the route is provided, by several services, and the call does not say which: it is no longer a unique match, not broken
                out.append({"kind": "ambiguous", "function": fid, "callsite": cs, "candidates": cands, "lost": [was] if was != "absent" else []})
                if was != "absent":
                    broken_lost.add(was.dst)
                continue
            if was is not None and was != "absent":
                # the same call as before, but what it reached is gone: the change moved or removed the endpoint (a full-stack repository
                # changing its back end and its front end together)
                out.append({"kind": "broken", "function": fid, "callsite": cs, "lost": [was], "same_call": True})
                broken_lost.add(was.dst)
            elif was == "absent":
                gone = [b_eps[x] for x in lost if x not in broken_lost]
                out.append({"kind": "broken" if gone else "unresolved", "function": fid, "callsite": cs, "lost": gone})
                broken_lost |= {x.dst for x in gone}
        for ep in sorted(set(h_eps) - set(b_eps)):
            out.append({"kind": "reaches", "function": fid, "endpoint": ep, "edge": h_eps[ep],
                        "callsite": next(cs for cs, e in h if e is not None and e.dst == ep)})
        for ep in lost:
            if ep in broken_lost:
                continue
            cs = next(cs for cs, e in b if e is not None and e.dst == ep)
            if key(cs) not in h_keys:                       # the call itself is gone (a call still made but unresolved is "broken" above)
                out.append({"kind": "no_longer_reaches", "function": fid, "endpoint": ep, "edge": b_eps[ep], "callsite": cs})
    return out


LABELS_SHOWN = 8              # a finding's reason names at most this many changes, then counts the rest
TESTS_NAMED = 10              # its "Run:" step names at most this many tests, then counts the rest (all are in test_recommendations)


def run_text(tests: list) -> str:
    names = sorted({f"{t['name']} ({t['file']})" for t in tests})
    return "Run: " + ", ".join(names[:TESTS_NAMED]) + (f" and {len(names) - TESTS_NAMED} more (every test is in the test recommendations)"
                                                        if len(names) > TESTS_NAMED else "")


def _path_status(edges, is_stale=lambda e: False) -> str:
    if any(is_stale(e) for e in edges):
        return STALE
    sts = [e.status for e in edges]
    if INFERRED in sts:
        return INFERRED
    if RUNTIME_OBSERVED in sts:                          # a hop seen only in telemetry: the path is no stronger than that hop
        return RUNTIME_OBSERVED
    if CORROBORATED in sts:
        return CORROBORATED
    if CONTRACT_CONFIRMED in sts:
        return CONTRACT_CONFIRMED
    return SOURCE_CONFIRMED


def _failed(req: AnalysisRequest, reason: str, store) -> dict:
    rep = {"analysis_id": f"tia-failed-{hashlib.sha1((req.target + req.base + req.head + reason).encode()).hexdigest()[:10]}",
           "status": FAILED, "failure_reason": reason,
           "change": {"repository": req.target, "pull_request": req.pull_request,
                      "base_revision": req.base, "proposed_revision": req.head, "changed_components": []},
           "findings": [], "unknowns": [{"area": "analysis", "reason": reason, "affects_confidence": True}],
           "policy_results": [], "generated_at": _now(), "configuration_version": CONFIG_VERSION,
           "extractor_versions": dict(EXTRACTOR_VERSIONS)}
    if store:
        store.put_analysis(rep)
        store.audit("analysis_failed", target=req.target, reason=reason)
    return rep


def _without_files(ex: RepoExtract, files: set) -> RepoExtract:
    """The extract with every declaration that lives in one of `files` left out (used where the file could not be read at the other revision)."""
    if not files:
        return ex
    keep = lambda xs: [x for x in xs if getattr(x, "file", None) not in files]
    # a schema is "used" through the endpoints that return or accept it; when those endpoints are unreadable, whether the schema is still
    # used (and so whether a change to it is breaking) cannot be told either
    gone = [e for e in ex.endpoints if e.file in files]
    unreadable_use = {e.response_schema for e in gone if e.response_schema} | {n for e in gone for n in e.request_schemas}
    return dataclasses.replace(ex, endpoints=keep(ex.endpoints), schemas=[x for x in keep(ex.schemas) if x.name not in unreadable_use],
                               functions=keep(ex.functions), tests=keep(ex.tests), entities=keep(ex.entities), migrations=keep(ex.migrations),
                               types=keep(ex.types))


from .testcases import is_test_path  # noqa: E402,F401  (lives in the extraction layer so the graph layer can use it too)


_EMPTY_FACTS = {"module": {}, "other": "", "imports": "", "classes": {}}


def _outside_functions(path: str, bf: Optional[dict], hf: Optional[dict], base_ex: RepoExtract, repo: str):
    """An edit to a file that changes code outside its functions, read from the file's shape at both revisions (file_facts): a module-level
    value (constant, alias, router) reaches the functions that read it; a class field reaches the methods that read it; a class declaration
    (bases, decorators, data annotations) reaches the class's methods and subclasses; comments, formatting, docstrings and imports reach
    nothing. -> (components, seeds, unattributed): unattributed is True when module-level code other than an assignment changed (a call,
    a conditional), whose effect cannot be pinned to a reader."""
    from .extract_python import _same_module, module_name
    added, deleted = bf is None, hf is None
    bf, hf = bf or _EMPTY_FACTS, hf or _EMPTY_FACTS
    comps, seeds = [], []
    mod = module_name(path)
    how = lambda b, h: "added" if b is None else "removed" if h is None else "modified"
    if added:                                           # a new file: nothing at the base revision can depend on it
        return [{"type": "file", "name": path, "change": "added", "effect": "compatible_change", "detail": f"{path} added",
                 "file": path}], [], False

    def seed(fn, text, removed):
        seeds.append({"node": fn.id, "kind": "breaking" if removed else "nonbreaking", "breaking": removed, "label": text,
                      "effect": "breaking" if removed else "behaviour_change"})
    for n in sorted(set(bf["module"]) | set(hf["module"])):
        b, h = bf["module"].get(n), hf["module"].get(n)
        if b == h:
            continue
        hw = how(b, h)
        readers = [f for f in base_ex.functions if any(r.rsplit(".", 1)[-1] == n and _same_module(r.rsplit(".", 1)[0], mod)
                                                       for r in f.reads if "." in r and not r.startswith("self."))]
        if deleted:                                     # the file's own functions are deleted with it: only readers elsewhere matter
            readers = [f for f in readers if f.file != path]
            if not readers:
                continue
        comps.append({"type": "module_value", "name": f"{path}::{n}", "change": hw, "effect": "behaviour_change",
                      "detail": f"module-level {n} {hw} in {path}; read by {len(readers)} analysed function(s)", "file": path})
        for f in readers:
            seed(f, f"module-level {n} {hw} in {path}; {f.qualname} reads it", hw == "removed")
    for c in sorted(set(bf["classes"]) | set(hf["classes"])) if not deleted else ():
        b, h = bf["classes"].get(c), hf["classes"].get(c)
        methods = [f for f in base_ex.functions if f.file == path and f.qualname.startswith(c + ".")
                   and f.qualname.count(".") == c.count(".") + 1]
        type_node = f"{repo}:{path}::{c.split('.')[-1]}"
        if b is None or h is None:
            if b is not None:                                   # a class removed: its subclasses and users of the type
                comps.append({"type": "class", "name": f"{path}::{c}", "change": "removed", "effect": "breaking",
                              "detail": f"class {c} removed from {path}", "file": path})
                seeds.append({"node": type_node, "kind": "breaking", "breaking": True, "label": f"class {c} removed", "effect": "breaking"})
            continue
        if b["decl"] != h["decl"]:
            comps.append({"type": "class", "name": f"{path}::{c}", "change": "declaration_changed", "effect": "behaviour_change",
                          "detail": f"class {c}: its declaration changed (bases, decorators, data annotations or class-level code)", "file": path})
            for f in methods:
                seed(f, f"class {c} declaration changed; {f.qualname} belongs to it", False)
            seeds.append({"node": type_node, "kind": "nonbreaking", "breaking": False, "label": f"class {c} declaration changed",
                          "effect": "behaviour_change"})
        added_fields = sorted(n for n in h["fields"] if n not in b["fields"])
        if added_fields:                                  # new fields: nothing at the base revision reads them; one line per class
            comps.append({"type": "class", "name": f"{path}::{c}", "change": "fields_added", "effect": "compatible_change",
                          "detail": f"{c}: {len(added_fields)} field(s) added ({', '.join(added_fields[:6])}{', ...' if len(added_fields) > 6 else ''})",
                          "file": path})
        for n in sorted(set(b["fields"]) | set(h["fields"])):
            bv, hv = b["fields"].get(n), h["fields"].get(n)
            if bv == hv or bv is None:
                continue
            hw = how(bv, hv)
            readers = [f for f in methods if f"self.{n}" in f.reads]
            comps.append({"type": "class_field", "name": f"{path}::{c}.{n}", "change": hw, "effect": "behaviour_change",
                          "detail": f"{c}.{n} {hw}; read by {len(readers)} of its methods (readers outside the class are not traced)",
                          "file": path})
            for f in readers:
                seed(f, f"{c}.{n} {hw}; {f.qualname} reads it", hw == "removed")
    if deleted:
        read_elsewhere = bool(seeds)
        for c in sorted(bf["classes"]):                 # a subclass elsewhere loses its base class
            seeds.append({"node": f"{repo}:{path}::{c.split('.')[-1]}", "kind": "breaking", "breaking": True,
                          "label": f"class {c} removed with {path}", "effect": "breaking"})
        return comps + [{"type": "file", "name": path, "change": "removed", "effect": "breaking" if read_elsewhere else "compatible_change",
                         "detail": f"{path} removed", "file": path}], seeds, False
    unattributed = bf["other"] != hf["other"]
    if not comps and not unattributed:
        what = "imports only" if bf["imports"] != hf["imports"] else "comments, docstrings or formatting only"
        comps.append({"type": "file", "name": path, "change": "no_functional_change", "effect": "no_functional_change",
                      "detail": f"{path}: {what}; no function, class or module-level value changed", "file": path})
    return comps, seeds, unattributed


def _at_proposed_revision(g, reached: dict, seeds: list, target: str, base_fn: dict, head_fn: dict, base_ex: RepoExtract,
                          head_ex: RepoExtract, changed_files) -> None:
    """The traversal runs on the base graph. What the change itself deletes in the changed repository (a caller, a test, a whole file) is
    not affected by it at the proposed revision: it is dropped, with everything reached only through it. Tests the change adds that test
    an affected component are added: they exist at the proposed revision and are the first ones to run."""
    from .graph import _path_matches
    from .models import Edge
    deleted = {p for st, p in (changed_files or ()) if str(st).startswith("D")}
    head_tests = {(t.file, t.name) for t in head_ex.tests}

    def gone(n: str) -> bool:
        a = g.nodes.get(n) or {}
        if a.get("repo") != target:
            return False
        if a.get("file") in deleted:
            return True
        if a.get("type") == "function":
            return n in base_fn and n not in head_fn
        if a.get("type") == "test":
            return (a.get("file"), a.get("name")) not in head_tests
        return False
    drop = {n for n, r in reached.items() if any(gone(x) for x in r["path"][1:])}
    for n in drop:
        del reached[n]
    # tests the change adds (or a test file it adds): link them the way the graph links tests, to affected nodes of the changed repository
    base_tests = {(t.file, t.name) for t in base_ex.tests}
    new_tests = [t for t in head_ex.tests if (t.file, t.name) not in base_tests]
    if not new_tests:
        return
    affected = {n: r for n, r in reached.items() if g.nodes[n]["repo"] == target and g.nodes[n]["type"] in ("function", "endpoint")}
    for i, s in enumerate(seeds):
        n = s["node"]
        if n not in affected and g.nodes.get(n, {}).get("repo") == target and g.nodes[n]["type"] in ("function", "endpoint"):
            affected[n] = {"path": [n], "edges": [], "seeds": [i]}
    from .extract_python import module_name
    by_short: dict = {}
    for n, r in affected.items():
        if g.nodes[n]["type"] == "function":
            by_short.setdefault(g.nodes[n]["name"].split(".")[-1], []).append(n)
    for t in new_tests:
        links = []
        for method, path in t.http_calls:
            links += [(n, "test-http-call") for n, r in affected.items() if g.nodes[n]["type"] == "endpoint"
                      and g.nodes[n].get("method") == method and _path_matches(g.nodes[n].get("path") or "", path)]
        stem = t.file.rsplit("/", 1)[-1].split(".")[0]
        stem = re.sub(r"^test_|_test$|(Tests|Test|IT)$", "", stem).lower()
        for name in t.called:
            cands = by_short.get(name, [])
            # several copies of a module (two versions of a service in one repository): the ones nearest the test (plan C1)
            imported = nearest([n for n in cands if any(_imports(i, module_name(g.nodes[n]["file"])) for i in t.imports)],
                               t.file, lambda n: g.nodes[n]["file"])
            for n in imported:
                links.append((n, "test-import-call"))
            # the file name alone (test_x.py -> x.py) is a name match, inferred, not an import (it was labelled test-import-call)
            named = [n for n in cands if n not in imported and g.nodes[n]["file"].rsplit("/", 1)[-1].split(".")[0].lower() == stem]
            named = nearest(named, t.file, lambda n: g.nodes[n]["file"])
            if len(named) <= NAMING_MAX:
                links += [(n, "test-naming") for n in named]
        for n, how in sorted(set(links)):
            if t.id not in g.nodes:
                g.add_node(t.id, type="test", repo=target, service=head_ex.service_of(t.file), file=t.file, line=t.line, name=t.name,
                           added=True)
            r = affected[n]
            status, rule = (INFERRED, "INF-TEST-NAMING") if how == "test-naming" else (SOURCE_CONFIRMED, None)
            e = Edge(t.id, "TESTS", n, status, how, rule, {"repo": target, "file": t.file, "line": t.line, "commit": head_ex.commit})
            if t.id not in reached:
                reached[t.id] = {"path": r["path"] + [t.id], "edges": r["edges"] + [e], "seeds": list(r["seeds"]), "also": []}
            elif n not in reached[t.id]["path"]:
                reached[t.id].setdefault("also", []).append(n)        # the same new test tests several affected components


def _imports(imp: str, fmod: str) -> bool:
    return import_matches(imp, fmod)


# docs/plans/RETRIEVER-PLAN.md phase 6: a provider of the analysis graph from the graph store's subgraph, installed by the orchestration
# layer (tia.graphdb.service.install_subgraph_provider) so the engine itself never talks to Neo4j: (store, graph_id, seeds, target) ->
# Graph or None (None: use the whole graph)
SUBGRAPH_PROVIDER = None


def _graph_for_analysis(store, extracts: dict, req: AnalysisRequest, seeds: list):
    """The analysis's graph: the graph store's subgraph when a provider is installed, TIA_ANALYSIS_SUBGRAPH is on and the analysis's graph
    version IS the landscape version the store holds (tia.graphdb.subgraph lists what the engine reads and why the subgraph is enough);
    otherwise the whole graph (persisted cache or built). -> (graph, graph_version)."""
    import os
    if store is not None and SUBGRAPH_PROVIDER is not None and (os.environ.get("TIA_ANALYSIS_SUBGRAPH") or "").lower() in ("1", "on", "true", "yes"):
        from .graphstore import graph_id, graph_inputs
        gid = graph_id(graph_inputs(extracts, req.strip_prefixes, req.test_naming))
        try:
            sub = SUBGRAPH_PROVIDER(store, gid, seeds, req.target)
            if sub is not None:
                return sub, gid
        except Exception as e:                       # noqa: BLE001 - the whole graph is always a correct answer
            store.audit("analysis_subgraph_failed", graph=gid, reason=str(e)[:200])
    g, graph_version, _ = get_or_build(store, extracts, req.strip_prefixes, req.test_naming)
    return g, graph_version


def analyze(req: AnalysisRequest, store: Optional[Store] = None, persist: bool = True) -> dict:
    """Run an analysis inside a trace span and record what it produced (status, findings, unknowns, resolution) as metrics."""
    t0 = time.monotonic()
    with tracing.span("analysis.run", target=req.target, repos=len(req.repos)) as sp:
        report = _analyze(req, store, persist)
        sp.set(status=report["status"], findings=len(report.get("findings", [])), analysis_id=report["analysis_id"])
    telemetry.record_analysis(report, time.monotonic() - t0)
    return report


def _analyze(req: AnalysisRequest, store: Optional[Store] = None, persist: bool = True) -> dict:
    """persist=False runs the analysis (still using the store's caches) without recording it: used to reproduce a result."""
    t0 = time.monotonic()
    rec = store if persist else None
    cfg = req.config or DEFAULT
    excl = tuple(req.exclude_patterns or cfg.exclude_patterns or ())
    if rec:
        rec.audit("analysis_requested", target=req.target, base=req.base, head=req.head,
                    repos=sorted(req.repos), pull_request=req.pull_request)

    # ---- 1. resolve revisions, extract (reusing cached evidence) ------------------------------------
    if req.target not in req.repos:
        return _failed(req, f"target repository '{req.target}' is not registered", rec)
    tsrc = as_source(req.repos[req.target])          # a readable repository (checkout or scan workspace), or the cards alone
    try:
        base_sha = tsrc.resolve(req.base)
        head_sha = tsrc.resolve(req.head)
        base_ex = tsrc.extract(req.target, base_sha, store, req.strip_prefixes, excl)
        head_ex = tsrc.extract(req.target, head_sha, store, req.strip_prefixes, excl)
        changed_files = tsrc.changed_files(base_sha, head_sha)
    except gitutil.GitError as e:
        return _failed(req, f"cannot read target revisions: {e}", rec)

    extracts: dict[str, RepoExtract] = {req.target: base_ex}
    repo_failures = []
    others = [(n, p) for n, p in sorted(req.repos.items()) if n != req.target]

    def one(item):
        name, path = item
        try:
            return name, as_source(path).extract(name, req.revisions.get(name, "HEAD"), store, req.strip_prefixes, excl), None
        except gitutil.GitError as e:
            return name, None, str(e)
    # every repository costs a git process to resolve its revision (tens of milliseconds each, mostly process start-up): do them side by side.
    # Results are consumed in the sorted order, so the report is exactly what the sequential loop produced.
    if len(others) > 4:
        with ThreadPoolExecutor(max_workers=min(16, len(others))) as pool:
            results = list(pool.map(one, others))
    else:
        results = [one(i) for i in others]
    for name, ex, err in results:
        if err is None:
            extracts[name] = ex
        else:
            repo_failures.append({"repo": name, "error": err})

    # ---- 2. change detection --------------------------------------------------------------------------
    # A file that parses at base but not at the proposed revision has not had its endpoints, schemas or functions REMOVED: they are
    # unreadable. Comparing them would report every one as deleted (and every consumer as broken), so they are left out of the
    # comparison and reported as an unknown instead.
    unparsed = {ff["file"] for ff in head_ex.files_failed}
    cmp_base = _without_files(base_ex, unparsed)
    unevaluated = {k: len(getattr(base_ex, k)) - len(getattr(cmp_base, k)) for k in ("endpoints", "schemas", "functions", "entities", "migrations")}
    unevaluated = {k: v for k, v in unevaluated.items() if v}
    contract_changes = diff_contracts(cmp_base, head_ex, cfg.compatibility)
    drift_report = specdrift.compare(cmp_base, head_ex)          # plan B8: where the specification and the code disagree
    event_changes = diff_events(cmp_base, head_ex, cfg.compatibility)
    data_changes, changed_migrations = diff_data(cmp_base, head_ex)
    base_fn = {f.id: f for f in cmp_base.functions}
    head_fn = {f.id: f for f in head_ex.functions}
    fn_changes = [(fid, "removed" if fid not in head_fn else "modified")
                  for fid, f in sorted(base_fn.items()) if fid not in head_fn or head_fn[fid].hash != f.hash]
    added_fns = sorted(set(head_fn) - set(base_fn))

    covered_files = {base_fn[i].file for i, _ in fn_changes} | {c["file"] for c in contract_changes + event_changes}
    covered_files |= {head_fn[i].file for i in added_fns}
    covered_files |= {m.file for m in cmp_base.migrations + head_ex.migrations}      # migrations are analysed as data changes
    test_files = {t.file for t in cmp_base.tests} | {t.file for t in head_ex.tests}
    changed_components, seeds = [], []     # seeds: dict(node, kind, breaking, label)
    only_tests = True
    for status, path in changed_files:
        if not is_test_path(path, test_files):
            only_tests = False
    for c in contract_changes:
        changed_components.append({"type": "api_schema" if "schema" in c["kind"] or "field" in c["kind"] else "api_endpoint",
                                   "name": c["element"], "change": c["kind"], "breaking": c["breaking"],
                                   "effect": "breaking" if c["breaking"] else "compatible_change",
                                   "detail": c["detail"], "file": c["file"], "line": c["line"],
                                   **({"rule": c["rule"]} if c.get("rule") else {}), **({"security_review": True} if c.get("security_review") else {})})
        for s in c["seeds"]:
            seeds.append({"node": s, "kind": "breaking" if c["breaking"] else "nonbreaking",
                          "breaking": c["breaking"], "label": c["detail"],
                          "effect": "breaking" if c["breaking"] else "compatible_change",
                          "contract": True,
                          **({"error_status": c["status"]} if c["kind"] == "error_status_removed" else {})})
    for c in event_changes:
        changed_components.append({"type": "event_schema" if c["seeds"][0].startswith(cmp_base.service + ":eschema:") else "event_topic",
                                   "name": c["element"], "change": c["kind"], "breaking": c["breaking"], "rule": c["rule"],
                                   "effect": "breaking" if c["breaking"] else "compatible_change", "detail": c["detail"], "file": c["file"],
                                   "line": c["line"], **({"topic": c["topic"]} if c.get("topic") else {})})
        for s in c["seeds"]:
            seeds.append({"node": s, "kind": "breaking" if c["breaking"] else "nonbreaking", "breaking": c["breaking"], "label": c["detail"],
                          "effect": "breaking" if c["breaking"] else "compatible_change"})
    data_components = []
    for c in data_changes:
        comp = {"type": "db_column" if c["column"] else "db_table",
                "name": f"{c['table']}.{c['column']}" if c["column"] else c["table"], "change": c["kind"],
                "breaking": c["breaking"], "effect": "breaking" if c["breaking"] else "compatible_change", "detail": c["detail"], "file": c["file"], "line": c["line"], "database": c["database"]}
        changed_components.append(comp)
        data_components.append((comp, c))
        for s in c["seeds"]:
            seeds.append({"node": s["node"], "kind": "breaking" if c["breaking"] else "nonbreaking", "breaking": c["breaking"],
                          "label": c["detail"], "access": s["access"], "effect": "breaking" if c["breaking"] else "compatible_change",
                          "data": {"table": c["table"], "column": c["column"], "kind": c["kind"], "database": c["database"]}})
    # FR-041: a stored procedure / view / trigger whose definition changed reaches everything that calls or reads it
    base_procs, head_procs = {p["name"]: p for p in cmp_base.procedures}, {p["name"]: p for p in head_ex.procedures}
    proc_db = database_of(head_ex)
    for name in sorted(set(base_procs) | set(head_procs)):
        b, h = base_procs.get(name), head_procs.get(name)
        if b and h and b["digest"] == h["digest"]:
            continue
        p = h or b
        if b is None:
            kind, breaking, detail = "procedure_added", False, f"{p['kind']} {name} added"
        elif h is None:
            kind, breaking, detail = "procedure_removed", True, f"{p['kind']} {name} removed"
        elif b["signature"] != h["signature"]:
            kind, breaking, detail = "procedure_signature_changed", True, f"{p['kind']} {name} signature changed: {h['signature'][:120]}"
        else:
            moved = [f"now writes {', '.join(sorted(set(h['writes']) - set(b['writes'])))}" if set(h["writes"]) - set(b["writes"]) else "",
                     f"no longer writes {', '.join(sorted(set(b['writes']) - set(h['writes'])))}" if set(b["writes"]) - set(h["writes"]) else ""]
            kind, breaking = "procedure_body_changed", False
            detail = f"{p['kind']} {name} body changed" + "".join(f"; {m}" for m in moved if m)
        covered_files.add(p["file"])
        changed_components.append({"type": "db_procedure", "name": name, "change": kind, "breaking": breaking,
                                   "effect": "breaking" if breaking else "compatible_change", "detail": detail, "file": p["file"],
                                   "line": p["line"], "database": proc_db})
        if kind != "procedure_added":
            seeds.append({"node": proc_id(proc_db, name), "kind": "breaking" if breaking else "nonbreaking", "breaking": breaking,
                          "label": detail, "effect": "breaking" if breaking else "compatible_change"})
            data_changes.append({"kind": kind, "breaking": breaking, "procedure": name})
    for fid, how in fn_changes:
        effect, why = classify_function(fid, base_fn, head_fn)
        changed_components.append({"type": "function", "name": fid, "change": how, "effect": effect, "detail": f"{base_fn[fid].qualname}: {why}"})
        if effect == "no_functional_change":
            continue                                    # a documentation-only change reaches nothing
        # only a call that can no longer work (a removed function still called, a signature its unchanged callers no longer match) is
        # breaking for severity; any other change to a function alters behaviour, which consumers must retest but which breaks no contract
        seeds.append({"node": fid, "kind": "breaking" if effect == "breaking" else "nonbreaking", "breaking": effect == "breaking",
                      "label": f"{how}: {base_fn[fid].qualname} - {why}", "effect": effect})
    for fid in added_fns:
        changed_components.append({"type": "function", "name": fid, "change": "added", "effect": "compatible_change",
                                   "detail": f"{head_fn[fid].qualname}: added"})
    # configuration and environment variables: a changed key reaches every function that reads it; a new read is told to the tester
    config_error = None
    try:
        cfg_change = tsrc.config_change(base_sha, head_sha, changed_files, base_ex.functions, head_ex.functions, excl)
    except gitutil.GitError as e:
        cfg_change, config_error = {"key_changes": [], "read_changes": [], "parsed_files": [], "unparsed_files": []}, str(e)[:200]
    covered_files |= set(cfg_change["parsed_files"])
    config_components = []
    for c in cfg_change["key_changes"]:
        readers = [r for r in c["readers"] if r["function"]]
        comp = {"type": "config_key", "name": c["key"], "change": c["change"], "effect": "behaviour_change" if readers else "unknown",
                "detail": f"configuration {c['key']} {configkeys.CHANGE_TEXT[c['change']]} {c['file']}"
                          + (f"; read by {len(readers)} function(s)" if readers else "; no analysed code reads it"), "file": c["file"]}
        config_components.append(comp)
        for r in readers:
            seeds.append({"node": r["function"], "kind": "nonbreaking", "breaking": False, "effect": "behaviour_change",
                          "label": f"configuration {c['key']} {configkeys.CHANGE_TEXT[c['change']]} {c['file']}; "
                                   f"{r['function'].split('::')[-1]} reads it"})
    for r in cfg_change["read_changes"]:
        config_components.append({"type": "config_key", "name": r["key"], "change": r["change"],
                                  "effect": "behaviour_change" if r["change"] == "newly_read" else "compatible_change",
                                  "detail": f"{(r['function'] or r['file']).split('::')[-1]} "
                                            + ("now reads" if r["change"] == "newly_read" else "no longer reads") + f" configuration {r['key']}"
                                            + ("" if r["change"] != "newly_read" else f" (set in {', '.join(r['set_in'][:2])})" if r["set_in"]
                                               else " (not set in any configuration file of the repository)"),
                                  "file": r["file"], "line": r["line"]})
    changed_components += config_components
    file_level = []
    for status, path in changed_files:
        if is_test_path(path, test_files) or path.endswith((".md", ".txt")):
            continue
        bf, hf = cmp_base.file_facts.get(path), head_ex.file_facts.get(path)
        if (bf is not None or hf is not None) and (bf is not None or status.startswith("A")) and (hf is not None or status.startswith("D")):
            # the file was read at every revision it exists in: classify the edit outside its functions instead of treating it as a whole
            comps, sds, unattributed = _outside_functions(path, bf, hf, cmp_base, req.target)
            if path in covered_files:                   # its functions changed too: keep what changed outside them, nothing else
                comps = [c for c in comps if c["change"] != "no_functional_change"]
            changed_components += comps
            seeds += sds
            if not unattributed or path in covered_files:
                continue
        elif path in covered_files:
            continue
        ctype = "config" if path.endswith((".yaml", ".yml", ".toml", ".cfg", ".json", ".ini")) else "file"
        changed_components.append({"type": ctype, "name": path, "change": "file_level", "effect": "unknown"})
        file_level.append(path)
        for f in base_ex.functions:
            if f.file == path:
                seeds.append({"node": f.id, "kind": "unclassified", "breaking": False,
                              "label": f"file-level change in {path}", "effect": "unknown"})
    if changed_files and only_tests:
        change_type = "test_only"
    elif changed_components and all(c.get("effect") == "no_functional_change" for c in changed_components):
        change_type = "no_functional_change"
    elif any(c["type"].startswith("api") for c in changed_components):
        change_type = "api_change"
    elif any(c["type"].startswith("event") for c in changed_components):
        change_type = "event_change"
    elif data_changes:
        change_type = "data_change"
    elif file_level or (config_components and not fn_changes and not added_fns):
        change_type = "config_or_file_change"
    else:
        change_type = "implementation_change"

    # ---- 3. graph + evidence snapshot ---------------------------------------------------------------------
    g, graph_version = _graph_for_analysis(store, extracts, req, [s["node"] for s in seeds])
    telemetry.record_graph(g)
    # the changed repository as a consumer: calls that now reach another endpoint, or nothing (a front end calling a back end)
    call_changes = consumer_call_changes(g, req.target, base_ex, head_ex, extracts, tuple(req.strip_prefixes))

    def ep_text(nid):
        n = g.nodes.get(nid) or {}
        return f"{n.get('method', '')} {n.get('route') or n.get('path') or nid} ({n.get('repo')})".strip()
    for c in call_changes:
        fn, cs = c["function"].split("::")[-1], c["callsite"]
        call = f"{cs.method or 'GET'} {cs.norm_path}"
        if c["kind"] == "broken" and c.get("same_call"):
            detail = (f"{fn} still calls {call}, which no analysed service provides any more (it reached "
                      f"{', '.join(ep_text(e.dst) for e in c['lost'])} before this change)")
            change, effect = "call_broken", "breaking"
        elif c["kind"] == "broken":
            detail = (f"{fn} no longer reaches {', '.join(ep_text(e.dst) for e in c['lost'])}: it now calls {call}, which no analysed "
                      "service provides")
            change, effect = "call_broken", "breaking"
        elif c["kind"] == "ambiguous":
            names = ", ".join(sorted({x.split(":", 1)[0] for x in c["candidates"]})[:4])             # endpoint ids start with their service
            detail, change, effect = (f"{fn} calls {call}, which {len(c['candidates'])} analysed services provide ({names}): TIA can no longer tell "
                                      "which one it reaches"), "call_ambiguous", "unknown"
        elif c["kind"] == "unresolved":
            detail, change, effect = f"{fn} now calls {call}, which no analysed service provides", "call_unresolved", "unknown"
        elif c["kind"] == "reaches":
            detail, change, effect = f"{fn} now calls {ep_text(c['endpoint'])}", "call_added", "behaviour_change"
        else:
            detail, change, effect = f"{fn} no longer calls {ep_text(c['endpoint'])}", "call_removed", "compatible_change"
        c["detail"] = detail
        changed_components.append({"type": "api_call", "name": cs.id, "change": change, "effect": effect, "detail": detail,
                                   "file": cs.file, "line": cs.line, "function": c["function"],
                                   **({"provider_endpoint": c["endpoint"]} if c.get("endpoint") else {}),
                                   **({"previous_endpoints": [e.dst for e in c["lost"]]} if c.get("lost") else {})})
    ev = req.evidence or {}
    runtime_labels = apply_runtime(g, extracts, ev.get("runtime_edge", []))      # this analysis's copy of the graph only
    smap = merged_service_map(extracts)
    smap["criticality"] = {**smap["criticality"], **cfg.criticality}      # the tenant's registry wins over a service's own file
    stale_by_key = {r["key"]: r for r in req.stale_relationships}

    def edge_key(e):
        src = g.nodes.get(e.src)
        return f"{src['repo']}|{src.get('file')}|{e.dst}" if src else None

    def is_stale(e):
        return e.rel == "CONSUMES_API" and edge_key(e) in stale_by_key

    snap_src = sorted((r, e.commit, e.extractor_version) for r, e in extracts.items()) + [("head", req.target, head_sha)]
    snap_src += [("graph", graph_version),
                 ("stale", sorted((r["key"], r["stale_reason"], r.get("stale_since")) for r in req.stale_relationships)),
                 ("freshness", sorted((r, sorted(f.items())) for r, f in req.freshness.items() if r in extracts)),
                 ("evidence", sorted((k, sorted(x["id"] for x in v)) for k, v in ev.items() if v))]
    snapshot_id = "snap-" + hashlib.sha256(repr((snap_src, cfg.ident(CONFIG_VERSION))).encode()).hexdigest()[:12]
    seeds = [s for s in seeds if s["node"] in g.nodes]

    # ---- 4. bounded traversal (confirmed edges first, then inferred) -----------------------------------------
    reached: dict[str, dict] = {}
    truncated, trunc_reason = False, None
    tests_seen, tests_capped = [0], [False]
    t_trav = time.monotonic()        # the time budget limits the traversal itself, not the reading and graph building before it

    def bfs(allow_inferred: bool):
        nonlocal truncated, trunc_reason
        for si, s in enumerate(seeds):
            visited = {s["node"]}
            dq = deque([(s["node"], [s["node"]], [])])
            while dq:
                node, path, edges = dq.popleft()
                if req.max_depth and len(edges) >= req.max_depth:
                    if g.impacted_by(node):
                        truncated, trunc_reason = True, f"traversal depth limit ({req.max_depth}) reached"
                    continue
                if g.nodes[node]["type"] == "test":
                    continue
                acc = s.get("access")           # a seed that only breaks writers (new required column) follows WRITES, not READS
                for nxt, e in g.impacted_by(node):
                    if nxt in visited or (e.status == INFERRED and not allow_inferred):
                        continue
                    if acc and e.rel in ("READS", "WRITES") and e.rel != ("WRITES" if acc == "write" else "READS"):
                        continue
                    if req.time_budget_s and time.monotonic() - t_trav > req.time_budget_s:
                        truncated, trunc_reason = True, "analysis time budget exceeded"
                        return
                    visited.add(nxt)
                    p, ed = path + [nxt], edges + [e]
                    is_test_node = g.nodes[nxt]["type"] == "test"
                    if nxt not in reached:
                        # tests are leaves (never expanded) and associations, not impact: they have their own, larger limit, so a
                        # heavily tested function does not truncate the impact itself
                        if is_test_node:
                            if req.max_results and tests_seen[0] >= req.max_results * 5:
                                tests_capped[0] = True
                                continue
                            tests_seen[0] += 1
                        elif req.max_results and len(reached) - tests_seen[0] >= req.max_results:
                            truncated, trunc_reason = True, f"result limit ({req.max_results}) reached"
                            return
                        reached[nxt] = {"path": p, "edges": ed, "seeds": [si]}
                    elif si not in reached[nxt]["seeds"]:
                        reached[nxt]["seeds"].append(si)
                    dq.append((nxt, p, ed))

    if req.max_depth or req.max_results:
        bfs(False)                                   # a tenant's configured limits: the bounded search, which can stop at them
        if not truncated:
            bfs(True)
    else:
        trunc_reason = reach_all(g, seeds, reached, t_trav, req.time_budget_s)       # the whole impact, in linear time
        truncated = trunc_reason is not None
    _at_proposed_revision(g, reached, seeds, req.target, base_fn, head_fn, cmp_base, head_ex, changed_files)

    # ---- 5. findings -----------------------------------------------------------------------------------------
    target_service = base_ex.service
    tests_reached = {n: r for n, r in reached.items() if g.nodes[n]["type"] == "test"}
    findings = []
    head_entities = {e.id: e for e in head_ex.entities}

    through, last_hop = {}, {}                   # node -> tests reached through it / tests whose last step is from it
    for tn, tr in tests_reached.items():
        if tr["edges"][-1].rel != "TESTS":
            continue
        also = tr.get("also", ())
        for x in set(tr["path"][:-1]) | set(also):
            through.setdefault(x, []).append(tn)
        for x in {tr["path"][-2]} | set(also):
            last_hop.setdefault(x, []).append(tn)

    tests_of: dict = {}

    def tests_for(node, direct=False):
        """Tests reached through `node`; direct=True: only the tests associated with `node` itself (an entry point's own tests, a function's
        own tests), not every test reached through it on the way to other entry points. Worked out once per node (a function shared by
        thousands of entry points is on every one of their paths); each caller gets its own copies, which enrich_tests adds states to."""
        key = (node, direct)
        if key not in tests_of:
            tests_of[key] = _tests_for(node, direct)
        return [dict(t) for t in tests_of[key]]

    def _tests_for(node, direct):
        out = []
        own = {s: e for s, e in g.impacted_by(node) if e.rel == "TESTS"} if direct else {}
        if direct:
            cands = set(last_hop.get(node, ())) | {tn for tn in own if tn in tests_reached and tests_reached[tn]["edges"][-1].rel == "TESTS"}
        else:
            cands = through.get(node, ())
        for tn in cands:
            tr = tests_reached[tn]
            te = own.get(tn) or tr["edges"][-1]
            out.append({"test": tn, "name": g.nodes[tn]["name"], "file": g.nodes[tn]["file"],
                        "repo": g.nodes[tn]["repo"], "association": te.strategy,
                        "evidence_status": te.status,
                        **({"inference_rule": te.rule} if te.rule else {}),
                        **({"added_by_change": True} if g.nodes[tn].get("added") else {})})
        return sorted(out, key=lambda t: t["test"])

    kind_mask, type_mask, label_order = {}, {}, sorted(range(len(seeds)), key=lambda i: seeds[i]["label"])
    for i, s in enumerate(seeds):
        kind_mask[s["kind"]] = kind_mask.get(s["kind"], 0) | (1 << i)
        t = g.nodes[s["node"]]["type"] if s["node"] in g.nodes else None
        type_mask[t] = type_mask.get(t, 0) | (1 << i)

    def change_label(b: int) -> str:
        """The labels of the changed components in bitset b, sorted; a long list is cut at LABELS_SHOWN with a count of the rest."""
        labels, seen_bits = [], 0
        for i in label_order:
            if b >> i & 1:
                lb = seeds[i]["label"]
                if not labels or labels[-1] != lb:
                    if len(labels) == LABELS_SHOWN:
                        break
                    labels.append(lb)
                seen_bits |= 1 << i
        rest = bin(b & ~seen_bits).count("1")
        return "; ".join(labels) + (f"; and {rest} more changed component(s)" if rest else "")

    def mapped_columns(ent, table):
        cols = set(ent.columns) if ent.table == table else set()
        for jt in ent.join_tables:
            if jt["table"] == table:
                cols |= set(jt["columns"])
        return cols

    def fixed_in_head(seed, ent_id):
        """True when the head revision no longer maps what the migration removes (the entity is updated in the same change)."""
        d, he = seed.get("data") or {}, head_entities.get(ent_id)
        if he is None:
            return True
        t, c, k = d.get("table"), d.get("column"), d.get("kind")
        tables = {he.table} | {jt["table"] for jt in he.join_tables}
        if k in ("table_dropped", "table_renamed"):
            return t not in tables
        if k in ("column_dropped", "column_renamed"):
            return c not in mapped_columns(he, t)
        if k == "column_added_required":
            return c in mapped_columns(he, t)
        return False

    def entity_finding(node, r):
        nd = g.nodes[node]
        sds = [seeds[i] for i in r["seeds"]]
        kinds = {s["kind"] for s in sds}
        kind = "breaking" if "breaking" in kinds else "nonbreaking" if "nonbreaking" in kinds else "unclassified"
        status = _path_status(r["edges"], is_stale)
        same_repo = nd["repo"] == req.target
        writers_only = all(s.get("access") == "write" for s in sds)
        accessors = []
        for fn, e in g.impacted_by(node):
            if e.rel in ("READS", "WRITES") and g.nodes[fn]["type"] == "function" and not (writers_only and e.rel == "READS"):
                accessors.append({"function": g.nodes[fn]["name"], "op": "read" if e.rel == "READS" else "write",
                                  "repo": nd["repo"], "file": g.nodes[fn].get("file"), "line": e.evidence.get("line")})
        accessors.sort(key=lambda a: (a["function"], a["op"]))
        if writers_only and not accessors:
            return None                  # a new required column only breaks services that insert; this one never writes
        fixed = same_repo and all(fixed_in_head(s, node) for s in sds)
        structural = any((s.get("data") or {}).get("kind") in ("table_dropped", "table_renamed", "column_dropped", "column_renamed")
                         for s in sds)
        crit = smap["criticality"].get(nd["service"])
        sev, rule = compute_data(kind, status, same_repo, fixed, structural, crit, cfg)
        ex = extracts[nd["repo"]]
        db, dsrc = nd["database"], (ex.service_map or {}).get("database_source")
        what = sorted({(f"column {d['table']}.{d['column']}" if d.get("column") and d["kind"] != "column_added_required"
                        else f"table {d['table']}") for d in (s.get("data") or {} for s in sds) if d})
        n_read = sum(1 for a in accessors if a["op"] == "read")
        n_write = sum(1 for a in accessors if a["op"] == "write")
        if accessors:
            uniq = sorted({a["function"] for a in accessors})
            names = ", ".join(uniq[:3]) + (", ..." if len(uniq) > 3 else "")
            acc_text = f"{n_read} analysed function(s) read it and {n_write} write it ({names})"
        else:
            acc_text = "no analysed function reads or writes it"
        label = change_label(bits_of(r["seeds"]))
        where = f"{nd['repo']}:{nd.get('file')}:{nd.get('line')}"
        reason = (f"{nd['service']} maps {nd['name']} ({where}) to {', '.join(what)} in database {db}; {acc_text}. "
                  f"Change: {label}." + (" The entity mapping is updated in the same change." if fixed else ""))
        tests = tests_for(node)
        limitations = []
        if not same_repo:
            limitations.append(f"Linked to the changed table through database '{db}' "
                               f"({'declared in tia-services.yaml' if dsrc == 'declared' else 'named by spring.datasource.url'})")
        if any((s.get("data") or {}).get("kind") in ("column_type_changed", "column_made_required") for s in sds):
            limitations.append("Type and nullability compatibility of the mapping is not evaluated")
        if ex.data_unknowns:
            limitations.append(f"{nd['service']} also has data access that is not analysed (see unknowns)")
        if not same_repo and not tests:
            limitations.append("No relevant test evidence found in the analysed sources")
        if not smap["criticality"]:
            limitations.append("Service criticality not configured")
        verification = [f"Review the mapping of {nd['name']} ({where}) against the migration"]
        if tests:
            verification.append(run_text(tests))
        elif not same_repo:
            verification.append(f"Identify and run data-access tests for {nd['service']} (none found in analysed sources)")
        if not same_repo:
            verification.append("Verify the migration against the deployed version of this service")
        return {
            "component": nd["service"], "repository": nd["repo"], "node": node, "node_type": "entity",
            "impact_type": "data", "severity": sev, "severity_rule": rule,
            "material": is_material(sev, kind == "breaking" and not fixed), "evidence_status": status,
            "resolution_strategy": r["edges"][-1].strategy, "reason": reason, "change_nature": kind, "depth": len(r["edges"]),
            "path": [{"node": n, "type": g.nodes[n]["type"], "repo": g.nodes[n]["repo"], "file": g.nodes[n].get("file"),
                      "line": g.nodes[n].get("line")} for n in r["path"]],
            "path_edges": [{"rel": e.rel, "status": e.status, "strategy": e.strategy} for e in r["edges"]],
            "evidence": r["edges"][-1].evidence,
            "data": {"entity": nd["name"], "table": nd["table"], "database": db, "database_source": dsrc,
                     "accessors": accessors[:20], "accessor_count": len(accessors),
                     "changes": sorted({s["label"] for s in sds})},
            "tests": tests, "limitations": limitations, "required_verification": verification}
    for node, r in reached.items():
        nd = g.nodes[node]
        typ = nd["type"]
        cross = nd["repo"] != req.target
        if typ == "function" and nd.get("file") and is_test_path(nd["file"]):
            continue                         # a helper in test code is traversed (its tests count) but is not an affected component
        if typ == "entity":
            ef = entity_finding(node, r)
            if ef:
                findings.append(ef)
            continue
        if typ == "listener":
            impact = "event"
        elif typ in ("callsite", "contract_ref", "runtime_ref"):
            sb = bits_of(r["seeds"])
            seed_types = {t for t, m in type_mask.items() if t is not None and sb & m}
            impact = ("contract" if seed_types & {"schema", "endpoint"} else
                      "transitive" if seed_types & {"table", "column"} else "direct")
        elif typ == "endpoint" and cross:
            impact = "transitive"
        elif typ == "function" and not cross:
            impact = "direct"
        elif typ == "procedure" or (typ == "function" and any(e.strategy == "sql" for e in r["edges"])):
            impact = "data"                                           # FR-041: reached through SQL (a procedure, embedded SQL)
        else:
            continue
        sb = bits_of(r["seeds"])
        kinds = {k for k, m in kind_mask.items() if sb & m}
        kind = "breaking" if "breaking" in kinds else "nonbreaking" if "nonbreaking" in kinds else "unclassified"
        # plan B6b: when the only breaking change on the path is a removed error status, a consumer that checks that status breaks; one
        # that does not is listed for review, not as breaking
        status_note = None
        if kind == "breaking" and typ in ("callsite", "contract_ref", "runtime_ref"):
            removed = [seeds[i] for i in r["seeds"] if seeds[i].get("breaking")]
            if removed and all("error_status" in s for s in removed):
                gone = {s["error_status"] for s in removed}
                checks = set(nd.get("handles_statuses") or [])
                if checks & gone:
                    status_note = (f"The consumer checks status {', '.join(map(str, sorted(checks & gone, key=str)))}, which the provider "
                                   "no longer returns")
                elif typ == "callsite":
                    kind = "nonbreaking"
                    status_note = (f"The consumer does not check status {', '.join(map(str, sorted(gone, key=str)))}: the removed error is "
                                   "listed for review, not as breaking")
        status = _path_status(r["edges"], is_stale)
        comp_service = nd["service"]
        crit = smap["criticality"].get(comp_service)
        sev, rule = compute(kind, status, cross, crit, cfg)
        cons = next((e for e in r["edges"] if e.rel in ("CONSUMES_API", "CONSUMES_EVENT")), None)
        tests = tests_for(node)
        limitations = []
        if status == INFERRED:
            limitations.append("Relationship is inferred (" + ", ".join(sorted({e.rule for e in r["edges"] if e.rule}))
                               + "); confirm the provider mapping before relying on it")
        if status == STALE:
            srec = next(stale_by_key[edge_key(e)] for e in r["edges"] if is_stale(e))
            limitations.append(f"Stale relationship ({srec['stale_reason']}): {srec['stale_detail']}. It cannot be verified "
                               "against the consumer's latest source; confirm before relying on it")
        if kind == "unclassified":
            limitations.append("File-level analysis: the change could not be classified at symbol level")
        if status_note:
            limitations.append(status_note)
        if cross and not tests:
            limitations.append("No relevant test evidence found in the analysed sources")
        if not smap["criticality"]:
            limitations.append("Service criticality not configured")
        label = change_label(sb)
        ev0 = cons.evidence if cons else {"repo": nd["repo"], "file": nd.get("file"), "line": nd.get("line")}
        where = f"{nd['repo']}:{nd.get('file')}:{nd.get('line')}" if typ != "runtime_ref" else "runtime telemetry"
        if typ in ("callsite", "contract_ref", "runtime_ref"):
            how = {"R1": "through a generated client", "R2": "through a fully resolved HTTP call",
                   "R3": "through a declared contract", "R5": "through a unique path match", "R6": "through calls observed at runtime"}
            strat = (cons.strategy or "").split("+")[0] if cons else ""
            reason = (f"{comp_service} depends on the changed provider {how.get(strat, 'via a resolved call')} at {where}. "
                      f"Change: {label}." + (" The relationship is stale: it could not be verified against the latest source."
                                              if status == STALE else ""))
        elif typ == "listener":
            consumed = [e for e in r["edges"] if e.rel == "CONSUMES_EVENT"]
            last = consumed[-1] if consumed else cons
            topic_node = last.dst if last else ""
            how_e = "declares in tia-services.yaml that it consumes" if last and last.strategy == "E2" else "consumes"
            # FR-042: an event reached through other consumers that re-publish (topic -> consumer -> topic ...) names each hop
            hops = [g.nodes.get(n, {}).get("name", n) for n in r["path"] if g.nodes.get(n, {}).get("type") == "topic"]
            via_hops = (" (reached through " + " -> ".join(hops) + ", each consumer re-publishing)") if len(hops) > 1 else ""
            reason = (f"{comp_service} {how_e} topic {g.nodes.get(topic_node, {}).get('name', topic_node)} at {where}{via_hops}. "
                      f"Change: {label}.")
            ev0 = last.evidence if last else ev0
        elif impact == "data":
            steps = []
            for e in r["edges"]:
                if e.strategy == "sql":
                    s_, d_ = g.nodes[e.src], g.nodes[e.dst]
                    verb = {"READS": "reads", "WRITES": "writes", "CALLS": "calls"}[e.rel]
                    what = {"table": "table", "column": "column", "procedure": d_.get("kind", "procedure")}.get(d_["type"], d_["type"])
                    steps.append(f"{s_.get('name')} {verb} {what} {d_.get('name')} ({e.evidence.get('file')}:{e.evidence.get('line')})")
            sql_ev = next((e.evidence for e in reversed(r["edges"]) if e.strategy == "sql"), None)
            ev0 = sql_ev or ev0
            reason = (f"{comp_service}: " + "; ".join(reversed(steps)) + f". SQL evidence: {sql_ev.get('sql') or 'definition'}. Change: {label}."
                      if steps else f"{nd.get('name')} in {where} depends on the changed data. Change: {label}.")
        elif typ == "endpoint":
            reason = f"{comp_service} endpoint {nd['method']} {nd['path']} depends on the changed component transitively ({where}). Change: {label}."
        else:
            reason = f"{nd.get('name')} in {where} calls or depends on the changed component. Change: {label}."
        verification = []
        if tests:
            verification.append(run_text(tests))
        elif cross:
            verification.append(f"Identify and run consumer tests for {comp_service} (none found in analysed sources)")
        if cross:
            verification.append("Verify compatibility with the deployed consumer version")
        if typ == "runtime_ref" and nd["repo"] is None:
            limitations.append("The caller is outside the analysed repositories: it is known only from runtime telemetry")
        findings.append({
            "component": comp_service, "repository": nd["repo"] or "(outside the analysed repositories)", "node": node, "node_type": typ,
            "impact_type": impact, "severity": sev, "severity_rule": rule,
            "material": is_material(sev, kind == "breaking"),
            "evidence_status": status,
            **({"resolution_strategy": cons.strategy} if cons else {"resolution_strategy": "sql"} if impact == "data" else {}),
            **({"inference_rule": sorted({e.rule for e in r["edges"] if e.rule})[0]} if status == INFERRED else {}),
            "reason": reason, "change_nature": kind, "depth": len(r["edges"]),
            "path": [{"node": n, "type": g.nodes[n]["type"], "repo": g.nodes[n]["repo"],
                      "file": g.nodes[n].get("file"), "line": g.nodes[n].get("line")} for n in r["path"]],
            "path_edges": [{"rel": e.rel, "status": e.status, "strategy": e.strategy} for e in r["edges"]],
            "evidence": ev0, "tests": tests, "limitations": limitations, "required_verification": verification})
    # stale relationships whose evidence can no longer be read (e.g. the consumer file no longer parses) are not in the
    # graph at all, but the consumer may still depend on the changed provider: report them as stale, not as absent
    affected_eps = {n for n, r in reached.items() if g.nodes[n]["type"] == "endpoint" and g.nodes[n]["repo"] == req.target}
    affected_eps |= {s["node"] for s in seeds if g.nodes[s["node"]]["type"] == "endpoint"}
    covered_keys = {edge_key(e) for r in reached.values() for e in r["edges"] if e.rel == "CONSUMES_API"}
    stale_on_change = []
    for srec in sorted(req.stale_relationships, key=lambda x: x["key"]):
        ep = srec["provider_endpoint"]
        if srec["provider_repo"] != req.target or srec["consumer_repo"] == req.target or ep not in affected_eps:
            continue
        stale_on_change.append(srec)
        if srec["key"] in covered_keys:
            continue
        sds = [seeds[i] for i in reached[ep]["seeds"]] if ep in reached else [s for s in seeds if s["node"] == ep]
        kinds = {s["kind"] for s in sds}
        kind = "breaking" if "breaking" in kinds else "nonbreaking" if "nonbreaking" in kinds else "unclassified"
        sev, rule = compute(kind, STALE, True, smap["criticality"].get(srec["consumer_service"]), cfg)
        label = change_label(bits_of(reached[ep]["seeds"]) if ep in reached else bits_of(i for i, s in enumerate(seeds) if s["node"] == ep))
        where = f"{srec['consumer_repo']}:{srec['consumer_file']}:{srec['consumer_line']}"
        findings.append({
            "component": srec["consumer_service"], "repository": srec["consumer_repo"], "node": srec["key"],
            "node_type": "callsite", "impact_type": "contract", "severity": sev, "severity_rule": rule,
            "material": is_material(sev, kind == "breaking"), "evidence_status": STALE,
            "resolution_strategy": srec["strategy"],
            "reason": (f"{srec['consumer_service']} previously depended on {srec['method']} {srec['path']} ({where}), but that "
                       f"relationship is stale and could not be re-verified. Change: {label}."),
            "change_nature": kind, "depth": 1,
            "path": [{"node": ep, "type": "endpoint", "repo": req.target, "file": g.nodes[ep].get("file"), "line": g.nodes[ep].get("line")},
                     {"node": srec["key"], "type": "callsite", "repo": srec["consumer_repo"], "file": srec["consumer_file"],
                      "line": srec["consumer_line"]}],
            "path_edges": [{"rel": "CONSUMES_API", "status": STALE, "strategy": srec["strategy"]}],
            "evidence": {"repo": srec["consumer_repo"], "file": srec["consumer_file"], "line": srec["consumer_line"],
                         "commit": srec.get("last_confirmed_consumer_commit")},
            "tests": [],
            "limitations": [f"Stale relationship ({srec['stale_reason']}): {srec['stale_detail']}. It cannot be verified "
                            "against the consumer's latest source; confirm before relying on it"],
            "required_verification": [f"Re-scan {srec['consumer_repo']} and confirm whether it still calls "
                                      f"{srec['method']} {srec['path']}",
                                      "Verify compatibility with the deployed consumer version"]})
    # a call of the changed repository that no longer reaches any service: it fails at run time (a consumer-side contract break)
    for c in call_changes:
        if c["kind"] != "broken":
            continue
        cs, prev = c["callsite"], c["lost"][0]
        status = SOURCE_CONFIRMED if all(e.status != INFERRED for e in c["lost"]) else INFERRED
        sev, rule = compute("breaking", status, True, smap["criticality"].get(head_ex.service_of(cs.file)), cfg)
        pn = g.nodes.get(prev.dst) or {}
        same = next((f for f in findings if f["node"] == cs.id), None)
        if same is not None:                         # the change reaches this call through its provider too: one finding, the stronger one
            if SEVERITY_ORDER.index(sev) > SEVERITY_ORDER.index(same["severity"]):
                same["severity"], same["severity_rule"] = sev, rule
            same["material"], same["change_nature"] = True, "breaking"
            same["reason"] = same["reason"].rstrip() + " " + c["detail"][0].upper() + c["detail"][1:] + "."
            continue
        findings.append({
            "component": head_ex.service_of(cs.file), "repository": req.target, "node": cs.id, "node_type": "callsite",
            "impact_type": "contract", "severity": sev, "severity_rule": rule, "material": is_material(sev, True), "evidence_status": status,
            "resolution_strategy": prev.strategy, "reason": c["detail"] + ".", "change_nature": "breaking", "depth": 1,
            "path": [{"node": prev.dst, "type": "endpoint", "repo": pn.get("repo"), "file": pn.get("file"), "line": pn.get("line")},
                     {"node": cs.id, "type": "callsite", "repo": req.target, "file": cs.file, "line": cs.line}],
            "path_edges": [{"rel": "CONSUMES_API", "status": status, "strategy": prev.strategy}],
            "evidence": {"repo": req.target, "file": cs.file, "line": cs.line, "commit": head_sha},
            "tests": [], "limitations": ([f"The call was linked to {', '.join(e.dst for e in c['lost'])} by a unique path match (inferred): "
                                          "confirm which service the base URL points to"] if status == INFERRED else []),
            "required_verification": [f"Confirm the new call {cs.method or 'GET'} {cs.norm_path} exists in the service it is sent to "
                                      "(or add it there)", f"Run the {head_ex.service_of(cs.file)} flows that use it end to end"]})
    # plan C3 (10 Dec 2026): a breaking change to an endpoint of the changed repository that no analysed repository calls is a finding of
    # its own. Callers outside the analysed repositories (front ends, partners, other teams) cannot be seen. Before, such a change was
    # only a changed component, and the report said "N low" with nothing needing attention.
    with_consumer = {p["node"] for f in findings
                     if f["repository"] != req.target or f["node_type"] in ("callsite", "contract_ref", "runtime_ref") for p in f["path"]}
    # only a breaking change to the endpoint's own contract (its route, parameters, request or response schema, errors): a data or code
    # change that merely reaches an endpoint through its handler is not a contract change of that endpoint
    broken_eps: dict = {}
    for s in seeds:
        n = s["node"]
        if (s.get("breaking") and s.get("contract") and n in g.nodes and g.nodes[n]["type"] == "endpoint"
                and g.nodes[n]["repo"] == req.target):
            broken_eps.setdefault(n, set()).add(s["label"])
    for n, r in reached.items():
        nd = g.nodes[n]
        if nd["type"] == "endpoint" and nd["repo"] == req.target:
            labels = {seeds[i]["label"] for i in r["seeds"] if seeds[i].get("breaking") and seeds[i].get("contract")}
            if labels:
                broken_eps.setdefault(n, set()).update(labels)
    internal_paths = {ex.service: [str(p) for p in (ex.service_map or {}).get("internal_paths") or []] for ex in extracts.values()}
    for n in sorted(broken_eps):
        nd = g.nodes[n]
        if n in with_consumer or (nd.get("file") and is_test_path(nd["file"])):
            continue
        ep_path = nd.get("path") or ""
        internal = any(ep_path.startswith(p) for p in internal_paths.get(nd["service"], []))
        sev, rule = compute_no_known_consumer(internal)
        labels = "; ".join(sorted(x for x in broken_eps[n] if x)) or "breaking change"
        tests = tests_for(n, direct=True)
        findings.append({
            "component": nd["service"], "repository": nd["repo"], "node": n, "node_type": "endpoint", "impact_type": "contract",
            "severity": sev, "severity_rule": rule, "material": True, "evidence_status": SOURCE_CONFIRMED,
            "reason": (f"{nd['service']} endpoint {nd.get('method')} {ep_path} changes in a breaking way ({labels}) and no analysed "
                       "repository calls it. Callers outside the analysed repositories (front ends, partners, other teams) cannot be "
                       "seen, so treat the change as breaking for them."
                       + (" The service declares this path internal (tia-services.yaml internal_paths)." if internal else "")),
            "change_nature": "breaking", "depth": 0,
            "path": [{"node": n, "type": "endpoint", "repo": nd["repo"], "file": nd.get("file"), "line": nd.get("line")}],
            "path_edges": [], "evidence": {"repo": nd["repo"], "file": nd.get("file"), "line": nd.get("line"), "commit": base_sha},
            "tests": tests,
            "limitations": ["No consumer was found in the analysed repositories; consumers elsewhere are not visible to the analysis"],
            "required_verification": [f"Find every caller of {nd.get('method')} {ep_path} (front ends, partner integrations, other teams) "
                                      "and confirm each is updated, or keep the old contract working (for example the old route "
                                      "beside the new one)"] + ([run_text(tests)] if tests else [])})
    # plan B8: drift the change adds between the specification and the code is a low finding (never breaking on its own); drift that
    # already existed is counted in the report, not repeated on every pull request
    for d in drift_report["new"]:
        findings.append({
            "component": head_ex.service_of(d["file"]), "repository": req.target, "node": d["endpoint"], "node_type": "endpoint",
            "impact_type": "contract", "severity": "low", "severity_rule": d["rule"], "material": False,
            "evidence_status": SOURCE_CONFIRMED, "reason": f"Specification drift: {d['detail']}.", "change_nature": "nonbreaking",
            "depth": 0, "path": [{"node": d["endpoint"], "type": "endpoint", "repo": req.target, "file": d["file"], "line": d["line"]}],
            "path_edges": [], "evidence": {"repo": req.target, "file": d["file"], "line": d["line"], "commit": head_sha,
                                           **({"spec_file": d["spec_file"], "spec_line": d["spec_line"]} if d.get("spec_file") else {})},
            "tests": [], "limitations": [],
            "required_verification": ["Update the specification or the code so they agree; consumers generated from the specification "
                                      "follow the specification"]})
    # the tenant's policy, applied once to the finished findings: severity overrides (each records the default it replaced) and the
    # materiality thresholds. Under the default policy this changes nothing.
    for f in findings:
        sev, ov = apply_override(f["severity"], f["severity_rule"], cfg)
        if ov:
            f["severity"], f["severity_override"] = sev, ov
            f["limitations"] = list(f.get("limitations", [])) + [f"Severity set by tenant configuration {cfg.id} ({ov['default']} under the default rules)"]
        f["material"] = is_material(f["severity"], f["change_nature"] == "breaking" and f["severity_rule"] != "SEV-DATA-UPDATED", cfg)
    findings.sort(key=lambda f: (-SEVERITY_ORDER.index(f["severity"]), f["depth"], f["component"], f["node"]))
    for i, f in enumerate(findings, 1):
        f["id"] = f"F{i}"
    scope = test_scope(g, extracts, reached, seeds, tests_for, _path_status, req.target, head_ex, is_stale)
    scope["config_checks"] = configkeys.checks(cfg_change, g, scope["entry_points"] + scope["code_without_entry_point"], req.target)
    scope["regression"] = regression.select(scope, extracts, req.target, head_ex.manual_tests)
    # long per-entry test lists are capped here (testscope.TESTS_LISTED), not after the evidence states of every listed test were worked
    # out: Elasticsearch (100,000 tests, a change reaching 45,000 functions) spent most of 49 minutes on tests the cap then dropped.
    # Every test reached stays in the report: the ones a capped list no longer names are added to test_recommendations (lane_tests).
    lane_tests: dict = {}             # test -> its identity, the reasons the lists gave it (in their order) and the entry it was last under
    for k in ("entry_points", "code_without_entry_point"):
        for e in scope.get(k) or []:
            for t in e.get("tests") or []:
                info = lane_tests.setdefault((t["repo"], t["file"], t["name"]), {
                    "test": {x: t.get(x) for x in ("name", "file", "repo", "association", "evidence_status")}, "reasons": [], "seen": set()})
                why = f"tests {e.get('label') or e['entry_point']} ({t.get('association')})"
                if why not in info["seen"]:
                    info["seen"].add(why)
                    info["reasons"].append(why)
                info["last"] = (e["node"], e["type"] == "endpoint")
    for k in ("entry_points", "code_without_entry_point"):
        cap_section(scope.get(k) or [])
    for f in findings:
        rt = runtime_of(f, runtime_labels)
        if rt:
            f["runtime"] = rt
    analysed_revs = {r: e.commit for r, e in extracts.items()}
    builds = build_view(extracts, ev.get("build", []), analysed_revs, req.target, base_sha, head_sha) if ev.get("build") else None
    deploy = (deployment_view(extracts, ev.get("deployment", []), analysed_revs, req.target, base_sha, head_sha, builds)
              if ev.get("deployment") else None)
    if deploy:
        for f in findings:
            if f["repository"] != req.target:
                f["deployed"] = deploy["by_repo"].get(f["repository"], {})
                f["limitations"] = list(f.get("limitations", [])) + deployment_limitations(f, deploy)

    # ---- 6. unknowns, coverage, status ----------------------------------------------------------------------------
    unknowns = []
    if base_sha == head_sha:
        unknowns.append({"area": "empty_change", "affects_confidence": True,
                         "reason": "base and proposed revisions are the same commit, so there is no change to analyse; "
                                   "check the base branch (for a pull request, the default branch may not be its target)"})
    if g.unresolved:
        unknowns.append({"area": "unresolved_outbound_calls", "count": len(g.unresolved), "affects_confidence": True,
                         "reason": f"{len(g.unresolved)} outbound call site(s)/contract interaction(s) could not be resolved to a provider.",
                         "items": g.unresolved})
    naming_ambiguous = getattr(g, "naming_ambiguous", [])
    if naming_ambiguous:
        unknowns.append({"area": "tests_not_linked_by_name", "count": len(naming_ambiguous), "affects_confidence": False,
                         "reason": f"{len(naming_ambiguous)} test file(s) are named like several equally near modules (such as test_api.py) "
                                   "and import none of them; they were not linked to any of them by name alone.",
                         "items": naming_ambiguous[:50]})
    contract_or_endpoint_involved = bool(contract_changes) or any(
        g.nodes[n]["type"] == "endpoint" and g.nodes[n]["repo"] == req.target for n in reached) or any(
        g.nodes[s["node"]]["type"] == "function" and any(
            e.rel == "HANDLES" for e in [x for _, x in g.impacted_by(s["node"])]) for s in seeds)
    topics_hit = sorted({n for n in set(reached) | {s["node"] for s in seeds} if g.nodes.get(n, {}).get("type") == "topic"}
                        | {e.dst for s in seeds for _, e in g.impacted_by(s["node"]) if e.rel == "USES_SCHEMA" and g.nodes.get(e.dst, {}).get("type") == "topic"}
                        | {n for s in seeds for n, e in g.impacted_by(s["node"]) if g.nodes.get(n, {}).get("type") == "topic"})
    no_consumer = [g.nodes[t]["name"] for t in topics_hit if not any(e.rel == "CONSUMES_EVENT" for _, e in g.impacted_by(t))]
    if no_consumer:
        unknowns.append({"area": "event_consumers_unknown", "affects_confidence": True, "count": len(no_consumer),
                         "reason": "No analysed repository consumes " + ", ".join(no_consumer) + ": consumers outside the analysed repositories "
                                   "cannot be seen.", "items": [{"topic": t} for t in no_consumer]})
    if contract_or_endpoint_involved:
        unknowns.append({"area": "event_consumers", "affects_confidence": True,
                         "reason": "Event consumers are analysed for Kafka (code and tia-services.yaml declarations) only; consumers over other "
                                   "messaging (AMQP, JMS, cloud queues) are not seen."})
        unknowns.append({"area": "external_consumers", "affects_confidence": True,
                         "reason": f"Consumers outside the {len(extracts)} analysed repositories cannot be seen; "
                                   "no external consumer inventory is connected."})
        unknowns.append({"area": "compatibility_not_evaluated", "affects_confidence": False,
                         "reason": "Compatibility was not evaluated for: " + ", ".join(NOT_EVALUATED) + "."})
    if not smap["criticality"]:
        unknowns.append({"area": "service_criticality", "affects_confidence": False,
                         "reason": "Service criticality is not configured; all services are treated as non-critical."})
    if g.ambiguous_calls:
        unknowns.append({"area": "ambiguous_intra_repo_calls", "count": g.ambiguous_calls, "affects_confidence": True,
                         "reason": f"{g.ambiguous_calls} intra-repository call candidate(s) matched more than one function; "
                                   "they are linked as inferred CALLS (INF-CALL-AMBIGUOUS), not as confirmed edges."})
    if getattr(g, "ambiguous_dropped", 0):
        from .graph import AMBIGUOUS_MAX
        unknowns.append({"area": "calls_too_ambiguous", "count": g.ambiguous_dropped, "affects_confidence": True,
                         "reason": f"{g.ambiguous_dropped} call(s) have no declared receiver type and name a function shared by more than "
                                   f"{AMBIGUOUS_MAX} functions of the repository: they are not linked (they would link to all of them), so impact "
                                   "through them is not followed."})
    if data_changes:
        mapped_by: dict = {}
        for s in seeds:
            if g.nodes[s["node"]]["type"] in ("table", "column"):
                mapped_by.setdefault(s["node"], sorted({n for n, e in g.impacted_by(s["node"]) if e.rel in ("MAPS_TO", "MAPS_COLUMN") or (e.rel in ("READS", "WRITES") and e.strategy == "sql")}))
        unmapped = []
        for comp, c in data_components:
            ents = sorted({n for s in c["seeds"] for n in mapped_by.get(s["node"], [])})
            if c["seeds"]:
                comp["mapped_by"] = [{"entity": n, "repo": g.nodes[n]["repo"], "service": g.nodes[n]["service"]} for n in ents]
                if not ents:
                    unmapped.append({"repo": req.target, "file": c["file"], "line": c["line"], "detail": c["detail"]})
        if unmapped:
            unknowns.append({"area": "data_change_not_mapped", "affects_confidence": False, "count": len(unmapped),
                             "reason": "No analysed ORM mapping uses the changed table/column, so no consumer was found; services "
                                       "that reach it through raw SQL or an unanalysed repository would not appear.",
                             "items": unmapped})
        data_unk = [{"repo": r, **u} for r, e in sorted(extracts.items()) for u in e.data_unknowns]
        if data_unk:
            unknowns.append({"area": "data_access_not_analysed", "affects_confidence": True, "count": len(data_unk),
                             "reason": f"{len(data_unk)} data access declaration(s) could not be analysed (raw SQL, EntityManager/"
                                       "JDBC, repository methods or table names that cannot be resolved), so data impact may be "
                                       "understated.", "items": data_unk[:100]})
        no_db = [{"repo": r, "service": e.service} for r, e in sorted(extracts.items()) if e.entities and not database_declared(e)]
        if no_db:
            unknowns.append({"area": "database_identity", "affects_confidence": True, "count": len(no_db),
                             "reason": f"{len(no_db)} service(s) map tables without a declared database (database: in "
                                       "tia-services.yaml or a literal spring.datasource.url); each is assumed to use its own "
                                       "database, so none is linked to the changed table unless it is the changed repository itself.",
                             "items": no_db})
    bad_mig = [{"repo": req.target, "file": m.file, **u} for m in changed_migrations for u in m.unparsed]
    if bad_mig:
        unknowns.append({"area": "unparsed_migration_statements", "affects_confidence": True, "count": len(bad_mig),
                         "reason": f"{len(bad_mig)} statement(s) in the changed migrations could not be analysed, so their "
                                   "effect on the schema is unknown.", "items": bad_mig})
    if getattr(g, "sql_unresolved", None) and (data_changes or any(s["node"].startswith("proc:") for s in seeds)):
        unknowns.append({"area": "procedures_not_found", "affects_confidence": True, "count": len(g.sql_unresolved),
                         "reason": f"{len(g.sql_unresolved)} stored-procedure call(s) name a procedure whose definition is not in the analysed "
                                   "repositories, so the tables it reads and writes are unknown.", "items": g.sql_unresolved[:100]})
    if not data_changes and any(u.get("kind") == "dynamic_sql" for e in extracts.values() for u in e.data_unknowns):
        dyn = [{"repo": r, **u} for r, e in sorted(extracts.items()) for u in e.data_unknowns if u.get("kind") == "dynamic_sql"]
        unknowns.append({"area": "dynamic_sql", "affects_confidence": False, "count": len(dyn),
                         "reason": f"{len(dyn)} SQL statement(s) build a table or procedure name at run time and cannot be read.",
                         "items": dyn[:100]})
    overridden = [f for f in findings if f.get("severity_override")]
    if overridden:
        by_rule: dict = {}
        for f in overridden:
            by_rule[f["severity_override"]["rule"]] = by_rule.get(f["severity_override"]["rule"], 0) + 1
        unknowns.append({"area": "severity_overridden", "affects_confidence": False, "count": len(overridden),
                         "reason": f"{len(overridden)} finding(s) have a severity set by this tenant's configuration ({cfg.id}) instead of the "
                                   "default rules; each records the default it replaced.",
                         "items": [{"rule": r, "count": n} for r, n in sorted(by_rule.items())]})
    if config_error:
        unknowns.append({"area": "configuration_not_analysed", "affects_confidence": True,
                         "reason": f"Configuration keys and environment-variable reads could not be compared ({config_error}): functions that "
                                   "read a changed setting may be missing from the impact."})
    unset = sorted({r["key"] for r in cfg_change["read_changes"] if r["change"] == "newly_read" and not r["set_in"]})
    if unset:
        unknowns.append({"area": "configuration_outside_repository", "affects_confidence": False, "count": len(unset),
                         "reason": "The change reads configuration that no file in the repository sets (" + ", ".join(unset[:10]) + "). Its value "
                                   "comes from the environment, a pipeline or a vault, which TIA cannot see: confirm it is set wherever the "
                                   "change is deployed.", "items": [{"key": k} for k in unset]})
    if file_level:
        unknowns.append({"area": "file_level_analysis", "affects_confidence": True,
                         "reason": "Symbol-level comparison unavailable for: " + ", ".join(file_level) + " (file-level analysis)."})
    unsupported = {r: e.non_python_files for r, e in extracts.items() if e.non_python_files}
    if unsupported:
        unknowns.append({"area": "unsupported_language_files", "affects_confidence": True,
                         "reason": "Files in unsupported languages were not analysed.", "files_by_repo": unsupported})
    struct_only = [{"repo": r, "language": lang, "files": n} for r, e in sorted(extracts.items())
                   for lang, n in sorted((e.structure_only or {}).items())]
    if struct_only:
        by_lang: dict = {}
        for x in struct_only:
            by_lang[x["language"]] = by_lang.get(x["language"], 0) + x["files"]
        total = sum(by_lang.values())
        unknowns.append({"area": "structure_only_languages", "affects_confidence": contract_or_endpoint_involved, "count": total,
                         "reason": f"{total} file(s) in " + ", ".join(f"{k} ({v})" for k, v in sorted(by_lang.items())) + " were read for functions, "
                                   "classes, calls and tests only: their HTTP routes, outbound HTTP calls, request and response schemas and data "
                                   "access are not analysed, so a service written in these languages may serve or call the changed code without "
                                   "appearing in this report.", "items": struct_only})
    routes_unk = [{"repo": r, **x} for r, e in sorted(extracts.items()) for x in e.route_unknowns]
    if routes_unk:
        unknowns.append({"area": "routes_not_resolved", "affects_confidence": True, "count": len(routes_unk),
                         "reason": f"{len(routes_unk)} declared route(s) could not be resolved to a handler (an include, router or view TIA "
                                   "cannot follow), so endpoints may be missing and their consumers unseen.", "items": routes_unk[:100]})
    http_libs = [{"repo": r, **x} for r, e in sorted(extracts.items()) for x in e.unsupported_clients]
    if http_libs:
        libs = sorted({x["library"] for x in http_libs})
        unknowns.append({"area": "unsupported_http_clients", "affects_confidence": True, "count": len(http_libs),
                         "reason": "Outbound calls made through " + ", ".join(libs) + " are not analysed, so consumers that "
                                   "use them cannot be seen.", "items": http_libs})
    if repo_failures:
        unknowns.append({"area": "inaccessible_repositories", "affects_confidence": True,
                         "reason": "Some repositories could not be read.", "items": repo_failures})
    all_failures = [{"repo": r, **ff} for r, e in extracts.items() for ff in e.files_failed]
    # the proposed revision is only diffed (the graph uses base), so its parse failures must be reported too
    all_failures += [{"repo": req.target, "revision": "proposed", **ff} for ff in head_ex.files_failed]
    # A file that does not parse can hide what is in it. It matters for this analysis when it is in the changed repository or in a
    # repository the change reaches, or when the change reaches something another repository could use (an endpoint, a contract, an
    # event, a table): then an unreadable file anywhere could hold a consumer. A change that stays inside its repository cannot be
    # hidden by a file elsewhere: those failures are listed, but do not make the analysis partial.
    involved = {req.target} | {g.nodes[n]["repo"] for n in reached} | {f["repository"] for f in findings}
    crosses = bool(contract_changes or event_changes or data_changes or topics_hit) or contract_or_endpoint_involved or any(
        g.nodes[n]["type"] in ("endpoint", "callsite", "contract_ref", "listener", "table", "column", "entity", "procedure") for n in reached)
    # a file in a structure-only language (tia.lang.generic: Bash, Ruby, ...) is never read for routes, calls or data, so failing to read
    # it hides none of those: it matters only when the change edits it
    from .graph import _structural
    edited = {p for _, p in (changed_files or ())}
    could_hide = lambda x: not _structural(x["file"]) or x["file"] in edited                   # noqa: E731
    parse_failures = [x for x in all_failures if (crosses or x["repo"] in involved) and could_hide(x)]
    elsewhere = [x for x in all_failures if x not in parse_failures]
    if parse_failures:
        unknowns.append({"area": "parse_failures", "affects_confidence": True,
                         "reason": f"{len(parse_failures)} file(s) failed to parse.", "items": parse_failures})
    if elsewhere:
        unknowns.append({"area": "parse_failures_elsewhere", "affects_confidence": False, "count": len(elsewhere),
                         "reason": f"{len(elsewhere)} file(s) failed to parse that cannot hide an affected component: they are in repositories "
                                   "this change does not reach (and it reaches nothing another repository could use), or in a language TIA reads "
                                   "for structure only (never for routes, calls or data) and not edited by this change.", "items": elsewhere})
    # context paths that a configuration repository sets for services (Spring Cloud Config shared/<service>.yml) are not applied automatically:
    # an analysis must not depend on which other repositories happened to be scanned. Say so, with the setting that would apply them.
    ext = {}
    for e in extracts.values():
        ext.update(e.external_context_paths or {})
    services = {e.service: e for e in extracts.values()}
    missing_cp = sorted({cp for svc, cp in ext.items() if svc in services and not services[svc].context_path
                         and cp not in tuple(req.strip_prefixes)})
    if missing_cp:
        unknowns.append({"area": "context_paths_not_applied", "affects_confidence": True,
                         "reason": "A configuration repository sets servlet context paths for some services (" + ", ".join(missing_cp) + "). Calls that go through "
                                   "them are matched only if the tenant configuration lists them in paths.strip_prefixes.",
                         "items": [{"service": s_, "context_path": cp} for s_, cp in sorted(ext.items()) if cp in missing_cp]})
    if unevaluated:
        unknowns.append({"area": "changes_not_evaluated", "affects_confidence": True,
                         "reason": "Declarations in file(s) that do not parse at the proposed revision could not be compared with the base ("
                                   + ", ".join(f"{n} {k}" for k, n in sorted(unevaluated.items())) + "): they are NOT reported as removed, "
                                   "and whether they changed is unknown.",
                         "items": [{"repo": req.target, "file": f} for f in sorted(unparsed)]})
    if truncated:
        unknowns.append({"area": "truncated_traversal", "affects_confidence": True, "reason": trunc_reason})
    if tests_capped[0] and req.max_results:
        unknowns.append({"area": "tests_truncated", "affects_confidence": False,
                         "reason": f"More than {req.max_results * 5} associated tests were reached; the first {req.max_results * 5} are listed."})
    stale_scans = [{"repo": r, **req.freshness[r]} for r in sorted(extracts)
                   if req.freshness.get(r, {}).get("scan_status") == "failed"]
    if stale_scans:
        parts = [f"'{x['repo']}': the latest scan failed ({(x.get('scan_error') or 'unknown error')[:120]}); analysed its last "
                 f"successful scan ({x.get('last_successful_scan') or 'unknown time'}) at revision {extracts[x['repo']].commit[:7]}"
                 for x in stale_scans]
        unknowns.append({"area": "repository_freshness", "affects_confidence": True,
                         "reason": "Analysis used stale data: " + "; ".join(parts) + ".", "items": stale_scans})
    if stale_on_change:
        unknowns.append({"area": "stale_relationships", "affects_confidence": True, "count": len(stale_on_change),
                         "reason": f"{len(stale_on_change)} previously confirmed consumer relationship(s) on the changed "
                                   "provider could not be re-verified and are reported as stale.",
                         "items": [{"repo": x["consumer_repo"], "file": x["consumer_file"], "stale_reason": x["stale_reason"],
                                    "detail": x["stale_detail"]} for x in stale_on_change]})

    if truncated or repo_failures or parse_failures or stale_scans:
        status = PARTIAL
    elif any(u["affects_confidence"] for u in unknowns):
        status = COMPLETE_WITH_GAPS
    else:
        status = COMPLETE

    material = [f for f in findings if f["material"]]
    summary = {"findings": len(findings), "material_findings": len(material),
               "by_severity": {s: sum(1 for f in findings if f["severity"] == s) for s in reversed(SEVERITY_ORDER)},
               "by_evidence_status": {}}
    for f in findings:
        summary["by_evidence_status"][f["evidence_status"]] = summary["by_evidence_status"].get(f["evidence_status"], 0) + 1
    if not findings:
        summary["message"] = ("No downstream impact was identified within the analysed scope (see coverage and unknowns); "
                              "this is not proof that no impact exists.")
        if file_level and not seeds:
            summary["message"] = ("The changed code could not be compared symbol by symbol (file-level analysis: " + ", ".join(file_level[:5])
                                  + ("..." if len(file_level) > 5 else "") + "), so its impact is unknown, not none: review what calls it.")
    if change_type == "test_only":
        summary["message"] = "Test-only change; no production components affected within the analysed scope."
    if change_type == "no_functional_change":
        summary["message"] = ("No functional change (comments, docstrings, formatting or imports only); no behaviour changed, so nothing "
                              "needs retesting.")

    # issue keys (PAY-4521) the change names: its commit messages, then the pull request's title and branch (docs/KF-BRIDGE.md section 13).
    # Recorded in every report as change.issue_keys, so a Knowledge Fabric question about a story finds its analyses.
    issue_refs = []
    if base_sha != head_sha:
        try:
            for sha, msg in tsrc.commit_messages(base_sha, head_sha):
                issue_refs += [{"key": k, "commit": sha, "subject": msg.splitlines()[0][:200] if msg else ""} for k in kf_issue_keys(msg)]
        except gitutil.GitError:
            pass
    for src, text in (("pull_request_title", req.pr_title), ("branch", req.pr_branch)):
        issue_refs += [{"key": k, "commit": None, "source": src, "subject": (text or "")[:200]} for k in kf_issue_keys(text or "")]
    aid = (f"tia-pr-{req.pull_request}-{head_sha[:7]}" if req.pull_request is not None
           else "tia-" + hashlib.sha256(f"{req.target}|{base_sha}|{head_sha}|{snapshot_id}".encode()).hexdigest()[:12])
    report = {
        "analysis_id": aid, "status": status, "summary": summary,
        "change": {"repository": req.target, "service": target_service, "pull_request": req.pull_request,
                   **({"pull_request_title": req.pr_title[:300]} if req.pr_title else {}), **({"branch": req.pr_branch[:250]} if req.pr_branch else {}),
                   "issue_keys": list(dict.fromkeys(r["key"] for r in issue_refs)),
                   "change_record": req.change_record, "base_revision": base_sha, "proposed_revision": head_sha,
                   "change_type": change_type, "changed_components": changed_components,
                   "tests_in_changed_repository": [
                       {"test": n, "name": g.nodes[n]["name"], "association": r["edges"][-1].strategy,
                        "evidence_status": r["edges"][-1].status}
                       for n, r in sorted(tests_reached.items()) if g.nodes[n]["repo"] == req.target]},
        "evidence_snapshot_id": snapshot_id,
        "coverage": {
            "repositories_analysed": [{"repo": r, "service": e.service, "commit": e.commit,
                                       "files_analysed": e.files_analysed, "files_failed": len(e.files_failed),
                                       "freshness": {**req.freshness.get(r, {"scan_status": "unknown"}),
                                                     "analysed_revision": e.commit}}
                                      for r, e in sorted(extracts.items())],
            "repositories_inaccessible": repo_failures,
            **g.resolution_stats,
            **({"data": ds} if (ds := data_summary(extracts)) else {}),
            "traversal": {"max_depth": req.max_depth or None, "max_results": req.max_results or None, "truncated": truncated,
                          "reached": len(reached), "limits": "configured" if (req.max_depth or req.max_results or req.time_budget_s) else "none"},
            **({"configuration": {"id": cfg.id, "version": cfg.version,
                                  "settings_changed": [d["path"] for d in config_diff(DEFAULT.to_dict(), cfg.to_dict())][:50]}}
               if not cfg.is_default else {}),
            "criticality_configured": bool(smap["criticality"])},
        "findings": findings, "test_scope": scope, "unknowns": unknowns, "policy_results": [],
        # plan B8: drift between OpenAPI documents and the code - what this change adds, fixes, and what already existed
        "spec_drift": {"new": drift_report["new"], "new_unverified": drift_report["new_unverified"][:50],
                       "resolved": drift_report["resolved"][:50], "existing": drift_report["existing"]},
        "generated_at": _now(), "configuration_version": cfg.ident(CONFIG_VERSION),
        "extractor_versions": dict(EXTRACTOR_VERSIONS)}
    # Pulse ports: structural overlay, communities, architecture diagram, finding catalog packaging (derived context, not evidence)
    # changed_files holds (status, path) pairs from git: the overlay matches on the paths
    # both overlays cover the changed repository only: its paths are what changed, and a reader may not see the others
    gkey = (graph_version, len(g.edges))            # the graph this analysis used (runtime evidence adds edges to its own copy)
    structural = structure_mod.analyse(g, {p for _, p in changed_files or ()}, repo=req.target, cache_key=gkey)
    report["structural_risk"] = structural
    cm = communities_mod.cluster(g, repo=req.target, cache_key=gkey)
    if cm.get("file_community"):                     # the files this change touches or reaches (a large repository's whole map is megabytes)
        relevant = {p for _, p in changed_files} | {g.nodes[n].get("file") for n in reached if n in g.nodes}
        cm = {**cm, "file_community": {f: c for f, c in cm["file_community"].items() if f in relevant}}
    report["communities"] = cm
    for f in findings:
        if f.get("repository") != req.target:
            continue                                     # the overlay's paths belong to the changed repository
        ev_file = (f.get("evidence") or {}).get("file") or next((p.get("file") for p in f.get("path") or [] if p.get("file")), None)
        for note in structure_mod.limitations_for_file(ev_file, structural):
            if note not in f.setdefault("limitations", []):
                f["limitations"].append(note)
    enrich_all(findings)
    report["architecture_diagram"] = diagram_mod.build_architecture_diagram(g, report)
    # FR-022 to FR-029: what the ingested evidence says about the tests, the runtime and the deployments (informational unknowns only:
    # missing evidence limits what the report can say, it does not make the static analysis less complete)
    te = TestEvidence(extracts, ev.get("test_run", []), ev.get("coverage", []),
                      {r: ([head_sha, base_sha] if r == req.target else [e.commit]) for r, e in extracts.items()})
    no_ci = enrich_tests(g, report, te, base_fn, req.target, lane_tests)
    if no_ci:
        report["unknowns"].append({"area": "ci_results_unavailable", "affects_confidence": False, "count": len(no_ci),
                                   "reason": f"No CI test results have been ingested for {len(no_ci)} repository(ies) with relevant tests: their tests "
                                             "are listed as associated, not as passed or failed.", "items": [{"repo": r} for r in no_ci]})
    if not ev.get("coverage"):
        report["unknowns"].append({"area": "coverage_unavailable", "affects_confidence": False,
                                   "reason": "No coverage has been ingested: whether a test executes a component is unknown, not 'no'."})
    if ev.get("runtime_edge"):
        envs = sorted({x["data"].get("environment") or "unspecified" for x in ev["runtime_edge"]})
        report["unknowns"].append({"area": "runtime_evidence_scope", "affects_confidence": False,
                                   "reason": f"Runtime observations cover {', '.join(envs)}; a dependency not observed in that window may still exist."})
    else:
        report["unknowns"].append({"area": "runtime_evidence_absent", "affects_confidence": False,
                                   "reason": "No runtime evidence has been ingested: relationships come from source and contracts only, and a "
                                             "dependency not seen in them is not excluded."})
    if deploy:
        report["deployments"] = deploy
        if deploy["incomplete"]:
            report["unknowns"].append({"area": "environment_mapping_incomplete", "affects_confidence": False, "count": len(deploy["incomplete"]),
                                       "reason": "Deployment records are missing for some environments, so what runs there is unknown.",
                                       "items": [{"repo": x["repo"], "environments": x["environments_without_record"]} for x in deploy["incomplete"]]})
    else:
        report["unknowns"].append({"area": "deployment_evidence_absent", "affects_confidence": False,
                                   "reason": "No deployment records have been ingested: the revision running in each environment is unknown."})
    # FR-007: builds and their artifacts, failure signatures across the pinned test history (and incidents carrying the same signature)
    if builds:
        report["builds"] = {k: v for k, v in builds.items() if k != "_all"}
        if builds["proposed_revision_unbuilt"]:
            report["unknowns"].append({"area": "proposed_revision_not_built", "affects_confidence": False,
                                       "reason": f"No build record exists for the proposed revision {head_sha[:7]} of {req.target}: whether it "
                                                 "builds, and what it produces, is unknown."})
    else:
        report["unknowns"].append({"area": "build_evidence_absent", "affects_confidence": False,
                                   "reason": "No build records have been ingested: build status and the artifacts each revision produced are unknown."})
    if ev.get("test_run"):
        fs = failure_signatures(ev["test_run"], ev.get("incident", []), req.target, base_sha, head_sha)
        if fs["signatures"]:
            report["failure_signatures"] = fs
    # Knowledge Fabric: the business side of the change (docs/KF-BRIDGE.md), from the context the bridge captured and this
    # analysis pinned as evidence; never a live call. The changed service first, then every service with a material finding.
    kf = kf_canonical(cfg.knowledge_fabric)
    if kf["enabled"]:
        affected = list(dict.fromkeys([target_service] + [f["component"] for f in report["findings"] if f.get("material")]))
        repo_of = {e.service: r for r, e in extracts.items()}
        suite = {tc["id"] for e in extracts.values() for tc in e.manual_tests if tc.get("id")}
        ctx = (ev.get("kf_context") or [None])[0]
        # what the change touches (phase 7: screens, entities, tables and rules are shown only when touched): the changed components,
        # every finding's node and the nodes on its path
        touched = {c.get("name") for c in report["change"].get("changed_components", []) if c.get("name")}
        for c in report["change"].get("changed_components", []):                 # a changed column or table: its table, and the
            if c.get("type") in ("db_column", "db_table") and c.get("database") and c.get("name"):   # entities that map it
                touched |= {f"col:{c['database']}:{c['name']}", f"table:{c['database']}:{c['name'].split('.')[0]}"}
                touched |= {m.get("entity") for m in c.get("mapped_by") or [] if isinstance(m, dict)}
        for f in report["findings"]:
            touched.add(f.get("node"))
            touched |= {p.get("id") for p in f.get("path") or [] if isinstance(p, dict)}
        gap_rules = {(x.get("repo"), x.get("expr")) for gp in (report["test_scope"].get("rule_gaps") or [])     # the rule a consumer misses
                     for x in gp.get("applied_by", []) if isinstance(x, dict)}
        if gap_rules:
            touched |= {n for n, a in g.nodes.items() if a.get("type") == "rule" and (a.get("repo"), a.get("expr") or a.get("name")) in gap_rules}
        touched.discard(None)
        refs = issue_refs if kf["link_issue_keys"] else []
        eps: dict = {}
        for e in report["test_scope"].get("entry_points") or []:
            eps[e.get("service")] = eps.get(e.get("service"), 0) + 1
        section, kf_unknowns = kf_business_impact(ctx["data"] if ctx else None, affected, repo_of, suite, kf, touched=touched,
                                                  issue_refs=refs, target_repo=req.target, entry_points=eps)
        if section:
            section["paths"] = kf_business_paths(section, report["test_scope"])       # CONSUMER-VALUE-PLAN B.2
            report["business_impact"] = section
            reg = report["test_scope"].get("regression")
            if reg is not None:
                reg["knowledge_fabric"] = {"business_test_cases": section["summary"]["test_cases"],
                                           "not_in_repository_suite": section["summary"]["test_cases_not_in_repository_suite"],
                                           "headline": section["summary"]["headline"]}
        report["unknowns"] += kf_unknowns
    # FR-033/034/036: the tenant's release policy, evaluated on this report (owners: the tenant registry wins over tia-services.yaml)
    owners = {**{e.service: str(e.service_map["owner"]) for e in extracts.values() if (e.service_map or {}).get("owner")}, **cfg.ownership}
    report["owners"] = {s: owners[s] for s in sorted({f["component"] for f in report["findings"]} | {target_service}) if s in owners}
    pol = evaluate_policy(report, cfg.policies, smap["criticality"], owners, [{**x["data"], "evidence_id": x["id"]} for x in ev.get("approval", [])])
    report["policy"] = {k: pol[k] for k in ("mode", "outcome", "blocking")}
    report["policy_results"] = pol["results"]
    # PL-011: nothing that looks like a credential may leave in a report, whatever the source code contained
    cap_section(report["findings"])                  # long per-item test lists: see testscope.TESTS_LISTED (all tests stay in the report)
    for k in ("entry_points", "code_without_entry_point"):
        cap_section((report.get("test_scope") or {}).get(k) or [])
    report, in_report = scrub_json(report)
    in_source = {r: e.secrets_withheld for r, e in sorted(extracts.items()) if e.secrets_withheld}
    if head_ex.secrets_withheld and head_ex.secrets_withheld > in_source.get(req.target, 0):
        in_source[req.target] = head_ex.secrets_withheld
    if in_report or in_source:
        report["unknowns"].append({
            "area": "secrets_withheld", "affects_confidence": False, "count": in_report + sum(in_source.values()),
            "reason": f"{in_report + sum(in_source.values())} secret-like value(s) found in the analysed source or evidence were withheld "
                      "from TIA's records and this report. Treat them as exposed and rotate them.",
            "items": [{"repo": r, "count": c} for r, c in in_source.items()]})
    if rec:
        rec.put_snapshot(snapshot_id, {
            "id": snapshot_id, "target": req.target, "target_base": base_sha, "target_head": head_sha,
            "revisions": {r: e.commit for r, e in sorted(extracts.items())},
            "extractor_versions": dict(EXTRACTOR_VERSIONS), "config_version": CONFIG_VERSION, "graph_id": graph_version,
            "tenant_config": {"version": cfg.version, "digest": cfg.digest, "settings": cfg.to_dict()},
            "strip_prefixes": list(req.strip_prefixes), "exclude_patterns": list(excl),
            "test_naming": req.test_naming,
            "max_depth": req.max_depth, "max_results": req.max_results, "time_budget_s": req.time_budget_s,
            "freshness": {r: f for r, f in sorted(req.freshness.items()) if r in extracts},
            "stale_relationships": req.stale_relationships,
            "evidence_ids": {k: sorted(x["id"] for x in v) for k, v in ev.items() if v}})
        rec.put_analysis(report)
        rec.audit("analysis_completed", analysis_id=aid, status=status, snapshot=snapshot_id, findings=len(findings))
    return report
