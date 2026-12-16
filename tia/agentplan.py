"""The agent plan of one analysed change (schema tia.agent-plan/1; docs/plans/AGENT-TEST-PLAN.md): ONE response a test automation agent
acts on without another call in the common case. MCP ``get_change_test_plan``, REST GET /api/v1/impact-analyses/{id}/agent-plan.

It is the test pyramid's items (already limited to what the reader may see, with agent results applied) with, per item, what an agent
would otherwise fetch or guess:

* the endpoint's digest (inputs and rules, success status, response fields, errors documented and returned by code, a sample request),
* assertions, each naming where its expected result comes from (oracle source); an item TIA cannot give an expected result for is
  ``needs_oracle``, never ``write``;
* preconditions, credentials by reference (an environment variable name, never a value), side effects (tables, other services),
* how to run each existing test (runner, command, folder), where to write a new one and a test to copy the style of,
* confidence (exact / probable / heuristic, a path as strong as its weakest edge), graph distance, reason codes, technique, acceptance.

Around the items: a summary, risk as likelihood times impact with its drivers, how complete the analysis is, the blind spots (what could
hide impact), the blast radius by kind, specification drift, business impact, and paging. Concise plans stay under 30,000 characters and
detailed ones under 48,000 (Claude Code moves a tool result over 50,000 characters into a file); the rest is behind ``next_cursor``.

Built by rules from the analysis, its extracts and its graph: no model, and the same change gives the same plan.
"""
from __future__ import annotations

import base64
import hashlib
import json
import re
from typing import Optional

from . import testpyramid
from .graphschema import CONFIDENCE_TIERS, confidence_of, weakest
from .testrunners import command_for, language_of, suggest_test_file

SCHEMA = "tia.agent-plan/1"
SCHEMA_VERSION = "1.0.0"
SCHEMA_PATH = "/api/v1/agent-plan/schema"
FORMATS = ("concise", "detailed")
BUDGET = {"concise": 30_000, "detailed": 48_000}
DEFAULT_MAX = {"concise": 20, "detailed": 60}
MAX_ITEMS = 200
LIMITS = {"concise": {"inputs": 8, "errors": 8, "fields": 10, "tests": 3, "nodes": 25, "elements": 8, "assertions": 8, "blind": 10,
                      "components": 15, "drift": 3, "side": 8},
          "detailed": {"inputs": 40, "errors": 25, "fields": 40, "tests": 10, "nodes": 120, "elements": 30, "assertions": 25, "blind": 50,
                       "components": 60, "drift": 10, "side": 30}}
PLAN_STATUSES = testpyramid.STATUSES + ("needs_oracle",)
PRIORITIES = testpyramid.PRIORITIES
ORACLE_SOURCES = ("spec", "code_rule", "code_status", "business_rule", "business_test_case", "consumer_consistency", "http_semantics",
                  "security_guidance", "regression_observed", "framework_default", "none")
TECHNIQUES = ("equivalence_partitioning", "boundary_value_analysis", "decision_table", "specified_error", "state_transition",
              "crud_lifecycle", "idempotency", "security_candidate", "regression", "contract", "scenario")
ASPECTS = ("missing_input", "invalid_value", "allowed_values", "error_status", "rule", "call")
# kind -> (technique, reason codes, oracle source when nothing more precise is known)
KINDS = {
    "new_function": ("scenario", ["new_code"], "none"),
    "changed_function": ("regression", ["changed_code"], "regression_observed"),
    "changed_value": ("regression", ["changed_code"], "none"),
    "procedure_changed": ("regression", ["data_changed"], "regression_observed"),
    "data_change": ("regression", ["data_changed"], "regression_observed"),
    "event_change": ("contract", ["contract_changed"], "consumer_consistency"),
    "consumer_call": ("contract", ["changed_outbound_call"], "consumer_consistency"),
    "provider_contract": ("contract", ["contract_changed"], "spec"),
    "new_endpoint": ("scenario", ["new_code"], "spec"),
    "endpoint_behaviour": ("regression", ["changed_code_reached"], "regression_observed"),
    "consumer_reads": ("contract", ["consumer_of_changed_endpoint"], "consumer_consistency"),
    "declared_contract": ("contract", ["contract_changed"], "spec"),
    "reached_code": ("regression", ["changed_code_reached"], "regression_observed"),
    "missing_input": ("equivalence_partitioning", ["input_rule"], "framework_default"),
    "invalid_value": ("boundary_value_analysis", ["input_rule"], "framework_default"),
    "allowed_values": ("equivalence_partitioning", ["input_rule"], "code_rule"),
    "error_status": ("specified_error", ["error_status"], "spec"),
    "rule": ("decision_table", ["business_rule"], "code_rule"),
    "call": ("contract", ["consumer_of_changed_endpoint"], "consumer_consistency"),
    "config_key": ("regression", ["configuration_read"], "none"),
    "consistency": ("contract", ["consumers_must_agree"], "consumer_consistency"),
    "rule_gap": ("decision_table", ["rule_differs_between_channels"], "consumer_consistency"),
    "written_test_case": ("scenario", ["written_case_matches"], "business_test_case"),
    "page": ("scenario", ["screen_calls_changed_endpoint"], "regression_observed"),
    "security_check": ("security_candidate", ["security_candidate", "generated_design"], "security_guidance"),
    "crud_lifecycle": ("crud_lifecycle", ["generated_design"], "http_semantics"),
    "idempotency": ("idempotency", ["generated_design"], "http_semantics"),
    "decision_table": ("decision_table", ["generated_design", "changed_code"], "none"),
}
CHANGED_KINDS = {"new_endpoint", "new_function", "changed_function", "changed_value", "procedure_changed", "data_change", "event_change", "consumer_call",
                 "provider_contract", "declared_contract", "decision_table"}
NAME_ONLY = testpyramid.NAME_ONLY
NOTE = ("Built by rules from the analysis: every expected result names its source (oracle). 'regression_observed' is today's behaviour "
        "and may encode a bug; 'framework_default' is a status TIA assumes; 'confirm_first' and 'needs_oracle' items need a person before "
        "an agent writes a test. Coverage is static unless a result was posted. Credentials are references, never values.")


class CursorError(ValueError):
    pass


# ---- small helpers ------------------------------------------------------------------------------------------------------------------
def _statuses_in(text) -> list:
    return [int(x) for x in re.findall(r"\b([1-5]\d\d)\b", str(text or ""))]


def _resource(path: str, param: str) -> str:
    """/owners/{ownerId}/pets -> 'owners' for ownerId: the collection a path parameter names an item of."""
    segs = [s for s in (path or "").split("/") if s]
    for i, s in enumerate(segs):
        if s.strip("{}:") == param and i:
            return segs[i - 1]
    return "resource"


def _cred_ref(name: str) -> str:
    return "TEST_CREDENTIAL_" + (re.sub(r"[^A-Za-z0-9]+", "_", name or "default").strip("_").upper() or "DEFAULT")


def _cursor(offset: int, key: str) -> str:
    return base64.urlsafe_b64encode(json.dumps({"o": offset, "k": key}).encode()).decode().rstrip("=")


def _uncursor(cursor: str, key: str) -> int:
    try:
        d = json.loads(base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)).decode())
        offset = int(d["o"])
    except Exception as e:                                  # noqa: BLE001 - any malformed cursor is the same error for the caller
        raise CursorError("the cursor is not one this plan gave: ask again without it") from e
    if d.get("k") != key or offset < 0:
        raise CursorError("the cursor belongs to another plan or other filters (or the plan changed): ask again without it")
    return offset


def _size(x) -> int:
    return len(json.dumps(x, ensure_ascii=False, default=str))


