"""The TIA graph schema: every node type and relationship type, what each relationship connects, and which ones a change travels along.

This is the representation the stakeholders asked to be fixed once (docs/USER-GUIDE.md): each use case is answered from it, and it changes only by
a deliberate, versioned decision. tests/test_graphschema.py checks every graph the fixtures build against it, and docs/GRAPH-SCHEMA.md is
generated from it (python tools/gen_graph_schema.py), so the code, the check and the document cannot drift apart.

`impact` says how a change travels along a relationship in TIA's impact walk (tia.graph.Graph.add_edge):
  "dst->src"  a change to the target reaches the source (a callee change reaches its caller)
  "src->dst"  a change to the source reaches the target (a handler change reaches its endpoint)
  None        not traversed: structure and detail that use cases read, but that does not carry impact
"""
from __future__ import annotations

GRAPH_SCHEMA_VERSION = "gs-9"        # part of every graph version's identity (tia.graphstore): a schema change builds new versions
                                     # gs-4 (10 Dec 2026, plan Part B): doc and error nodes, DOCUMENTED_BY and RETURNS_ERROR
                                     # gs-5 (11 Dec 2026): specification nodes and DESCRIBES; an endpoint's spec_file / spec_line / routed_by
                                     # gs-6: an endpoint carries its documentation's description, tags and operation_id
                                     # gs-7: gs-5 and gs-6 merged
                                     # gs-8 (12 Dec 2026): no HANDLES edge from a function that is not in the graph; a Go handler
                                     # found by its name alone is inferred (strategy go-handler-name)
                                     # gs-9 (12 Dec 2026, Sentry): a Django view class is one node, the function of its configuration
                                     # (kind class), which INHERITS from its bases like a type; a stored procedure CALLS another
                                     # (Lemmy's PL/pgSQL triggers)
LIMITS = ("max_length", "min_length", "minimum", "maximum", "exclusive_minimum", "exclusive_maximum", "pattern", "format")

# ---- evidence and confidence: one scale for every module (docs/plans/AGENT-TEST-PLAN.md WP5, WP10) ------------------------------------
# The evidence status an edge carries, strongest first, and what it means. A test agent sees three tiers instead: exact (TIA read it),
# probable (seen only at run time, or matched by a name alone), heuristic (inferred by a rule, or its evidence is gone). A path is as
# strong as its weakest edge.
EVIDENCE_STATUSES = {
    "corroborated": "confirmed in the code and by a contract or a runtime observation (two independent sources agree)",
    "source_confirmed": "read from the code",
    "contract_confirmed": "read from a contract or a specification",
    "runtime_observed": "seen only in runtime telemetry (may depend on the environment)",
    "inferred": "matched by a rule (a unique path, a name), not read",
    "stale": "its evidence can no longer be read",
}
CONFIDENCE_TIERS = ("exact", "probable", "heuristic")
CONFIDENCE_OF = {"corroborated": "exact", "source_confirmed": "exact", "contract_confirmed": "exact", "confirmed": "exact",
                 "runtime_observed": "probable", "inferred": "heuristic", "stale": "heuristic", "unknown": "heuristic"}
EVIDENCE_RANK = {s: len(EVIDENCE_STATUSES) - i for i, s in enumerate(EVIDENCE_STATUSES)}     # higher is stronger: corroborated 6 .. stale 1
# strategies that make an otherwise read link only probable: a handler or a test matched by its name alone
PROBABLE_STRATEGIES = ("go-handler-name", "test-naming")


def confidence_of(status, strategy=None) -> str:
    """The tier of one edge (or of a status alone). An unknown status is heuristic: never upgraded."""
    tier = CONFIDENCE_OF.get(status or "unknown", "heuristic")
    # a link found by a unique name (the only method GetCustomer, test_orders.py for orders.py) is better than other inferred rules
    # and weaker than a read link: probable, unless its evidence is gone
    if strategy and status != "stale" and any(s in str(strategy) for s in PROBABLE_STRATEGIES):
        return "probable"
    return tier


def weakest(tiers) -> str:
    """A path's tier: its weakest edge (no edge: exact, the changed component itself)."""
    tiers = [t for t in tiers if t]
    return max(tiers, key=CONFIDENCE_TIERS.index) if tiers else "exact"

