# TIA architecture as built

The system as it is coded today: 184 Python modules (59,777 lines) in 10 layers, 43 PostgreSQL tables, three processes from one container image. Everything here is read from the code by `tools/gen_architecture.py`; the design written before the build (ARCHITECTURE.md v1.3, archived) is summarised in section 7 with where the build differs.

**Status: Built.** The layer rule in section 2 is checked against the real imports on every test run (`tests/test_architecture_doc.py`), so this document cannot silently go out of date.

---

## 1. The system in one picture

<!-- figure: system -->

| Process | Command | Database role | Listens on, and does |
|---|---|---|---|
| API server | `python -m tia.server` | `tia_app` | 8080 (HTTP), web UI, REST, `/mcp`, `/query/tia`, `/healthz`, `/metrics` |
| Worker | `python -m tia.worker` | `tia_worker` | 9090 (health and metrics only); claims jobs, fetches from git hosts |
| Migration | `python -m tia.migrate` | owner (admin DSN) | none; runs once before every install or upgrade (Helm pre-install hook, Compose `migrate` service) |
| Command line | `tia analyze` (`tia.cli:main`) | `tia_app`, optional | none; an analysis from a terminal, with or without a database |

All three run the same image (`deploy/Dockerfile`, entry point `python -m`, non-root user, read-only file system). The API and the worker scale independently. They share two things only: the PostgreSQL database and the `repos` volume. Nothing else holds state.

## 2. Layers

<!-- figure: layers -->

**The rule:** a module may use only modules in its own layer or in the layers below it. Requests come in at the top; data and rules sit at the bottom. So the impact engine cannot call a git host or ServiceNow (connectors are above it), and storage cannot call the engine.

