"""Canonical data structures (TECHNICAL-FRAMEWORK.md section 5)."""
from __future__ import annotations

from dataclasses import asdict, dataclass, field, fields, is_dataclass
from typing import Any, Optional

# Evidence statuses (TFD 5.3)
SOURCE_CONFIRMED = "source_confirmed"
CONTRACT_CONFIRMED = "contract_confirmed"
RUNTIME_OBSERVED = "runtime_observed"
CORROBORATED = "corroborated"
INFERRED = "inferred"
UNKNOWN = "unknown"
STALE = "stale"

# Statuses that count as confirmed (anything except inferred/unknown/stale)
CONFIRMED = {SOURCE_CONFIRMED, CONTRACT_CONFIRMED, RUNTIME_OBSERVED, CORROBORATED}

# Analysis statuses (TFD 7.3)
RUNNING, COMPLETE, COMPLETE_WITH_GAPS, PARTIAL, FAILED = (
    "running", "complete", "complete_with_gaps", "partial", "failed")

SEVERITY_ORDER = ["unknown", "low", "medium", "high", "critical"]


@dataclass
class Endpoint:
    id: str
    service: str
    repo: str
    method: str
    path: str
    norm_path: str
    handler: str            # function qualname
    handler_id: str
    file: str
    line: int
    response_schema: Optional[str] = None
    request_schemas: list = field(default_factory=list)
    params: list = field(default_factory=list)   # [{"name", "in": path|query|header, "type", "required", "constraints"}] (not the body)
    response_shape: Optional[str] = None         # "object" | "list": a response that changes between them breaks its consumers
    success_status: Optional[int] = None         # the declared success status (201 for a create), when the code states it
    auth: list = field(default_factory=list)     # authentication / authorisation markers on the route (Depends(get_current_user), @PreAuthorize)
    source: str = "code"                         # "code" | "openapi" (declared in a specification file only)
    operation: Optional[str] = None              # the OpenAPI operation id (@Operation(operationId=...), else the handler's name): what a client
                                                 # generated from the specification calls, so a test using that client reaches this endpoint
    router: Optional[str] = None                 # Python: "<module>:<router variable>" the route is declared on; its include prefixes are
                                                 # applied at assembly (include_router(..., prefix=), register_blueprint(..., url_prefix=))
    # ---- from an OpenAPI document (TODO-UPGRADE.md / plan Part B, 10 Dec 2026) ----
    doc: Optional[dict] = None                   # {summary, description, tags, operation_id, file, line}: shown, never used to match or link
    deprecated: bool = False                     # the operation is marked deprecated (a fact: becoming deprecated is a change for consumers)
    errors: list = field(default_factory=list)   # documented error responses [{status, description, schema, file, line}];
                                                 # status is a number, "4XX", "5XX" or "default"
    spec_file: Optional[str] = None              # the specification that documents this code-declared endpoint (merged at assembly)
    spec_line: Optional[int] = None
    spec_contract: Optional[dict] = None         # what that specification declares, kept to compare with the code (drift):
                                                 # {params, success_status, request_schemas, response_schema, request_fields, response_fields}
    routed_by: Optional[str] = None              # "openapi": the framework routes the specification's operation to this handler (Connexion,
                                                 # openapi-generator interfaces); the route, inputs and errors come from the specification
    handler_hint: Optional[dict] = None          # Go: a handler registered through a variable or another package (h.GetCustomer,
                                                 # handler.Health), found at assembly: {"kind": func|method, "import", "dir", "type", "ctor",
                                                 # "name", "resolved": exact|probable|None} (tia.lang.golang.resolve_handlers)


@dataclass
class Schema:
    id: str
    service: str
    repo: str
    name: str
    fields: dict            # name -> {"type": str, "required": bool, optional "multi": bool, "nullable": bool, "constraints": {...}}
    file: str
    line: int
    extends: Optional[str] = None     # Java: simple name of the superclass (its fields are merged at assembly)


@dataclass
class CallSite:
    id: str
    repo: str
    service: str
    file: str
    line: int
    function_id: Optional[str]
    method: Optional[str]
    norm_path: Optional[str]      # None when the path could not be determined
    base_kind: Optional[str]      # config_key | host | literal_url | None
    base_value: Optional[str]
    client_pkg: Optional[str] = None
    client_attr: Optional[str] = None
    reason: Optional[str] = None  # why path/base is unknown
    client_cls: Optional[str] = None   # the class of the client object (FeesApi): tells a generated API client from a library (plan C5)
    handles_statuses: list = field(default_factory=list)   # HTTP statuses the calling function checks (resp.status_code == 409,
                                                            # HttpClientErrorException.Conflict): a removed one breaks it (plan B6b)