# ---- the context of one plan ----------------------------------------------------------------------------------------------------------
class _Ctx:
    def __init__(self, rep: dict, extracts: dict, g, fmt: str):
        self.rep, self.ex, self.g, self.fmt, self.L = rep, extracts or {}, g, fmt, LIMITS[fmt]
        ts = rep.get("test_scope") or {}
        self.rows = {r.get("node"): r for r in (ts.get("entry_points") or []) + (ts.get("code_without_entry_point") or []) if r.get("node")}
        self.findings: dict = {}
        for f in rep.get("findings") or []:
            self.findings.setdefault(f.get("node"), f)
        ch = rep.get("change") or {}
        self.target = ch.get("repository")
        self.changed = ch.get("changed_components") or []
        self.changed_contracts = {c.get("name") for c in self.changed if c.get("type") in ("api_endpoint", "api_schema")}
        self.cards: dict = {}
        self.drift_cache: dict = {}
        self._pages = None
        self.tests_by_key: dict = {}
        for repo, x in self.ex.items():
            for t in x.tests:
                self.tests_by_key.setdefault((repo, t.file, t.name), t)

    def card(self, node: Optional[str]) -> Optional[dict]:
        if not node or self.g is None or node not in self.g.nodes or self.g.nodes[node].get("type") != "endpoint":
            return None
        if node not in self.cards:
            from .endpointcard import describe
            try:
                c = describe(self.ex, self.g, node, limit=self.L["fields"] * 2, drift_cache=self.drift_cache)
            except Exception:                               # noqa: BLE001 - a digest is extra: the item stands without it
                c = None
            self.cards[node] = c if c and c.get("status") == "ok" else None
        return self.cards[node]

    def pages(self) -> dict:
        if self._pages is None:
            from .automation import ui_inventory
            try:
                self._pages = {(p["repo"], p["page"]): p for p in ui_inventory(self.ex)}
            except Exception:                               # noqa: BLE001
                self._pages = {}
        return self._pages

    def extract_of(self, repo):
        return self.ex.get(repo)


# ---- one item -------------------------------------------------------------------------------------------------------------------------
def _confidence(it: dict, row: Optional[dict]) -> str:
    if it.get("source") == "test_design":
        return "heuristic" if it.get("status") == "confirm_first" else "exact"
    tiers = [confidence_of((it.get("why") or {}).get("evidence_status") or (row or {}).get("evidence_status") or "source_confirmed")]
    for e in (row or {}).get("path_edges") or []:
        tiers.append(confidence_of(e.get("status"), e.get("strategy")))
    return weakest(tiers)


def _distance(it: dict, row: Optional[dict], finding: Optional[dict]) -> Optional[int]:
    if it["kind"] in CHANGED_KINDS:
        return 0
    if row is not None and row.get("depth") is not None:
        return int(row["depth"])
    if finding is not None and finding.get("depth") is not None:
        return int(finding["depth"])
    return None


def _crossed(row: Optional[dict]) -> int:
    repos = [p.get("repo") for p in (row or {}).get("path") or [] if p.get("repo")]
    return sum(1 for a, b in zip(repos, repos[1:]) if a != b)


def digest(card: dict, L: dict) -> dict:
    """The part of describe_endpoint an agent needs to call the endpoint and check its answer."""
    ep = card["endpoint"]
    inputs = []
    for i in card.get("inputs") or []:
        d = {k: i.get(k) for k in ("name", "in", "type", "required", "rules") if i.get(k) not in (None, "", [])}
        for k in ("example", "default", "format"):
            if i.get(k) is not None:
                d[k] = i[k]
        if i.get("description"):
            d["description"] = str(i["description"])[:160]
        if str(i.get("name")).lower() == "authorization" and i.get("in") == "header":
            d["valid"] = ["Bearer <token>"]                # a credential, not a sample string: see auth.obtain_via and credential_ref
        elif i.get("valid_values"):
            d["valid"] = i["valid_values"][:2]
        if i.get("invalid_values"):
            d["invalid"] = [x.get("value") for x in i["invalid_values"][:3]]
        inputs.append(d)
    resp = card.get("response") or {}
    out = {"node": card["node"], "method": ep["method"], "path": ep["path"], "service": ep.get("service"), "repo": ep.get("repo"),
           **({"summary": ep["summary"]} if ep.get("summary") else {}),
           **({"operation_id": card["specification"]["operation_id"]} if (card.get("specification") or {}).get("operation_id") else {}),
           "documentation_status": card.get("documentation_status"),
           **({"handler": card["code"]} if card.get("code") else {}),
           **({"specification": {k: card["specification"][k] for k in ("file", "line") if k in card["specification"]}}
              if card.get("specification") else {}),
           "inputs_from": card.get("inputs_from"),
           "inputs": inputs[:L["inputs"]], **({"inputs_total": len(inputs)} if len(inputs) > L["inputs"] else {}),
           **({"request_schema": card["request_schema"]} if card.get("request_schema") else {}),
           "success_status": resp.get("success_status"),
           "response_fields": [{k: f.get(k) for k in ("name", "type") if f.get(k) is not None} for f in resp.get("fields") or []][:L["fields"]],
           "errors": [{k: x[k] for k in ("status", "documented", "returned_by_code", "description") if k in x}
                      | ({"code": x["code"][0]} if x.get("code") else {}) for x in card.get("errors") or []][:L["errors"]],
           **({"content_types": card["content_types"]} if any((card.get("content_types") or {}).values()) else {}),
           "sample_request": card.get("sample_request"),
           **({"drift": [d["detail"] for d in card["drift"]][:L["drift"]]} if card.get("drift") else {})}
    return out


_LOGIN_PATH = re.compile(r"(?:^|/)(?:log-?in|sign-?in|authenticate|authorize|token|session|auth|jwt)s?/?$", re.I)      # the LAST segment names it


def _obtain(card: dict, ctx) -> list:
    """How to get a credential: the sign-in endpoints of the same service (POST .../login, .../authenticate, .../token) with the fields they
    take, so an agent that must send "Authorization" can first call one. Candidates only: TIA does not know which the code accepts."""
    ep = card["endpoint"]
    x = ctx.extract_of(ep.get("repo"))
    if x is None:
        return []
    schemas = {s.name: s for s in x.schemas}
    out = []
    for e in sorted(x.endpoints, key=lambda e: (len(e.path), e.path)):
        if e.service != ep.get("service") or e.method != "POST" or e.id == card["node"] or not _LOGIN_PATH.search(e.path):
            continue
        fields = [p["name"] for p in e.params if p.get("in") in ("query", "body") and not p.get("from_template")]
        for n in e.request_schemas:
            sc = schemas.get(n)
            fields += list((sc.fields if sc else {}) or {})
        out.append({"endpoint": f"POST {e.path}", "node": e.id, "send": sorted(set(fields))[:8],
                    "note": "a sign-in endpoint of the same service; its answer usually carries the token to send as Authorization"})
        if len(out) == 2:
            break
    return out


def _auth(card: Optional[dict], ctx=None) -> Optional[dict]:
    if not card:
        return None
    sec = card.get("security") or {}
    reqs, schemes = list(sec.get("requirements") or []), sec.get("schemes") or {}
    authz_header = any(i.get("in") == "header" and str(i.get("name")).lower() == "authorization" for i in card.get("inputs") or [])
    if not reqs and not schemes and not authz_header:
        return None
    from .testdesign import roles_of
    out = {"required": bool(reqs) or authz_header,
           "schemes": [{"scheme": n, **{k: s[k] for k in ("type", "in", "name", "scheme", "bearer_format") if s.get(k)},
                        "credential_ref": _cred_ref(n)} for n, s in sorted(schemes.items())][:6]}
    if reqs:
        out["markers"] = [str(r)[:160] for r in reqs][:6]
        roles = roles_of(reqs)
        if roles:
            out["roles"] = roles
    if authz_header and not reqs:
        out["markers"] = ["the handler takes an Authorization header"]
    if not schemes:
        out["credential_ref"] = _cred_ref("default")
    obtain = _obtain(card, ctx) if ctx is not None else []
    if obtain:
        out["obtain_via"] = obtain
    out["note"] = "credential_ref names an environment variable your test environment sets; TIA never holds the value"
    return out


