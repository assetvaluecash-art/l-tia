# Release note: one test plan per change for test agents (12 December 2026)

For administrators and testers. Plan and design: `development/docs/plans/AGENT-TEST-PLAN.md`.

## What is new

- **The agent plan.** One call per change gives a test automation agent everything it needs: MCP tool `get_change_test_plan`,
  `GET /api/v1/impact-analyses/{id}/agent-plan`, `GET /api/v1/agent-plan?repository=...&pull_request=...`, Python client
  `get_change_test_plan`. Schema `tia.agent-plan/1` at `GET /api/v1/agent-plan/schema`. Each item has the endpoint's inputs and a sample
  request, assertions naming the source of each expected result, preconditions, credentials by reference, side effects, the command
  that runs each existing test, where to write a new test, confidence and acceptance criteria. See the user guide, section 4c3.
- **Generated test ideas** in the test pyramid: OWASP API Top 10 security candidates, collection life cycles, idempotency of PUT and
  DELETE, decision tables for changed rules.
- **CTRF results**: `POST /api/v1/impact-analyses/{id}/test-pyramid/results/ctrf`, idempotent (`Idempotency-Key` header).
- **Failing results are visible**: a pyramid item whose newest result failed is `covered_failing`; a skipped test no longer counts as
  covered. Results were previously ordered by a field the records do not have, so an older result could win over a newer one: fixed.
- **Go**: handlers registered through a variable, a constructor, a parameter or another package (`orders.Get`, `handler.Health`) are
  linked to the method that serves them. Before, such endpoints had no handler, so changes inside it reached nothing.