@dataclass
class Function:
    id: str
    repo: str
    file: str
    qualname: str
    line: int
    hash: str
    calls: list = field(default_factory=list)
    signature: Optional[dict] = None    # {"params": [{"name", "kind", "default"|"type"}], "returns"}: compared to classify a change
    body_hash: Optional[str] = None     # hash without the docstring: equal hashes mean a documentation-only change
    filters: list = field(default_factory=list)   # [{"line", "expr", "fields"}] item filters the function applies (business rules)
    statuses: list = field(default_factory=list)  # [{"status", "line", "detail"}] HTTP error statuses the function raises or returns
    end_line: Optional[int] = None      # last line of the function (coverage: did a test execute it)
    invokes: list = field(default_factory=list)   # [{"function": id, "rule", "status"}] code the framework runs for this function although
                                                  # it never calls it (Spring @ModelAttribute / @InitBinder / @ExceptionHandler, FastAPI Depends)
    reads: list = field(default_factory=list)     # module-level names and own-class attributes ("self.x" / "this.x") the function reads:
                                                  # a changed module constant or class field reaches exactly these
    receivers: list = field(default_factory=list) # "Type#method" for each call whose receiver type is known (Java declared types, this / self),
                                                  # "?#method" when it is not: calls are linked through the type, not by name alone


@dataclass
class TestCase:
    id: str
    repo: str
    file: str
    name: str
    line: int
    imports: list = field(default_factory=list)       # module names
    called: list = field(default_factory=list)        # simple names called
    http_calls: list = field(default_factory=list)    # [(method, norm_path)]
    statuses: list = field(default_factory=list)      # HTTP statuses the test asserts
    literals: list = field(default_factory=list)      # string / number literals and dict keys in the test (bounded): its data
    bodies: list = field(default_factory=list)        # [[method, norm_path, [body keys], {key: literal value}]] request bodies it sends


@dataclass
class Entity:
    """An ORM-mapped data entity (JPA entity, SQLAlchemy/SQLModel model, Django model) and the table it maps."""
    id: str
    service: str
    repo: str
    name: str
    table: str                  # normalised: lower-case, unqualified
    table_source: str           # declared | naming_strategy | django_default | unresolved
    columns: dict               # column name -> {"field": str, "type": str, "nullable": bool, "pk": bool}
    kind: str                   # jpa | sqlalchemy | django
    file: str
    line: int
    bases: list = field(default_factory=list)       # superclasses / mixins whose columns are merged at assembly
    abstract: bool = False      # @MappedSuperclass / abstract model / mixin: contributes columns, maps no table
    app: Optional[str] = None   # Django app label (table prefix)
    joins: list = field(default_factory=list)       # owning relationships whose column name depends on the target's key
    embedded: list = field(default_factory=list)    # @Embedded types merged at assembly
    join_tables: list = field(default_factory=list)  # [{"table", "columns": {name: {...}}}] many-to-many link tables
    notes: list = field(default_factory=list)       # why a mapping is approximate


@dataclass
class DataAccess:
    """A function that reads or writes an entity through the ORM."""
    function_id: str
    entity: str                 # Entity.id
    op: str                     # read | write
    file: str
    line: int
    via: str                    # e.g. OwnerRepository.save, Order.objects.filter, session.query


@dataclass
class Migration:
    """One versioned schema-migration file and the structural operations it declares."""
    id: str
    repo: str
    service: str
    file: str
    tool: str                   # flyway | liquibase | alembic | django | sql
    version: str
    ops: list = field(default_factory=list)         # [{"op", "table", "column"?, ...}]
    unparsed: list = field(default_factory=list)    # [{"line", "reason", "text"}] statements that could not be analysed
    parent: Optional[str] = None                    # Alembic down_revision


@dataclass
class TypeDecl:
    """A class / interface / record declaration used for inheritance blast edges."""
    id: str
    repo: str
    service: str
    name: str
    file: str
    line: int
    bases: list = field(default_factory=list)   # simple superclass / interface names
    kind: str = "class"                         # class | interface | record


@dataclass
class Edge:
    src: str
    rel: str
    dst: str
    status: str
    strategy: Optional[str] = None
    rule: Optional[str] = None
    evidence: dict = field(default_factory=dict)