def _side_effects(card: Optional[dict], L: dict) -> list:
    if not card:
        return []
    ro = card.get("runs_on") or {}
    out = []
    columns: dict = {}                                       # users.email, users.name ... belong to the entry of their table
    for d in ro.get("data") or []:
        rel = str(d.get("relationship") or "").upper()
        if d.get("type") == "column" and "." in str(d.get("name")):
            tbl, col = str(d["name"]).rsplit(".", 1)
            columns.setdefault(tbl, []).append(col)
            continue
        kind = "db_write" if "WRITE" in rel else "db_read" if "READ" in rel else "data_use"
        out.append({"kind": kind, "target": d.get("name"), "type": d.get("type"),
                    **({"evidence": f"{d['file']}:{d.get('line')}"} if d.get("file") else {}), "confidence": confidence_of(d.get("evidence_status"))})
    for e in out:
        if e["target"] in columns:
            e["columns"] = sorted(set(columns.pop(e["target"])))[:12]
    for tbl, cols in sorted(columns.items()):                # columns whose table is not listed itself
        out.append({"kind": "data_use", "target": tbl, "type": "table", "columns": sorted(set(cols))[:12], "confidence": "exact"})
    for d in ro.get("calls_endpoints_of") or []:
        out.append({"kind": "http_call", "target": d.get("name"), "service": d.get("service"), "confidence": confidence_of(d.get("evidence_status"))})
    return sorted(out, key=lambda x: ({"db_write": 0, "http_call": 1, "db_read": 2}.get(x["kind"], 3), str(x.get("target"))))[:L["side"]]


def _preconditions(card: Optional[dict], side: list, auth: Optional[dict]) -> list:
    out = []
    if card:
        for i in card.get("inputs") or []:
            if i.get("in") == "path":
                res = _resource(card["endpoint"]["path"], i["name"])
                out.append({"kind": "existing_resource", "state": f"an existing {res} item whose id goes in '{i['name']}'", "input": i["name"]})
    for s in side:
        if s["kind"] == "db_read":
            out.append({"kind": "data", "state": f"rows in {s['target']} that the handler reads", "table": s["target"]})
    if auth and auth.get("required"):
        out.append({"kind": "caller", "state": "a caller with valid credentials" + (f" and the role {' or '.join(auth['roles'][:3])}" if auth.get("roles") else ""),
                    "credential_ref": (auth.get("schemes") or [{}])[0].get("credential_ref") or auth.get("credential_ref")})
    return out


def _status_source(card: dict) -> str:
    succ = (card.get("response") or {}).get("success_status")
    documented = {str(k) for k in (card.get("responses_documented") or {})}
    if succ and str(succ) in documented:
        return "spec"
    return "code_status" if succ else "http_semantics"


def _assertions(it: dict, card: Optional[dict], side: list, ctx: _Ctx) -> list:
    kind, L, out = it["kind"], ctx.L, []
    inp = it.get("inputs") or {}
    if card and kind in ASPECTS:
        field = inp.get("field")
        cases = card.get("test_cases") or []
        if kind in ("missing_input", "invalid_value"):
            c = next((c for c in cases if c.get("kind") == "invalid" and c.get("field") == field), None)
            exp = _statuses_in((c or {}).get("expect")) or [422]
            out.append({"type": "status", "operator": "in", "expected": exp,
                        "when": f"'{field}' is left out" if kind == "missing_input" else f"'{field}' has an invalid value"
                                + (f" ({', '.join(str(v) for v in inp['values'][:3])})" if inp.get("values") else ""),
                        "source": (c or {}).get("expect_source") or "framework_default"})
        elif kind == "allowed_values":
            out.append({"type": "status", "operator": "in_range", "expected": "2xx", "when": f"'{field}' is each allowed value", "source": "code_rule"})
            c = next((c for c in cases if c.get("kind") == "invalid" and c.get("field") == field), None)
            out.append({"type": "status", "operator": "in", "expected": _statuses_in((c or {}).get("expect")) or [422],
                        "when": f"'{field}' is any other value", "source": (c or {}).get("expect_source") or "framework_default"})
        elif kind == "error_status":
            st = inp.get("status")
            err = next((x for x in card.get("errors") or [] if str(x.get("status")) == str(st)), {})
            out.append({"type": "status", "operator": "eq", "expected": st, "when": err.get("description") or f"the condition the handler answers {st} for",
                        "source": "spec" if err.get("documented") else "code_status", **({"ref": err["code"][0]} if err.get("code") else {})})
        elif kind == "rule":
            out.append({"type": "rule", "operator": "holds", "expected": inp.get("expr"), "source": "code_rule"})
    elif card and kind in ("endpoint_behaviour", "new_endpoint", "consumer_reads", "provider_contract", "declared_contract", "reached_code", "call"):
        succ = (card.get("response") or {}).get("success_status")
        out.append({"type": "status", "operator": "eq" if succ else "in_range", "expected": succ or "2xx",
                    "when": "the sample request (a valid request)", "source": _status_source(card)})
        fields = sorted(f.get("name") for f in (card.get("response") or {}).get("fields") or [] if f.get("name"))
        if fields:
            out.append({"type": "response_fields", "operator": "has", "expected": fields[:L["fields"]], "when": "the sample request",
                        "source": "spec" if card.get("documentation_status") in ("documented", "specification_only") else "code_rule"})
        for x in card.get("errors") or []:
            if x.get("documented") or x.get("returned_by_code"):
                out.append({"type": "status", "operator": "eq", "expected": x["status"],
                            "when": x.get("description") or "the condition the handler answers it for",
                            "source": "spec" if x.get("documented") else "code_status",
                            **({"ref": x["code"][0]} if x.get("code") else {}),
                            **({"unverified": "documented, but TIA does not see the code return it"} if x.get("documented") and not x.get("returned_by_code") else {}),
                            **({"undocumented": True} if x.get("returned_by_code") and not x.get("documented") and card.get("documentation_status") == "documented" else {})})
        for s in side:
            if s["kind"] == "db_write":
                out.append({"type": "db_row", "target": s["target"], "operator": "written", "when": "the sample request", "source": "regression_observed"})
    elif kind in ("security_check", "crud_lifecycle", "idempotency"):
        o = it.get("oracle") or {}
        exp = o.get("expected")
        out.append({"type": "security" if kind == "security_check" else "status",
                    "operator": "in" if isinstance(exp, list) else "eq" if isinstance(exp, int) else "as_described",
                    "expected": exp if exp is not None else "as the check says", "when": it.get("check"), "source": o.get("source", "http_semantics")})
    elif kind in ("data_change", "procedure_changed"):
        out.append({"type": "db_row", "target": (it.get("target") or {}).get("name"), "operator": "readers_and_writers_agree",
                    "source": "regression_observed"})
    return out[:L["assertions"]]