| # | Layer | Modules | Lines | Responsible for |
|---|---|---|---|---|
| 1 | Entry points | 7 | 1,219 | The processes and commands that start everything: the API server, the queue worker, the command line and the schema migration. |
| 2 | HTTP API, web UI and agent surfaces | 38 | 13,114 | Every way in: the REST API and web UI, sign-in, permissions on each request, the shareable report page, MCP for coding assistants, Ask TIA (questions in plain words, answered from the same views; `chat`) and the Knowledge Fabric adapter. Requests are authenticated, classified and bound to one tenant here, before any work starts. |
| 3 | Orchestration, ingestion and jobs | 17 | 5,453 | Turns a request into work: resolves revisions, registers and syncs repositories, queues jobs and runs an analysis end to end, the same way for the UI, the API and a pull-request webhook. |
| 4 | Source-control and change-management connectors | 21 | 5,508 | Talks to the outside on the platform's behalf: webhooks in, pull-request comments and check runs out, repository permissions mirrored from the host, ServiceNow change records, and the graph store on Neo4j (`graphdb`: versioned landscape, pull-request overlays, the named queries retrieval reads through) shared with Knowledge Fabric. Nothing below this layer calls a git host, ITSM or Neo4j. |
| 5 | Impact engine and tester views | 30 | 9,730 | The deterministic core: diff the change, follow its whole impact through the graph (`reach`: one pass, whatever the repository's size; or within limits an organisation sets), attach evidence, score with the rule table, and turn the result into the report and the tester views (test scope, regression test selection, configuration checks, coverage, automation inventory, tester pack, graph questions, the agent plan of one change with its generated test ideas, run commands and CTRF results). |
| 6 | Graph and identity resolution | 9 | 3,313 | Connects facts from many repositories into one typed graph: who calls which endpoint, which code reads which table, with the resolution strategy and evidence on every edge, plus the use-case structure (screens, elements, locators, requests, fields, rules). `graphschema` fixes the node and relationship types (docs/GRAPH-SCHEMA.md). Versioned graphs are stored, never edited. `kfontology` publishes this schema as a software ontology, `kfbridge` plans the links from it to Knowledge Fabric's business graph and `kfreview` turns the uncertain ones into review items. |
| 7 | Extraction (language adapters) | 31 | 14,252 | Reads code as bytes and parses it into facts (endpoints, call sites, functions, schemas, tables, tests, UI elements). Never imports, runs or builds customer code. Facts are cached per git blob, so an unchanged file is never parsed twice. A large scan reads in batches saved as it goes (a retried scan continues after them) and in reader processes (`readerproc`), where a file that crashes or hangs a reader is named and skipped. |
| 8 | Tenancy, identity and persistence | 11 | 3,788 | Everything stored, and who it belongs to: tenant-bound database transactions, the analysis and evidence store with its audit chain, tenants and their configuration, users, roles, secrets and customer keys, retention and backup. |
| 9 | Rules (deterministic, versioned) | 6 | 1,263 | The rule tables and their evaluation: severity, release policy, contract and event compatibility, team coordination. They depend on nothing but the foundations. Tenants can override them through configuration; every finding records which rule version produced it. One module here also acts: `coordination` delivers the team notifications its rules call for (chat webhook or e-mail, through the air-gap and outbound-safety guards). |
| 10 | Foundations | 14 | 2,137 | Shared building blocks with no business logic: the data model, read-only git access, secret scrubbing, safe outbound connections, air-gap guard, transport security, logging, metrics and tracing. |

### Imports between layers

How many module imports go from each layer (row) to each layer (column), counted from the code. Every count is on or to the right of the diagonal (a layer using itself or a layer below it), except the recorded exceptions below.

| From \ to | 1 | 2 | 3 | 4 | 5 | 6 | 7 | 8 | 9 | 10 |
|---|---|---|---|---|---|---|---|---|---|---|
| 1. Entry points | 1 | 4 | 7 | 10 | 8 | 2 | 1 | 9 | 1 | 16 |
| 2. HTTP API, web UI and agent surfaces | · | 69 | 12 | 19 | 23 | 6 | 2 | 16 | 2 | 16 |
| 3. Orchestration, ingestion and jobs | 1 | · | 14 | 15 | 12 | 8 | 6 | 6 | 2 | 20 |
| 4. Source-control and change-management connectors | · | · | · | 26 | 14 | 9 | 1 | 1 | 3 | 23 |
| 5. Impact engine and tester views | · | · | · | · | 40 | 17 | 10 | 2 | 5 | 21 |
| 6. Graph and identity resolution | · | · | · | · | · | 10 | 5 | 1 | 3 | 6 |
| 7. Extraction | · | · | · | · | · | · | 57 | 1 | 3 | 27 |
| 8. Tenancy, identity and persistence | · | · | 1 | · | · | · | · | 17 | 6 | 13 |
| 9. Rules | · | · | · | · | · | · | · | · | 1 | 5 |
| 10. Foundations | · | · | · | · | · | · | · | · | · | 12 |

### Recorded exceptions to the rule

| Import | Why it is allowed |
|---|---|
| `analysis_service` uses `worker` (layer 3 to 1) | Imports the `PermanentError` exception class so a job handler can tell the worker not to retry; no worker code runs. |
| `store` uses `repos` (layer 8 to 3) | Lazy import of the `Repo` record type (a dataclass) to rebuild registry rows; no repository sync is called from storage. |

Any other import that crosses the rule stops `python tools/gen_architecture.py` and fails the test suite.

## 3. Every module, by layer

What each module does is its own description (the first sentence of its docstring). *Uses* and *Used by* are its imports of other TIA modules.

### 3.1 Entry points

The processes and commands that start everything: the API server, the queue worker, the command line and the schema migration.

| Module | Lines | What it does | Uses | Used by |
|---|---|---|---|---|
| [`server`](../../../tia/server.py) | 105 | Run the TIA server: python -m tia.server | 11 modules (layer 2: 2, layer 3: 1, layer 4: 2, layer 8: 2, layer 10: 4) | none |
| [`worker`](../../../tia/worker.py) | 177 | Worker loop: claims jobs from the queue and runs handlers. | 12 modules (layer 2: 1, layer 3: 3, layer 4: 1, layer 8: 1, layer 10: 6) | `analysis_service` |
| [`cli`](../../../tia/cli.py) | 502 | tia command line: analyze | 19 modules (layer 2: 1, layer 3: 1, layer 4: 4, layer 5: 7, layer 6: 2, layer 8: 2, layer 9: 1, layer 10: 1) | none |
| [`migrate`](../../../tia/migrate.py) | 37 | Apply database migrations and manage tenants | `credentials`, `db`, `transport` | none |
| [`kfadmin`](../../../tia/kfadmin.py) | 99 | Operator commands for the Knowledge Fabric bridge that need more than the tenant registry (docs/plans/KF-PRODUCTION-HARDENING-PLAN.md). | `analysis_service`, `credentials`, `db`, `kfinbox`, `neo4jgraph`, `store`, `tenants` | none |
| [`scan/scanner`](../../../tia/scan/scanner.py) | 289 | The TIA Code Scanner (docs/plans/CARDS-AND-PR-TESTING-PLAN.md phase 7): TIA's code reader on its own - no server, no database. | `__init__`, `configkeys`, `github`, `gitutil`, `models`, `scan/cards` | `scan/__main__` |
| [`scan/__main__`](../../../tia/scan/__main__.py) | 10 | python -m tia.scan: the TIA Code Scanner (see tia/scan/scanner.py). | `scan/scanner` | none |

### 3.2 HTTP API, web UI and agent surfaces

Every way in: the REST API and web UI, sign-in, permissions on each request, the shareable report page, MCP for coding assistants, Ask TIA (questions in plain words, answered from the same views; `chat`) and the Knowledge Fabric adapter. Requests are authenticated, classified and bound to one tenant here, before any work starts.

| Module | Lines | What it does | Uses | Used by |
|---|---|---|---|---|
| [`api`](../../../tia/api.py) | 4,488 | TIA HTTP API and web UI (TFD section 8). | 83 modules (layer 2: 14, layer 3: 12, layer 4: 16, layer 5: 18, layer 6: 4, layer 7: 2, layer 8: 9, layer 9: 2, layer 10: 6) | `server` |
| [`authapi`](../../../tia/authapi.py) | 618 | Authentication, authorisation and the sign-in/administration endpoints (PL-001, PL-002). | `identity`, `jwtverify`, `netsafe`, `oidc`, `rbac`, `saml` | `api`, `server` |
| [`oidc`](../../../tia/oidc.py) | 133 | OpenID Connect (PL-001): browser sign-in by the authorization-code flow with PKCE, and bearer-token verification for API clients. | `identity`, `jwtverify`, `netsafe` | `authapi` |
| [`saml`](../../../tia/saml.py) | 216 | SAML 2.0 service provider (PL-001): SP-initiated sign-in, HTTP-Redirect request, HTTP-POST response. | `identity` | `authapi` |
| [`ratelimit`](../../../tia/ratelimit.py) | 114 | Request rate limiting (SECURITY T17, PRD 11 SaaS operations). | none | `api` |
| [`gate`](../../../tia/gate.py) | 92 | Request-path enforcement of the tenant lifecycle (UC1-20): is this tenant allowed to act, and is there storage room? | `db`, `tenants` | `api` |
| [`health`](../../../tia/health.py) | 214 | Health, readiness and scrape-time metrics (PL-007). | `credentials`, `db`, `metrics` | `api`, `worker` |
| [`reportpage`](../../../tia/reportpage.py) | 523 | The shareable report page for one analysis (UC1-16): what the PR comment and the check run link to. | none | `api` |
| [`mcp`](../../../tia/mcp.py) | 179 | MCP server for coding assistants (PRD FR-037, AC-032): read-only tools over the Model Context Protocol (JSON-RPC 2.0, the streamable-HTTP transport answered with single JSON responses) at POST /mcp, behind the same authentication ... | `agentplan`, `retriever/contract` | `api` |
| [`kfadapter`](../../../tia/kfadapter.py) | 520 | Knowledge Fabric V2.5 adapter: a finished Change Impact Report in the shape KF agents already consume (QueryResponse). | none | `api` |
| [`kfrouter`](../../../tia/kfrouter.py) | 206 | The reference router: one question, two retrievers (docs/KF-BRIDGE.md section 13). | `kfbridge` | `chat/engine`, `retriever/analyse` |
| [`chat`](../../../tia/chat/__init__.py) | 15 | Ask TIA: a question in plain words, answered from the code graph the caller may read (docs/plans/CHAT-PLAN.md). | `chat/client`, `chat/engine`, `chat/index`, `chat/intent`, `chat/settings` | `api` |
| [`chat/actions`](../../../tia/chat/actions.py) | 146 | Actions: the verb a question asks about decides which components can answer it (docs/plans/CONSUMER-VALUE-PLAN.md A.6.1). | `chat/text` | `chat/resolve` |
| [`chat/client`](../../../tia/chat/client.py) | 81 | How the chat reads TIA: the same answers as the REST views, asked in-process for the current request. | none | `chat`, `chat/engine`, `chat/retrieve`, `retriever/sources` |
| [`chat/engine`](../../../tia/chat/engine.py) | 699 | One question in, a ranked answer out: intent -> component -> TIA -> rank. | 14 modules (layer 2: 13, layer 6: 1) | `chat`, `retriever/engine` |
| [`chat/index`](../../../tia/chat/index.py) | 177 | The name index: every component of the graph a question may name, with the words of its name and of its file path. | `chat/text` | `chat`, `chat/engine`, `chat/resolve` |
| [`chat/intent`](../../../tia/chat/intent.py) | 122 | What kind of question is it? | none | `chat`, `chat/engine`, `chat/llm`, `retriever/analyse` |
| [`chat/knowledge`](../../../tia/chat/knowledge.py) | 131 | A short code snapshot from the TIA name index for the LLM. | `chat/text` | `chat/llm` |
| [`chat/llm`](../../../tia/chat/llm.py) | 392 | Optional language-model help for Ask TIA. | `airgap`, `chat/intent`, `chat/knowledge`, `chat/text`, `credentials`, `metrics`, `netsafe` | `api` |
| [`chat/rank`](../../../tia/chat/rank.py) | 90 | Ranking the rows TIA returned for the resolved component(s). | `chat/settings` | `chat/engine`, `chat/retrieve` |
| [`chat/resolve`](../../../tia/chat/resolve.py) | 325 | Which component does the question mean? | `chat/actions`, `chat/index`, `chat/settings`, `chat/text` | `chat/engine`, `chat/retrieve`, `retriever/engine` |
| [`chat/retrieve`](../../../tia/chat/retrieve.py) | 401 | Asking TIA, one lane per kind of question. | `chat/client`, `chat/rank`, `chat/resolve`, `chat/settings` | `chat/engine`, `chat/landscape` |
| [`chat/settings`](../../../tia/chat/settings.py) | 43 | The numbers that decide resolution and ranking, in one place so they can be tuned on the golden set (development/tests/golden/chat.yaml). | none | `chat`, `chat/engine`, `chat/rank`, `chat/resolve`, `chat/retrieve` |
| [`chat/text`](../../../tia/chat/text.py) | 131 | Words: how a question and a code name are cut into pieces that can be compared. | none | `api`, `chat/actions`, `chat/engine`, `chat/index`, `chat/knowledge`, `chat/llm`, `chat/resolve` |
| [`chat/followup`](../../../tia/chat/followup.py) | 45 | Follow-ups: a question read against the previous answer of the same conversation (docs/plans/CONSUMER-VALUE-PLAN.md A.3). | none | `chat/engine` |
| [`chat/split`](../../../tia/chat/split.py) | 24 | Several questions in one message (docs/plans/CONSUMER-VALUE-PLAN.md A.5): "who uses fetch_payments and what does statement_pdf depend on?" is two questions; "who calls stop_job or DELETE /jobs?" is one question about two ... | none | `chat/engine` |
| [`chat/planner`](../../../tia/chat/planner.py) | 74 | The rules planner: multi-step questions with no language model (docs/plans/CONSUMER-VALUE-PLAN.md A.8). | none | `chat/engine`, `retriever/analyse`, `retriever/engine` |
| [`chat/landscape`](../../../tia/chat/landscape.py) | 257 | Questions about the landscape and about one repository or service, not about one component (docs/plans/CONSUMER-VALUE-PLAN.md A.12). | `chat/retrieve` | `chat/engine` |
| [`retriever`](../../../tia/retriever/__init__.py) | 16 | The retriever (docs/plans/RETRIEVER-PLAN.md section 7): one question in plain words -> one answer in tia.answer/1 (section 10). | `retriever/catalogue`, `retriever/contract`, `retriever/engine`, `retriever/sources` | `api` |
| [`retriever/analyse`](../../../tia/retriever/analyse.py) | 348 | Step 1 of the retriever (docs/plans/RETRIEVER-PLAN.md 7.2 and 10.2): a message -> clauses -> parts. | `chat/intent`, `chat/planner`, `kfrouter`, `retriever/catalogue` | `retriever/engine` |
| [`retriever/catalogue`](../../../tia/retriever/catalogue.py) | 83 | The intent catalogue (docs/plans/RETRIEVER-PLAN.md sections 8 and 10.6): every intent the retriever answers, its group, the targets it needs, its default shape and row kind, the other shapes a question may ask for, and example ... | none | `retriever`, `retriever/analyse`, `retriever/engine`, `retriever/llm` |
| [`retriever/contract`](../../../tia/retriever/contract.py) | 216 | The answer format tia.answer/1 (docs/plans/RETRIEVER-PLAN.md section 10): one envelope for every question, one part per question asked, each part in one of eight shapes whose rows are one of nine row kinds. | none | `mcp`, `retriever`, `retriever/engine` |
| [`retriever/engine`](../../../tia/retriever/engine.py) | 1,329 | The retriever (docs/plans/RETRIEVER-PLAN.md section 7): a question in plain words -> tia.answer/1. | `chat/engine`, `chat/planner`, `chat/resolve`, `graphdb`, `retriever/analyse`, `retriever/catalogue`, `retriever/changes`, `retriever/contract`, `retriever/graphops`, `retriever/llm` | `retriever` |
| [`retriever/render`](../../../tia/retriever/render.py) | 82 | tia.answer/1 as plain text, for the command line (tia ask) and logs: the summary, then each part in its shape. | none | `cli` |
| [`retriever/sources`](../../../tia/retriever/sources.py) | 109 | What the retriever reads, bound to the current request (docs/plans/RETRIEVER-PLAN.md 7.5): the API builds a `Sources` whose callables are its own route functions, so the caller's permissions and repository narrowing apply to ... | `chat/client`, `retriever/ops` | `retriever` |
| [`retriever/ops`](../../../tia/retriever/ops.py) | 179 | Where the retriever's graph and change rows come from (docs/plans/RETRIEVER-PLAN.md 6.5, 7.5). | `graphdb/overlay`, `graphdb/reads`, `retriever/changes`, `retriever/graphops` | `api`, `retriever/sources` |
| [`retriever/llm`](../../../tia/retriever/llm.py) | 225 | Optional language-model summary for the retriever (docs/plans/RETRIEVER-PLAN.md 7.7, phase 8, decision D5). | `retriever/catalogue` | `api`, `retriever/engine` |
| [`retriever/followup`](../../../tia/retriever/followup.py) | 71 | Follow-ups across turns of one conversation (docs/plans/RETRIEVER-PLAN.md 9.1, 13.1 "follow-ups"): a short question that only makes sense after the previous answer is rewritten into a whole question before it is read, and the ... | none | `api` |

### 3.3 Orchestration, ingestion and jobs

Turns a request into work: resolves revisions, registers and syncs repositories, queues jobs and runs an analysis end to end, the same way for the UI, the API and a pull-request webhook.

| Module | Lines | What it does | Uses | Used by |
|---|---|---|---|---|
| [`analysis_service`](../../../tia/analysis_service.py) | 2,272 | Resolve -> execute an impact analysis. | 38 modules (layer 1: 1, layer 3: 6, layer 4: 10, layer 5: 6, layer 6: 5, layer 7: 2, layer 8: 3, layer 9: 2, layer 10: 3) | `api`, `cli`, `graphdb/service`, `kfadmin`, `worker` |
| [`jobs`](../../../tia/jobs.py) | 252 | PostgreSQL job queue (UC1-03). | `db`, `saas`, `scrub` | `analysis_service`, `api`, `worker` |
| [`repos`](../../../tia/repos.py) | 856 | Repository ingestion: register and sync repositories from GitHub, Azure DevOps, any git URL, or a local path. | 14 modules (layer 3: 5, layer 5: 2, layer 7: 1, layer 10: 6) | `analysis_service`, `api`, `scan/fetch`, `store`, `upload` |
| [`upload`](../../../tia/upload.py) | 258 | Code upload (UC1 ingestion): a zip archive or a whole folder from the user's own drive becomes a git repository in TIA's storage, so uploaded code gets the same revisions, diffs, graph and impact analysis as a cloned repository. | `repos` | `api`, `repos`, `server` |
| [`relationships`](../../../tia/relationships.py) | 124 | Relationship history and staleness (UC1-12, AC-011, FR-005). | `graph`, `store` | `analysis_service` |
| [`incidents`](../../../tia/incidents.py) | 96 | Incident association and historical investigation (PRD FR-031, FR-032, AC-034). | `evidence`, `testscope` | `api` |
| [`temporal`](../../../tia/temporal.py) | 72 | Temporal relationships and release comparisons (PRD FR-011, FR-030, AC-033). | none | `api` |
| [`calibration`](../../../tia/calibration.py) | 121 | Severity-rule calibration from validated outcomes (PRD FR-044, AC-038) and change-risk trends (FR-043). | none | `api` |
| [`freshness`](../../../tia/freshness.py) | 103 | How current and how complete the graph behind an answer is (docs/plans/CONSUMER-VALUE-PLAN.md C.4, C.5). | `metrics` | `api` |
| [`prpoll`](../../../tia/prpoll.py) | 209 | Pull-request poller (docs/plans/RETRIEVER-PLAN.md 5.2, WP3.5, decision D8): live analyses for repositories no webhook reaches. | `netsafe` | `analysis_service` |
| [`graphdb/service`](../../../tia/graphdb/service.py) | 332 | The graph store as the API and the worker use it (docs/plans/RETRIEVER-PLAN.md 4.3, 5.1, 5.4, 5.5, decision D4). | `analysis_service`, `graphdb`, `graphdb/landscape`, `graphdb/overlay`, `graphdb/reads`, `graphdb/subgraph`, `graphstore`, `impact` | `analysis_service`, `api` |
| [`scan`](../../../tia/scan/__init__.py) | 1 | Scans: the only time TIA reads code (docs/plans/CARDS-AND-PR-TESTING-PLAN.md phases 2, 3 and 7). | none | none |
| [`scan/workspace`](../../../tia/scan/workspace.py) | 82 | A scan workspace: the only place a repository's code exists on a TIA server, and only while one scan runs (docs/plans/CARDS-AND-PR-TESTING-PLAN.md 2.1). | none | `api`, `repos`, `worker` |
| [`scan/fetch`](../../../tia/scan/fetch.py) | 211 | Bringing a remote repository's commits into a scan workspace with as little code as possible (CARDS-AND-PR-TESTING-PLAN 2.2-2.4). | `airgap`, `gitutil`, `jobctx`, `repos` | `analysis_service`, `repos` |
| [`scan/cards`](../../../tia/scan/cards.py) | 150 | Turning the code of a commit into cards while it is in a scan workspace (CARDS-AND-PR-TESTING-PLAN 1.1-1.4, 2.3). | `__init__`, `configkeys`, `extraction`, `gitutil`, `kfbridge` | `repos`, `scan/scanner` |
| [`scan/run`](../../../tia/scan/run.py) | 194 | One scan's progress and record (CARDS-AND-PR-TESTING-PLAN phase 3). | `jobctx`, `metrics`, `scrub` | `api`, `repos` |
| [`scan/cardcheck`](../../../tia/scan/cardcheck.py) | 120 | Checks on cards a Code Scanner sends (CARDS-AND-PR-TESTING-PLAN 7.4): the card schema, no unknown fields, capped string lengths, the key belongs to the scan's repository. | `__init__`, `models` | `api` |

### 3.4 Source-control and change-management connectors

Talks to the outside on the platform's behalf: webhooks in, pull-request comments and check runs out, repository permissions mirrored from the host, ServiceNow change records, and the graph store on Neo4j (`graphdb`: versioned landscape, pull-request overlays, the named queries retrieval reads through) shared with Knowledge Fabric. Nothing below this layer calls a git host, ITSM or Neo4j.

| Module | Lines | What it does | Uses | Used by |
|---|---|---|---|---|
| [`webhooks`](../../../tia/webhooks.py) | 144 | SCM webhook receiving (UC1-05): signature verification, pull-request event parsing, repository matching, and the server-side connector configuration used by the webhook endpoint and the worker. | `credentials`, `transport` | `access`, `analysis_service`, `api`, `githubapp`, `publish`, `server`, `worker` |
| [`github`](../../../tia/github.py) | 178 | Publish the advisory PR comment (PRD FR-035 P0) and a check run. | `airgap`, `metrics`, `policy`, `report`, `tracing` | `access`, `cli`, `githubapp`, `publish`, `scan/scanner` |
| [`githubapp`](../../../tia/githubapp.py) | 257 | GitHub App connector (UC1-04): the platform's own GitHub App replaces personal access tokens. | `airgap`, `github`, `jwtverify`, `webhooks` | `analysis_service`, `api` |
| [`publish`](../../../tia/publish.py) | 92 | Publish an analysis to a GitHub pull request: one advisory comment and one advisory check run, both updated in place. | `github`, `metrics`, `report`, `webhooks` | `analysis_service`, `api` |
| [`scmhosts`](../../../tia/scmhosts.py) | 342 | GitLab and Bitbucket connectors (PRD FR-039, AC-036): the same capabilities as GitHub - receiving merge/pull-request events, revision-aware analysis, one advisory comment updated in place plus a commit status, and the permission ... | `airgap`, `credentials`, `metrics`, `policy`, `report` | `access`, `analysis_service`, `api` |
| [`ado`](../../../tia/ado.py) | 311 | Azure DevOps connector (UC1-06 service hooks, UC1-15 pull-request thread and status). | `airgap`, `credentials`, `metrics`, `policy`, `report` | `access`, `analysis_service`, `api`, `server` |
| [`itsm`](../../../tia/itsm.py) | 139 | Change-management integration: ServiceNow first (PRD FR-038, AC-031). | `netsafe` | `analysis_service`, `api` |
| [`access`](../../../tia/access.py) | 225 | Per-repository access control (PL-002, AC-016): which repositories a principal may read, mirrored from the source-code host. | `ado`, `github`, `identity`, `scmhosts`, `webhooks` | `analysis_service`, `api` |
| [`neo4jgraph`](../../../tia/neo4jgraph.py) | 867 | TIA's graph mirrored into Neo4j (docs/NEO4J.md). | `airgap`, `credentials`, `graphschema`, `kfbridge`, `kfontology`, `regression` | `analysis_service`, `api`, `cli`, `graphdb`, `graphdb/landscape`, `kfadmin` |
| [`kflinks`](../../../tia/kflinks.py) | 307 | Links between TIA's code graph and Knowledge Fabric's document-derived nodes (docs/NEO4J.md, docs/NEO4J.md). | `models` | `api`, `cli` |
| [`kfinbox`](../../../tia/kfinbox.py) | 162 | TIA's review items in Knowledge Fabric's review screen (docs/KF-BRIDGE.md section 12, phase 2). | `netsafe` | `analysis_service`, `api`, `kfadmin` |
| [`kfcontext`](../../../tia/kfcontext.py) | 86 | The domains and product lines a repository can be scanned under (docs/plans/KF-PRODUCTION-HARDENING-PLAN.md step 5). | `netsafe` | `api` |
| [`graphdb`](../../../tia/graphdb/__init__.py) | 147 | TIA's graph store on Neo4j (docs/plans/RETRIEVER-PLAN.md sections 4 to 6): the landscape as versioned elements, every pull request's analysis as an overlay next to it, and the named queries retrieval reads through. | `neo4jgraph` | `api`, `graphdb/landscape`, `graphdb/neograph`, `graphdb/overlay`, `graphdb/queries`, `graphdb/service`, `retriever/engine` |
| [`graphdb/landscape`](../../../tia/graphdb/landscape.py) | 663 | Writing a landscape version into Neo4j (docs/plans/RETRIEVER-PLAN.md 4.1 to 4.4). | `graph`, `graphdb`, `graphschema`, `kfontology`, `neo4jgraph`, `testscope` | `analysis_service`, `cli`, `graphdb/neograph`, `graphdb/overlay`, `graphdb/parity`, `graphdb/reads`, `graphdb/service` |
| [`graphdb/overlay`](../../../tia/graphdb/overlay.py) | 384 | Pull requests in the graph (docs/plans/RETRIEVER-PLAN.md section 5): one overlay per pull request for its newest analysed head, next to the landscape, and the change's live state. | `graphdb`, `graphdb/landscape`, `graphdb/queries`, `retriever/changes` | `graphdb/service`, `retriever/ops` |
| [`graphdb/neograph`](../../../tia/graphdb/neograph.py) | 296 | A Graph-shaped view of ONE landscape version in Neo4j that loads only what a walk touches (docs/plans/RETRIEVER-PLAN.md 6.5, 13.3). | `graphdb`, `graphdb/landscape`, `graphdb/queries`, `graphschema`, `models` | `graphdb/queries`, `graphdb/reads`, `graphdb/subgraph` |
| [`graphdb/queries`](../../../tia/graphdb/queries.py) | 281 | The named graph queries (docs/plans/RETRIEVER-PLAN.md section 6 and appendix A): retrieval reads Neo4j only through these. | `graphdb`, `graphdb/neograph` | `api`, `graphdb/neograph`, `graphdb/overlay`, `graphdb/reads` |
| [`graphdb/reads`](../../../tia/graphdb/reads.py) | 319 | Landscape questions answered from Neo4j (docs/plans/RETRIEVER-PLAN.md 6.2): each function returns exactly the rows of its in-memory reference (tia.graphquery, tia.retriever.graphops, tia.testscope.shared_components), which the ... | `graphdb/landscape`, `graphdb/neograph`, `graphdb/queries`, `graphquery`, `graphschema`, `models`, `retriever/graphops`, `testrunners`, `testscope` | `api`, `graphdb/history`, `graphdb/parity`, `graphdb/service`, `retriever/ops` |
| [`graphdb/parity`](../../../tia/graphdb/parity.py) | 119 | Parity (docs/plans/RETRIEVER-PLAN.md 13.3): every landscape query on Neo4j against its in-memory reference on the same graph version, row for row. | `graphdb/landscape`, `graphdb/reads`, `graphquery`, `retriever/graphops`, `testscope` | `api` |
| [`graphdb/subgraph`](../../../tia/graphdb/subgraph.py) | 116 | Q15 change_reach and the analysis engine on a subgraph (docs/plans/RETRIEVER-PLAN.md phase 6). | `graph`, `graphdb/neograph`, `graphquery`, `models` | `graphdb/service` |
| [`graphdb/history`](../../../tia/graphdb/history.py) | 73 | Landscape history (docs/plans/RETRIEVER-PLAN.md phase 7, decision D2b): questions about kept landscape versions. | `graphdb/reads` | `api` |

### 3.5 Impact engine and tester views

The deterministic core: diff the change, follow its whole impact through the graph (`reach`: one pass, whatever the repository's size; or within limits an organisation sets), attach evidence, score with the rule table, and turn the result into the report and the tester views (test scope, regression test selection, configuration checks, coverage, automation inventory, tester pack, graph questions, the agent plan of one change with its generated test ideas, run commands and CTRF results).

| Module | Lines | What it does | Uses | Used by |
|---|---|---|---|---|
| [`impact`](../../../tia/impact.py) | 1,597 | Change-impact engine. | 33 modules (layer 5: 11, layer 6: 5, layer 7: 5, layer 8: 2, layer 9: 5, layer 10: 5) | `analysis_service`, `api`, `cli`, `graphdb/service`, `sources`, `testscope` |
| [`reach`](../../../tia/reach.py) | 248 | Everything a change reaches, with no depth or result limit (docs/ADMIN-GUIDE.md 18j: an analysis is complete whatever the size of the repository). | `models` | `impact` |
| [`enrich`](../../../tia/enrich.py) | 390 | Evidence enrichment of an analysis (PRD FR-022 to FR-029): CI results, coverage, runtime observations and deployments, read from TIA's evidence store (never queried live) and pinned in the analysis's evidence snapshot. | `evidence`, `graph`, `models` | `api`, `impact` |
| [`evidence`](../../../tia/evidence.py) | 441 | Ingested evidence (PRD FR-022 CI results, FR-023 coverage, FR-026/027 runtime, FR-028/029 deployments): parsers and the tenant store. | `models`, `scrub` | `analysis_service`, `api`, `enrich`, `incidents` |
| [`report`](../../../tia/report.py) | 531 | Report rendering and audience filtering (PRD section 8, 9.1, 11.1). | `configkeys`, `diagram`, `kfbridge`, `regression`, `testpyramid`, `testscope` | `ado`, `analysis_service`, `api`, `cli`, `github`, `publish`, `scmhosts` |
| [`findingfilter`](../../../tia/findingfilter.py) | 98 | Report filters (PRD 9.3): severity; service or repository; direct versus transitive impact; contract, data, test, runtime and operational impact; evidence status; environment; policy result; unresolved or stale evidence. | none | `api` |
| [`findings_catalog`](../../../tia/findings_catalog.py) | 98 | Explainable finding catalog packaging (Pulse RULE_CATALOG shape, TIA content). | none | `impact`, `structure` |
| [`structure`](../../../tia/structure.py) | 190 | Structural risk amplifiers on the evidence graph (Pulse cycles / coupling / layers port). | `findings_catalog` | `impact` |
| [`communities`](../../../tia/communities.py) | 116 | File-level communities and god nodes (Pulse Leiden port, pure-Python label propagation). | `models` | `impact` |
| [`diagram`](../../../tia/diagram.py) | 99 | Mermaid architecture block for impact reports (Pulse architecture-diagram port). | none | `impact`, `report` |
| [`retriever/graphops`](../../../tia/retriever/graphops.py) | 302 | Landscape questions answered from the in-memory graph of what the caller may read (docs/plans/RETRIEVER-PLAN.md 6.2): rows, paths, service-to-service links, data access, events, endpoints, owners and cards. | `graphschema`, `testrunners` | `graphdb/parity`, `graphdb/reads`, `retriever/changes`, `retriever/engine`, `retriever/ops` |
| [`retriever/changes`](../../../tia/retriever/changes.py) | 334 | Changes: a pull request or commit named in a question -> its live state and its analysis, and the sets the plan's change intents and cross-PR intents read (docs/plans/RETRIEVER-PLAN.md 5.3, 7.3, 9.4). | `graphschema`, `retriever/graphops` | `graphdb/overlay`, `retriever/engine`, `retriever/ops` |
| [`testscope`](../../../tia/testscope.py) | 456 | Test scope (UC-1 in docs/USER-GUIDE.md): what a change means for a tester, in things a tester can test without reading code. | `impact`, `models` | 12 modules (layer 1: 1, layer 2: 1, layer 3: 1, layer 4: 3, layer 5: 6) |
| [`coverage`](../../../tia/coverage.py) | 387 | Technical coverage (UC-2, docs/USER-GUIDE.md): "are my test cases enough?" on the technical side. | `automation`, `graph`, `models`, `testscope` | `api`, `cli`, `regression`, `testerpack` |
| [`automation`](../../../tia/automation.py) | 449 | Automation inventory (UC-3, docs/USER-GUIDE.md): what an automation tester needs from the code, without reading it. | `graphstructure`, `models` | `agentplan`, `api`, `cli`, `coverage`, `endpointcard`, `scripts`, `testerpack` |
| [`testerpack`](../../../tia/testerpack.py) | 113 | The tester pack of one analysis (docs/USER-GUIDE.md: one change, three answers from the same code facts). | `automation`, `coverage`, `testdesign`, `testscope` | `analysis_service`, `api` |
| [`graphquery`](../../../tia/graphquery.py) | 167 | Direct questions to the code graph, for testing agents and people (no change needed) | `graphschema`, `models` | `api`, `endpointcard`, `graphdb/parity`, `graphdb/reads`, `graphdb/subgraph` |
| [`endpointcard`](../../../tia/endpointcard.py) | 253 | Everything TIA knows about one endpoint, in one answer: for a testing agent (MCP ``describe_endpoint``), Ask TIA and the REST route GET /api/v1/graph/endpoint (11 Dec 2026). | `automation`, `graphquery`, `specdrift` | `agentplan`, `api` |
| [`graphview`](../../../tia/graphview.py) | 282 | Code / dependency graph views for the UI (PRD 9.2 supporting visualisation). | `graph`, `graphschema`, `models`, `resolve` | `api` |
| [`regression`](../../../tia/regression.py) | 156 | Regression test selection (docs/USER-GUIDE.md): "out of your 10 test cases, these 4 must be regression-tested". | `coverage`, `testscope` | `impact`, `neo4jgraph`, `report` |
| [`configkeys`](../../../tia/configkeys.py) | 604 | Configuration and environment-variable changes (docs/USER-GUIDE.md: "he also added a new environment variable that other methods use - test these too"). | `exclude`, `extract_openapi`, `gitutil` | `impact`, `report`, `repos`, `scan/cards`, `scan/scanner`, `sources` |
| [`flows`](../../../tia/flows.py) | 234 | Execution flow and design view (docs/USER-GUIDE.md: "show me the execution flow, the main entities, the controllers and models - the design, not which method calls which"). | `models` | `api`, `cli` |
| [`scripts`](../../../tia/scripts.py) | 156 | Automation script for a user flow (docs/USER-GUIDE.md: "develop an automation script for this flow, from screen A to screen B"). | `automation`, `models` | `api`, `cli` |
| [`sources`](../../../tia/sources.py) | 115 | Where an analysis reads a repository from (docs/plans/CARDS-AND-PR-TESTING-PLAN.md 1.5). | `__init__`, `configkeys`, `gitutil`, `impact` | `analysis_service`, `impact`, `repos` |
| [`testpyramid`](../../../tia/testpyramid.py) | 398 | The test pyramid of a change (docs/plans/CARDS-AND-PR-TESTING-PLAN.md phase 5): what to test, level by level, for testers and agents. | `testscope` | `agentplan`, `analysis_service`, `api`, `report` |
| [`specdrift`](../../../tia/specdrift.py) | 114 | Specification drift: where an OpenAPI document and the code disagree about the same endpoint (TODO-UPGRADE.md / plan B8, 10 Dec 2026). | `graphstructure`, `models` | `endpointcard`, `impact`, `speccheck` |
| [`speccheck`](../../../tia/speccheck.py) | 113 | OpenAPI check: one OpenAPI (Swagger) document, YAML or JSON, of a repository against the code, endpoint by endpoint, from the current graph (GET /api/v1/spec-check). | `models`, `specdrift` | `api` |
| [`agentplan`](../../../tia/agentplan.py) | 1,024 | The agent plan of one analysed change (schema tia.agent-plan/1; docs/plans/AGENT-TEST-PLAN.md): ONE response a test automation agent acts on without another call in the common case. | `automation`, `endpointcard`, `graphschema`, `testdesign`, `testpyramid`, `testrunners` | `api`, `mcp` |
| [`testdesign`](../../../tia/testdesign.py) | 205 | Test ideas generated from graph facts for the endpoints and functions a change reaches (docs/plans/AGENT-TEST-PLAN.md WP7). | none | `agentplan`, `testerpack` |
| [`ctrf`](../../../tia/ctrf.py) | 60 | CTRF test reports (ctrf.io, Common Test Report Format) as pyramid results (docs/plans/AGENT-TEST-PLAN.md WP6). | none | `api` |

### 3.6 Graph and identity resolution

Connects facts from many repositories into one typed graph: who calls which endpoint, which code reads which table, with the resolution strategy and evidence on every edge, plus the use-case structure (screens, elements, locators, requests, fields, rules). `graphschema` fixes the node and relationship types (docs/GRAPH-SCHEMA.md). Versioned graphs are stored, never edited. `kfontology` publishes this schema as a software ontology, `kfbridge` plans the links from it to Knowledge Fabric's business graph and `kfreview` turns the uncertain ones into review items.

| Module | Lines | What it does | Uses | Used by |
|---|---|---|---|---|
| [`graph`](../../../tia/graph.py) | 597 | In-memory typed dependency graph built from repository extracts. | `data`, `extract_python`, `graphschema`, `graphstructure`, `lang/generic`, `models`, `pymodules`, `resolve` | 11 modules (layer 1: 1, layer 2: 1, layer 3: 2, layer 4: 2, layer 5: 4, layer 6: 1) |
| [`resolve`](../../../tia/resolve.py) | 257 | Identity and relationship resolution (TFD 5.4 / 5.5). | `models`, `testcases` | `graph`, `graphview`, `impact` |
| [`graphstore`](../../../tia/graphstore.py) | 58 | Persisted, versioned dependency graph (UC1-11). | `__init__`, `graph`, `graphschema`, `models`, `store` | `analysis_service`, `api`, `cli`, `graphdb/service`, `impact` |
| [`data`](../../../tia/data.py) | 377 | Data layer of the graph and data-change detection (FR-006, FR-006a, FR-015, AC-024). | `models` | `graph`, `impact` |
| [`graphschema`](../../../tia/graphschema.py) | 201 | The TIA graph schema: every node type and relationship type, what each relationship connects, and which ones a change travels along. | none | 13 modules (layer 4: 4, layer 5: 5, layer 6: 4) |
| [`graphstructure`](../../../tia/graphstructure.py) | 244 | Use-case structure in the graph (docs/GRAPH-SCHEMA.md): screens, elements and locators for automation; requests, responses and fields for API testing; business rules found in code. | `contracts`, `graphschema`, `models` | `automation`, `graph`, `kfbridge`, `specdrift` |
| [`kfontology`](../../../tia/kfontology.py) | 137 | TIA's software ontology and the TIA <-> Knowledge Fabric bridge ontology, in Knowledge Fabric's canonical shape (docs/KF-BRIDGE.md section 5). | `graphschema` | `analysis_service`, `api`, `graphdb/landscape`, `neo4jgraph` |
| [`kfbridge`](../../../tia/kfbridge.py) | 1,127 | The TIA <-> Knowledge Fabric bridge: settings, link planning and business impact (docs/KF-BRIDGE.md). | `graphstructure`, `kfidentity`, `kfsettings` | `analysis_service`, `chat/engine`, `impact`, `kfreview`, `kfrouter`, `neo4jgraph`, `report`, `scan/cards` |
| [`kfreview`](../../../tia/kfreview.py) | 315 | Review of the links between code and Knowledge Fabric (human in the loop; docs/KF-BRIDGE.md section 12). | `kfbridge`, `kfsettings` | `analysis_service`, `api` |

### 3.7 Extraction (language adapters)

Reads code as bytes and parses it into facts (endpoints, call sites, functions, schemas, tables, tests, UI elements). Never imports, runs or builds customer code. Facts are cached per git blob, so an unchanged file is never parsed twice. A large scan reads in batches saved as it goes (a retried scan continues after them) and in reader processes (`readerproc`), where a file that crashes or hangs a reader is named and skipped.

| Module | Lines | What it does | Uses | Used by |
|---|---|---|---|---|
| [`extraction`](../../../tia/extraction.py) | 164 | Incremental extraction (UC1-11, AC-021): per-file facts are cached by git blob id, so a commit that changes one file re-extracts only that file. | `__init__`, `exclude`, `extract_python`, `gitutil`, `jobctx`, `models`, `readerproc`, `store`, `telemetry`, `tracing` | `analysis_service`, `impact`, `scan/cards` |
| [`readerproc`](../../../tia/readerproc.py) | 320 | Reading a repository's files in separate reader processes (docs/ADMIN-GUIDE.md 18j: very large repositories). | `__init__`, `extract_python`, `models` | `extraction` |
| [`tia (package root)`](../../../tia/__init__.py) | 26 | TIA - Technical Impact Analysis. | `adapters` | 19 modules (layer 1: 1, layer 2: 1, layer 3: 4, layer 5: 2, layer 6: 1, layer 7: 10) |
| [`adapters`](../../../tia/adapters.py) | 178 | Language adapter registry (PRD FR-040, adapter SDK). | `lang/common`, `lang/csharp`, `lang/generic`, `lang/golang`, `lang/kotlin`, `lang/typescript`, `models` | `__init__`, `extract_python`, `lang/generic` |
| [`extract_python`](../../../tia/extract_python.py) | 2,234 | Python source adapter: endpoints, schemas, outbound call sites, functions, tests. | 24 modules (layer 7: 21, layer 9: 1, layer 10: 2) | `extraction`, `graph`, `impact`, `readerproc` |
| [`extract_django`](../../../tia/extract_django.py) | 579 | Django and Django REST framework routes (PRD FR-004: "Python: FastAPI / Flask / Django REST (routes)"). | `models`, `pymodules` | `extract_python` |
| [`extract_java`](../../../tia/extract_java.py) | 1,390 | Java source adapter (Spring Boot / Spring Web): endpoints, DTO schemas, outbound HTTP call sites, functions, tests. | `__init__`, `events`, `extract_data`, `models` | `extract_python` |
| [`extract_data`](../../../tia/extract_data.py) | 1,149 | Data-layer adapter: schema migrations and assembly-time resolution of ORM mappings (FR-006, FR-006a). | `__init__`, `models` | `extract_java`, `extract_orm`, `extract_python`, `sqllineage`, `streams` |
| [`extract_orm`](../../../tia/extract_orm.py) | 360 | Python ORM adapter: SQLAlchemy (declarative, Mapped/mapped_column, Flask-SQLAlchemy), SQLModel and Django models. | `extract_data`, `models` | `extract_python` |
| [`extract_openapi`](../../../tia/extract_openapi.py) | 515 | OpenAPI / Swagger adapter (PRD FR-017 "external catalogs enrich and corroborate", FR-018 full comparison). | `__init__`, `models` | `configkeys`, `extract_asyncapi`, `extract_python`, `spec_refs` |
| [`extract_ui`](../../../tia/extract_ui.py) | 647 | Front-end adapter (UC-3, docs/USER-GUIDE.md): pages, their UI elements, how to locate each one uniquely, whether it is mandatory, its input rules, the values a dropdown offers, and the API calls a page makes. | `models` | `extract_python` |
| [`spec_refs`](../../../tia/spec_refs.py) | 212 | Resolve OpenAPI references to other files of the repository at assembly (TODO-UPGRADE.md / plan B3, 10 Dec 2026). | `extract_openapi`, `models` | `extract_python` |
| [`pymodules`](../../../tia/pymodules.py) | 50 | Which module an import refers to, and which of several candidates is nearest a test (plan Part C1/C2, 10 Dec 2026). | none | `extract_django`, `graph`, `impact` |
| [`apiformats`](../../../tia/apiformats.py) | 36 | API description documents TIA does not read yet (docs/plans/AGENT-TEST-PLAN.md WP11). | none | `extract_python` |
| [`testrunners`](../../../tia/testrunners.py) | 179 | How to run one existing test, for a test agent (docs/plans/AGENT-TEST-PLAN.md, work package 3). | none | `agentplan`, `extract_python`, `graphdb/reads`, `retriever/graphops` |
| [`extract_asyncapi`](../../../tia/extract_asyncapi.py) | 428 | AsyncAPI adapter (PRD FR-019 / FR-020 events, FR-017 "external catalogs enrich and corroborate"). | `__init__`, `events`, `extract_openapi`, `models` | `extract_python` |
| [`extract_graphql`](../../../tia/extract_graphql.py) | 816 | GraphQL schema adapter: a GraphQL schema declares operations the way an OpenAPI document does. | `__init__`, `models`, `testcases` | `extract_python` |
| [`extract_proto`](../../../tia/extract_proto.py) | 636 | Protocol Buffers / gRPC adapter. | `__init__`, `models`, `testcases` | `extract_python` |
| [`extract_routes`](../../../tia/extract_routes.py) | 543 | Endpoints of web frameworks whose routes live in a route file of their own, in a language TIA otherwise reads for structure only | `models` | `extract_python` |
| [`sqllineage`](../../../tia/sqllineage.py) | 296 | SQL and stored-procedure data lineage (PRD FR-041, AC-037). | `extract_data` | `extract_python` |
| [`streams`](../../../tia/streams.py) | 189 | Event-stream and data-pipeline lineage (PRD FR-042). | `extract_data`, `models` | `extract_python` |
| [`testcases`](../../../tia/testcases.py) | 90 | Written (manual) test cases kept in a repository: `testcases/*.csv` / *.yaml / *.yml / *.json (UC-2, docs/USER-GUIDE.md). | none | `extract_graphql`, `extract_proto`, `extract_python`, `impact`, `resolve` |
| [`registry`](../../../tia/registry.py) | 109 | Ownership and criticality registry connector (PRD 7.3 criticality, FR-033 owner approval, FR-045 owning teams). | none | `api`, `extract_python` |
| [`exclude`](../../../tia/exclude.py) | 57 | Tenant-configurable path exclusion for extraction (Pulse exclude-patterns port). | none | `configkeys`, `extraction` |
| [`lang`](../../../tia/lang/__init__.py) | 2 | Language adapters beyond Python and Java (PRD FR-040): C#/.NET, TypeScript/JavaScript, Go, Kotlin. | none | none |
| [`lang/common`](../../../tia/lang/common.py) | 187 | Shared helpers for the tree-sitter based language adapters. | `__init__`, `lang/generic`, `models` | `adapters`, `lang/csharp`, `lang/generic`, `lang/golang`, `lang/kotlin`, `lang/typescript` |
| [`lang/csharp`](../../../tia/lang/csharp.py) | 323 | C#/.NET adapter (PRD FR-040: ASP.NET Core, HttpClient). | `lang/common`, `models` | `adapters` |
| [`lang/generic`](../../../tia/lang/generic.py) | 1,354 | Structural adapter for 39 more languages (PRD FR-040): functions, classes and inheritance, calls, imports and tests. | `adapters`, `lang/common`, `models` | `adapters`, `graph`, `lang/common` |
| [`lang/golang`](../../../tia/lang/golang.py) | 485 | Go adapter (PRD FR-040: net/http, chi, gin; also echo and gorilla/mux). | `lang/common`, `models` | `adapters`, `extract_python` |
| [`lang/kotlin`](../../../tia/lang/kotlin.py) | 197 | Kotlin adapter (PRD FR-040: Spring). | `lang/common`, `models` | `adapters` |
| [`lang/typescript`](../../../tia/lang/typescript.py) | 501 | TypeScript/JavaScript adapter (PRD FR-040: Express, NestJS, fetch, axios). | `lang/common`, `models` | `adapters`, `extract_python` |

### 3.8 Tenancy, identity and persistence

Everything stored, and who it belongs to: tenant-bound database transactions, the analysis and evidence store with its audit chain, tenants and their configuration, users, roles, secrets and customer keys, retention and backup.

| Module | Lines | What it does | Uses | Used by |
|---|---|---|---|---|
| [`db`](../../../tia/db.py) | 128 | PostgreSQL access: connection pool with tenant-bound transactions, migrations, tenant registry. | none | 14 modules (layer 1: 5, layer 2: 3, layer 3: 1, layer 8: 5) |
| [`store`](../../../tia/store.py) | 937 | Tenant-scoped persistence on PostgreSQL: evidence cache, analyses, repository registry, audit chain. | `db`, `identity`, `models`, `repos`, `scrub`, `tenantconfig` | `analysis_service`, `api`, `cli`, `extraction`, `graphstore`, `impact`, `kfadmin`, `relationships`, `retention` |
| [`tenants`](../../../tia/tenants.py) | 584 | Tenant lifecycle (UC1-20, PL-013, AC-039): provision, suspend / resume, SCM installation mapping, storage quota, offboarding with verified deletion. | `credentials`, `db`, `identity`, `kms`, `saas`, `secretstore`, `tenantconfig` | `gate`, `kfadmin`, `secretstore` |
| [`tenantconfig`](../../../tia/tenantconfig.py) | 482 | Per-tenant configuration, versioned (UC1-24; PRD 7.3 configurable severity, FR-016 configurable limits, PL-003 per-tenant configuration). | `contracts`, `coordination`, `events`, `kfsettings`, `models`, `policy`, `retention`, `scrub`, `severity` | `analysis_service`, `api`, `impact`, `retention`, `store`, `tenants` |
| [`identity`](../../../tia/identity.py) | 585 | Identity store (PL-001, PL-002): identity providers, users, browser sessions, service-account tokens, and the Principal every request runs as. | `db`, `jwtverify`, `netsafe`, `rbac`, `scrub` | `access`, `api`, `authapi`, `oidc`, `saml`, `store`, `tenants` |
| [`rbac`](../../../tia/rbac.py) | 155 | Roles, permissions and the route table (PL-002). | none | `api`, `authapi`, `identity` |
| [`secretstore`](../../../tia/secretstore.py) | 231 | Per-tenant secret storage with envelope encryption (PL-011; the key hierarchy of PL-016 without customer-managed keys). | `credentials`, `db`, `tenants` | `analysis_service`, `api`, `server`, `tenants` |
| [`kms`](../../../tia/kms.py) | 208 | Customer-managed keys (PRD PL-016 BYOK): a tenant's data-encryption key wrapped by a key in the CUSTOMER's KMS. | `airgap`, `credentials` | `api`, `tenants` |
| [`saas`](../../../tia/saas.py) | 118 | SaaS operations per tenant: usage metering and plan limits (PRD PL-014), data residency (PL-015, AC-041). | none | `api`, `jobs`, `tenants` |
| [`retention`](../../../tia/retention.py) | 166 | Data retention (PRD 11.4) and audit reporting. | `credentials`, `db`, `store`, `tenantconfig` | `api`, `tenantconfig` |
| [`backup`](../../../tia/backup.py) | 194 | Backup, restore and disaster recovery (PRD PL-005). | `credentials` | none |

### 3.9 Rules (deterministic, versioned)

The rule tables and their evaluation: severity, release policy, contract and event compatibility, team coordination. They depend on nothing but the foundations. Tenants can override them through configuration; every finding records which rule version produced it. One module here also acts: `coordination` delivers the team notifications its rules call for (chat webhook or e-mail, through the air-gap and outbound-safety guards).

| Module | Lines | What it does | Uses | Used by |
|---|---|---|---|---|
| [`severity`](../../../tia/severity.py) | 88 | Severity rules (PRD 7.3). | `models` | `impact`, `tenantconfig` |
| [`policy`](../../../tia/policy.py) | 277 | Release policy (PRD FR-033 configurable rules, FR-034 evaluation, FR-036 advisory and enforcement modes, AC-013, AC-014, AC-030). | `coordination` | `ado`, `api`, `github`, `impact`, `scmhosts`, `tenantconfig` |
| [`contracts`](../../../tia/contracts.py) | 289 | REST contract comparison (PRD FR-018 basic and full). | `models` | `graphstructure`, `impact`, `tenantconfig` |
| [`events`](../../../tia/events.py) | 176 | Event and message contracts (PRD FR-019, FR-020 events, AC-028). | none | `extract_asyncapi`, `extract_java`, `extract_python`, `impact`, `tenantconfig` |
| [`coordination`](../../../tia/coordination.py) | 197 | Multi-team change coordination (PRD FR-045). | `airgap`, `netsafe` | `analysis_service`, `policy`, `tenantconfig` |
| [`kfsettings`](../../../tia/kfsettings.py) | 236 | The `knowledge_fabric` tenant setting: defaults and validation (docs/KF-BRIDGE.md section 7). | `kfidentity` | `analysis_service`, `api`, `cli`, `impact`, `kfbridge`, `kfreview`, `tenantconfig` |

### 3.10 Foundations

Shared building blocks with no business logic: the data model, read-only git access, secret scrubbing, safe outbound connections, air-gap guard, transport security, logging, metrics and tracing.

| Module | Lines | What it does | Uses | Used by |
|---|---|---|---|---|
| [`models`](../../../tia/models.py) | 342 | Canonical data structures (TECHNICAL-FRAMEWORK.md section 5). | none | 51 modules (layer 1: 1, layer 3: 1, layer 4: 4, layer 5: 14, layer 6: 5, layer 7: 22, layer 8: 2, layer 9: 2) |
| [`jobctx`](../../../tia/jobctx.py) | 38 | The job a piece of work runs in, for the layers below the job queue (extraction reads it; it never imports the queue). | none | `extraction`, `scan/fetch`, `scan/run`, `worker` |
| [`gitutil`](../../../tia/gitutil.py) | 151 | Read-only git access. | none | `analysis_service`, `api`, `configkeys`, `extraction`, `impact`, `repos`, `scan/cards`, `scan/fetch`, `scan/scanner`, `sources` |
| [`scrub`](../../../tia/scrub.py) | 189 | Keep secrets out of TIA's records and reports (PL-011; PRD 11.4 P0: "secrets, credentials ... must not be copied into graph records or reports"; TFD 11: credentials found in source files are never copied). | none | 12 modules (layer 1: 1, layer 2: 1, layer 3: 2, layer 5: 2, layer 7: 1, layer 8: 3, layer 10: 2) |
| [`credentials`](../../../tia/credentials.py) | 248 | Where TIA's own secrets come from (PL-011): an approved secrets manager, never source code and never the database in clear. | `airgap` | 18 modules (layer 1: 4, layer 2: 2, layer 3: 1, layer 4: 4, layer 8: 5, layer 10: 2) |
| [`transport`](../../../tia/transport.py) | 68 | Encryption in transit (PL-011): refuse insecure transport instead of discovering it later. | `airgap`, `credentials` | `migrate`, `server`, `tracing`, `webhooks`, `worker` |
| [`netsafe`](../../../tia/netsafe.py) | 158 | Outbound fetches to addresses a tenant administrator controls (identity-provider discovery, JWKS, token endpoint). | `airgap` | `authapi`, `chat/llm`, `coordination`, `identity`, `itsm`, `kfcontext`, `kfinbox`, `oidc`, `prpoll`, `repos` |
| [`airgap`](../../../tia/airgap.py) | 62 | Air-gapped operation (PRD deployment option: no connection outside the customer's network). | none | 15 modules (layer 2: 2, layer 3: 2, layer 4: 5, layer 8: 1, layer 9: 1, layer 10: 4) |
| [`jwtverify`](../../../tia/jwtverify.py) | 186 | JSON Web Token verification for OpenID Connect (PL-001), on the `cryptography` package, no other dependency. | none | `authapi`, `githubapp`, `identity`, `oidc` |
| [`metrics`](../../../tia/metrics.py) | 235 | Platform and analysis metrics in the Prometheus text exposition format (PL-007, TFD 14). | none | 14 modules (layer 1: 1, layer 2: 3, layer 3: 4, layer 4: 4, layer 10: 2) |
| [`telemetry`](../../../tia/telemetry.py) | 53 | Turn finished work into metrics: what an analysis and an extraction produced. | `metrics` | `extraction`, `impact` |
| [`tracing`](../../../tia/tracing.py) | 207 | Distributed tracing (PL-007): W3C Trace Context in and out, spans around the work that matters, optional OTLP/HTTP export. | `airgap`, `credentials`, `metrics`, `scrub`, `transport` | `api`, `extraction`, `github`, `impact`, `obs`, `repos`, `server`, `worker` |
| [`obs`](../../../tia/obs.py) | 92 | Structured logging (PL-007): one JSON object per line, with the request and trace it belongs to, and no secrets. | `scrub`, `tracing` | `api`, `server`, `worker` |
| [`kfidentity`](../../../tia/kfidentity.py) | 108 | Knowledge Fabric 2.5's node identity, reproduced exactly (docs/KF-BRIDGE.md section 6). | none | `analysis_service`, `kfbridge`, `kfsettings` |

## 4. How work flows through the layers

### 4.1 Someone runs an analysis (web UI or REST)

1. `api` receives `POST /api/v1/impact-analyses`. The middleware in `authapi` classifies the route with `rbac` (a route with no entry is refused), `ratelimit` and `gate` check the caller and the tenant, and the database transaction is bound to that tenant (`db`).
2. `analysis_service` resolves the request into exact commits (`repos`, `gitutil`) and caps its limits with the tenant's configuration (`tenantconfig`). With `?async=true` it is queued instead (`jobs`) and a `worker` picks it up; the steps below are the same.
3. `extraction` lists the changed files with `gitutil` and parses only blobs it has not seen (`extract_python`, `extract_java`, `extract_data`, `extract_ui`, the `lang` adapters); facts are cached per blob in `file_extracts`.
4. `graph` and `resolve` connect the facts into one typed graph; `graphstore` records its version in `graph_versions`.
5. `impact` diffs the change (`contracts`, `data`, `events`), walks the graph within bounds, adds evidence (`enrich`, `evidence`), scores each finding (`severity`), evaluates release policy (`policy`) and builds the tester views (`testscope`, `coverage`, `automation`).
6. `report` renders the result; `store` saves it in `analyses` with its evidence snapshot id and appends to the `audit_log` hash chain. The web UI shows it; `reportpage` serves the shareable page; `testerpack` answers the tester-pack call.

### 4.2 A pull request is opened or updated

1. The host's webhook reaches `api`: `webhooks` (GitHub, with `githubapp` for App installations), `scmhosts` (GitLab, Bitbucket) or `ado` (Azure DevOps). The signature is verified and the repository matched before anything is queued.
2. `jobs` queues one analysis per pull request; a newer push supersedes the older queued job. `worker` claims it with `FOR UPDATE SKIP LOCKED` under a lease, and retries with backoff on failure.
3. `analysis_service` runs exactly the same analysis as above.
4. `publish` updates one advisory comment and one check run in place (`github`, or the matching connector); `access` keeps findings from repositories the pull request's readers cannot see out of the comment; `itsm` attaches the report to a ServiceNow change record when one is configured.

### 4.3 CI, deployments and runtime send evidence

1. Pipelines post test results, coverage, deployments and observed calls to `api` (`/api/v1/evidence/*`). `evidence` parses them, removes secrets (`scrub`) and stores them in `evidence_records`.
2. Nothing is fetched during an analysis: the next analysis reads those records through `enrich` and pins their ids in its snapshot (`evidence_snapshots`). Ingest first, then analyse.

### 4.4 An AI agent or another tool asks a question

1. Coding assistants and testing agents call `mcp` (JSON-RPC over `POST /mcp`, read-only tools only). Knowledge Fabric calls `kfadapter` through `POST /query/tia`. Scripts use the Python SDK in `sdk/python`. All of them go through `api`, so the same sign-in, permissions and tenant binding apply.
2. Direct questions about the code (who consumes this, what does it depend on, which tests cover it) are answered by `graphquery` from the stored graph; an ambiguous name returns the candidates instead of a guess.

## 5. Storage

One PostgreSQL database, shared by all tenants. Every tenant-owned row carries `tenant_id`; forced row-level security means a query sees only the rows of the tenant its transaction is bound to (`set_config('tia.tenant_id', ..., true)` in `tia/db.py`), and a transaction bound to no tenant sees nothing. The runtime roles are created without the right to bypass it.

| Table | Created by | Tenant isolation |
|---|---|---|
| `tenants` | `0001_init.sql` | no row-level security: a platform registry the runtime roles cannot read at all; they call narrow SECURITY DEFINER functions instead |
| `repositories` | `0001_init.sql` | forced row-level security |
| `extractions` | `0001_init.sql` | forced row-level security |
| `analyses` | `0001_init.sql` | forced row-level security |
| `audit_log` | `0001_init.sql` | forced row-level security |
| `jobs` | `0002_jobs.sql` | forced row-level security |
| `file_extracts` | `0003_file_extracts.sql` | forced row-level security |
| `graph_versions` | `0004_graphs.sql` | forced row-level security |
| `graph_heads` | `0004_graphs.sql` | forced row-level security |
| `relationships` | `0005_relationships.sql` | forced row-level security |
| `evidence_snapshots` | `0006_snapshots.sql` | forced row-level security |
| `tenant_installations` | `0007_tenant_lifecycle.sql` | no row-level security: a platform registry the runtime roles cannot read at all; they call narrow SECURITY DEFINER functions instead |
| `tenant_events` | `0007_tenant_lifecycle.sql` | no row-level security: a platform registry the runtime roles cannot read at all; they call narrow SECURITY DEFINER functions instead |
| `tenant_keys` | `0008_tenant_secrets.sql` | forced row-level security |
| `tenant_secrets` | `0008_tenant_secrets.sql` | forced row-level security |
| `worker_heartbeats` | `0009_observability.sql` | no row-level security: holds no tenant data, and the runtime roles are granted it directly |
| `tenant_config_versions` | `0010_tenant_config.sql` | forced row-level security |
| `tenant_idps` | `0011_identity.sql` | forced row-level security |
| `tenant_users` | `0011_identity.sql` | forced row-level security |
| `auth_sessions` | `0011_identity.sql` | forced row-level security |
| `auth_login_states` | `0011_identity.sql` | forced row-level security |
| `saml_assertions_seen` | `0011_identity.sql` | forced row-level security |
| `service_tokens` | `0011_identity.sql` | forced row-level security |
| `repo_access` | `0012_repo_access.sql` | forced row-level security |
| `repo_grants` | `0012_repo_access.sql` | forced row-level security |
| `scm_permissions` | `0012_repo_access.sql` | forced row-level security |
| `scm_sync_status` | `0012_repo_access.sql` | forced row-level security |
| `evidence_records` | `0014_evidence.sql` | forced row-level security |
| `audit_anchors` | `0017_releases_incidents_retention.sql` | forced row-level security |
| `kf_review_items` | `0022_kf_review_items.sql` | forced row-level security |
| `kf_webhook_events` | `0024_kf_binding.sql` | forced row-level security |
| `kf_decisions_current` | `0025_kf_decisions_current.sql` | forced row-level security |
| `kf_decisions_backfill` | `0025_kf_decisions_current.sql` | forced row-level security |
| `kf_bridge_links` | `0026_kf_bridge_links.sql` | forced row-level security |
| `kf_repository_scope` | `0027_kf_repository_scope.sql` | forced row-level security |
| `discovered_repositories` | `0028_discovered_repositories.sql` | forced row-level security |
| `chat_conversations` | `0029_chat_conversations.sql` | forced row-level security |
| `chat_turns` | `0029_chat_conversations.sql` | forced row-level security |
| `chat_unread_words` | `0030_chat_unread_words.sql` | forced row-level security |
| `commit_cards` | `0031_commit_cards.sql` | forced row-level security |
| `change_records` | `0031_commit_cards.sql` | forced row-level security |
| `scan_records` | `0032_scan_records.sql` | forced row-level security |
| `pull_requests` | `0033_pull_requests.sql` | forced row-level security |

Outside the database there is one volume, `/var/lib/tia/repos`: a bare git clone per registered repository and each uploaded folder or zip turned into a git repository. Code there is read as bytes and parsed; it is never imported, executed or built.

## 6. Deployment

| File | What it is |
|---|---|
| [`deploy/Dockerfile`](../../../deploy/Dockerfile) | the one image: Python, TIA and its parsers, non-root, health check |
| [`deploy/Dockerfile.poc`](../../../deploy/Dockerfile.poc) | a rebuild of an existing tia:poc image without apt (only the Python wheel is refreshed), for a host that blocks deb.debian.org |
| [`deploy/Dockerfile.scanner`](../../../deploy/Dockerfile.scanner) | see the file |
| [`deploy/README.md`](../../../deploy/README.md) | how to deploy |
| [`deploy/bootstrap_on_server.sh`](../../../deploy/bootstrap_on_server.sh) | see the file |
| [`deploy/docker-compose.poc.yml`](../../../deploy/docker-compose.poc.yml) | see the file |
| [`deploy/docker-compose.yml`](../../../deploy/docker-compose.yml) | one machine: PostgreSQL on an internal network, the migration, the API and a worker |
| [`deploy/gen-secrets.sh`](../../../deploy/gen-secrets.sh) | see the file |
| [`deploy/helm/tia/Chart.yaml`](../../../deploy/helm/tia/Chart.yaml) | the Helm chart |
| [`deploy/helm/tia/templates/_helpers.tpl`](../../../deploy/helm/tia/templates/_helpers.tpl) | shared labels and pod security settings |
| [`deploy/helm/tia/templates/api.yaml`](../../../deploy/helm/tia/templates/api.yaml) | API Deployment and Service |
| [`deploy/helm/tia/templates/platform.yaml`](../../../deploy/helm/tia/templates/platform.yaml) | migration hook Job, repos volume claim, Ingress, NetworkPolicy |
| [`deploy/helm/tia/templates/worker.yaml`](../../../deploy/helm/tia/templates/worker.yaml) | worker Deployment |
| [`deploy/helm/tia/values-dedicated.yaml`](../../../deploy/helm/tia/values-dedicated.yaml) | values for a dedicated single-tenant deployment |
| [`deploy/helm/tia/values-region-eu.yaml`](../../../deploy/helm/tia/values-region-eu.yaml) | values for an EU data-residency region |
| [`deploy/helm/tia/values.yaml`](../../../deploy/helm/tia/values.yaml) | default Helm values |
| [`deploy/poc_purge_unregistered.sh`](../../../deploy/poc_purge_unregistered.sh) | see the file |
| [`deploy/push_to_poc.sh`](../../../deploy/push_to_poc.sh) | see the file |
| [`deploy/scanner-examples/azure-pipelines.yml`](../../../deploy/scanner-examples/azure-pipelines.yml) | see the file |
| [`deploy/scanner-examples/github-actions.yml`](../../../deploy/scanner-examples/github-actions.yml) | see the file |
| [`deploy/start_stack.sh`](../../../deploy/start_stack.sh) | see the file |
| [`deploy/terraform/azure/README.md`](../../../deploy/terraform/azure/README.md) | how to apply the Azure Terraform |
| [`deploy/terraform/azure/main.tf`](../../../deploy/terraform/azure/main.tf) | Azure resources (Terraform) |
| [`deploy/terraform/azure/outputs.tf`](../../../deploy/terraform/azure/outputs.tf) | Terraform outputs |
| [`deploy/terraform/azure/variables.tf`](../../../deploy/terraform/azure/variables.tf) | Terraform inputs |

Verification: the Compose stack was built and run on Docker Desktop (migration, server, worker, tenant creation, an analysis, upgrade, backup and restore). The Helm chart and the Azure Terraform are written but not deployed to a real cluster or subscription.

## 7. Design versus build

| Design (ARCHITECTURE.md v1.3, archived) | As built | Status |
|---|---|---|
| API and backend: Python + FastAPI | Python 3, FastAPI app in `tia/api.py` served by uvicorn (`tia/server.py`) | Built as designed |
| Web UI: React | One HTML page with plain JavaScript (`tia/web/index.html`) and Cytoscape.js vendored under `tia/web/vendor/`; no build step and no CDN, so it works air-gapped. The shareable page (`tia/reportpage.py`) is server-rendered with no script at all. | Built differently |
| Graph store: PostgreSQL first | Facts cached per git blob in PostgreSQL; the typed graph is built in memory for each analysis (`tia/graph.py`) and its versions recorded in PostgreSQL (`tia/graphstore.py`). No separate graph database. | Built as designed |
| Evidence store: S3-compatible object storage | Evidence records and snapshots are PostgreSQL tables; source code is kept as bare git clones and uploads on one volume. There is no object store. | Built differently |
| Background jobs: PostgreSQL-backed queue | `jobs` table with leases, retries, per-tenant caps and `FOR UPDATE SKIP LOCKED` (`tia/jobs.py`, `tia/worker.py`) | Built as designed |
| Graph writer is the only writer of the graph | The graph is a pure function of the cached facts and configuration; a version is written once and never edited | Built as designed |
| Impact engine never calls external systems | `tia/impact.py` reads only the stores and the local git clones; connectors sit in a higher layer and the layer rule below is checked on every test run | Built as designed |
| API gateway with SSO, tenant resolution and rate limits | No separate gateway: sign-in, tenant binding and rate limits run inside the API (`authapi`, `gate`, `ratelimit`); TLS ends at the ingress or reverse proxy | Built differently |
| Tenant admin service | A module and command (`tia/tenants.py`, `python -m tia.tenants`) plus admin API routes, not a separate service | Built differently |
| GitHub App + webhooks | Built (`tia/githubapp.py`, `tia/webhooks.py`); the PR comment verified live on github.com, the App installation flow against a stand-in only | Verified (simulated) |
| GitLab, Bitbucket, Azure DevOps, ServiceNow, customer KMS | Built; verified against stand-ins, not the real services | Verified (simulated) |
| Containers, customer-controlled deployment | One image (`deploy/Dockerfile`), Docker Compose (run on Docker Desktop), Helm chart, Terraform for Azure (written, not applied) | Built |
| Optional LLM summary, never inventing edges | No LLM or AI library is used anywhere in `tia/`; every result comes from parsing and fixed rules | Built as designed |

## 8. Keeping this document true

```
python tools/gen_architecture.py            # rewrite docs/ARCHITECTURE-AS-BUILT.md and .html
python tools/gen_architecture.py --check    # what the test suite runs
```

Adding a module means placing it in a layer in `tools/gen_architecture.py`; the generator refuses to run until it is placed, and refuses an import that breaks the layer rule unless the reason is recorded there.
