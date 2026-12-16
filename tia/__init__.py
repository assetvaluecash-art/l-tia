"""TIA - Technical Impact Analysis."""

__version__ = "1.0.0"

from .adapters import versions as _adapter_versions

# python/java/data are built into tia.extract_*; the rest come from the adapter registry (built-in Go, C#, Kotlin, TypeScript adapters
# plus any installed third-party adapter), so installing or upgrading an adapter changes the cache key and re-extracts.
# 10 Dec 2026 (plan Parts B and C): py-12 = test imports recorded as module names, client classes and checked statuses on call sites,
# Python projects as services; java-10 = checked statuses and client classes; oa-1 = OpenAPI read by content, descriptions, errors and
# references (one forced re-scan for all of it)
# 11 Dec 2026: oa-2 = the servers' URL path is part of each OpenAPI 3 route, each operation's own line, operation ids (and Connexion's
# x-openapi-router-controller) kept to link a specified operation to the function that serves it; py-13 = Flask / Connexion error
# statuses (return body, 404 / abort(404)); java-11 = new ResponseEntity<>(..., HttpStatus.X); py-14 = also copies of one project in
# several folders are separate services, Header(alias=) and Header()'s hyphenated names, File()/UploadFile and Optional request models
# are not query parameters
# 12 Dec 2026 (docs/plans/AGENT-TEST-PLAN.md): py-15 = assembly records the test runners and the API documents TIA does not read, and
# links Go handlers declared in other files; go-5 = Go handler hints (variables, constructors, parameters, packages) and the body types a
# handler binds and answers with; py-16 = a call to a Python built-in the file does not shadow is not recorded, and a call through a name
# imported from a package is marked with that package (the graph links it only when the repository has that package), Django annotated
# url lists / as_view() aliases / re-exported views, Python 3.12 syntax, test resources are not event schemas - Sentry, Elasticsearch;
# java-12 = JUnit 3 style tests (public void testXxx()) - Elasticsearch; go-6 = .Methods(http.MethodX), handlers wrapped in middleware
EXTRACTOR_VERSIONS = {"python": "py-16", "java": "java-12", "data": "data-2", "openapi": "oa-2", "asyncapi": "aa-1", "graphql": "gql-1", "protobuf": "pb-1", "routes": "rt-1", **_adapter_versions()}
EXTRACTOR_VERSION = "+".join(EXTRACTOR_VERSIONS.values())      # cache key: any adapter change re-extracts
# sev-2 (10 Dec 2026, plan C3): a breaking change to an endpoint no analysed repository calls is a finding (SEV-BREAKING-NO-KNOWN-CONSUMER)
CONFIG_VERSION = "cfg-2;sev-2;inf-2"
