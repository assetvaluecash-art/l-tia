# TIA on 20 public banking applications: is the output useful?

12 December 2026. Harness: `tools/banking_eval/` (clone list, evaluator, aggregation). Plan being tested: `plans/AGENT-TEST-PLAN.md`.

## 1. What was done

Twenty open-source banking applications were cloned from GitHub (shallow, git hooks off, nothing built or run: they are untrusted) and
ingested by TIA: Spring and plain Java, Python (FastAPI), Go (REST and gRPC), C#/ASP.NET, TypeScript/React/Next.js with GraphQL, and a
Kotlin/Quarkus monorepo of about 70 services. Several are multi-service systems (Bank of Anthos, two Spring Cloud microservice
demos, BankForge, BankMore, a Go gRPC bank).

For each repository TIA analysed **its own recent commits as the change** (so the changes are real, not written by me): the three most
recent commits touching 1 to 10 source files, plus one that adds routes or touches a route file. That is 67 commits in 19 repositories
(the Kotlin monorepo is reported in section 6). For every commit TIA built the analysis and the agent plan (`get_change_test_plan`),
and the harness checked the plan against the repository **without asking TIA whether TIA was right**:

* every file, line, handler, test name, run command, style reference and status code the plan cites was looked up in the repository at
  that commit;
* route recall: a regular expression over the source against the endpoints TIA extracted;
* new endpoints: route declarations on the added lines of the diff against the plan's new-endpoint items;
* size, time, determinism (the same plan twice), validity against the published JSON Schema.

What the checks do **not** show: whether an agent writes passing tests from a plan, or whether an expected result is the right one. That
needs an agent in the loop (work package 13 of the plan).

## 2. Results (final code, 19 repositories, 67 commits)

| Repository | Main languages | Files | Endpoints found | Functions | Tests | Ingest | Commits replayed |
|---|---|---|---|---|---|---|---|
| BankingPortal-API | java, md, xml | 110 | 19 http | 196 | 150 | 1.5 s | 5 |
| ledgers (adorsys) | java, xml, yml | 1198 | 101 http | 1640 | 686 | 7.5 s | 0 (no qualifying commit in the clone) |
| banking (Next.js) | tsx, svg, ts | 107 | 1 http | 88 | 0 | 1.1 s | 3 |
| nextgenbank-fastapi | py, txt, html | 204 | 45 http | 257 | 0 | 4.5 s | 5 |
| BankSystem | cs, cshtml, csproj | 331 | 20 http | 306 | 88 | 4.6 s | 3 |
| apollobank | ts, tsx, graphql | 140 | 2 http | 113 | 0 | 2.0 s | 1 |
| fingo | go, sql | 237 | 23 grpc | 525 | 97 | 4.0 s | 5 |
| Banking_Platform_Golang | go, sql, proto | 146 | 20 http, 3 grpc | 152 | 7 | 1.7 s | 5 |
| BankMore-Challenge | cs, py, md | 274 | 48 http | 623 | 146 | 7.2 s | 5 |
| bank-of-anthos | yaml, md, java | 449 | 39 http | 277 | 76 | 3.5 s | 1 |
| go-clean-architecture | go, yml | 83 | 12 http | 210 | 19 | 1.2 s | 3 |
| BankForge | md, java, yaml | 260 | 8 http | 136 | 53 | 1.6 s | 4 |
| AltoroJ | htm, java | 227 | 24 http | 639 | 0 | 4.1 s | 2 |
| internet-banking-concept-microservices | java, yml, gradle | 243 | 14 http | 166 | 25 | 1.1 s | 3 |
| react-bank | tsx, js, scss | 294 | 22 http | 301 | 0 | 3.0 s | 3 |
| Spring-Boot-Microservices-Banking-Application | html, java, md | 474 | 23 http | 175 | 3 | 5.7 s | 5 |
| bank-demo | yaml, java, go | 152 | 8 grpc, 2 http | 81 | 5 | 1.0 s | 4 |
| DigitalBank | py, yaml | 102 | 39 http | 272 | 0 | 2.4 s | 5 |
| royal-reserve-bank | html, java, properties | 363 | 5 http | 85 | 67 | 4.8 s | 5 |

**Ingest.** Every repository ingested, none crashed, 5,394 files in about a minute in total (63 s). Files that failed to parse: 16 in AltoroJ
and 2 in nextgenbank-fastapi, none elsewhere. An analysis of one commit takes a median 6.3 s (90th percentile 11.1 s); building the plan
takes under a second.