- **New API document readers**: Protocol Buffers / gRPC (methods, messages, HTTP rules; linked to the Python, Java or Go class that
  implements them), GraphQL schemas (root fields linked to resolvers) and AsyncAPI 2.x/3.x (events and message schemas joined to
  the code's producers and listeners). See the user guide, "gRPC, GraphQL and AsyncAPI documents".
- **Blind spots**: API documents TIA does not read yet (WSDL, RAML, API Blueprint, Postman, HAR, Arazzo, TypeSpec, Smithy) are
  listed in the plan.
- **Neo4j mirror**: every relationship carries `confidence` (exact, probable, heuristic) and `rank`; an `IMPACTS` relationship keeps the
  strongest evidence and its file and line; a property dropped by a newer graph version is removed from the mirror.

## Fixes

- Scans of code containing the text `\u0000` (common in Java and C) failed to save: fixed.
- UUID and URL inputs were given "sample text" as a valid test value; the guessed 422/400 rejection status is now labelled as assumed.
- An error-status check read "The missing error response is returned" instead of the status number: fixed.
- The OpenAPI check (formerly "YAML checker") no longer lists Swagger UI and api-docs routes as "not in the spec".
- **Very large repositories** (found on Sentry, 24,000 files; `development/docs/LARGE-REPOS-EVALUATION.md`):
  - One commit's analysis ran for more than an hour: the test recommendations searched each test's list of reasons for every new reason,
    and a test reached from thousands of entry points has thousands. It is a set now (and each node's tests are worked out once).
  - Calls linked by name crossed languages: Python's built-in `str()` was a call to a TypeScript function named `str`, a TypeScript
    `set.has()` a call to a Python method `has`. A call or a base class linked by name now stays in its own language family (Java,
    Kotlin and Scala are one family; JavaScript and TypeScript are one).
  - Python calls to built-ins (`list()`, `open()`) and to installed libraries (`click.echo()`, `logger.error()` on a `logging` logger)
    linked to the repository's functions of the same name. They link nothing now, and a call through an imported name links to the
    function of that module (`from app import utils; utils.helper()`), not to every `helper` in the repository.
  - Together these took one nine-line change from 30,504 findings and a 410 MB report (over PostgreSQL's limit for one value, so it
    could not have been saved) to 197 findings and 4.6 MB.
  - Django: url lists declared with a type annotation (`urlpatterns: list[...] = [...]`), views made once with `as_view()` and routed
    by name, and views a package re-exports from one of its modules were not followed; a model's `delete()` or a serializer's
    `create()` made the class a view. A view class is now one node of the graph (a function, kind class) instead of a function
    relabelled a type, which broke 3,797 of Sentry's relationships.
  - Python 3.12 syntax that the rewrite for older interpreters missed (type parameters over several lines, f-strings that reuse their
    own quote or hold a backslash) is read; a file that still fails says it may use syntax newer than the Python TIA runs on.
  - Grafana (2,365 endpoints, thousands of schemas): each agent plan page took 38-49 seconds, because the API inventory rebuilt the
    schema table for every endpoint. It is built once.
  - A test's own HTTP calls no longer make `ISSUES` relationships from test nodes (not allowed by the graph schema; 685 on Grafana).
  - Go tests are linked to the functions and methods of their own package folder that they call (`test-call-same-package`): Grafana's
    linked Go tests went from 1,944 to 11,733 of 13,401.
  - Go (Mattermost): gorilla/mux routes declared with `.Methods(http.MethodPost)` were read as GET, and handlers wrapped in middleware
    (`api.APISessionRequired(getDrafts)`) were not linked, so a change to a handler reached no endpoint. Both are read now.
  - Elasticsearch: every commit reported 57 event-schema fields removed (breaking). Test resources were read as event schemas, and many
    shared the title "Root", so they shared one id and the comparison took whichever came last. Schema files under test folders are not
    event schemas now, and two schemas of one service with the same name are each known by their file.
  - Django (NetBox, 0 of about 900 routes found): a site mounted under a prefix set at run time (`path(settings.BASE_PATH,
    include(...))`), a project's own router class (`NetBoxRouter()`), and url modules that import nothing from Django
    (`urlpatterns = router.urls`) are followed now; NetBox gives 928 endpoints.
  - Structure-only languages: a file that yields nothing fails only when most of it does not parse. Redis's C headers whose braces
    open in one preprocessor branch (`#ifdef __cplusplus extern "C" {`) made every analysis "partial" (48 headers; 4 now, which
    genuinely do not parse).
  - C++ Catch2 and Boost.Test cases (`TEST_CASE("name", "[tag]") { ... }`) are tests (Crow: 0 found; 173 now, 164 linked). A class in a
    test file no longer makes an inheritance relationship from the test node, and a stored procedure may call another (PL/pgSQL
    triggers): both broke the graph schema (drogon, Lemmy).
  - JavaScript / TypeScript tests are linked to the functions they call in the modules they import by relative path (Excalidraw: 0 of
    2,720 tests were linked; 1,643 now).
  - Java tests in JUnit 3 style (`public void testXxx()` without `@Test`, as Elasticsearch's runner uses) are tests.
  - A call on a receiver whose type TIA does not know, named like a method of the language's standard types (Java `isPresent`,
    `entrySet`, `stream`; Python `append`, `items`; JavaScript `map`, `has`), is no longer linked to a repository method of that name
    (Keycloak's `optional.isPresent()` reached `Attribute.isPresent`). Calls on `this` / `self`, on a declared type or through an
    imported module are linked as before.
  - Keycloak: building the tester pack of a change that reaches 346 endpoints ran for more than 45 minutes (the coverage check
    normalised every literal of a test again for each field of each aspect, and walked each endpoint's dependencies twice). It takes
    under two minutes now.

## Endpoints for Rails, Laravel and Phoenix (13 December 2026)

- Ruby on Rails (`config/routes.rb`), Laravel (`routes/*.php`) and Phoenix (`router.ex`) routes are endpoints now, each linked to the
  controller method that handles it (inherited actions included): a change to the method reaches the endpoint, its consumers and
  its tests, and the test pyramid and agent plan get API items for these applications. Before, these languages were read for structure
  only and a change never reached an API. Measured: Mastodon 4 endpoints -> 724 (682 with their handler), Koel 0 -> 205 (165),
  Plausible 0 -> 201 (197). What is followed: `development/docs/ADAPTER-SDK.md`, "Route files".

## Upgrade

- Extractor versions `py-16`, `java-12`, `go-6`, `ts-7`, `gen-3`, `rt-1`, `aa-1`, `gql-1`, `pb-1`, graph builder `b5` and graph schema `gs-9`: the first scan after upgrading
  re-reads every file. Update the Code Scanner together with the server.
- Endpoint ids do not change. Go endpoints that had no handler now have one, so their findings, data and tests change.
- Analyses made before the upgrade still give a plan, without generated items, and with run commands guessed from each language's usual
  runner.
- New permissions: `read` for the plan routes, `evidence_write` for CTRF results (same as the existing results route).