# group: what the node belongs to, for the document. detail: many per screen/endpoint; overview views leave them out unless asked.
NODE_TYPES = {
    # ---- code and services ------------------------------------------------------------------------------------------------------------
    "service": {"group": "code", "description": "A deployable service (one per analysed repository).",
                "properties": ["service", "repo"]},
    "endpoint": {"group": "code", "description": "An HTTP API entry point a service exposes.",
                 "properties": ["method", "route", "path", "repo", "service", "file", "line"],
                 "optional": ["summary", "description", "tags", "operation_id", "deprecated", "spec_file", "spec_line", "routed_by"]},
    "function": {"group": "code", "description": "A function or method (qualified name).", "properties": ["name", "repo", "service", "file", "line"]},
    "type": {"group": "code", "description": "A class, interface or record (for inheritance).", "properties": ["name", "kind", "repo", "file", "line"]},
    "schema": {"group": "code", "description": "A request or response body type declared in code or OpenAPI.", "properties": ["name", "repo", "file", "line"]},
    "callsite": {"group": "code", "description": "An outbound HTTP call in code (the consumer side of CONSUMES_API).", "properties": ["repo", "file", "line"],
                 "optional": ["client_pkg", "client_attr", "handles_statuses"]},
    "test": {"group": "code", "description": "An automated test in a repository.", "properties": ["name", "repo", "file", "line"]},
    "contract_ref": {"group": "code", "description": "A consumer contract declared in a repository whose code does not show the call.",
                     "properties": ["repo", "service", "file"]},
    "runtime_ref": {"group": "code", "description": "A caller seen only in runtime telemetry (added to an analysis's own copy of the graph).",
                    "properties": ["service", "repo"]},
    # ---- data and events --------------------------------------------------------------------------------------------------------------
    "entity": {"group": "data", "description": "An ORM-mapped class (JPA, SQLAlchemy, Django).",
               "properties": ["name", "orm", "table", "database", "repo", "service", "file", "line"]},
    "table": {"group": "data", "description": "A database table.", "properties": ["name", "database"]},
    "column": {"group": "data", "description": "A table column.", "properties": ["database", "table", "column"]},
    "migration": {"group": "data", "description": "A schema migration (Flyway, Liquibase, Alembic, Django, SQL).", "properties": ["name", "tool", "repo", "file"]},
    "procedure": {"group": "data", "description": "A stored procedure, view or trigger.", "properties": ["name", "kind", "database"]},
    "topic": {"group": "events", "description": "A message topic (Kafka).", "properties": ["name"]},
    "event_schema": {"group": "events", "description": "The schema of the messages on a topic.", "properties": ["name", "repo", "file", "line"]},
    "listener": {"group": "events", "description": "Code that consumes a topic.", "properties": ["name", "repo", "file", "line"]},
    # ---- automation: Application > Screen > Element > Locator ------------------------------------------------------------------------
    "application": {"group": "automation", "description": "The front end of a repository (all of its screens).",
                    "properties": ["name", "frameworks", "repo", "service"]},
    "screen": {"group": "automation", "description": "A page or screen: its route, component and framework.",
               "properties": ["name", "route", "component", "framework", "repo", "file"]},
    "element": {"group": "automation", "detail": True,
                "description": "A UI element on a screen: tag and type, label, mandatory, input rules, dropdown values.",
                "properties": ["name", "tag", "input_type", "label", "mandatory", "mandatory_source", "repeated", "repo", "file", "line"],
                "optional": ["options", "options_source", *LIMITS]},
    "locator": {"group": "automation", "detail": True,
                "description": "One way to find an element when the application runs: CSS, XPath and Playwright forms, whether it is unique, "
                               "and whether it is the one to use.",
                "properties": ["strategy", "css", "xpath", "playwright", "unique", "best", "rank"]},
    # ---- API testing: Endpoint > Request / Response > Field --------------------------------------------------------------------------
    "request": {"group": "api", "description": "What an endpoint accepts: its parameters and request body.",
                "properties": ["name", "body_schema", "repo", "service"]},
    "response": {"group": "api", "description": "What an endpoint answers: body schema, success status, shape, error statuses.",
                 "properties": ["name", "schema", "success_status", "shape", "error_statuses", "repo", "service"]},
    "field": {"group": "api", "detail": True,
              "description": "One input or output field with its definition: where it goes (path, query, header, body), type, required, "
                            "allowed values and limits.",
              "properties": ["name", "in", "field_type", "required", "multi", "nullable", "repo", "service"],
              "optional": ["allowed_values", *LIMITS]},
    "specification": {"group": "api",
                      "description": "An OpenAPI / Swagger document of a repository (one YAML or JSON file): its title and version, and the "
                                     "endpoints it describes.",
                      "properties": ["name", "repo", "service", "file"], "optional": ["title", "version"]},
    "doc": {"group": "api", "detail": True,
            "description": "What the OpenAPI document says about an operation: summary, description, tags and operation id. Shown to "
                           "readers; never used to match or link anything.",
            "properties": ["name", "summary", "description", "tags", "operation_id", "repo", "service", "file", "line"],
            "optional": ["controller"]},
    "error": {"group": "api", "description": "An error response of an endpoint: its status (409, 4XX, default), what the documentation "
                                            "says it means, and its body schema. Documented in a specification, returned by the code, or both.",
              "properties": ["name", "status", "description", "schema", "source", "documented", "repo", "service", "file", "line"]},
    "example": {"group": "api", "detail": True,
                "description": "An example or expected response: from the OpenAPI specification, or what a test asserts about the response "
                               "(partial when the test checks only some fields). The body is JSON text.",
                "properties": ["name", "status", "body_json", "partial", "source", "repo", "service", "file", "line"], "optional": ["test"]},
    # ---- business rules --------------------------------------------------------------------------------------------------------------
    "rule": {"group": "rules", "detail": True,
             "description": "A business rule found in code: a condition a function applies to the data it handles (\"disputed payments "
                            "are left out\"). The link to a Knowledge Fabric rule is made by mapping (docs/NEO4J.md).",
             "properties": ["name", "expr", "fields", "function", "repo", "service", "file", "line"]},
}