@dataclass
class RepoExtract:
    repo: str
    service: str
    commit: str
    extractor_version: str
    files_analysed: int = 0
    files_failed: list = field(default_factory=list)       # [{file, error}]
    non_python_files: int = 0
    endpoints: list = field(default_factory=list)
    schemas: list = field(default_factory=list)
    callsites: list = field(default_factory=list)
    functions: list = field(default_factory=list)
    tests: list = field(default_factory=list)
    contracts: list = field(default_factory=list)          # pact-like dicts
    service_map: dict = field(default_factory=dict)
    clients: list = field(default_factory=list)            # Java: declared HTTP clients (OpenFeign interfaces)
    typed_calls: list = field(default_factory=list)        # Java: calls on typed variables, resolved at assembly
    unsupported_clients: list = field(default_factory=list)  # files that use HTTP client libraries the adapters do not analyse
    entities: list = field(default_factory=list)           # ORM-mapped data entities
    data_access: list = field(default_factory=list)        # DataAccess, resolved at assembly
    migrations: list = field(default_factory=list)
    data_unknowns: list = field(default_factory=list)      # data access that is declared but not analysed [{file, line, kind, reason}]
    repositories: list = field(default_factory=list)       # Java: Spring Data repository declarations (assembly input)
    data_refs: list = field(default_factory=list)          # Python: model references in functions (assembly input)
    secrets_withheld: int = 0                              # secret-like values found in source and kept out of these records
    strip_prefixes: list = field(default_factory=list)     # gateway prefixes the paths were normalised with: part of the cache identity
    exclude_patterns: list = field(default_factory=list)   # tenant path globs skipped during extraction: part of the cache identity
    context_path: Optional[str] = None                     # Spring server.servlet.context-path of this service (already applied to its endpoints)
    external_context_paths: dict = field(default_factory=dict)   # service -> context path, from a configuration repository (shared/<service>.yml)
    enums: dict = field(default_factory=dict)              # enum type name -> allowed values (Python Enum, Java enum)
    ui_facts: list = field(default_factory=list)           # per-file front-end facts (templates, components, routes): assembly input
    ui_pages: list = field(default_factory=list)           # assembled pages: elements, locators, mandatory flags, options, API calls
    manual_tests: list = field(default_factory=list)       # written test cases from testcases/*.csv|yaml|json
    api_examples: list = field(default_factory=list)       # example / expected responses: [{method, norm_path, status, body, partial, source, file, line}]
    events: list = field(default_factory=list)             # [{kind: produces|consumes, topic, function_id, file, line, via, declared?}]
    event_schemas: list = field(default_factory=list)      # [{id, name, format: avro|json-schema, fields, file, line, topic, topic_source}]
    sql_access: list = field(default_factory=list)         # SQL in code (FR-041): [{function_id, op: read|write|call, target, file, line, sql, columns}]
    procedures: list = field(default_factory=list)         # SQL definitions (FR-041): [{name, kind, reads, writes, calls, columns, file, line, ...}]
    types: list = field(default_factory=list)              # TypeDecl: class/interface inheritance for blast edges
    django_facts: list = field(default_factory=list)       # Django / DRF url modules, routers and views per file: assembly input
    route_facts: list = field(default_factory=list)        # Rails / Laravel / Phoenix routes per route file: assembly input
    route_unknowns: list = field(default_factory=list)     # routes declared but not resolvable [{file, line, reason}]
    structure_only: dict = field(default_factory=dict)     # language -> files read for structure only (tia.lang.generic): no routes or calls
    file_facts: dict = field(default_factory=dict)         # path -> the file's shape outside its functions, comments and formatting left out:
                                                           # {"module": {name: hash}, "other": hash, "imports": hash, "classes": {class:
                                                           # {"decl": hash, "fields": {name: hash}}}}; an edit outside functions is classified
                                                           # with it (no functional change / a module constant / a class field), not file-level
    router_includes: list = field(default_factory=list)    # Python: [{"router", "parent", "prefix", "file", "line"}] include_router /
                                                           # register_blueprint calls (assembly input)
    dep_aliases: dict = field(default_factory=dict)        # Python: alias -> [dependency function names] (CurrentUser = Annotated[User,
                                                           # Depends(get_current_user)]): an endpoint parameter typed with the alias runs them
    advice: list = field(default_factory=list)             # Java: [{"function", "kind", "scoped"}] @ControllerAdvice methods Spring runs around
                                                           # every handler (assembly input)
    service_roots: dict = field(default_factory=dict)      # folder -> service, for a repository holding several services (a monorepo):
                                                           # each file belongs to the service of the deepest folder containing it
    js_bases: dict = field(default_factory=dict)           # JavaScript/TypeScript: path -> {exported name: [kind, value, path prefix]}, the
                                                           # address constants a module exports (API_BASE_URL), for the calls of the modules
                                                           # that import them (assembly input)
    api_documents_unread: list = field(default_factory=list)  # [{file, format}] API descriptions TIA does not read (.proto, .graphql,
                                                              # asyncapi.yaml ...): blind spots of the agent plan (tia.apiformats)
    test_runners: dict = field(default_factory=dict)       # folder -> test runners configured there, from file names only (pytest.ini, pom.xml,
                                                           # go.mod, playwright.config.ts ...): how an agent runs one test (tia.testrunners)
    spec_refs: list = field(default_factory=list)          # OpenAPI: references to another file of the repository [{from_file, target_path,
                                                           # pointer}], read and resolved at assembly, never inside one file's card (plan B3)

    def to_dict(self) -> dict:
        """The extract as plain data (the same as dataclasses.asdict, without its deep copy, which took tens of seconds on a repository of
        35,000 functions). Records are flat dataclasses, so one level of conversion is complete."""
        out = {}
        for f in fields(self):
            v = getattr(self, f.name)
            if isinstance(v, list) and v and is_dataclass(v[0]):
                v = [dict(x.__dict__) for x in v]
            out[f.name] = v
        return out

    @staticmethod
    def from_dict(d: dict) -> "RepoExtract":
        return RepoExtract(
            repo=d["repo"], service=d["service"], commit=d["commit"],
            extractor_version=d["extractor_version"],
            files_analysed=d["files_analysed"], files_failed=d["files_failed"],
            non_python_files=d.get("non_python_files", 0),
            endpoints=[Endpoint(**e) for e in d["endpoints"]],
            schemas=[Schema(**s) for s in d["schemas"]],
            callsites=[CallSite(**c) for c in d["callsites"]],
            functions=[Function(**f) for f in d["functions"]],
            tests=[TestCase(**t) for t in d["tests"]],
            contracts=d["contracts"], service_map=d["service_map"],
            clients=d.get("clients", []), typed_calls=d.get("typed_calls", []),
            unsupported_clients=d.get("unsupported_clients", []),
            entities=[Entity(**e) for e in d.get("entities", [])],
            data_access=[DataAccess(**a) for a in d.get("data_access", [])],
            migrations=[Migration(**m) for m in d.get("migrations", [])],
            data_unknowns=d.get("data_unknowns", []), repositories=d.get("repositories", []),
            data_refs=d.get("data_refs", []), secrets_withheld=d.get("secrets_withheld", 0),
            strip_prefixes=d.get("strip_prefixes", []), exclude_patterns=d.get("exclude_patterns", []),
            context_path=d.get("context_path"),
            external_context_paths=d.get("external_context_paths", {}), enums=d.get("enums", {}),
            ui_facts=d.get("ui_facts", []), ui_pages=d.get("ui_pages", []), manual_tests=d.get("manual_tests", []), api_examples=d.get("api_examples", []),
            events=d.get("events", []), event_schemas=d.get("event_schemas", []),
            sql_access=d.get("sql_access", []), procedures=d.get("procedures", []),
            types=[TypeDecl(**t) for t in d.get("types", [])],
            django_facts=d.get("django_facts", []), route_facts=d.get("route_facts", []), route_unknowns=d.get("route_unknowns", []),
            structure_only=d.get("structure_only", {}), file_facts=d.get("file_facts", {}),
            router_includes=d.get("router_includes", []), dep_aliases=d.get("dep_aliases", {}), advice=d.get("advice", []),
            service_roots=d.get("service_roots", {}), js_bases=d.get("js_bases", {}), spec_refs=d.get("spec_refs", []),
            test_runners=d.get("test_runners", {}), api_documents_unread=d.get("api_documents_unread", []))

    def service_of(self, path: Optional[str]) -> str:
        """The service a file belongs to: the deepest service folder containing it (a monorepo), else the repository's service."""
        if path and self.service_roots:
            best = max((r for r in self.service_roots if r and (path == r or path.startswith(r + "/"))), key=len, default=None)
            if best is not None:
                return self.service_roots[best]
        return self.service

    def services(self) -> list:
        """Every service of the repository: its own and those of its service folders."""
        return sorted({self.service, *self.service_roots.values()})


def normalize_path(path: str, strip_prefixes: tuple = ()) -> str:
    """TFD 5.5 path-template normalisation."""
    import re
    p = path.split("?", 1)[0]
    p = re.sub(r"\$\{[^}]*\}|\{[^}]*\}|<[^>]*>", "{}", p)
    p = re.sub(r"(?<=/):[A-Za-z_][A-Za-z0-9_]*", "{}", p)
    parts = [seg if seg == "{}" else seg.lower() for seg in p.split("/")]
    p = "/".join(parts)
    for pre in strip_prefixes:
        if p.startswith(pre):
            p = p[len(pre):]
            break
    if len(p) > 1:
        p = p.rstrip("/")
    return p or "/"