def _oracle(it: dict, asserts: list, effect: Optional[str]) -> dict:
    kind = it["kind"]
    if it.get("oracle"):                                     # generated items say it themselves
        return {k: v for k, v in it["oracle"].items() if k != "expected"}
    if kind == "changed_function" and effect in ("behaviour_change", "breaking", "unknown"):
        return {"source": "none", "note": "TIA sees that the behaviour changed, not what it should now be: take the expected result from the "
                                          "pull request, its issue or the specification"}
    if kind == "new_function":
        return {"source": "none", "note": "a new function: its expected results come from the pull request, its issue or the specification"}
    if kind == "config_key":
        return {"source": "none", "note": "the expected value of a configuration key is the environment's, not the code's: ask its owner"}
    if asserts:
        src = [a["source"] for a in asserts if a.get("source")]
        best = next((s for s in ("spec", "business_test_case", "business_rule", "code_rule", "code_status", "consumer_consistency",
                                 "http_semantics", "security_guidance", "framework_default", "regression_observed") if s in src), None)
        if best:
            return {"source": best, **({"note": "today's behaviour: a test built on it may encode a bug"} if best == "regression_observed" else {}),
                    **({"note": "a status TIA assumes from the framework: confirm it"} if best == "framework_default" else {})}
    src = KINDS.get(kind, ("regression", [], "regression_observed"))[2]
    return {"source": src, **({"note": "today's behaviour: a test built on it may encode a bug"} if src == "regression_observed" else {})}


def _tests(it: dict, ctx: _Ctx) -> list:
    out = []
    for t in (it.get("existing_tests") or [])[: ctx.L["tests"]]:
        d = dict(t)
        d["confidence"] = "probable" if t.get("association") == NAME_ONLY else "exact"
        repo = t.get("repo") or (it.get("target") or {}).get("repo")
        x = ctx.extract_of(repo)
        if t.get("kind", "automated") == "automated" and x is not None and t.get("file") and t.get("name"):
            tc = ctx.tests_by_key.get((repo, t["file"], t["name"]))
            qual = tc.id.split("::", 1)[1] if tc is not None and "::" in tc.id else None
            run = command_for(t["file"], t["name"], qual, x.test_runners or {})
            if run:
                d["run"] = run
        out.append(d)
    more = len(it.get("existing_tests") or []) - len(out)
    if more > 0:
        out.append({"more": more})
    return out


def _write(it: dict, card: Optional[dict], ctx: _Ctx) -> Optional[dict]:
    t = it.get("target") or {}
    repo = t.get("repo") or ctx.target
    x = ctx.extract_of(repo)
    if x is None:
        return None
    file = ((card or {}).get("code") or {}).get("file") or t.get("file")
    if not file and t.get("node") and ctx.g is not None:
        file = (ctx.g.nodes.get(t["node"]) or {}).get("file")          # a changed function's item names its node, not its file
    lang = language_of(file or "")
    if not lang:
        return None
    test_files = sorted({tc.file for tc in x.tests})
    suggested = suggest_test_file(file, lang, test_files)
    if not suggested:
        return None
    out = {"test_file": suggested, "language": lang, "exists": suggested in test_files}
    placeholder = {"go": "TestNew", "python": "test_new", "java": "newTest", "kotlin": "newTest", "csharp": "NewTest"}.get(lang, "new test")
    probe = command_for(suggested, placeholder, None, x.test_runners or {})
    if probe:
        out.update(runner=probe["runner"], run=probe["command"], cwd=probe["cwd"],
                   run_note=f"replace {placeholder} with the new test's name")
    same = sorted((tc for tc in x.tests if tc.file == suggested), key=lambda tc: tc.line) or \
        sorted((tc for tc in x.tests if language_of(tc.file) == lang and tc.file.rsplit("/", 1)[0] == suggested.rsplit("/", 1)[0]), key=lambda tc: (tc.file, tc.line))
    if same:
        out["style_from"] = f"{same[0].file}::{same[0].name}"
    return out


def _acceptance(it: dict, status: str, oracle: dict, relevance: str, effect: Optional[str], ctx: _Ctx) -> dict:
    if status in ("run", "covered", "covered_passing", "covered_failing") and it["kind"] not in ASPECTS:
        acc = {"fails_before_passes_after": "not_expected", "expect": "the existing test passes on the change"
               + ("; if it fails, check whether the change meant to alter what it asserts" if effect in ("breaking", "behaviour_change") else "")}
    elif relevance == "changed" and oracle.get("source") in ("spec", "code_rule", "code_status", "business_rule", "business_test_case"):
        acc = {"fails_before_passes_after": "required"}
    elif effect in ("breaking", "behaviour_change") or it["kind"] in ("changed_function", "new_function", "decision_table"):
        acc = {"fails_before_passes_after": "if_intended"}
    else:
        acc = {"fails_before_passes_after": "not_expected"}
    acc["non_flaky_runs"] = 3
    t = it.get("target") or {}
    if it["level"] == "unit" and t.get("type") == "function":
        x = ctx.extract_of(t.get("repo") or ctx.target)
        fn = next((f for f in (x.functions if x else []) if f.id == t.get("node")), None)
        if fn is not None and fn.end_line:
            acc["cover"] = {"file": fn.file, "lines": [fn.line, fn.end_line]}
    return acc


def _screen(it: dict, ctx: _Ctx) -> Optional[dict]:
    t = it.get("target") or {}
    p = ctx.pages().get((t.get("repo"), t.get("name")))
    if not p:
        return None
    L = ctx.L
    els = []
    for el in p.get("elements") or []:
        loc = el.get("locator") or {}
        els.append({k: v for k, v in {"label": el.get("label") or el.get("name"), "tag": el.get("tag"), "type": el.get("type"),
                                      "mandatory": el.get("mandatory") or None, "rules": el.get("rules") or None,
                                      "locator": {k: loc[k] for k in ("strategy", "playwright", "css") if loc.get(k)} or None}.items() if v})
    return {"page": p.get("page"), "file": p.get("file"), "repo": p.get("repo"),
            **({"route": p["route"]} if p.get("route") else {}),
            "api_calls": [{"method": c.get("method"), "path": c.get("path") or c.get("norm_path"),
                           "endpoints": [e["entry_point"] for e in c.get("endpoints") or []][:3]} for c in p.get("api_calls") or []][:L["elements"]],
            "elements": els[:L["elements"]], **({"elements_total": len(els)} if len(els) > L["elements"] else {}),
            "note": "locators are TIA's reading of the source: prefer role and label locators when they exist"}


def _contract(it: dict, row: Optional[dict], ctx: _Ctx) -> Optional[dict]:
    t = it.get("target") or {}
    provider = None
    if it["kind"] == "consumer_call":
        provider = t.get("provider_endpoint")
    else:
        for p in reversed((row or {}).get("path") or []):
            if p.get("type") == "endpoint" and p.get("repo") == ctx.target and p.get("node") != t.get("node"):
                provider = p.get("node")
                break
        if provider is None and t.get("type") == "endpoint" and t.get("repo") == ctx.target:
            provider = t.get("node")
    card = ctx.card(provider)
    if not card:
        return None
    ep, sr = card["endpoint"], card.get("sample_request") or {}
    fields = sorted(f.get("name") for f in (card.get("response") or {}).get("fields") or [] if f.get("name"))
    consumer = t.get("service") if it["kind"] != "consumer_call" else ((ctx.rep.get("change") or {}).get("service") or ctx.target)
    return {"consumer": consumer, "provider": ep.get("service"), "provider_endpoint": provider, "pending": True,
            "interaction": {"type": "Synchronous/HTTP", "description": f"{consumer} calls {ep['method']} {ep['path']}",
                            "providerStates": [{"name": p["state"]} for p in _preconditions(card, [], None)][:3],
                            "request": {"method": ep["method"], "path": re.sub(r"^[a-z]+://[^/]+", "", sr.get("url") or ep["path"]),
                                        **({"body": sr["body"]} if "body" in sr else {})},
                            "response": {"status": (card.get("response") or {}).get("success_status") or 200,
                                         **({"body_fields": fields[: ctx.L["fields"]]} if fields else {})},
                            "matchingRules": "match response body fields by type, not value"},
            "note": "a draft in the shape of a Pact v4 interaction: check it against the consumer's real call before publishing"}