# rel: from types, to types, impact direction, meaning
EDGE_TYPES = {
    "EXPOSES": {"from": {"service"}, "to": {"endpoint"}, "impact": None, "description": "A service exposes the endpoint."},
    "HANDLES": {"from": {"function"}, "to": {"endpoint"}, "impact": "src->dst", "description": "The function handles requests to the endpoint."},
    "CALLS": {"from": {"function", "procedure"}, "to": {"function", "procedure"}, "impact": "dst->src",
              "description": "A function calls another function or a stored procedure (or a stored procedure calls another)."},
    "INHERITS": {"from": {"type", "function"}, "to": {"type", "function"}, "impact": "dst->src",
                 "description": "A type extends or implements another (a Django view class is the function of its configuration, kind class)."},
    "ISSUES": {"from": {"function"}, "to": {"callsite", "listener"}, "impact": "dst->src", "description": "A function makes an outbound call or registers a listener."},
    "CONSUMES_API": {"from": {"callsite", "contract_ref", "runtime_ref"}, "to": {"endpoint"}, "impact": "dst->src",
                     "description": "A consumer calls the endpoint (resolved call, declared contract or runtime observation)."},
    "USES_SCHEMA": {"from": {"endpoint", "topic"}, "to": {"schema", "event_schema"}, "impact": "dst->src",
                    "description": "An endpoint or topic uses the schema for its messages."},
    "TESTS": {"from": {"test"}, "to": {"endpoint", "function"}, "impact": "dst->src", "description": "An automated test exercises the endpoint or function."},
    "PUBLISHES": {"from": {"function", "service"}, "to": {"topic"}, "impact": "src->dst", "description": "Code publishes to the topic."},
    "CONSUMES_EVENT": {"from": {"listener"}, "to": {"topic"}, "impact": "dst->src", "description": "A listener consumes the topic."},
    "MAPS_TO": {"from": {"entity"}, "to": {"table"}, "impact": "dst->src", "description": "An entity maps the table."},
    "MAPS_COLUMN": {"from": {"entity"}, "to": {"column"}, "impact": "dst->src", "description": "An entity maps the column."},
    "READS": {"from": {"function", "procedure"}, "to": {"entity", "table", "column"}, "impact": "dst->src", "description": "Code reads the data."},
    "WRITES": {"from": {"function", "procedure"}, "to": {"entity", "table", "column"}, "impact": "dst->src", "description": "Code writes the data."},
    "MIGRATES": {"from": {"migration"}, "to": {"table"}, "impact": None, "description": "A migration changes the table."},
    # automation
    "HAS_APPLICATION": {"from": {"service"}, "to": {"application"}, "impact": None, "description": "The service's repository has this front end."},
    "HAS_SCREEN": {"from": {"application"}, "to": {"screen"}, "impact": None, "description": "The application has the screen."},
    "HAS_ELEMENT": {"from": {"screen"}, "to": {"element"}, "impact": None, "description": "The screen shows the element."},
    "LOCATED_BY": {"from": {"element"}, "to": {"locator"}, "impact": None, "description": "One way to find the element (best first: rank 1)."},
    "NAVIGATES_TO": {"from": {"screen"}, "to": {"screen"}, "impact": None,
                     "description": "The screen sends the user to another screen (a link, or a navigation call in its code)."},
    "CALLS_API": {"from": {"screen"}, "to": {"endpoint"}, "impact": None,
                  "description": "The screen calls the endpoint (matched by method and path; inferred when more than one endpoint matches)."},
    # API testing
    "ACCEPTS": {"from": {"endpoint"}, "to": {"request"}, "impact": None, "description": "The endpoint's request."},
    "RETURNS": {"from": {"endpoint"}, "to": {"response"}, "impact": None, "description": "The endpoint's response."},
    "HAS_FIELD": {"from": {"request", "response", "error"}, "to": {"field"}, "impact": None,
                  "description": "A field of the request, the response or an error response body."},
    "RETURNS_ERROR": {"from": {"endpoint"}, "to": {"error"}, "impact": None,
                      "description": "An error response the endpoint documents or returns (plan B5)."},
    "DOCUMENTED_BY": {"from": {"endpoint"}, "to": {"doc"}, "impact": None,
                      "description": "The OpenAPI description of the endpoint's operation (plan B4)."},
    "HAS_EXAMPLE": {"from": {"response"}, "to": {"example"}, "impact": None, "description": "An example or expected response."},
    "DESCRIBES": {"from": {"specification"}, "to": {"endpoint"}, "impact": None,
                  "description": "The OpenAPI document describes the endpoint (the evidence is the operation's line in it). An endpoint the "
                                 "code also declares is the same node: the document and the code are joined on it."},
    # rules
    "APPLIES_RULE": {"from": {"function"}, "to": {"rule"}, "impact": None, "description": "The function applies the business rule."},
}