**Route recall.** TIA finds as many routes as the regular expression everywhere except where the expression itself is wrong. The two
Spring microservice demos (70% and 74% against the expression) are false positives of the expression: every "missing" mapping is a
Feign client interface, an outbound call, not an endpoint. ledgers: 101 against 110 (92%). Bank of Anthos: 39 of 39 after the fixes in
section 4 (17 of 39 before).

**Accuracy of what the plan cites** (every claim looked up in the repository at the analysed commit):

| Claim | Checked | Correct |
|---|---|---|
| Handler file and line (the handler's name is at that line) | 564 | **564** |
| Command that runs an existing test (file exists, test name is in it) | 313 | **313** |
| Test file to copy the style from (file exists, test exists) | 225 | **225** |
| HTTP status the plan attributes to a line of code | 51 | **51** |
| Same plan twice | 67 | **67 identical** |
| Valid against the published JSON Schema | 67 | **67** |
| Plans within the size limit (30,000 characters, concise) | 67 | **67** (median 20,700 characters, about 5,200 tokens; largest 29,989) |

**New endpoints.** Every commit that adds a real route has a new-endpoint item (13 items). Seven commits show an added route line in the
diff without one, and each is explained: a Feign client interface mapping (two commits, an outbound call, not an endpoint), Go
`c.Get("KEY")` configuration getters matched by my expression (two commits, and those projects are gRPC), a route line removed and added
again, a path changed from `/` to `/me`, and a login route whose method changed from GET to POST on the same handler. That last one was
a real miss in a different place (defect 13 below): the change was not reported at all until the contract diff was fixed.

**What these checks cannot see.** They verify what a plan *says* (every handler, line, test and command it cites), not what it
*omits*. The two significant omissions of this evaluation (new endpoints, and the login method change) were found by reading plans
next to the commits' diffs, not by the automated checks.

## 3. Is it useful? The honest verdict

**What an agent gets that it cannot easily get itself**

* The **blast radius across files and services**: for a change in a login handler, the endpoints and consumers it reaches, with the
  path, distance and how sure TIA is (exact, probable, heuristic).
* **New endpoints** found and planned: the highest-value test targets, and nothing else in the analysis reaches them.
* Everything needed to **act on an item**: the handler and its file:line, inputs with rules, a sample request, how to authenticate
  (the sign-in endpoint of the same service and its fields), tables and columns read or written, the test file to put a new test in, a
  test to copy the style from, and the exact command to run existing tests (Maven, Gradle, pytest, go, npm/Playwright/Vitest, dotnet).
  All 1,201 items were checked for the claims that can be checked; none was wrong.
* **Honesty**: unresolved handlers, unread API documents, files that did not parse and configuration nobody reads are listed with
  counts, and `completeness` is `partial` only when one of the relevant ones applies (13 of 67 plans, each with its reason).

**What it does not give**

* **About half of the items cannot be asserted without a person.** Of 1,201 items: 538 are `write` (45%, an agent can act), 52 `run`
  (4%, an existing test addresses it), 412 `needs_oracle` (34%, TIA sees that behaviour changed but not what it should now be),
  199 `confirm_first` (17%, the link is inferred, or a generated security candidate may not apply). The oracle problem is intrinsic:
  the intended result is in the pull request, not in the code.
* **Thin assertions on new code.** A new endpoint gets the status it returns and the fields of its response. It does not get what it
  does (the Bank Statement endpoint sends an e-mail; TIA does not model that side effect).
* **The risk level separates little**: 57 of 67 commits are `medium`, 4 `high`, 6 `low`. Use the drivers, not the level.
* **Few existing tests are linked**: the demo applications have few tests (353 listed in all), so only 52 items are "run".

**In short.** For a human tester TIA's plan is a trustworthy, specific checklist with the work of finding handlers, tests, data and
commands already done. For an autonomous agent it is directly actionable for about half of the items, safe (it never presents a guess as
a fact), and short enough to read in one call; the other half needs the pull request's intent. Whether an agent writes passing tests
from it is the measurement still missing.

## 4. Defects the evaluation found, and what was done

| # | Found on | Defect | Fix | Effect |
|---|---|---|---|---|
| 1 | Bank of Anthos | Routes declared inside `create_app()` (Flask / FastAPI application factories) were not extracted: the extractor only visited module-level functions | Route handlers nested in a function are extracted as functions of their own, their calls not counted twice | 17 of 39 routes before, **39 of 39** after |
| 2 | Bank of Anthos | A path variable of an unannotated handler (`def get(username)` for `/contacts/<username>`) was lost as an input | Path variables of the route template become mandatory path inputs, typed by their converter | contacts, user and item endpoints have their ids as inputs |
| 3 | DigitalBank | `current_user: CurrentUser` and `FromDishka[...]` parameters listed as required query inputs; the endpoint showed no authentication | Parameters typed with a dependency alias or a container marker are not inputs; an alias that runs `get_current_user` makes the endpoint authenticated | the sample request no longer sends `?current_user=` |
| 4 | Bank of Anthos | Four services' `/ready` and `/version` routes collided because a Maven or Python monorepo without `spring.application.name` was one service | A folder with a Dockerfile and its own build file is a service when there are at least two | endpoint ids per service, no false "declared by 4 handlers" |
| 5 | BankingPortal, nextgenbank | A commit adding five endpoints produced no API item for any of them: the contract diff only walked the base's endpoints | A new endpoint is a compatible change and an API item (priority must) with the full endpoint details | 13 new-endpoint items on 6 commits |
| 6 | Bank of Anthos | A load-test call to `POST /login` was reported as "no analysed service provides it any more" when two services now did | A call that now matches several services is ambiguous (effect unknown), not broken; a call with no provider is still broken | the false breaking item and its `high` severity are gone |
| 7 | Banking_Platform_Golang | One repository ran for more than 22 minutes: the TypeScript adapter searched a list of every captured function for each function it found, and the repository vendors 1.4 MB minified Swagger UI bundles | Set lookup; minified or oversized files are skipped by content and counted as not analysed | 22 minutes (limit hit) to **3 seconds**; AltoroJ 40 s to 4 s |
| 8 | adrianhajdin/banking | Next.js App Router `route.ts` handlers not read | Exported `GET`/`POST`... functions are endpoints, `[id]` folders path variables | 0 of 1 routes before, 1 of 1 after |
| 9 | all | `completeness` was `partial` on 51 of 51 plans: standing limits true of every analysis counted | Specific blind spots with counts; standing limits listed once; partial only for a file that did not parse, an unreadable repository, an unresolved handler or a truncated analysis | 13 of 67 partial, each with its reason |
| 10 | all | Configuration keys that no analysed code reads (docker-compose, Prometheus) were 23% of all items | One blind spot lists them | 198 items before, 43 after |
| 11 | all | Vague check wording ("still does what its callers expect", "is exercised", "agrees with the change") on five kinds of item; one plan 41,401 characters because the blast radius carried six full node ids per path | Specific wording per kind; duplicates folded; the blast radius is compacted and limited to a share of the budget | 2 of 1,201 items match the vague phrases; no plan over the limit |
| 12 | all | Per-column side effects (six of eight for one table); a sample URL ending in `?`; `Authorization: sample text` | Columns fold into their table; URL fixed; `Authorization: Bearer <token>` and `auth.obtain_via` (the sign-in endpoint of the service and its fields) | the first request of an authenticated endpoint can succeed |
| 13 | Bank of Anthos | The commit's main API change, userservice's login moving from GET to POST, was not reported at all (only five compatible "new error" items): the contract diff grouped endpoints by method and path across services, so a route two services both serve (`GET /version`, `create_app.login`) could not be paired and was skipped | Endpoints are matched within their service (a service with no counterpart falls back to the path) | reported as `GET /login -> POST /login`, breaking |

One more "defect" was in the harness: `git show rev:path` fails with "Filename too long" for deep Java paths on Windows and was counted as a
missing file (87 handlers and 91 tests "missing" in the first run). The harness uses `git cat-file` now; TIA was right.

Each fix has a regression test (`tests/test_bank_repo_findings.py`, `tests/test_scale_guards.py`, `tests/test_agent_plan.py`).

## 5. What is still weak (known, not fixed)

* **Handlers declared as inline lambdas** (C# minimal APIs in `Program.cs`, Go closures, Express arrow functions) have no function of
  their own: a change inside them is attributed to the registering function or, for C# top-level statements, to nothing. BankMore's
  69-line `Program.cs` change shows no changed function.
* **Code-first GraphQL** (TypeGraphQL, NestJS, graphene, Strawberry) is not read; only schema-first SDL is. apollobank's server schema is
  code-first and its `.graphql` files are client queries: 0 GraphQL operations found, and client operations are not yet linked as calls.
* **Next.js server actions** (`'use server'` functions) are not HTTP routes and are invisible; the Next.js banking demo uses them for
  almost everything.
* **Go handlers reached through struct fields** stay unresolved (Banking_Platform_Golang, bank-demo: four plans each list an unresolved
  handler and are `partial`).
* **No per-file time limit in-process**: a pathological file can still stall a small scan; large scans already read in worker
  processes that skip a file that hangs.
* **Outbound calls through client libraries TIA does not analyse** and JDBC data access are listed as blind spots in most plans.
* **Risk level** is coarse (see section 3).
* The evaluation itself: 67 commits, mostly recent ones of small demo applications, not production banking systems; no agent in the
  loop; the expected results are not judged.

## 6. The bank's path: the Code Scanner, not a clone

A bank does not let TIA clone its repositories. It runs the **Code Scanner** in its own pipeline on a checkout it already has; the scanner
reads the code there and sends only cards (the facts TIA extracts: endpoints, functions, calls, schemas, tests), never source. The
repositories above were cloned only so that the harness had something to check TIA's claims against.

To show that the plan does not depend on the clone, three of the repositories were run the bank's way: the scanner sent a baseline and
the commit as a pull request to a TIA server, the server analysed **only the cards it received**, and its plan was compared with the plan
built by reading the repository directly (`tests/test_bank_scanner_path.py`, optional: it needs the cloned repositories).

| Repository | Cards sent (baseline + pull request) | Items | Same items, statuses, kinds, confidence, risk, completeness | Source text in what was sent |
|---|---|---|---|---|
| DigitalBank | 180 + 27 file cards, 2.0 MB | 187 | yes | none |
| BankingPortal-API | 187 + 24 file cards, 2.8 MB | 4 | yes | none |
| bank-of-anthos | 529 + 21 file cards, 4.1 MB | 72 | yes | none |

The only difference was the **order of fields inside lists** (a response's fields, a body's inputs): the server keeps extracts in PostgreSQL
`jsonb`, which orders object keys by length. One consequence was not cosmetic: a security candidate named "the first unbounded field",
which was `pin` on one path and `address` on the other. Choices of "the first field" now use sorted names, so the plan is the same whatever
the extract went through; the test compares lists by content.

## 7. The Kotlin monorepo (scale test)

`JiRaska/open-bank-oss`: 17,311 tracked files, a Quarkus/Kotlin system of about 30 services (Kafka, PostgreSQL, Flyway). The four-commit
replay was impractical (each commit's analysis extracts base and head again without TIA's per-file cache, which a deployment has), so the
repository was ingested once, without any cache:

| Measure | Result |
|---|---|
| Files read | 11,319 in 194 s (3.2 minutes), 7 failed to parse; graph built in 20 s |
| Found | 1,834 endpoints in 29 services, 43,479 functions, 26,578 tests, 6,979 schemas, 101 events |
| Graph | 127,173 nodes, 242,232 edges, 3 schema violations |
| Endpoint recall | 1,834 against 1,663 JAX-RS verbs counted in resource classes: nothing missed; the 166 REST *client* interfaces (303 methods) are correctly not counted as endpoints |

**Scale is not the problem; coverage of this stack is.** Three things that tie a Quarkus system together are not read for Kotlin:

* **MicroProfile REST clients** (`@RegisterRestClient`, 166 interfaces): the calls between the services. Only 9 of 1,718 outbound calls are
  linked to another service, so the cross-service blast radius of this system is mostly missing. (Java reads OpenFeign clients only.)
* **JPA and Panache entities** (214 `@Entity`, 310 Panache classes): 0 entities found, so "which data does this handler touch" comes only
  from SQL TIA can read, not from the entity model.
* **SmallRye Reactive Messaging** (`@Incoming` / `@Outgoing`, 89 classes): Kafka handlers are not linked to their topics.

These are the next adapter work for banks on this stack (round 2 of the plan), with this repository as the test case.

## 8. Reproduce

`tools/banking_eval/README.md`: `clone.sh`, `run_all.py`, `aggregate.py`, `tables.py`. The repositories are untrusted: nothing in them is
built or run.
