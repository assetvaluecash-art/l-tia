"""MCP server for coding assistants (PRD FR-037, AC-032): read-only tools over the Model Context Protocol (JSON-RPC 2.0, the
streamable-HTTP transport answered with single JSON responses) at POST /mcp, behind the same authentication and repository visibility as
the REST API.

Rules (FR-037): tools return structured report JSON; there is NO write tool (an assistant cannot record or change a relationship, a
finding or a verdict); the instructions tell the assistant to narrate only fields present in the report and that no blast-radius claim
may be made in review without a TIA analysis id.
"""
from __future__ import annotations

import json
from typing import Callable, Optional

PROTOCOL = "2025-06-18"
INSTRUCTIONS = ("TIA is the system of record for change impact. Narrate only fields present in the report a tool returns; do not infer "
                "consumers, severities or test results that are not in it. Organisation guidance: no blast-radius claim in a review without a "
                "TIA analysis id. Unknowns and the analysis status say what TIA could not see: always mention them. For testing: coverage "
                "is static ('covered' means a test addresses an aspect, not that it passes); 'not_evaluated' is not 'safe'; a graph answer "
                "with status 'ambiguous' must be asked again with one candidate, never guessed; inferred rows are leads, not facts.")
TOOLS = [
    {"name": "get_impact_report", "title": "Get a TIA impact report",
     "description": "The full Change Impact Report of one analysis (findings, evidence, test scope, policy outcomes, unknowns), as the caller may see it.",
     "inputSchema": {"type": "object", "properties": {"analysis_id": {"type": "string"}}, "required": ["analysis_id"], "additionalProperties": False},
     "annotations": {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False}},
    {"name": "find_impact_report", "title": "Find the latest TIA report for a pull request or revision",
     "description": "The newest report for a repository's pull request number or revision (commit id or prefix of 7+ characters).",
     "inputSchema": {"type": "object", "properties": {"repository": {"type": "string"}, "pull_request": {"type": "integer"},
                                                      "revision": {"type": "string"}}, "required": ["repository"], "additionalProperties": False},
     "annotations": {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False}},
    {"name": "get_test_scope", "title": "What to test for an analysis",
     "description": "Which written test cases to regression-test and why, entry points to test, configuration and environment-variable "
                    "checks, rule gaps, consistency checks, recommended tests and test gaps of one analysis.",
     "inputSchema": {"type": "object", "properties": {"analysis_id": {"type": "string"}}, "required": ["analysis_id"], "additionalProperties": False},
     "annotations": {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False}},
    {"name": "get_policy_outcome", "title": "Release-policy outcome of an analysis",
     "description": "Each configured release-policy rule's outcome (pass, fail, not_evaluated, requires_review) with its evidence, including approvals recorded since.",
     "inputSchema": {"type": "object", "properties": {"analysis_id": {"type": "string"}}, "required": ["analysis_id"], "additionalProperties": False},
     "annotations": {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False}},
]

# ---- tools for testing agents: the tester views and direct graph questions (each is its REST route, for this caller) -----------------
_RO = {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False}
_REPOS = {"repositories": {"type": "string", "description": "Optional: comma-separated repository names to limit the answer to."}}


def _tool(name: str, title: str, description: str, properties: dict, required: tuple = ()) -> dict:
    return {"name": name, "title": title, "description": description,
            "inputSchema": {"type": "object", "properties": properties, "required": list(required), "additionalProperties": False}, "annotations": _RO}


def _agent_plan_schema() -> dict:
    from .agentplan import OUTPUT_SCHEMA
    return OUTPUT_SCHEMA


def _answer_schema() -> dict:
    from .retriever.contract import json_schema
    return json_schema()