TRAVERSED_SRC_TO_DST = tuple(r for r, e in EDGE_TYPES.items() if e["impact"] == "src->dst")
TRAVERSED_DST_TO_SRC = tuple(r for r, e in EDGE_TYPES.items() if e["impact"] == "dst->src")
DETAIL_TYPES = frozenset(t for t, n in NODE_TYPES.items() if n.get("detail"))
STRUCTURE_TYPES = frozenset(t for t, n in NODE_TYPES.items() if n["group"] in ("automation", "api", "rules"))


def violations(g) -> list:
    """Every node or relationship of a graph that the schema does not allow (an empty list means the graph conforms)."""
    out = []
    for nid, a in g.nodes.items():
        if a.get("type") not in NODE_TYPES:
            out.append(f"node {nid}: unknown type {a.get('type')!r}")
    for e in g.edges:
        spec = EDGE_TYPES.get(e.rel)
        st, dt = (g.nodes.get(e.src) or {}).get("type"), (g.nodes.get(e.dst) or {}).get("type")
        if spec is None:
            out.append(f"edge {e.src} -{e.rel}-> {e.dst}: unknown relationship")
        elif st not in spec["from"] or dt not in spec["to"]:
            out.append(f"edge {e.rel}: {st} -> {dt} is not allowed (allowed: {sorted(spec['from'])} -> {sorted(spec['to'])})")
    return out