def _check(it: dict, card: Optional[dict], oracle: dict, ctx: _Ctx) -> str:
    """One action and one observable outcome where TIA knows them; otherwise the pyramid's own wording."""
    kind, t = it["kind"], it.get("target") or {}
    if card and kind == "new_endpoint":
        succ = (card.get("response") or {}).get("success_status")
        ep = card["endpoint"]
        errs = [str(x["status"]) for x in card.get("errors") or [] if x.get("documented") or x.get("returned_by_code")]
        return (f"New endpoint {ep['method']} {ep['path']}: a valid request answers {succ or 'a 2xx status'}, an invalid one is refused"
                + (f", and {', '.join(errs[:4])} {'is' if len(errs) == 1 else 'are'} returned when they should be" if errs else ""))
    if card and kind == "endpoint_behaviour":
        succ = (card.get("response") or {}).get("success_status")
        fields = sorted(f.get("name") for f in (card.get("response") or {}).get("fields") or [] if f.get("name"))[:4]
        ep = card["endpoint"]
        return (f"{ep['method']} {ep['path']} with a valid request answers {succ or 'a 2xx status'}" + (f" with {', '.join(fields)}" if fields else "")
                + " after the change")
    if card and kind == "consumer_reads":
        succ = (card.get("response") or {}).get("success_status")
        return f"{t.get('name')} ({t.get('service')}) still answers {succ or 'a 2xx status'} with the changed provider behind it"
    if kind == "changed_function":
        qual = t.get("name") or "the function"
        if oracle.get("source") == "none":
            return f"{qual} gives the result the change intends (expected result needed: see oracle)"
        return f"{qual} returns what it returned before for the inputs its callers pass"
    if kind == "page":
        return f"Page {t.get('name')}: using it still sends its API calls and shows their answers after the change"
    if kind == "changed_value":
        nm = str(t.get("name") or "").split("::")[-1]
        why = (it.get("why") or {}).get("change") or ""
        return f"Behaviour that reads {nm} follows its new value ({why[:110]})" if why else f"Behaviour that reads {nm} follows its new value"
    if kind == "reached_code":
        return f"{t.get('name')} ({t.get('service')}) gives the same results as before for the same inputs"
    if kind == "declared_contract":
        return f"{t.get('name')}: the declared contract still matches what {t.get('service')} answers"
    if kind == "call":
        return f"{(t.get('name') or '').split(': ')[0]}: a valid request is sent and the answer is checked (status, fields)"
    return it.get("check") or ""


def enrich(it: dict, ctx: _Ctx) -> dict:
    kind = it["kind"]
    t = it.get("target") or {}
    node = t.get("node")
    row, finding = ctx.rows.get(node), ctx.findings.get(node)
    effect = (it.get("why") or {}).get("effect") or (row or {}).get("change_effect")
    endpoint_node = node if kind not in ("consumer_call",) else None
    card = ctx.card(endpoint_node) if t.get("type") in (None, "endpoint") or kind in ASPECTS else None
    side = _side_effects(card, ctx.L) if kind not in ASPECTS else []
    auth = _auth(card, ctx)
    asserts = _assertions(it, card, side, ctx)
    oracle = _oracle(it, asserts, effect)
    technique = it.get("technique") or KINDS.get(kind, ("regression", [], ""))[0]
    if kind in ASPECTS:
        relevance = "changed" if node in ctx.changed_contracts or any(n and node and node in str(n) for n in ctx.changed_contracts) else "regression"
    else:
        relevance = "changed" if kind in CHANGED_KINDS else "reached"
    status = it["status"]
    if oracle.get("source") == "none" and status == "write":
        status = "needs_oracle"
    conf = _confidence(it, row)
    codes = list(KINDS.get(kind, ("", ["changed_code_reached"], ""))[1])
    if status in ("write", "needs_oracle"):
        codes.append("no_test_linked")
    if conf == "heuristic" and it.get("source") != "test_design":
        codes.append("inferred_link")
    tests = it.get("existing_tests") or []
    if tests and all(x.get("association") == NAME_ONLY for x in tests):
        codes.append("name_only_test")
    if card and card.get("drift"):
        codes.append("spec_drift")
    out = {"id": it["id"], "result_key": it["id"], "level": it["level"], "kind": kind, "priority": it["priority"], "status": status,
           "confidence": conf, "check": _check(it, card, oracle, ctx), "target": t, "why": it.get("why") or {},
           "reason_codes": sorted(set(codes)), "graph_distance": _distance(it, row, finding)}
    if row is not None:
        out["services_crossed"] = _crossed(row)
    out.update(technique=technique, oracle=oracle, change_relevance=relevance)
    if it.get("owasp"):
        out["owasp"] = it["owasp"]
    if it.get("inputs"):
        out["inputs"] = it["inputs"]
    if card:
        out["endpoint"] = digest(card, ctx.L)
    if asserts:
        out["assertions"] = asserts
    if side:
        out["side_effects"] = side
    pre = _preconditions(card, side, auth) if kind not in ("changed_function", "new_function", "decision_table") else []
    if pre:
        out["preconditions"] = pre
    if auth:
        out["auth"] = auth
    if tests:
        out["existing_tests"] = _tests(it, ctx)
    if status in ("write", "confirm_first", "needs_oracle"):
        w = _write(it, card, ctx)
        if w:
            out["write"] = w
    if status == "confirm_first":
        out["confirm_reason"] = ("a candidate TIA cannot be sure applies: a person confirms it before an agent writes the test"
                                 if it.get("source") == "test_design" else
                                 "the link to the change is inferred, or its only tests are matched by file name: confirm it first")
    out["acceptance"] = _acceptance(it, status, oracle, relevance, effect, ctx)
    if it["level"] == "e2e_business" and kind == "page":
        s = _screen(it, ctx)
        if s:
            out["screen"] = s
    if it["level"] == "contract" and kind in ("consumer_reads", "consumer_call", "provider_contract", "declared_contract"):
        c = _contract(it, row, ctx)
        if c:
            out["contract"] = c
    keys = (ctx.rep.get("change") or {}).get("issue_keys") or []
    if keys:
        out["trace"] = {"issue_keys": keys[:10]}
    if it.get("agent_results"):
        out["agent_results"] = it["agent_results"]
    return out


# ---- the envelope ---------------------------------------------------------------------------------------------------------------------
_LEVEL = {"high": 3, "medium": 2, "low": 1}


def _lvl(n: int) -> str:
    return "high" if n >= 3 else "medium" if n == 2 else "low"


def risk(rep: dict, items: list, impact_counts: dict) -> dict:
    """Likelihood that the change breaks something, impact if it does (ISTQB: risk = likelihood x impact), each with its drivers."""
    ch = rep.get("change") or {}
    effects = {c.get("effect") or ("breaking" if c.get("breaking") else None) for c in ch.get("changed_components") or []}
    effects |= {e.get("change_effect") for e in (rep.get("test_scope") or {}).get("entry_points") or []}
    lk, ld = 1, []
    if "breaking" in effects:
        lk, ld = 3, ld + ["a breaking change (a contract, a signature or a removed endpoint)"]
    elif effects & {"behaviour_change", "unknown"}:
        lk, ld = 2, ld + ["behaviour changes in reached code"]
    must_write = sum(1 for i in items if i["priority"] == "must" and i["status"] in ("write", "needs_oracle"))
    if must_write:
        lk = max(lk, 2)
        ld.append(f"{must_write} must-test item(s) with no linked test")
    heur = sum(1 for i in items if i.get("_conf") == "heuristic")
    if heur:
        ld.append(f"{heur} item(s) reached only through inferred links")
    failing = sum(1 for i in items if i["status"] == "covered_failing")
    if failing:
        lk, ld = 3, ld + [f"{failing} item(s) whose latest test result failed"]
    drift = len((rep.get("spec_drift") or {}).get("new") or [])
    if drift:
        ld.append(f"{drift} new difference(s) between the specification and the code")
    sev = (rep.get("summary") or {}).get("by_severity") or {}
    im, idr = 1, []
    if sev.get("critical") or sev.get("high"):
        im, idr = 3, idr + [f"{(sev.get('critical') or 0) + (sev.get('high') or 0)} high or critical finding(s)"]
    elif sev.get("medium"):
        im, idr = 2, idr + [f"{sev['medium']} medium finding(s)"]
    for key, label in (("consumers", "consumer(s) in other services"), ("screens", "screen(s)"), ("tables", "table(s) and entities")):
        n = impact_counts.get(key) or 0
        if n:
            idr.append(f"{n} {label}")
            if key == "consumers" or n >= 3:
                im = max(im, 2)
    if (impact_counts.get("consumers") or 0) >= 3:
        im = 3
    eps = impact_counts.get("endpoints") or 0
    if eps >= 25:
        im = 3
        idr.append(f"{eps} endpoints reached: a wide change")
    elif eps >= 8:
        im = max(im, 2)
        idr.append(f"{eps} endpoints reached")
    level = _lvl(3 if (lk == 3 and im >= 2) or (im == 3 and lk >= 2) else 2 if max(lk, im) >= 2 else 1)
    return {"level": level, "likelihood": {"level": _lvl(lk), "drivers": ld or ["no behaviour change found in reached code"]},
            "impact": {"level": _lvl(im), "drivers": idr or ["nothing outside the changed code is reached"]}}