TOOLS += [
    _tool("get_tester_pack", "Tester pack of one change",
          "For the entry points one analysed change reaches: what to retest with a coverage gate (covered / gaps / not_evaluated), the UI locator "
          "pack of the pages that call them, and the API test matrix of the touched endpoints. 'Covered' means a test addresses the aspect, "
          "not that it passes.", {"analysis_id": {"type": "string"}}, ("analysis_id",)),
    _tool("get_test_pyramid", "Test pyramid of one change",
          "What to test for one analysed change, level by level (unit, API, contract, integration and data, end-to-end and business). Each item "
          "has a stable id, what to check, why, the tests that already address it and a status: run, write, written_case, confirm_first (a "
          "person confirms the link first: do not write a test for it alone), covered, covered_passing. Built by rules, not a model.",
          {"analysis_id": {"type": "string"}}, ("analysis_id",)),
    _tool("get_coverage", "Technical coverage of the test repository",
          "With no change: the technical aspects every entry point and page should be tested for (inputs, rules, error answers) and the "
          "automated tests and written test cases that address each: covered, partial or missing.", _REPOS),
    _tool("get_api_inventory", "API automation inventory",
          "Every endpoint with its inputs (mandatory, type, rules), generated valid and invalid values, a test matrix with expected outcomes "
          "and the error statuses its handler answers with.", _REPOS),
    _tool("get_ui_inventory", "UI automation inventory",
          "Every page with its elements: a locator for each (CSS, XPath, Playwright; fragile ones flagged), mandatory flags, input rules, "
          "dropdown values, and the API calls the page makes.", _REPOS),
    _tool("check_test_case", "Is this test case enough?",
          "One test case as a query: the entry points it addresses, the technical aspects it covers and the ones it misses. Matching is static "
          "and textual.", {"title": {"type": "string"}, "entry_point": {"type": "string", "description": "e.g. 'POST /accounts/{id}/payments' or a page route"},
                           "steps": {"type": "string"}, "expected": {"type": "string"}, **_REPOS}),
    _tool("get_shared_components", "Shared components and rule gaps",
          "Endpoints and functions that several entry points depend on (a change to them needs the widest testing), and rules one consumer of a "
          "shared endpoint applies and another does not.", {"limit": {"type": "integer"}}),
    _tool("query_graph", "Ask the code graph",
          "A direct question about one component, with no change involved. question: 'consumers' (who depends on it), 'dependencies' (what it "
          "depends on), 'tests' (which tests exercise it) or 'covers' (what one test exercises). component: a node id, 'METHOD /path', or a "
          "function, test, service, table or topic name. status is ok, ambiguous (candidates listed: ask again with one node id) or not_found. "
          "Always report the answer's 'limits'.",
          {"question": {"type": "string", "enum": ["consumers", "dependencies", "tests", "covers"]}, "component": {"type": "string"},
           "repository": {"type": "string"}, "limit": {"type": "integer"}}, ("question", "component")),
    _tool("describe_endpoint", "Everything known about one endpoint",
          "One endpoint with the code and its OpenAPI document side by side: handler file:line and operation file:line (routed_by "
          "'openapi' when the framework routes the document's operation to the handler), documentation_status (documented, undocumented, "
          "no_specification, specification_only), inputs with type, mandatory, rules, description, example, valid and invalid values; "
          "request body, response fields, documented responses, errors (documented / returned_by_code with the code line), security "
          "schemes, servers, content types, a sample_request to send, drift between document and code, the data the handler reads and "
          "writes, the other services it calls, consumers, screens, tests and generated test_cases. Sample values are TIA's, not business "
          "data; 'documented but not returned_by_code' is unverified, not wrong. Report its notes.",
          {"endpoint": {"type": "string", "description": "e.g. 'POST /owners' or a node id"}, "repository": {"type": "string"},
           "limit": {"type": "integer"}}, ("endpoint",)),
    {**_tool("get_change_test_plan", "The test plan of one change, for a test automation agent",
             "ONE call per change: what to test and how, in priority order. Give analysis_id, or repository with pull_request (or "
             "revision). Returns summary, risk (likelihood x impact with drivers), completeness, blind_spots (what TIA could not see), the "
             "blast radius, and items: each with level, priority, status, confidence (exact / probable / heuristic), a concrete check, the "
             "endpoint's inputs and sample_request, assertions (each names the source of its expected result: oracle), preconditions, auth "
             "(credential_ref is an environment variable NAME, never a value), side_effects, existing tests with the command that runs each, "
             "where to write a new test, and acceptance. Do not write tests for status confirm_first or needs_oracle items alone: ask a "
             "person. 'regression_observed' expectations are today's behaviour and may encode a bug. More items: pass page.next_cursor "
             "back. Report results over REST (results.submit / results.submit_ctrf) with each item's result_key.",
             {"analysis_id": {"type": "string"}, "repository": {"type": "string"}, "pull_request": {"type": "integer"},
              "revision": {"type": "string", "description": "commit id or a prefix of 7+ characters"},
              "response_format": {"type": "string", "enum": ["concise", "detailed"]},
              "levels": {"type": "array", "items": {"type": "string", "enum": ["unit", "api", "contract", "integration_data", "e2e_business"]}},
              "min_confidence": {"type": "string", "enum": ["exact", "probable", "heuristic"]},
              "max_items": {"type": "integer", "minimum": 1, "maximum": 200}, "cursor": {"type": "string"}}),
     "outputSchema": _agent_plan_schema()},
    {**_tool("ask_tia", "Ask TIA a question in plain words",
             "For questions in words, or several things at once: about code (who calls X, what X depends on, which tests cover X, how A "
             "reaches B, who owns X, who reads table T), an API (how to call an endpoint, endpoints of a service, the OpenAPI check), one "
             "change (what PR 12 reaches, changes, adds or breaks, which tests to run, why X is affected, risk, analysis status), several "
             "changes (overlap, conflicts, tests for all) or open pull requests, across services and repositories. Returns tia.answer/1: "
             "one part per question, each with how it was read (intent, targets), status, shape (list, count, yes_no, describe, explain, "
             "compare, plan, status), result, limits and sources. Read status first: needs_choice -> ask again with choice set to one of "
             "ask_back.options; analysis_pending -> ask again after retry_after_s. Report each part's limits. Agents that know exactly "
             "what they want can call the specific tools instead.",
             {"question": {"type": "string", "maxLength": 1000}, "repository": {"type": "string"},
              "detail": {"type": "string", "enum": ["concise", "full"]}, "cursor": {"type": "string"}, "choice": {"type": "string"}},
             ("question",)),
     "outputSchema": _answer_schema()},
    _tool("get_business_impact", "Business impact of an analysis (Knowledge Fabric)",
          "The business side of a change, when the tenant's Knowledge Fabric bridge is on: the products (domain > product line) the change "
          "reaches, the Knowledge Fabric Systems the affected services "
          "realise, the requirements, processes, defects and incidents on them, and the business test cases covering those requirements, each "
          "with its chain from the code and its evidence status. Knowledge Fabric's own relationships come from its documents and are not "
          "verified by TIA: say so when you report them.", {"analysis_id": {"type": "string"}}, ("analysis_id",)),
]


