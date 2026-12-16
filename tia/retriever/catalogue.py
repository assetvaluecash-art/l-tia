"""The intent catalogue (docs/plans/RETRIEVER-PLAN.md sections 8 and 10.6): every intent the retriever answers, its group, the targets it
needs, its default shape and row kind, the other shapes a question may ask for, and example questions (GET /api/v1/ask/intents).
"""
from __future__ import annotations

_C, _Y = ("count", "yes_no"), ("yes_no",)


def _i(group, shape, row_kind, also, needs, *examples):
    return {"group": group, "shape": shape, "row_kind": row_kind, "also": also, "needs": needs, "examples": list(examples)}


INTENTS = {
    # 8.1 code
    "consumers": _i("code", "list", "node", _C, "component", "who calls fetch_payments?", "what breaks if I change Payment?"),
    "dependencies": _i("code", "list", "node", _C, "component", "what does statement_pdf depend on?"),
    "tests": _i("code", "list", "test", _C, "component", "which tests cover list_payments?"),
    "covers": _i("code", "list", "node", _C, "test", "what does test_list_payments cover?"),
    "flow": _i("code", "explain", "node", _Y, "component", "show the flow of GET /statements/{id}/pdf"),
    "path": _i("code", "explain", "node", _Y, "two components", "how does fetch_payments reach GET /portal/accounts/{account_id}/payments?"),
    "describe": _i("code", "describe", None, (), "component", "what is list_payments?", "where is statement_pdf defined?"),
    "hotspots": _i("code", "list", "node", _C, None, "which components are most shared?"),
    "data_access": _i("code", "list", "node", _C, "table or entity", "who writes the payments table?"),
    "events": _i("code", "list", "node", _C, "topic", "who publishes the payment-events topic?"),
    "owners": _i("code", "list", "node", _C, "component or change", "who owns list_payments?", "which teams own what PR 12 reaches?"),
    "contains": _i("code", "list", "repository", _C, "component", "which repository has statement_pdf?"),
    "file": _i("code", "list", "node", _C, "file", "what is in app.py?"),
    "profile": _i("code", "list", "repository", _C, "repository or service", "what is in payments-service?"),
    "landscape": _i("code", "list", "repository", _C, None, "which repositories are registered?", "how many services are there?"),
    "freshness": _i("code", "status", None, (), None, "how fresh is the scan?", "when was payments-service last scanned?"),
    # 8.2 API
    "endpoint_card": _i("api", "describe", None, (), "endpoint", "how do I call GET /accounts/{account_id}/payments?"),
    "endpoints_of": _i("api", "list", "endpoint", _C, "service or repository", "list the endpoints of payments-service"),
    "spec_check": _i("api", "list", "endpoint", _C, "repository", "does the OpenAPI document of payments-service match the code?"),
    "api_consumers": _i("api", "list", "node", _C, "endpoint", "which front ends call GET /accounts/{account_id}/payments?"),
    # 8.3 one change
    "change_impact": _i("change", "list", "node", _C, "change", "what does PR 12 reach?", "which endpoints does PR 12 affect?"),
    "change_tests": _i("change", "list", "test", _C, "change", "which tests should I run for PR 12?"),
    "change_files": _i("change", "list", "node", _C, "change", "what did PR 12 change?", "does PR 12 change Payment?"),
    "change_new_endpoints": _i("change", "list", "endpoint", _C, "change", "which endpoints does PR 12 add?"),
    "change_breaking": _i("change", "list", "node", _C, "change", "what does PR 12 break?"),
    "change_consumers": _i("change", "list", "node", _C, "change", "which other services does PR 12 affect?"),
    "change_why": _i("change", "explain", "node", _Y, "change and component", "why is GET /portal/payments affected by PR 12?"),
    "change_plan": _i("change", "plan", None, (), "change", "what should an agent test for PR 12?"),
    "change_risk": _i("change", "describe", None, (), "change", "how risky is PR 12?", "what could TIA not check in PR 12?"),
    "change_status": _i("change", "status", None, (), "change", "is PR 12 analysed?"),
    "business_impact": _i("change", "list", "business", ("count",), "change", "which user stories does PR 12 touch?"),
    # 8.4 several changes, open pull requests
    "compare_changes": _i("changes", "compare", "node", _Y, "2 to 5 changes", "do PR 12 and PR 15 overlap?"),
    "change_conflicts": _i("changes", "list", "conflict", _C, "2 to 5 changes", "do PR 12 and PR 15 conflict?"),
    "combined_tests": _i("changes", "list", "test", _C, "2 to 5 changes", "which tests should I run for PR 12 and PR 15?"),
    "changes_affecting": _i("changes", "list", "change", _C, "component, service or repository", "which open PRs touch payments-service?"),
    "open_changes": _i("changes", "list", "change", _C, None, "which pull requests are open?", "what is open on payments-service?"),
    # 8.5 across repositories and services
    "service_dependencies": _i("services", "list", "dependency", _C, "service", "which services use payments-service?"),
    "service_links": _i("services", "list", "link", _C, "two services", "how does customer-portal talk to payments-service?"),
    "repository_dependencies": _i("services", "list", "dependency", _C, "repository", "what does customer-portal depend on?"),
    "cross_repo_impact": _i("services", "list", "node", _C, "component and repository",
                            "what in customer-portal breaks if Payment changes?"),
    # 8.6 tests and coverage
    "coverage": _i("tests", "list", "node", _C, None, "what is tested and what is not?"),
    "untested": _i("tests", "list", "node", _C, None, "which endpoints have no tests?"),
    "test_run": _i("tests", "describe", None, (), "test", "how do I run test_list_payments?"),
    # 8.7 landscape history (phase 7: kept versions in the graph store)
    "landscape_diff": _i("history", "list", "node", _C, "version or time", "what changed in the landscape since version 3?",
                         "what changed in the landscape last week?"),
    "as_of": _i("history", "list", "node", _C, "component and version or time", "what did statement_pdf depend on a week ago?",
                "who called list_payments at version 2?"),
}

CHANGE_INTENTS = tuple(k for k, v in INTENTS.items() if v["group"] == "change")
SEVERAL_CHANGES = ("compare_changes", "change_conflicts", "combined_tests")
# intents Ask TIA (tia.chat) already answers: the retriever asks it and converts the answer
CHAT_INTENT = {"consumers": "consumers", "dependencies": "dependencies", "tests": "tests", "covers": "covers", "flow": "flow",
               "hotspots": "hotspots", "coverage": "coverage", "untested": "coverage", "landscape": "landscape", "profile": "profile",
               "contains": "contains", "file": "file", "api_consumers": "consumers", "cross_repo_impact": "consumers"}


def public() -> list:
    """GET /api/v1/ask/intents."""
    return [{"intent": k, **{f: (list(v[f]) if isinstance(v[f], tuple) else v[f]) for f in ("group", "shape", "row_kind", "also", "needs",
                                                                                          "examples")}}
            for k, v in INTENTS.items()]