IMPACT_KINDS = {"endpoint": "endpoints", "page": "screens", "screen": "screens", "table": "tables", "entity": "tables", "column": "tables",
                "callsite": "consumers", "runtime_ref": "consumers", "contract_ref": "consumers", "client": "consumers", "topic": "topics",
                "procedure": "tables", "function": "functions"}


def _short(nid) -> str:
    """A node id as a short label for a path: the part after the file ('...::OrdersService.create' -> 'OrdersService.create')."""
    t = str(nid or "")
    t = t.rsplit("::", 1)[-1] if "::" in t else t.split(":", 1)[-1]
    return t[:48]


IMPACT_SHARE = {"concise": 0.4, "detailed": 0.5}


def impact(rep: dict, L: dict, fmt: str = "concise") -> dict:
    target = (rep.get("change") or {}).get("repository")
    ts = rep.get("test_scope") or {}
    nodes: dict = {}
    for r in (ts.get("entry_points") or []) + (ts.get("code_without_entry_point") or []):
        if not r.get("node"):
            continue
        edges = r.get("path_edges") or []
        conf = weakest([confidence_of(r.get("evidence_status") or "source_confirmed")] + [confidence_of(e.get("status"), e.get("strategy")) for e in edges])
        nodes[r["node"]] = {"id": r["node"], "kind": r.get("type") or "endpoint", "name": r.get("entry_point"),
                            **({"label": r["label"]} if r.get("label") else {}), "service": r.get("service"), "repo": r.get("repo"),
                            "graph_distance": r.get("depth"), "services_crossed": _crossed(r), "change_effect": r.get("change_effect"),
                            "evidence_status": r.get("evidence_status"), "confidence": conf,
                            "path": [_short(p.get("node")) for p in r.get("path") or []][-4:]}
    for f in rep.get("findings") or []:
        n = f.get("node")
        if not n:
            continue
        conf = weakest([confidence_of(f.get("evidence_status"))] + [confidence_of(e.get("status"), e.get("strategy")) for e in f.get("path_edges") or []])
        cur = nodes.setdefault(n, {"id": n, "kind": f.get("node_type"), "name": (f.get("path") or [{}])[-1].get("node") if f.get("path") else n,
                                   "service": f.get("component"), "repo": f.get("repository"), "graph_distance": f.get("depth"),
                                   "change_effect": f.get("change_nature"), "evidence_status": f.get("evidence_status"), "confidence": conf,
                                   "path": [_short(p.get("node")) for p in f.get("path") or []][-4:]})
        cur["severity"] = f.get("severity")
    counts: dict = {}
    for n in nodes.values():
        k = IMPACT_KINDS.get(n["kind"], n["kind"] or "other")
        if k == "endpoints" and n.get("repo") not in (None, target):
            k = "consumers"
        counts[k] = counts.get(k, 0) + 1
    counts["services"] = len({n.get("service") for n in nodes.values() if n.get("service")} - {(rep.get("change") or {}).get("service")})
    order = {"critical": 0, "high": 1, "medium": 2, "low": 3}
    ranked = sorted(nodes.values(), key=lambda n: (order.get(n.get("severity"), 4), n.get("graph_distance") if n.get("graph_distance") is not None else 99,
                                                   CONFIDENCE_TIERS.index(n["confidence"]), str(n["id"])))
    kept = ranked[:L["nodes"]]
    cap = int(BUDGET[fmt] * IMPACT_SHARE[fmt])                     # the blast radius never crowds out the items an agent acts on
    while len(kept) > 5 and _size(kept) > cap:
        kept = kept[:-max(1, len(kept) // 5)]
    return {"counts": counts, "nodes": kept, **({"nodes_total": len(ranked)} if len(ranked) > len(kept) else {})}


STANDING_LIMITS = {
    "event_consumers": "Event consumers are analysed for Kafka (code and declarations) only: consumers over other messaging are not seen.",
    "external_consumers": "Consumers outside the analysed repositories cannot be seen: no external consumer inventory is connected.",
}


def _data_of(u: dict) -> str:
    extra = {k: v for k, v in u.items() if k not in ("area", "affects_confidence", "reason", "detail", "message")}
    t = json.dumps(extra, default=str, ensure_ascii=False) if extra else ""
    return t[:200] + ("..." if len(t) > 200 else "")


def blind_spots(rep: dict, extracts: dict, L: dict) -> list:
    """What could hide impact, each with its own count or place. Limits true of every analysis (event consumers, outside consumers) are
    standing_limits, not blind spots: an agent that reads the same line in every plan learns nothing from it."""
    out = []
    for u in rep.get("unknowns") or []:
        if not u.get("affects_confidence") or u.get("area") in STANDING_LIMITS:
            continue
        out.append({"kind": u.get("area") or "unknown", "scope": "repository",
                    "detail": str(u.get("detail") or u.get("reason") or u.get("message") or "")[:300],
                    **({"data": _data_of(u)} if _data_of(u) else {})})
    for repo, x in sorted((extracts or {}).items()):
        for r in x.route_unknowns or []:
            if r.get("kind") == "go_handler":
                out.append({"kind": "unresolved_handler", "scope": "endpoint", "repo": repo, "where": f"{r.get('file')}:{r.get('line')}", "detail": r.get("reason"),
                            "suggestion": "its inputs, data and calls are not linked: test the endpoint end to end"})
        for d in x.api_documents_unread or []:
            out.append({"kind": "unread_api_document", "scope": "repository", "repo": repo, "where": d["file"], "format": d["format"],
                        "detail": f"{d['format']} document TIA does not read yet: the operations it declares are not in the graph",
                        "suggestion": "check the operations it declares by hand, or ask for its reader"})
        for c in (x.unsupported_clients or [])[:5]:
            out.append({"kind": "unanalysed_http_client", "scope": "repository", "repo": repo, "where": c.get("file") if isinstance(c, dict) else str(c),
                        "detail": "HTTP calls through a client library TIA does not analyse: their targets are not linked"})
        for d in (x.data_unknowns or [])[:5]:
            out.append({"kind": "unanalysed_data_access", "scope": "repository", "repo": repo, "where": f"{d.get('file')}:{d.get('line')}",
                        "detail": str(d.get("reason") or d.get("kind") or "")[:200]})
        if x.files_failed:
            out.append({"kind": "files_not_parsed", "scope": "files", "repo": repo, "detail": f"{len(x.files_failed)} file(s) did not parse",
                        "where": ", ".join(f.get("file", "") for f in x.files_failed[:3])})
    # what matters most first: things tied to an endpoint or file, then repository-wide counts
    order = {"endpoint": 0, "files": 0, "repository": 1}
    return sorted(out, key=lambda b: (order.get(b.get("scope"), 1), b["kind"]))


def standing_limits(rep: dict) -> list:
    return [STANDING_LIMITS[u["area"]] for u in rep.get("unknowns") or [] if u.get("area") in STANDING_LIMITS]


RELEVANT_SPOTS = ("unresolved_handler", "files_not_parsed", "parse_failures")


def _completeness(rep: dict, spots: list) -> dict:
    """complete: every repository read, no file of it failed, nothing cut short, no handler left unresolved. Anything else that TIA cannot
    see is a blind spot (listed, with counts); it does not make the whole analysis partial, or every plan would be."""
    cov = rep.get("coverage") or {}
    ra = cov.get("repositories_analysed") or []
    failed = sum(r.get("files_failed") or 0 for r in ra)
    inacc = cov.get("repositories_inaccessible") or []
    truncated = bool((cov.get("traversal") or {}).get("truncated"))
    relevant = sorted({b["kind"] for b in spots if b["kind"] in RELEVANT_SPOTS})
    reasons = ([f"{failed} file(s) failed to parse"] if failed else []) + ([f"{len(inacc)} repository(ies) not readable"] if inacc else []) \
        + (["the analysis was cut short by its limits"] if truncated else []) + ([f"unresolved: {', '.join(relevant)}"] if relevant else [])
    status = "failed" if rep.get("status") == "failed" else "partial" if (rep.get("status") == "partial" or reasons) else "complete"
    return {"status": status, "repositories_analysed": len(ra), "files_analysed": sum(r.get("files_analysed") or 0 for r in ra),
            "files_failed": failed, "repositories_inaccessible": [r.get("repo") if isinstance(r, dict) else r for r in inacc][:20],
            "blind_spots": len(spots), **({"reasons": reasons} if reasons else {}), **({"truncated": True} if truncated else {})}


# ---- the plan ------------------------------------------------------------------------------------------------------------------------
def _base_items(pyr: dict) -> list:
    return [i for lv in testpyramid.LEVELS for i in (pyr.get("levels") or {}).get(lv, [])]


def item_ids(pyr: dict) -> set:
    return {i["id"] for i in _base_items(pyr)}


def build(rep: dict, pyr: dict, extracts: dict, g, response_format: str = "concise", levels=None, min_confidence: str = "heuristic",
          max_items: Optional[int] = None, cursor: Optional[str] = None, base_url: str = "") -> dict:
    """rep: the reader's (redacted) report; pyr: the reader's pyramid with results applied; extracts / g: readable repositories at the
    analysed revisions (may be empty: the plan is then built from the report alone, without digests or run commands)."""
    if response_format not in FORMATS:
        raise ValueError(f"response_format must be one of {', '.join(FORMATS)}")
    if min_confidence not in CONFIDENCE_TIERS:
        raise ValueError(f"min_confidence must be one of {', '.join(CONFIDENCE_TIERS)}")
    levels = [lv for lv in (levels or testpyramid.LEVELS)]
    bad = [lv for lv in levels if lv not in testpyramid.LEVELS]
    if bad:
        raise ValueError(f"unknown level(s) {', '.join(bad)}: use {', '.join(testpyramid.LEVELS)}")
    max_items = min(max(int(max_items or DEFAULT_MAX[response_format]), 1), MAX_ITEMS)
    ctx = _Ctx(rep, extracts, g, response_format)
    L = ctx.L
    aid = rep.get("analysis_id")
    ch = rep.get("change") or {}

    # every item's cheap facts first (filters, sort, risk), the expensive ones only for the page returned
    pool = []
    folded = 0
    unread_keys: list = []                                # configuration keys a change touched that no analysed code reads
    own_item_nodes = {(i.get("target") or {}).get("node") for i in _base_items(pyr)
                      if i["kind"] in ("endpoint_behaviour", "new_endpoint", "consumer_reads") and i["level"] in levels}
    for it in _base_items(pyr):
        if it["level"] not in levels:
            continue
        node = (it.get("target") or {}).get("node")
        row = ctx.rows.get(node)
        conf = _confidence(it, row)
        if CONFIDENCE_TIERS.index(conf) > CONFIDENCE_TIERS.index(min_confidence):
            continue
        if it["kind"] == "config_key" and "No analysed code reads it" in (it.get("check") or ""):
            m = re.search(r"`([^`]+)`", it["check"])
            unread_keys.append(m.group(1) if m else str((it.get("target") or {}).get("name")))
            continue                                       # a deployment, framework or other service reads it: one blind spot, not an item each
        if it["kind"] == "call" and node in own_item_nodes:
            folded += 1                                   # "GET /x is exercised" is what the endpoint's own item already asks
            continue
        if response_format == "concise" and it["kind"] in ASPECTS and it["kind"] != "rule" and not (
                node in ctx.changed_contracts or any(n and node and node in str(n) for n in ctx.changed_contracts)):
            folded += 1
            continue
        pool.append({**it, "_conf": conf})
    pool.sort(key=lambda i: (PRIORITIES.index(i["priority"]), CONFIDENCE_TIERS.index(i["_conf"]), testpyramid.LEVELS.index(i["level"]), i["id"]))
    key = hashlib.sha256(json.dumps([aid, response_format, levels, min_confidence, max_items, [i["id"] for i in pool]]).encode()).hexdigest()[:16]
    offset = _uncursor(cursor, key) if cursor else 0
    imp = impact(rep, L, response_format)
    counts = imp["counts"]
    plan = {
        "$schema": base_url + SCHEMA_PATH, "schema": SCHEMA, "schema_version": SCHEMA_VERSION,
        "analysis_id": aid, "status": rep.get("status"), "generated_at": rep.get("generated_at"),
        "request": {"response_format": response_format, "levels": levels, "min_confidence": min_confidence, "max_items": max_items,
                    **({"cursor": cursor} if cursor else {})},
        "summary": None,
        "risk": risk(rep, pool, counts),
        "selection": None,
    }
    spots = blind_spots(rep, extracts, L)
    if unread_keys:
        spots.append({"kind": "config_not_read_by_code", "scope": "repository", "detail": f"{len(unread_keys)} configuration key(s) changed that no "
                      "analysed code reads: a framework, another service or a deployment script may; ask the developer what each controls",
                      "data": ", ".join(unread_keys[:12]) + (" ..." if len(unread_keys) > 12 else "")})
    plan["completeness"] = _completeness(rep, spots)
    plan["blind_spots"] = spots[:L["blind"]]
    if len(spots) > L["blind"]:
        plan["blind_spots_total"] = len(spots)
    plan["standing_limits"] = standing_limits(rep)
    comps = ch.get("changed_components") or []
    plan["change"] = {**{k: ch.get(k) for k in ("repository", "service", "pull_request", "base_revision", "proposed_revision", "change_type")
                         if ch.get(k) is not None},
                      **({"issue_keys": ch["issue_keys"]} if ch.get("issue_keys") else {}),
                      "components": [{k: c.get(k) for k in ("type", "name", "change", "effect", "file", "line", "detail") if c.get(k) is not None}
                                     for c in comps][:L["components"]],
                      **({"components_total": len(comps)} if len(comps) > L["components"] else {})}
    plan["impact"] = imp
    drift = rep.get("spec_drift") or {}
    if drift.get("new") or drift.get("existing"):
        ex_d = drift.get("existing")
        plan["spec_drift"] = {"new": (drift.get("new") or [])[:L["drift"] * 3],
                              "existing": ex_d if isinstance(ex_d, int) else len(ex_d or [])}
    bi = rep.get("business_impact")
    if bi:
        plan["business_impact"] = {k: bi[k] for k in ("summary", "headline") if k in bi} or {"present": True}
        if bi.get("test_cases"):
            plan["business_impact"]["test_cases"] = bi["test_cases"][:10]
    if ch.get("issue_keys") or ch.get("pull_request") is not None:
        plan["traceability"] = {"issue_keys": ch.get("issue_keys") or [], "pull_request": ch.get("pull_request")}

    # ---- the page: enriched items until the count or the character budget is reached (the first item always)
    items, used = [], _size(plan) + 2_000
    i = offset
    while i < len(pool) and len(items) < max_items:
        e = enrich(pool[i], ctx)
        n = _size(e)
        if items and used + n > BUDGET[response_format]:
            break
        items.append(e)
        used += n
        i += 1
    plan["items"] = items
    s = pyr.get("summary") or {}
    st = {k: sum(1 for x in items if x["status"] == k) for k in ("run", "write", "needs_oracle", "confirm_first")}
    plan["page"] = {"returned": len(items), "total": len(pool), "offset": offset,
                    "next_cursor": _cursor(i, key) if i < len(pool) else None,
                    **({"folded": {"regression_aspects": folded, **({"config_keys_not_read_by_code": len(unread_keys)} if unread_keys else {}),
                                   "note": "aspects of inputs the change did not touch (response_format=detailed shows them); configuration keys "
                                           "no analysed code reads are in blind_spots"}} if folded or unread_keys else {})}
    nothing = not pool and not imp["nodes"]
    plan["selection"] = {"mode": "nothing_reached" if nothing else "partial" if plan["completeness"]["status"] != "complete" else "impacted",
                         "reason": ("the change reaches no entry point, data or consumer TIA can see" if nothing else
                                    "part of the landscape could not be analysed: see completeness and blind_spots" if plan["completeness"]["status"] != "complete"
                                    else "the items are what the change reaches, by TIA's code graph")}
    reach = ", ".join(f"{counts[k]} {k}" for k in ("endpoints", "screens", "tables", "consumers", "topics") if counts.get(k))
    plan["summary"] = (f"{(ch.get('change_type') or 'change').replace('_', ' ').capitalize()} to {ch.get('repository')}"
                       + (f" (pull request {ch['pull_request']})" if ch.get("pull_request") is not None else "")
                       + f": reaches {reach or 'nothing outside the changed code'}; risk {plan['risk']['level']}. "
                       + f"Plan: {s.get('to_run', 0)} test(s) to run, {s.get('to_write', 0)} to write, {s.get('confirm_first', 0)} to confirm first"
                       + (f"; on this page {st['needs_oracle']} need an expected result" if st["needs_oracle"] else "") + ".")
    q = f"/api/v1/impact-analyses/{aid}"
    plan["links"] = {"plan": base_url + q + "/agent-plan", "report": base_url + q, "test_pyramid": base_url + q + "/test-pyramid",
                     "csv": base_url + q + "/test-pyramid?format=csv", "gherkin": base_url + q + "/test-pyramid?format=gherkin",
                     "describe_endpoint": base_url + "/api/v1/graph/endpoint?endpoint={node}", "schema": base_url + SCHEMA_PATH}
    plan["results"] = {"submit": base_url + q + "/test-pyramid/results", "submit_ctrf": base_url + q + "/test-pyramid/results/ctrf",
                       "result_key": "Put the item's result_key in CTRF tests[].extra.tia_item_id (or a tag @tia-<result_key>)",
                       "statuses": ["written", "passed", "failed", "skipped"],
                       "effect": "passed: covered_passing; failed: covered_failing; written: covered; skipped: unchanged",
                       "idempotency": "an Idempotency-Key header, or the same body twice, is stored once"}
    plan["notes"] = [NOTE] + ([f"{len(spots)} blind spot(s): what TIA could not see may hide impact"] if spots else [])
    return plan


# ---- the published JSON Schema (MCP outputSchema; GET /api/v1/agent-plan/schema) ------------------------------------------------------
_STR = {"type": "string"}
_ANY_OBJ = {"type": "object"}
ITEM_SCHEMA = {
    "type": "object",
    "required": ["id", "result_key", "level", "kind", "priority", "status", "confidence", "check", "target", "reason_codes",
                 "technique", "oracle", "change_relevance", "acceptance"],
    "properties": {
        "id": _STR, "result_key": _STR, "kind": _STR, "check": _STR,
        "level": {"enum": list(testpyramid.LEVELS)}, "priority": {"enum": list(PRIORITIES)}, "status": {"enum": list(PLAN_STATUSES)},
        "confidence": {"enum": list(CONFIDENCE_TIERS)}, "technique": {"enum": list(TECHNIQUES)},
        "change_relevance": {"enum": ["changed", "reached", "regression"]},
        "graph_distance": {"type": ["integer", "null"]}, "services_crossed": {"type": "integer"},
        "target": _ANY_OBJ, "why": _ANY_OBJ, "reason_codes": {"type": "array", "items": _STR},
        "oracle": {"type": "object", "required": ["source"], "properties": {"source": {"enum": list(ORACLE_SOURCES)}, "note": _STR, "ref": _STR}},
        "endpoint": _ANY_OBJ, "auth": _ANY_OBJ, "screen": _ANY_OBJ, "contract": _ANY_OBJ, "write": _ANY_OBJ, "inputs": _ANY_OBJ,
        "assertions": {"type": "array", "items": {"type": "object", "required": ["type", "operator", "source"],
                                                  "properties": {"type": _STR, "operator": _STR, "source": {"enum": list(ORACLE_SOURCES)}}}},
        "side_effects": {"type": "array", "items": _ANY_OBJ}, "preconditions": {"type": "array", "items": _ANY_OBJ},
        "existing_tests": {"type": "array", "items": _ANY_OBJ},
        "acceptance": {"type": "object", "required": ["fails_before_passes_after", "non_flaky_runs"],
                       "properties": {"fails_before_passes_after": {"enum": ["required", "if_intended", "not_expected"]},
                                      "non_flaky_runs": {"type": "integer"}}},
        "owasp": _STR, "confirm_reason": _STR, "trace": _ANY_OBJ, "agent_results": {"type": "array"},
    },
}
OUTPUT_SCHEMA = {
    "$schema": "https://json-schema.org/draft/2020-12/schema",
    "$id": SCHEMA_PATH, "title": "TIA agent plan of one change (tia.agent-plan/1)",
    "type": "object",
    "required": ["schema", "schema_version", "analysis_id", "status", "request", "summary", "risk", "selection", "completeness",
                 "blind_spots", "change", "impact", "items", "page", "links", "results", "notes"],
    "properties": {
        "schema": {"const": SCHEMA}, "schema_version": _STR, "analysis_id": _STR, "status": _STR, "summary": _STR,
        "request": _ANY_OBJ,
        "risk": {"type": "object", "required": ["level", "likelihood", "impact"],
                 "properties": {"level": {"enum": ["low", "medium", "high"]}}},
        "selection": {"type": "object", "required": ["mode"], "properties": {"mode": {"enum": ["impacted", "partial", "nothing_reached"]}}},
        "completeness": {"type": "object", "required": ["status"], "properties": {"status": {"enum": ["complete", "partial", "failed"]}}},
        "blind_spots": {"type": "array", "items": {"type": "object", "required": ["kind"]}},
        "change": _ANY_OBJ, "impact": {"type": "object", "required": ["counts", "nodes"]},
        "items": {"type": "array", "items": ITEM_SCHEMA},
        "page": {"type": "object", "required": ["returned", "total", "next_cursor"]},
        "links": _ANY_OBJ, "results": _ANY_OBJ, "notes": {"type": "array", "items": _STR},
    },
}