class ToolError(Exception):
    pass


def _error(mid, code: int, message: str) -> dict:
    return {"jsonrpc": "2.0", "id": mid, "error": {"code": code, "message": message}}


def handle(msg, tools: dict[str, Callable[[dict], dict]], server_version: str = "1") -> Optional[dict]:
    """One JSON-RPC message -> its response (None for a notification). `tools`: name -> callable(arguments) -> JSON result."""
    if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0" or not isinstance(msg.get("method"), str):
        return _error(msg.get("id") if isinstance(msg, dict) else None, -32600, "invalid JSON-RPC request")
    mid, method, params = msg.get("id"), msg["method"], msg.get("params") or {}
    if "id" not in msg:                                          # notifications (initialized, cancelled): nothing to answer
        return None
    if method == "initialize":
        return {"jsonrpc": "2.0", "id": mid, "result": {"protocolVersion": PROTOCOL, "capabilities": {"tools": {"listChanged": False}},
                                                       "serverInfo": {"name": "tia", "title": "TIA - Technical Impact Analysis", "version": server_version},
                                                       "instructions": INSTRUCTIONS}}
    if method == "ping":
        return {"jsonrpc": "2.0", "id": mid, "result": {}}
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": mid, "result": {"tools": TOOLS}}
    if method == "tools/call":
        name, args = params.get("name"), params.get("arguments") or {}
        spec = next((t for t in TOOLS if t["name"] == name), None)
        if spec is None or name not in tools:
            return _error(mid, -32602, f"unknown tool '{name}' (TIA's MCP tools are read-only: {', '.join(t['name'] for t in TOOLS)})")
        allowed = set(spec["inputSchema"]["properties"])
        if not isinstance(args, dict) or set(args) - allowed or any(r not in args for r in spec["inputSchema"].get("required", [])):
            return _error(mid, -32602, f"invalid arguments for {name}: expected {sorted(allowed)}")
        try:
            out = tools[name](args)
        except ToolError as e:
            return {"jsonrpc": "2.0", "id": mid, "result": {"content": [{"type": "text", "text": str(e)}], "isError": True}}
        return {"jsonrpc": "2.0", "id": mid, "result": {"content": [{"type": "text", "text": json.dumps(out, ensure_ascii=False)}],
                                                       "structuredContent": out, "isError": False}}
    return _error(mid, -32601, f"method '{method}' is not supported")
