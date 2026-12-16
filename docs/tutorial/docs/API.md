# TIA HTTP API reference

*Generated from the application's route table and OpenAPI schema by `tools/gen_docs.py`; do not edit by hand (a test fails when it is out of date).*

All paths are relative to the server's address. Request and response bodies are JSON unless stated.

## Authentication

With `TIA_AUTH_REQUIRED=true` every route except the ones marked **public** needs one of:

| Credential | How it is sent | Who it is for |
|---|---|---|
| Service-account token | `Authorization: Bearer tia_<tenant>_<id>_<secret>` | CI jobs, scripts. Has roles and an optional repository scope; created by an administrator; shown once. |
| OpenID Connect token | `Authorization: Bearer <JWT>` from the tenant's identity provider | Programs acting for a signed-in person. Issuer and audience select the tenant. |
| Browser session | `tia_session` cookie set by `/auth/login` (OIDC or SAML) | The web interface. State-changing calls must also send the `X-TIA-CSRF` value from `GET /auth/me`. |

The credential names the **tenant**: every request runs against that tenant's data only. Without `TIA_AUTH_REQUIRED` (development) everyone is an administrator on one tenant.

Roles: `viewer`, `engineer`, `release_manager`, `auditor`, `administrator` (additive). Each route below lists the permission it needs and the roles that hold it.
A repository the caller may not read answers `404`, as if it did not exist.

Common answers: `401` no/invalid credential (`code`: `authentication_required`, `invalid_token`, `no_session`, `session_expired`, `session_revoked`), `403` not permitted
(`forbidden`, `csrf`, `user_disabled`, `no_role`, `tenant_suspended`, `storage_quota_exceeded`), `404` unknown or not readable, `410` tenant offboarded, `422` invalid body
(configuration endpoints list every problem), `424` a GitHub App installation problem, `429` too many pending sign-ins, `503` a required service is not configured.
Every response carries `X-Request-ID` and `X-Trace-Id`.


## Administration (/api/v1/admin)

### `POST /api/v1/admin/cards/prune`

**Needs:** `admin` (`administrator`).  Card clean-up (2.10): keeps the newest tracked heads, open pull requests' heads and every commit an analysis refers to.

| Parameter | In | Type | Required |
|---|---|---|---|
| `keep_heads` | query | integer | no |

### `GET /api/v1/admin/github/installations`

**Needs:** `admin` (`administrator`).  

### `POST /api/v1/admin/github/installations`

**Needs:** `admin` (`administrator`).  Link a GitHub App installation to this organisation. The caller must prove, through GitHub's own user authorisation, that they can see the installation: knowing its id is not enough.

Request body:

| Field | Type | Required | Notes |
|---|---|---|---|
| `installation_id` | integer | yes |  |
| `code` | string | yes |  |

### `DELETE /api/v1/admin/github/installations/{iid}`

**Needs:** `admin` (`administrator`).  

| Parameter | In | Type | Required |
|---|---|---|---|
| `iid` | path | string | yes |

### `GET /api/v1/admin/idps`

**Needs:** `admin` (`administrator`).  

### `POST /api/v1/admin/idps`

**Needs:** `admin` (`administrator`).  

Request body:

| Field | Type | Required | Notes |
|---|---|---|---|
| `name` | string | yes |  |
| `protocol` | string | no |  |
| `config` | object | yes |  |
| `enabled` | boolean | no |  |
| `client_secret_ref` | string (optional) | no |  |
| `client_secret` | string (optional) | no |  |

### `DELETE /api/v1/admin/idps/{iid}`

**Needs:** `admin` (`administrator`).  

| Parameter | In | Type | Required |
|---|---|---|---|
| `iid` | path | string | yes |

### `PUT /api/v1/admin/idps/{iid}`

**Needs:** `admin` (`administrator`).  

| Parameter | In | Type | Required |
|---|---|---|---|
| `iid` | path | string | yes |

Request body:

| Field | Type | Required | Notes |
|---|---|---|---|
| `name` | string | yes |  |
| `protocol` | string | no |  |
| `config` | object | yes |  |
| `enabled` | boolean | no |  |
| `client_secret_ref` | string (optional) | no |  |
| `client_secret` | string (optional) | no |  |

### `POST /api/v1/admin/purge-unregistered`

**Needs:** `admin` (`administrator`).  Remove analyses, scan records and pull requests for repositories that are no longer registered (5b/7 leftovers).

### `POST /api/v1/admin/remove-stored-code`

**Needs:** `admin` (`administrator`).  Make cards of every kept clone's head, then delete the clones and upload repositories (D7): afterwards TIA keeps no code.

### `GET /api/v1/admin/repo-access`

**Needs:** `admin` (`administrator`).  How every repository is governed, who is granted, and how fresh the mirror of the source-code host's permissions is.

### `POST /api/v1/admin/repo-access/sync`

**Needs:** `access_sync` (`release_manager`, `administrator`).  Refresh the mirror of who the source-code host says can read each hosted repository. Needs a token with push access to them.

### `PUT /api/v1/admin/repo-access/{name}`

**Needs:** `admin` (`administrator`).  

| Parameter | In | Type | Required |
|---|---|---|---|
| `name` | path | string | yes |

Request body:

| Field | Type | Required | Notes |
|---|---|---|---|
| `mode` | string (optional) | no |  |
| `grants` | array (optional) | no |  |

### `GET /api/v1/admin/sessions`

**Needs:** `admin` (`administrator`).  

### `DELETE /api/v1/admin/sessions/{sid}`

**Needs:** `admin` (`administrator`).  

| Parameter | In | Type | Required |
|---|---|---|---|
| `sid` | path | string | yes |

### `GET /api/v1/admin/stored-code`

**Needs:** `admin` (`administrator`).  Repository code TIA still keeps from before cards existed (clones, upload repositories): should be empty (D7).

### `GET /api/v1/admin/tokens`

**Needs:** `admin` (`administrator`).  

### `POST /api/v1/admin/tokens`

**Needs:** `admin` (`administrator`).  

Request body:

| Field | Type | Required | Notes |
|---|---|---|---|
| `name` | string | yes |  |
| `roles` | array of string | yes |  |
| `repos` | any | no |  |
| `expires_in_days` | integer (optional) | no |  |

### `DELETE /api/v1/admin/tokens/{tid}`

**Needs:** `admin` (`administrator`).  

| Parameter | In | Type | Required |
|---|---|---|---|
| `tid` | path | string | yes |

### `GET /api/v1/admin/users`

**Needs:** `admin` (`administrator`).  

### `PUT /api/v1/admin/users/{uid}`

**Needs:** `admin` (`administrator`).  

| Parameter | In | Type | Required |
|---|---|---|---|
| `uid` | path | string | yes |

Request body:

| Field | Type | Required | Notes |
|---|---|---|---|
| `roles` | array (optional) | no |  |
| `disabled` | boolean (optional) | no |  |
| `scm_logins` | object (optional) | no |  |


## Audit

### `GET /api/v1/audit`

**Needs:** `audit_read` (`auditor`, `administrator`).  

| Parameter | In | Type | Required |
|---|---|---|---|
| `limit` | query | integer | no |

### `GET /api/v1/audit/report`

**Needs:** `audit_read` (`auditor`, `administrator`).  Who did what in a period, by event and by actor (auditors).

| Parameter | In | Type | Required |
|---|---|---|---|
| `start` | query | string | yes |
| `end` | query | string | yes |

### `GET /api/v1/audit/verify`

**Needs:** `audit_read` (`auditor`, `administrator`).  


## Code graph

### `GET /api/v1/graph`

**Needs:** `read` (`viewer`, `engineer`, `release_manager`, `auditor`, `administrator`).  

| Parameter | In | Type | Required |
|---|---|---|---|
| `level` | query | string | no |
| `repos` | query | string|null | no |
| `q` | query | string|null | no |
| `focus` | query | string|null | no |
| `depth` | query | integer | no |
| `limit` | query | integer | no |

### `GET /api/v1/graph/endpoint`

**Needs:** `read` (`viewer`, `engineer`, `release_manager`, `auditor`, `administrator`).  Everything TIA knows about one endpoint, for a tester or a testing agent: the handler in the code and the operation in the OpenAPI document (joined on the endpoint), inputs with their rules, descriptions, examples and generated values, the response, errors (documented, returned by the code, or both), security, servers, a sample request, where the document and the code disagree, the data the handler reads and writes, consumers, screens, tests and generated test cases. endpoint: 'METHOD /path' or a node id. status is ok, ambiguous (candidates listed) or not_found.

| Parameter | In | Type | Required |
|---|---|---|---|
| `endpoint` | query | string | yes |
| `repository` | query | string|null | no |
| `limit` | query | integer | no |

### `GET /api/v1/graph/flows`

**Needs:** `read` (`viewer`, `engineer`, `release_manager`, `auditor`, `administrator`).  The execution flow of entry points (handler, the code it runs with each step's design role, the services it calls, the data it reads and writes, the rules it applies) and the design of each service (controllers, models, main entities).

| Parameter | In | Type | Required |
|---|---|---|---|
| `endpoint` | query | string|null | no |
| `repos` | query | string|null | no |
| `depth` | query | integer | no |

### `POST /api/v1/graph/kf-links`

**Needs:** `config_write` (`release_manager`, `administrator`).  Mirror the landscape into Neo4j, then link it to Knowledge Fabric's document-derived nodes: API registry rows to the endpoints they describe (confirmed and inferred links, each with its status and the registry row), and Knowledge Fabric test cases to TIA's written test cases with the same id. Labels and key properties are the caller's: TIA does not guess Knowledge Fabric's schema.

Request body:

| Field | Type | Required | Notes |
|---|---|---|---|
| `registry` | RegistryIn (optional) | no |  |
| `registry_from_neo4j` | Neo4jRegistryIn (optional) | no |  |
| `registry_label` | string (optional) | no | label of Knowledge Fabric's API registry nodes |
| `registry_key` | string (optional) | no | property holding the registry key (the rows' key column) |
| `rel` | string | no |  |
| `confirmed_only` | boolean | no |  |
| `testcase_label` | string (optional) | no | label of Knowledge Fabric's test-case nodes |
| `testcase_key` | string (optional) | no | property holding the test case id |
| `kf_customer_id` | string (optional) | no | optional: must equal the Knowledge Fabric customer this organisation is bound to (links are always made within the bound customer) |

### `POST /api/v1/graph/neo4j-sync`

**Needs:** `repo_write` (`engineer`, `release_manager`, `administrator`).  Mirror the current landscape graph (and the written test cases with the endpoints they test) into Neo4j for Knowledge Fabric and Cypher. The mirror holds every repository of the tenant, so only a caller who may read all of them can start it.

### `GET /api/v1/graph/ontology`

**Needs:** `read` (`viewer`, `engineer`, `release_manager`, `auditor`, `administrator`).  TIA's software ontology and the TIA <-> Knowledge Fabric bridge ontology, in Knowledge Fabric's canonical shape (node_types with a layer, relationship_types with allowed_triples). format=yaml returns YAML text; download=true asks the browser to save it as a file.

| Parameter | In | Type | Required |
|---|---|---|---|
| `format` | query | string | no |
| `download` | query | boolean | no |

### `GET /api/v1/graph/query`

**Needs:** `read` (`viewer`, `engineer`, `release_manager`, `auditor`, `administrator`).  A direct question to the code graph, with no change involved. question: consumers (who depends on the component), dependencies (what it depends on), tests (which tests exercise it), covers (what one test exercises). component: a node id, 'METHOD /path', or a function, test, service, table or topic name. The answer's status is ok, ambiguous (candidates are listed; nothing is guessed) or not_found. Only repositories the caller may read are searched.

| Parameter | In | Type | Required |
|---|---|---|---|
| `question` | query | string | yes |
| `component` | query | string | yes |
| `repository` | query | string|null | no |
| `limit` | query | integer | no |

### `POST /api/v1/graph/registry-match`

**Needs:** `read` (`viewer`, `engineer`, `release_manager`, `auditor`, `administrator`).  Match an API registry (its rows, as the spreadsheet has them) to the endpoints in the code, without writing anything. Each row is confirmed (its service has exactly one endpoint with that method and path), inferred (one endpoint matches on weaker ground, said in the reason), ambiguous, no_match or invalid; `unregistered` lists the endpoints no row names. Only repositories the caller may read are matched.

Request body:

| Field | Type | Required | Notes |
|---|---|---|---|
| `rows` | array of object | no | registry rows, each a header -> value object (the spreadsheet's rows) |
| `columns` | object | no | field -> header for key, service, method, path when not recognised |
| `aliases` | object | no | registry service name -> TIA service |
| `strip_prefixes` | array of string | no | gateway prefixes to remove from registry paths |

### `GET /api/v1/graph/relationships`

**Needs:** `read` (`viewer`, `engineer`, `release_manager`, `auditor`, `administrator`).  Cross-repository relationships with their state: current, or stale with the reason (AC-011).

| Parameter | In | Type | Required |
|---|---|---|---|
| `state` | query | string|null | no |

### `POST /api/v1/graph/rescan`

**Needs:** `repo_write` (`engineer`, `release_manager`, `administrator`).  Full rescan of every repository (ignores caches), with drift detection against the incremental result. async=true queues it as a job (follow GET /api/v1/jobs/{id}); a large landscape should always use it.

| Parameter | In | Type | Required |
|---|---|---|---|
| `async` | query | boolean | no |

### `GET /api/v1/graph/shared-components`

**Needs:** `read` (`viewer`, `engineer`, `release_manager`, `auditor`, `administrator`).  The landscape seen by a tester before any change: endpoints and functions that many entry points depend on (a change to them needs the widest testing), and rules on a shared endpoint's data that some consumers apply and others do not. Confirmed relationships only.

| Parameter | In | Type | Required |
|---|---|---|---|
| `min_entry_points` | query | integer | no |
| `limit` | query | integer | no |

### `GET /api/v1/graph/stats`

**Needs:** `read` (`viewer`, `engineer`, `release_manager`, `auditor`, `administrator`).  

### `GET /api/v1/graph/store`

**Needs:** `read` (`viewer`, `engineer`, `release_manager`, `auditor`, `administrator`).  The graph store: backend (neo4j, shadow or postgres), whether Neo4j is reachable (and since when it is not), the landscape version it holds against PostgreSQL's head, kept versions, and pull requests in the graph by state. `answers_from` says which store answers graph questions for this caller right now.

### `POST /api/v1/graph/store/backfill`

**Needs:** `repo_write` (`engineer`, `release_manager`, `administrator`).  Plan 5.9: an overlay job for every open pull request that has an analysis; those without one are listed.

### `GET /api/v1/graph/store/parity`

**Needs:** `repo_write` (`engineer`, `release_manager`, `administrator`).  Parity (plan 13.3): every landscape query answered by Neo4j against the in-memory engine on the same graph version, row for row. `equal` is the gate (100%); the first differing rows of each difference are listed.

| Parameter | In | Type | Required |
|---|---|---|---|
| `max_components` | query | integer | no |

### `POST /api/v1/graph/store/rebuild`

**Needs:** `repo_write` (`engineer`, `release_manager`, `administrator`).  Rebuild the organisation's graph in Neo4j from PostgreSQL alone (plan 4.4): the landscape from per-file facts and, with changes=true, the overlays of open and retained pull requests from their reports. Queued as a job unless async=false.

| Parameter | In | Type | Required |
|---|---|---|---|
| `changes` | query | boolean | no |
| `async` | query | boolean | no |

### `GET /api/v1/graph/store/versions`

**Needs:** `read` (`viewer`, `engineer`, `release_manager`, `auditor`, `administrator`).  Landscape versions kept in Neo4j (TIA_GRAPH_KEEP_VERSIONS, decision D2b) and, with since (and until, default the head), what changed between two of them: components and relationships added or removed (plan phase 7).

| Parameter | In | Type | Required |
|---|---|---|---|
| `since` | query | integer|null | no |
| `until` | query | integer|null | no |
| `limit` | query | integer | no |

### `GET /api/v1/graph/versions`

**Needs:** `read` (`viewer`, `engineer`, `release_manager`, `auditor`, `administrator`).  

| Parameter | In | Type | Required |
|---|---|---|---|
| `limit` | query | integer | no |

### `GET /api/v1/graph/versions/{gid}`

**Needs:** `read` (`viewer`, `engineer`, `release_manager`, `auditor`, `administrator`).  

| Parameter | In | Type | Required |
|---|---|---|---|
| `gid` | path | string | yes |


## Environments

### `GET /api/v1/environments`

**Needs:** `read` (`viewer`, `engineer`, `release_manager`, `auditor`, `administrator`).  FR-029: per repository and environment, the revision deployed; per environment, the runtime observations held.

### `GET /api/v1/environments/at`

**Needs:** `read` (`viewer`, `engineer`, `release_manager`, `auditor`, `administrator`).  FR-011: which revision of each repository was running in each environment at a point in time (from deployment records).

| Parameter | In | Type | Required |
|---|---|---|---|
| `at` | query | string | yes |
| `repo` | query | string|null | no |


## Evidence

### `GET /api/v1/evidence`

**Needs:** `read` (`viewer`, `engineer`, `release_manager`, `auditor`, `administrator`).  

| Parameter | In | Type | Required |
|---|---|---|---|
| `kind` | query | string | yes |
| `repo` | query | string|null | no |
| `limit` | query | integer | no |

### `POST /api/v1/evidence/builds`

**Needs:** `evidence_write` (`engineer`, `release_manager`, `administrator`).  Builds (FR-007): [{repo or service, revision, build_id, pipeline, status, artifacts: [{name, version, digest}], finished_at}]. A deployment whose artifact matches a build's artifact is linked to that build in later analyses.

| Parameter | In | Type | Required |
|---|---|---|---|
| `source` | query | string | no |

### `POST /api/v1/evidence/coverage`

**Needs:** `evidence_write` (`engineer`, `release_manager`, `administrator`).  Coverage of one run (Cobertura XML, JaCoCo XML, or coverage.py JSON with --show-contexts for per-test execution).

| Parameter | In | Type | Required |
|---|---|---|---|
| `repo` | query | string | yes |
| `revision` | query | string|null | no |
| `format` | query | string|null | no |

### `POST /api/v1/evidence/deployments`

**Needs:** `evidence_write` (`engineer`, `release_manager`, `administrator`).  Deployments: [{repo or service, environment, revision, artifact, deployed_at}].

| Parameter | In | Type | Required |
|---|---|---|---|
| `source` | query | string | no |

### `POST /api/v1/evidence/runtime`

**Needs:** `evidence_write` (`engineer`, `release_manager`, `administrator`).  Observed service-to-service calls: OpenTelemetry traces (OTLP/JSON) or pre-aggregated edges. One record per observed edge.

| Parameter | In | Type | Required |
|---|---|---|---|
| `format` | query | string | no |
| `source` | query | string | no |

### `POST /api/v1/evidence/test-results`

**Needs:** `evidence_write` (`engineer`, `release_manager`, `administrator`).  CI test results for one run of a repository (JUnit XML, or JSON: pytest-json-report or a list of {name, classname, result}).

| Parameter | In | Type | Required |
|---|---|---|---|
| `repo` | query | string | yes |
| `revision` | query | string|null | no |
| `build_id` | query | string|null | no |
| `environment` | query | string|null | no |
| `report_ref` | query | string|null | no |
| `format` | query | string | no |

### `DELETE /api/v1/evidence/{rid}`

**Needs:** `evidence_write` (`engineer`, `release_manager`, `administrator`).  

| Parameter | In | Type | Required |
|---|---|---|---|
| `rid` | path | integer | yes |


## Evidence snapshots

### `GET /api/v1/evidence-snapshots/{sid}`

**Needs:** `read` (`viewer`, `engineer`, `release_manager`, `auditor`, `administrator`).  

| Parameter | In | Type | Required |
|---|---|---|---|
| `sid` | path | string | yes |


## Health and metrics

### `GET /api/v1/health`

**Needs:** public.  

### `GET /healthz`

**Needs:** public.  Liveness: the process is serving. No dependencies.

### `GET /metrics`

**Needs:** public.  

### `GET /readyz`

**Needs:** public.  Readiness of the platform (database, schema, workspace, queue consumers); never about analysis completeness or tenant status.


## Impact analyses

### `POST /api/v1/impact-analyses`

**Needs:** `analyze` (`engineer`, `release_manager`, `administrator`).  Synchronous by default. With ?async=true the analysis is queued and a job is returned (HTTP 202); queued analyses never accept tokens (nothing secret is stored in the queue).

| Parameter | In | Type | Required |
|---|---|---|---|
| `async` | query | boolean | no |

Request body:

| Field | Type | Required | Notes |
|---|---|---|---|
| `target` | string | yes |  |
| `head` | string (optional) | no |  |
| `pr` | integer (optional) | no |  |
| `base` | string (optional) | no |  |
| `token` | string (optional) | no |  |
| `repos` | array (optional) | no |  |
| `revisions` | object | no |  |
| `change_record` | string (optional) | no |  |
| `max_depth` | integer (optional) | no |  |
| `max_results` | integer (optional) | no |  |

### `GET /api/v1/impact-analyses/{aid}`

**Needs:** `read` (`viewer`, `engineer`, `release_manager`, `auditor`, `administrator`).  

| Parameter | In | Type | Required |
|---|---|---|---|
| `aid` | path | string | yes |

### `POST /api/v1/impact-analyses/{aid}/acknowledgements`

**Needs:** `evidence_write` (`engineer`, `release_manager`, `administrator`).  An affected team acknowledges that it has seen the change (recorded with who and when).

| Parameter | In | Type | Required |
|---|---|---|---|
| `aid` | path | string | yes |

Request body:

| Field | Type | Required | Notes |
|---|---|---|---|
| `team` | string | yes |  |
| `comment` | string (optional) | no |  |

### `GET /api/v1/impact-analyses/{aid}/agent-plan`

**Needs:** `read` (`viewer`, `engineer`, `release_manager`, `auditor`, `administrator`).  The agent plan of one analysed change (schema tia.agent-plan/1): summary, risk (likelihood x impact), completeness, blind spots, blast radius and the test items in priority order, each with what an agent needs to act on it without another call: the endpoint's inputs and sample request, assertions with the source of each expected result, preconditions, credentials by reference, side effects, how to run the existing tests and where to write new ones, confidence and acceptance criteria. response_format: concise (at most 30,000 characters) | detailed (48,000); levels: comma-separated pyramid levels; min_confidence: exact | probable | heuristic; cursor: the previous page's next_cursor.

| Parameter | In | Type | Required |
|---|---|---|---|
| `aid` | path | string | yes |
| `response_format` | query | string | no |
| `levels` | query | string|null | no |
| `min_confidence` | query | string | no |
| `max_items` | query | integer|null | no |
| `cursor` | query | string|null | no |

### `POST /api/v1/impact-analyses/{aid}/approvals`

**Needs:** `analyze` (`engineer`, `release_manager`, `administrator`).  An owning team's approval (or rejection) of a change that materially affects it.

| Parameter | In | Type | Required |
|---|---|---|---|
| `aid` | path | string | yes |

Request body:

| Field | Type | Required | Notes |
|---|---|---|---|
| `owner` | string | yes |  |
| `decision` | string | yes |  |
| `comment` | string (optional) | no |  |

### `POST /api/v1/impact-analyses/{aid}/change-record`

**Needs:** `analyze` (`engineer`, `release_manager`, `administrator`).  Attach the report summary and its link to a change record (the PR's change record when none is given). Nothing else is modified.

| Parameter | In | Type | Required |
|---|---|---|---|
| `aid` | path | string | yes |

Request body:

| Field | Type | Required | Notes |
|---|---|---|---|
| `change_record` | string (optional) | no |  |

### `GET /api/v1/impact-analyses/{aid}/comment`

**Needs:** `read` (`viewer`, `engineer`, `release_manager`, `auditor`, `administrator`).  

| Parameter | In | Type | Required |
|---|---|---|---|
| `aid` | path | string | yes |

### `GET /api/v1/impact-analyses/{aid}/coordination`

**Needs:** `read` (`viewer`, `engineer`, `release_manager`, `auditor`, `administrator`).  FR-045: per affected team, the notification sent and the acknowledgement received.

| Parameter | In | Type | Required |
|---|---|---|---|
| `aid` | path | string | yes |

### `GET /api/v1/impact-analyses/{aid}/evidence`

**Needs:** `read` (`viewer`, `engineer`, `release_manager`, `auditor`, `administrator`).  AC-015: the evidence snapshot and the exact evidence path behind every material finding.

| Parameter | In | Type | Required |
|---|---|---|---|
| `aid` | path | string | yes |

### `GET /api/v1/impact-analyses/{aid}/findings`

**Needs:** `read` (`viewer`, `engineer`, `release_manager`, `auditor`, `administrator`).  PRD 9.3: the findings that match every filter given (comma-separated values are alternatives). reach: direct|transitive; kind: contract|data|test|runtime|operational; issue: unresolved|stale|inferred.

| Parameter | In | Type | Required |
|---|---|---|---|
| `aid` | path | string | yes |
| `severity` | query | string|null | no |
| `service` | query | string|null | no |
| `reach` | query | string|null | no |
| `kind` | query | string|null | no |
| `evidence` | query | string|null | no |
| `environment` | query | string|null | no |
| `policy` | query | string|null | no |
| `issue` | query | string|null | no |

### `GET /api/v1/impact-analyses/{aid}/graph`

**Needs:** `read` (`viewer`, `engineer`, `release_manager`, `auditor`, `administrator`).  

| Parameter | In | Type | Required |
|---|---|---|---|
| `aid` | path | string | yes |

### `POST /api/v1/impact-analyses/{aid}/notifications`

**Needs:** `evidence_write` (`engineer`, `release_manager`, `administrator`).  Notify the owning teams of materially affected components (once per team; a failed delivery is retried).

| Parameter | In | Type | Required |
|---|---|---|---|
| `aid` | path | string | yes |

### `GET /api/v1/impact-analyses/{aid}/paths`

**Needs:** `read` (`viewer`, `engineer`, `release_manager`, `auditor`, `administrator`).  

| Parameter | In | Type | Required |
|---|---|---|---|
| `aid` | path | string | yes |

### `GET /api/v1/impact-analyses/{aid}/policy`

**Needs:** `read` (`viewer`, `engineer`, `release_manager`, `auditor`, `administrator`).  The release-policy outcome of an analysis with the approvals recorded so far (the stored report is never changed).

| Parameter | In | Type | Required |
|---|---|---|---|
| `aid` | path | string | yes |

### `POST /api/v1/impact-analyses/{aid}/publish`

**Needs:** `analyze` (`engineer`, `release_manager`, `administrator`).  Post (or update in place) the advisory comment and check run for a stored analysis on a GitHub pull request.

| Parameter | In | Type | Required |
|---|---|---|---|
| `aid` | path | string | yes |

Request body:

| Field | Type | Required | Notes |
|---|---|---|---|
| `repository` | string | yes |  |
| `pr` | integer | yes |  |
| `head_sha` | string (optional) | no |  |
| `comment` | boolean | no |  |
| `check_run` | boolean | no |  |

### `POST /api/v1/impact-analyses/{aid}/reproduce`

**Needs:** `analyze` (`engineer`, `release_manager`, `administrator`).  Re-run the analysis on its pinned snapshot; the result must be identical (AC-015).

| Parameter | In | Type | Required |
|---|---|---|---|
| `aid` | path | string | yes |

### `GET /api/v1/impact-analyses/{aid}/test-pyramid`

**Needs:** `read` (`viewer`, `engineer`, `release_manager`, `auditor`, `administrator`).  Five levels (unit, API, contract, integration and data, end-to-end and business); each item says what to check, why, which tests already address it and its status (run, write, written_case, confirm_first, covered, covered_passing). format: json | csv | gherkin. Built by rules from the analysis: deterministic, and the same reader rules as the tester pack.

| Parameter | In | Type | Required |
|---|---|---|---|
| `aid` | path | string | yes |
| `format` | query | string | no |

### `POST /api/v1/impact-analyses/{aid}/test-pyramid/results`

**Needs:** `evidence_write` (`engineer`, `release_manager`, `administrator`).  An agent (or a tester) reports what it did with pyramid items: a test written, passed, failed or skipped. Stored as test_run evidence linked to the item ids; a written test makes the item `covered`, a passing run `covered_passing` (5.9).

| Parameter | In | Type | Required |
|---|---|---|---|
| `aid` | path | string | yes |

Request body:

| Field | Type | Required | Notes |
|---|---|---|---|
| `results` | array of PyramidResult | yes |  |

### `POST /api/v1/impact-analyses/{aid}/test-pyramid/results/ctrf`

**Needs:** `evidence_write` (`engineer`, `release_manager`, `administrator`).  A CTRF test report (ctrf.io) of the tests an agent ran for pyramid or plan items. Each test names its item: extra.tia_item_id or extra.result_key, or a tag / title containing @tia-<id> or tia:<id>. CTRF passed, failed, skipped, pending, other become passed, failed, skipped, skipped, skipped; flaky and retries are kept. The same report twice (or the same Idempotency-Key) is stored once.

| Parameter | In | Type | Required |
|---|---|---|---|
| `aid` | path | string | yes |

Request body:

| Field | Type | Required | Notes |
|---|---|---|---|
| `(object)` | object | yes | free-form JSON object |

### `GET /api/v1/impact-analyses/{aid}/tester-pack`

**Needs:** `read` (`viewer`, `engineer`, `release_manager`, `auditor`, `administrator`).  For the entry points this change reaches: what to retest with a coverage gate (covered / gaps / not_evaluated), the locator pack of the pages that call them, and the API test matrix of the touched endpoints. Reads the finished report; starts nothing.

| Parameter | In | Type | Required |
|---|---|---|---|
| `aid` | path | string | yes |

### `GET /api/v1/impact-analyses/{aid}/unknowns`

**Needs:** `read` (`viewer`, `engineer`, `release_manager`, `auditor`, `administrator`).  

| Parameter | In | Type | Required |
|---|---|---|---|
| `aid` | path | string | yes |

### `POST /api/v1/impact-analyses/{aid}/verdicts`

**Needs:** `evidence_write` (`engineer`, `release_manager`, `administrator`).  A reviewer's verdict on one finding: confirmed, false_positive or irrelevant. The report is never changed.

| Parameter | In | Type | Required |
|---|---|---|---|
| `aid` | path | string | yes |

Request body:

| Field | Type | Required | Notes |
|---|---|---|---|
| `finding_id` | string | yes |  |
| `verdict` | string | yes |  |
| `comment` | string (optional) | no |  |


## Incidents

### `POST /api/v1/incidents`

**Needs:** `evidence_write` (`engineer`, `release_manager`, `administrator`).  FR-031: an incident record {id, title, service or repo, environment, started_at, ended_at, severity, changes: [{repo, revision, pull_request, change_record}]}.

| Parameter | In | Type | Required |
|---|---|---|---|
| `source` | query | string | no |

### `GET /api/v1/incidents/{iid}/investigation`

**Needs:** `read` (`viewer`, `engineer`, `release_manager`, `auditor`, `administrator`).  FR-032, AC-034: candidate changes with how each is associated (never a root cause).

| Parameter | In | Type | Required |
|---|---|---|---|
| `iid` | path | string | yes |
| `window_hours` | query | number|null | no |

### `POST /api/v1/incidents/{iid}/links`

**Needs:** `evidence_write` (`engineer`, `release_manager`, `administrator`).  A person's validated link between an incident and a change: {repo, revision, note}. Recorded with who and when.

| Parameter | In | Type | Required |
|---|---|---|---|
| `iid` | path | string | yes |


## Jobs

### `DELETE /api/v1/jobs/{job_id}`

**Needs:** `analyze` (`engineer`, `release_manager`, `administrator`).  

| Parameter | In | Type | Required |
|---|---|---|---|
| `job_id` | path | string | yes |

### `GET /api/v1/jobs/{job_id}`

**Needs:** `read` (`viewer`, `engineer`, `release_manager`, `auditor`, `administrator`).  

| Parameter | In | Type | Required |
|---|---|---|---|
| `job_id` | path | string | yes |


## Other

### `GET /api/v1/agent-plan`

**Needs:** `read` (`viewer`, `engineer`, `release_manager`, `auditor`, `administrator`).  The agent plan of the newest analysis of a repository's pull request or revision (commit id or a prefix of 7+ characters).

| Parameter | In | Type | Required |
|---|---|---|---|
| `repository` | query | string | yes |
| `pull_request` | query | integer|null | no |
| `revision` | query | string|null | no |
| `response_format` | query | string | no |
| `levels` | query | string|null | no |
| `min_confidence` | query | string | no |
| `max_items` | query | integer|null | no |
| `cursor` | query | string|null | no |

### `GET /api/v1/agent-plan/schema`

**Needs:** `read` (`viewer`, `engineer`, `release_manager`, `auditor`, `administrator`).  The JSON Schema (2020-12) of the agent plan, tia.agent-plan/1: also the MCP tool's outputSchema.

### `POST /api/v1/ask`

**Needs:** `read` (`viewer`, `engineer`, `release_manager`, `auditor`, `administrator`).  A question in plain words, answered in tia.answer/1 (GET /api/v1/ask/schema): one part per question asked (several questions in one message, several question types about one thing), about code, one change, several changes or open pull requests, across repositories and services. Each part says how it was read (intent, the words that decided it, its targets), its status and its shape (list, count, yes_no, describe, explain, compare, plan, status), what TIA could not check and where each row came from. Always HTTP 200 for a question TIA could read: act on `status`. Rules only, deterministic. Continue a conversation with conversation_id ("more", "the second one", "same for X"); page a part with cursor; answer an ask_back with choice.

Request body:

| Field | Type | Required | Notes |
|---|---|---|---|
| `question` | string | yes |  |
| `conversation_id` | string (optional) | no | continue this conversation; absent: a new one |
| `repository` | string (optional) | no | answer from this repository only |
| `intent` | string (optional) | no | overrides the phrase rules for a one-question message (GET /api/v1/ask/intents) |
| `detail` | string | no | concise: 50 rows per part; full: 200 |
| `cursor` | string (optional) | no | a part's next_cursor, sent with the same question: the next page of that part |
| `choice` | string (optional) | no | the value of an ask_back option (a node id, or repository#number) |

### `GET /api/v1/ask/intents`

**Needs:** `read` (`viewer`, `engineer`, `release_manager`, `auditor`, `administrator`).  Every intent the retriever answers: its group, the targets it needs, its default shape and row kind, the other shapes a question may ask for, and example questions.

### `GET /api/v1/ask/schema`

**Needs:** `read` (`viewer`, `engineer`, `release_manager`, `auditor`, `administrator`).  The JSON Schema (2020-12) of tia.answer/1: also the MCP tool ask_tia's outputSchema.

### `GET /api/v1/calibration`

**Needs:** `read` (`viewer`, `engineer`, `release_manager`, `auditor`, `administrator`).  FR-044: per-rule precision from reviewer verdicts and incident outcomes.

| Parameter | In | Type | Required |
|---|---|---|---|
| `since` | query | string|null | no |
| `until` | query | string|null | no |

### `POST /api/v1/chat`

**Needs:** `read` (`viewer`, `engineer`, `release_manager`, `auditor`, `administrator`).  A question in plain words about the code the caller may read: who uses a component, what it depends on, which tests exercise it, what one test covers, the flow of an entry point, technical coverage, the most shared components, or a change named exactly (pull request, commit, issue key). The answer says how the question was read, which components it could also have meant, what TIA could not see, and how current the graph is (`freshness`). Every answer belongs to a conversation (`conversation_id`): send it back and "show me the rest", "the second one", "same for X" or, after a change, "which tests should I rerun?" are understood. Deterministic unless the organisation switched on the operator's language model (`llm` says what was sent).

Request body:

| Field | Type | Required | Notes |
|---|---|---|---|
| `question` | string | yes |  |
| `repository` | string (optional) | no | answer from this repository only |
| `component` | string (optional) | no | a node id chosen from the previous answer's alternatives |
| `intent` | string (optional) | no | overrides the phrase rules: consumers, dependencies, tests, covers, flow, coverage or hotspots |
| `top_n` | integer (optional) | no | the page size (an older name for page_size) |
| `page_size` | integer (optional) | no | rows in the first page (default 10); the rest are paged or exported |
| `conversation_id` | string (optional) | no | continue this conversation (from a previous answer); absent: a new conversation starts |
| `context` | ChatContextIn (optional) | no |  |

### `GET /api/v1/chat/conversations`

**Needs:** `read` (`viewer`, `engineer`, `release_manager`, `auditor`, `administrator`).  The caller's own conversations, newest first (kept `retention.chat_days`, default 30 days, after the last question).

### `DELETE /api/v1/chat/conversations/{cid}`

**Needs:** `read` (`viewer`, `engineer`, `release_manager`, `auditor`, `administrator`).  Forget one of the caller's conversations now (questions and answers).

| Parameter | In | Type | Required |
|---|---|---|---|
| `cid` | path | string | yes |

### `GET /api/v1/chat/conversations/{cid}`

**Needs:** `read` (`viewer`, `engineer`, `release_manager`, `auditor`, `administrator`).  One of the caller's conversations: every question and its answer (first page), oldest first.

| Parameter | In | Type | Required |
|---|---|---|---|
| `cid` | path | string | yes |

### `POST /api/v1/chat/conversations/{cid}/turns/{seq}/page`

**Needs:** `read` (`viewer`, `engineer`, `release_manager`, `auditor`, `administrator`).  Rows `offset`..`offset+limit` of one answer (the *Show more* button): read from the stored answer, re-filtered through the reader's current access; nothing is asked of the graph again.

| Parameter | In | Type | Required |
|---|---|---|---|
| `cid` | path | string | yes |
| `seq` | path | integer | yes |

Request body:

| Field | Type | Required | Notes |
|---|---|---|---|
| `offset` | integer | no |  |
| `limit` | integer | no |  |

### `GET /api/v1/chat/conversations/{cid}/turns/{seq}/rows.csv`

**Needs:** `read` (`viewer`, `engineer`, `release_manager`, `auditor`, `administrator`).  Every row of one answer as CSV (rank, name, type, repository, file, line, why, evidence), for a spreadsheet or a test plan.

| Parameter | In | Type | Required |
|---|---|---|---|
| `cid` | path | string | yes |
| `seq` | path | integer | yes |

### `GET /api/v1/chat/status`

**Needs:** `read` (`viewer`, `engineer`, `release_manager`, `auditor`, `administrator`).  Ask TIA question types and graph version. `llm` reports gateway availability for operators; the product UI does not surface it.

### `GET /api/v1/chat/unread-words`

**Needs:** `config_write` (`release_manager`, `administrator`).  Words of questions that matched nothing in the code, the most asked first (only the words and how often, never a question): add the organisation's own word with POST /api/v1/chat/vocabulary so the next question is understood (CONSUMER-VALUE-PLAN A.8).

### `POST /api/v1/chat/vocabulary`

**Needs:** `config_write` (`release_manager`, `administrator`).  Teach Ask TIA one of the organisation's words: `word` (as people ask) means `means` (as the code says it), e.g. terminate -> cancel. A new configuration version (chat.vocabulary), audited; `means: null` removes the word.

Request body:

| Field | Type | Required | Notes |
|---|---|---|---|
| `word` | string | yes | the word people use in questions |
| `means` | string (optional) | yes | the word the code uses (null removes the entry) |

### `GET /api/v1/freshness`

**Needs:** `read` (`viewer`, `engineer`, `release_manager`, `auditor`, `administrator`).  How current and complete the graph is: per readable repository its tracked branch, scanned commit, scan age, whether the remote has moved on (behind), failed or missing scans, and how many repositories send events to TIA without being registered; `line` is the one sentence the web UI shows under answers.

### `GET /api/v1/kf/catalog`

**Needs:** `read` (`viewer`, `engineer`, `release_manager`, `auditor`, `administrator`).  The Knowledge Fabric customer's business tree (domains > product lines > functions > sub-functions) as the latest bridge run read it: the places a repository can be mapped to.

### `GET /api/v1/kf/customers`

**Needs:** `config_write` (`release_manager`, `administrator`).  The Knowledge Fabric customer the operator bound this tenant to (python -m tia.tenants kf-bind), with its tenant id, industry and domains as Knowledge Fabric holds them. Other customers in the shared database are never listed.

### `GET /api/v1/kf/decisions`

**Needs:** `read` (`viewer`, `engineer`, `release_manager`, `auditor`, `administrator`).  Every decision people made on the bridge (links, business-rule pairs, product places, issue keys), newest first, with who, when and why; only those about code in repositories you may read.

| Parameter | In | Type | Required |
|---|---|---|---|
| `kind` | query | string|null | no |
| `limit` | query | integer | no |

### `GET /api/v1/kf/gaps`

**Needs:** `read` (`viewer`, `engineer`, `release_manager`, `auditor`, `administrator`).  What the latest bridge run could not link: services without a System, Systems without code, declared names not found, ambiguous names, test cases on one side only, domains the customer does not have. suggest=true adds, to each unlinked TIA item, up to three close Knowledge Fabric names (shared words), and to each unclaimed Knowledge Fabric node the TIA items it was suggested for: a person links one by saving an alias; nothing is linked by a suggestion.

| Parameter | In | Type | Required |
|---|---|---|---|
| `suggest` | query | boolean | no |

### `DELETE /api/v1/kf/links`

**Needs:** `config_write` (`release_manager`, `administrator`).  Remove every link TIA wrote into Knowledge Fabric's graph for this tenant's customer (used when turning the bridge off). Knowledge Fabric's nodes and TIA's mirror stay. Needs Neo4j.

### `GET /api/v1/kf/links`

**Needs:** `read` (`viewer`, `engineer`, `release_manager`, `auditor`, `administrator`).  The links of the latest bridge run (service -> System, test case -> TestCase, screen -> Form, entity -> Data entity, rule -> Rule, service -> product), with their evidence: every link, a page at a time (limit up to 5,000; offset).

| Parameter | In | Type | Required |
|---|---|---|---|
| `limit` | query | integer | no |
| `offset` | query | integer | no |

### `GET /api/v1/kf/node`

**Needs:** `read` (`viewer`, `engineer`, `release_manager`, `auditor`, `administrator`).  One graph node's Knowledge Fabric links with the business context the latest run captured: requirements, processes, defects, incidents and the test cases covering them (with the TIA test case ids they are the same as).

| Parameter | In | Type | Required |
|---|---|---|---|
| `id` | query | string | yes |

### `GET /api/v1/kf/overlay`

**Needs:** `read` (`viewer`, `engineer`, `release_manager`, `auditor`, `administrator`).  The latest run's links for the code graph view (tia_id = the graph's node id): only those whose code is in a repository you may read.

### `GET /api/v1/kf/products`

**Needs:** `read` (`viewer`, `engineer`, `release_manager`, `auditor`, `administrator`).  Every repository's place in the business tree: the setting, what the latest bridge run resolved (declared, or inherited through a linked System and therefore inferred), suggestions to review and the problems (places not found, conflicts, unmapped repositories).

### `PUT /api/v1/kf/products/{repository}`

**Needs:** `config_write` (`release_manager`, `administrator`).  Map a repository (and, optionally, its services) to places in the business tree, as a new configuration version. A place that the next bridge run does not find in the tree is reported as a product_not_found gap.

| Parameter | In | Type | Required |
|---|---|---|---|
| `repository` | path | string | yes |

Request body:

| Field | Type | Required | Notes |
|---|---|---|---|
| `places` | array of PlaceIn | no |  |
| `services` | object | no | per-service places for services of this repository |
| `expected_version` | integer (optional) | no | the configuration version you edited; a newer one answers 409 |
| `comment` | string (optional) | no |  |

### `POST /api/v1/kf/relink`

**Needs:** `repo_write` (`engineer`, `release_manager`, `administrator`).  Link the software graph to the Knowledge Fabric customer now (or queue it with ?async=true): mirror check, links, gaps and the business context reports use. The result is also kept as the latest bridge run.

| Parameter | In | Type | Required |
|---|---|---|---|
| `async` | query | boolean | no |

### `GET /api/v1/kf/repository-scopes`

**Needs:** `read` (`viewer`, `engineer`, `release_manager`, `auditor`, `administrator`).  Every readable repository's Knowledge Fabric ingestion scope (or none: such a repository is not linked).

### `GET /api/v1/kf/review-measures`

**Needs:** `read` (`viewer`, `engineer`, `release_manager`, `auditor`, `administrator`).  How the review is going: open items by kind and age, hours to a decision (median, 90th percentile), the share of links confirmed versus guessed, and the rejection rate of links found by name (with advice when most are rejected). Only your repositories count.

### `GET /api/v1/kf/reviews`

**Needs:** `read` (`viewer`, `engineer`, `release_manager`, `auditor`, `administrator`).  The review queue: what the bridge is not sure of, for a person to decide. status: open (default), awaiting_second, deferred, decided, superseded or all; filters by kind, domain, product line (name or id) and repository.

| Parameter | In | Type | Required |
|---|---|---|---|
| `status` | query | string | no |
| `kind` | query | string|null | no |
| `domain` | query | string|null | no |
| `product_line` | query | string|null | no |
| `repo` | query | string|null | no |
| `limit` | query | integer | no |
| `offset` | query | integer | no |

### `POST /api/v1/kf/reviews/decisions`

**Needs:** `kf_review` (`engineer`, `release_manager`, `administrator`).  Up to 200 decisions at once (for example, confirm every guessed link a person checked in the list). Each is recorded and audited on its own; one that fails does not stop the others.

Request body:

| Field | Type | Required | Notes |
|---|---|---|---|
| `decisions` | array of KfReviewBulkItem | yes |  |

### `GET /api/v1/kf/reviews/{item_id}`

**Needs:** `read` (`viewer`, `engineer`, `release_manager`, `auditor`, `administrator`).  One item: the question, both sides of the evidence, every candidate and why, the allowed actions and any decision.

| Parameter | In | Type | Required |
|---|---|---|---|
| `item_id` | path | string | yes |

### `POST /api/v1/kf/reviews/{item_id}/decision`

**Needs:** `kf_review` (`engineer`, `release_manager`, `administrator`).  Decide one item: confirm, choose (a candidate or a place), confirm_with_alias (also needs config_write), reject, defer, or reset a decided one. Recorded as evidence (kf_link_decision) and audited; the bridge relinks when auto_relink is on. With review_policy two_person a positive decision waits for a second, different person (status awaiting_second).

| Parameter | In | Type | Required |
|---|---|---|---|
| `item_id` | path | string | yes |

Request body:

| Field | Type | Required | Notes |
|---|---|---|---|
| `action` | string | yes |  |
| `kf_entity_id` | string (optional) | no | the chosen candidate (choose, confirm_with_alias) |
| `place` | PlaceIn (optional) | no | another place (product_suggestion choose, product_conflict choose) |
| `comment` | string (optional) | no |  |

### `GET /api/v1/kf/reviews/{item_id}/history`

**Needs:** `read` (`viewer`, `engineer`, `release_manager`, `auditor`, `administrator`).  

| Parameter | In | Type | Required |
|---|---|---|---|
| `item_id` | path | string | yes |

### `GET /api/v1/kf/rule-proposals`

**Needs:** `read` (`viewer`, `engineer`, `release_manager`, `auditor`, `administrator`).  Pairs of a rule found in code and a Knowledge Fabric Rule that the latest bridge run proposes (shared field names, word overlap), with any decision already made. A person confirms or rejects each one: a confirmed pair becomes an ENFORCES link on the next run. status: pending | confirmed (default: all).

| Parameter | In | Type | Required |
|---|---|---|---|
| `status` | query | string|null | no |

### `POST /api/v1/kf/rule-proposals/{proposal_id}`

**Needs:** `repo_write` (`engineer`, `release_manager`, `administrator`).  Confirm or reject one proposed pair. Recorded as evidence (kf_link_decision) and audited; the bridge relinks when it is set to (auto_relink), so a confirmed pair appears as an ENFORCES link and in the business impact of later analyses.

| Parameter | In | Type | Required |
|---|---|---|---|
| `proposal_id` | path | string | yes |

Request body:

| Field | Type | Required | Notes |
|---|---|---|---|
| `decision` | string | yes |  |
| `comment` | string (optional) | no |  |

### `GET /api/v1/kf/scope-options`

**Needs:** `read` (`viewer`, `engineer`, `release_manager`, `auditor`, `administrator`).  The Knowledge Fabric domains and product lines a repository can be scanned under: exactly what Knowledge Fabric's Ingestion Studio offers for this organisation's customer (its ingestion-context endpoint), or the customer's business tree in Neo4j.

### `PATCH /api/v1/kf/settings`

**Needs:** `config_write` (`release_manager`, `administrator`).  Change part of the knowledge_fabric setting (turn on, customer, domains, options) and add or remove single aliases, as a new configuration version with your comment. expected_version protects against two people editing at once (409 with the current version). The bridge relinks when auto_relink is on.

Request body:

| Field | Type | Required | Notes |
|---|---|---|---|
| `set` | object | no | settings to replace (enabled, customer_id, domains, poll_minutes, ...) |
| `add_aliases` | array of KfAliasIn | no |  |
| `remove_aliases` | array of KfAliasIn | no |  |
| `expected_version` | integer (optional) | no | the configuration version you edited; a newer one answers 409 |
| `comment` | string (optional) | no |  |

### `GET /api/v1/kf/status`

**Needs:** `read` (`viewer`, `engineer`, `release_manager`, `auditor`, `administrator`).  The state of the bridge for the status strip: off, never_run, running, failed or connected; the last run (when, why, how long, what was added, kept and removed), the counts of links, gaps and items to review, the bridge job being followed and the next poll. Names, warnings and the failure text only for a principal who may read every repository; others get the counts.

### `GET /api/v1/pull-requests`

**Needs:** `read` (`viewer`, `engineer`, `release_manager`, `auditor`, `administrator`).  Every pull request TIA has seen, newest event first: its state, the latest analysis (effect, findings that need attention), its scan, the test pyramid's counts (to run, to write) and how far agents got. Filters: repository, state, effect, has_tests_to_write.

| Parameter | In | Type | Required |
|---|---|---|---|
| `repository` | query | string|null | no |
| `state` | query | string|null | no |
| `effect` | query | string|null | no |
| `has_tests_to_write` | query | boolean|null | no |
| `limit` | query | integer | no |
| `offset` | query | integer | no |

### `GET /api/v1/pull-requests/{repository}/{number}`

**Needs:** `read` (`viewer`, `engineer`, `release_manager`, `auditor`, `administrator`).  One pull request: base -> head, its scan, "since the last push" and the full test pyramid.

| Parameter | In | Type | Required |
|---|---|---|---|
| `repository` | path | string | yes |
| `number` | path | integer | yes |

### `GET /api/v1/scans`

**Needs:** `read` (`viewer`, `engineer`, `release_manager`, `auditor`, `administrator`).  Scan records, newest first (the evidence a security team asks for: what was read and when the code was deleted). Metadata only. format=csv for the export.

| Parameter | In | Type | Required |
|---|---|---|---|
| `repository` | query | string|null | no |
| `pull_request` | query | integer|null | no |
| `outcome` | query | string|null | no |
| `limit` | query | integer | no |
| `format` | query | string | no |

### `POST /api/v1/scans`

**Needs:** `scan_upload` (`administrator`, `scanner`).  A Code Scanner starts a scan of a commit it read in the customer's own pipeline. TIA answers with what the scanner must use (gateway prefixes, exclude patterns, extractor version); the scanner then asks which file cards TIA already has and sends only the others.

Request body:

| Field | Type | Required | Notes |
|---|---|---|---|
| `repository` | string | yes |  |
| `commit` | string | yes |  |
| `trigger` | string | no |  |
| `pull_request` | integer (optional) | no |  |
| `extractor_version` | string | yes |  |

### `GET /api/v1/scans/{scan_id}`

**Needs:** `read` (`viewer`, `engineer`, `release_manager`, `auditor`, `administrator`).  

| Parameter | In | Type | Required |
|---|---|---|---|
| `scan_id` | path | string | yes |

### `PUT /api/v1/scans/{scan_id}/cards`

**Needs:** `scan_upload` (`administrator`, `scanner`).  A batch of file cards: at most 500 cards or 5 MB. Each is checked against the card schema; one bad card refuses the batch.

| Parameter | In | Type | Required |
|---|---|---|---|
| `scan_id` | path | string | yes |

### `PUT /api/v1/scans/{scan_id}/commit`

**Needs:** `scan_upload` (`administrator`, `scanner`).  A commit card (file list, parents, subject line, issue keys, configuration fingerprints) and the repository extracts assembled from the file cards, one per exclude set the start answer named.

| Parameter | In | Type | Required |
|---|---|---|---|
| `scan_id` | path | string | yes |

Request body:

| Field | Type | Required | Notes |
|---|---|---|---|
| `card` | object | yes |  |
| `extracts` | array of object | yes |  |

### `POST /api/v1/scans/{scan_id}/complete`

**Needs:** `scan_upload` (`administrator`, `scanner`).  The scan is done: its counts and files not understood, the change record (commits between base and head: sha, subject line, issue keys) and, for a pull request, what to analyse. TIA moves the repository's head (baseline, push), rebuilds the graph and queues the analysis; follow it with GET /api/v1/jobs/{id}.

| Parameter | In | Type | Required |
|---|---|---|---|
| `scan_id` | path | string | yes |

Request body:

| Field | Type | Required | Notes |
|---|---|---|---|
| `files` | object | no |  |
| `change_record` | object (optional) | no |  |
| `analyse` | object (optional) | no |  |

### `POST /api/v1/scans/{scan_id}/have`

**Needs:** `scan_upload` (`administrator`, `scanner`).  Which of these file-card keys TIA already holds (they are not sent again).

| Parameter | In | Type | Required |
|---|---|---|---|
| `scan_id` | path | string | yes |

Request body:

| Field | Type | Required | Notes |
|---|---|---|---|
| `keys` | array of string | yes |  |

### `POST /api/v1/scans/{scan_id}/stage`

**Needs:** `scan_upload` (`administrator`, `scanner`).  Progress reported by the Code Scanner, shown in the same bar ("reported by your Code Scanner").

| Parameter | In | Type | Required |
|---|---|---|---|
| `scan_id` | path | string | yes |

Request body:

| Field | Type | Required | Notes |
|---|---|---|---|
| `stage` | string | yes |  |
| `done` | integer (optional) | no |  |
| `total` | integer (optional) | no |  |
| `note` | string (optional) | no |  |

### `GET /api/v1/spec-check`

**Needs:** `read` (`viewer`, `engineer`, `release_manager`, `auditor`, `administrator`).  OpenAPI check: an OpenAPI (Swagger) document of a repository, YAML or JSON, against the code at its scanned head, endpoint by endpoint (tia.speccheck). Without spec: the repository's documents and the one declaring the most operations is checked.

| Parameter | In | Type | Required |
|---|---|---|---|
| `repo` | query | string | yes |
| `spec` | query | string|null | no |
| `include_code_only` | query | boolean | no |

### `GET /api/v1/trends`

**Needs:** `read` (`viewer`, `engineer`, `release_manager`, `auditor`, `administrator`).  FR-043: descriptive change-risk figures per application or team and period (never probabilities).

| Parameter | In | Type | Required |
|---|---|---|---|
| `group` | query | string | no |
| `period` | query | string | no |
| `since` | query | string|null | no |
| `until` | query | string|null | no |

### `POST /mcp`

**Needs:** `read` (`viewer`, `engineer`, `release_manager`, `auditor`, `administrator`).  

### `POST /query/tia`

**Needs:** `read` (`viewer`, `engineer`, `release_manager`, `auditor`, `administrator`).  A finished Change Impact Report in Knowledge Fabric's QueryResponse shape. The analysis is named (analysis_id, or repository plus pull_request/revision for the newest such report); the question text is never parsed and no analysis is started here.

Request body:

| Field | Type | Required | Notes |
|---|---|---|---|
| `intent` | string | no |  |
| `query` | string | no |  |
| `domain` | string | no |  |
| `top_k_semantic` | integer | no |  |
| `top_k_graph` | integer | no |  |
| `analysis_id` | string (optional) | no |  |
| `repository` | string (optional) | no |  |
| `pull_request` | integer (optional) | no |  |
| `revision` | string (optional) | no |  |
| `issue_key` | string (optional) | no | an issue key (PAY-4521) a change named: the newest such analysis |
| `customer_id` | string (optional) | no | Knowledge Fabric's customer; must be this tenant's |
| `product_line` | string (optional) | no | keep the business side of this product line only (name or id) |
| `include_tester_pack` | boolean | no |  |

### `POST /query/tia/resolve`

**Needs:** `read` (`viewer`, `engineer`, `release_manager`, `auditor`, `administrator`).  Exact lookup of the anchors a router found in a question (docs/KF-BRIDGE.md section 13): issue keys and pull requests and commits to the analyses that name them, repository, service, endpoint (METHOD /route) and written test case names to what TIA knows. Nothing fuzzy; an anchor that matches nothing is listed under unresolved. Only what the caller may read is returned.

Request body:

| Field | Type | Required | Notes |
|---|---|---|---|
| `anchors` | array of ResolveAnchor | yes |  |
| `customer_id` | string (optional) | no |  |

### `GET /spec-check`

**Needs:** public.  


## Releases

### `GET /api/v1/releases`

**Needs:** `read` (`viewer`, `engineer`, `release_manager`, `auditor`, `administrator`).  

### `POST /api/v1/releases`

**Needs:** `evidence_write` (`engineer`, `release_manager`, `administrator`).  A named release: {name, revisions: {repo: commit, tag or branch}, description}. The graph at exactly those revisions is built and kept.

### `GET /api/v1/releases/compare`

**Needs:** `read` (`viewer`, `engineer`, `release_manager`, `auditor`, `administrator`).  AC-033: dependencies introduced, removed and modified between two releases.

| Parameter | In | Type | Required |
|---|---|---|---|
| `base` | query | string | yes |
| `head` | query | string | yes |
| `cross_service_only` | query | boolean | no |

### `GET /api/v1/releases/{name}/consumers`

**Needs:** `read` (`viewer`, `engineer`, `release_manager`, `auditor`, `administrator`).  Who was known to depend on an endpoint, schema or topic in that release (component: a node id, or 'METHOD /path' of an endpoint).

| Parameter | In | Type | Required |
|---|---|---|---|
| `name` | path | string | yes |
| `component` | query | string | yes |


## Repositories

### `GET /api/v1/repositories`

**Needs:** `read` (`viewer`, `engineer`, `release_manager`, `auditor`, `administrator`).  

### `POST /api/v1/repositories`

**Needs:** `repo_write` (`engineer`, `release_manager`, `administrator`).  Register a repository. async=true (what the web UI uses; recommended for large repositories): the repository is registered at once (its branches are read with git ls-remote) and its first scan runs as a background job that is retried, and continues from what it had saved, if it fails or its worker stops (202; follow the job with GET /api/v1/jobs/{id}). Without it the first scan runs inside this request. A token given here is kept, encrypted, for the background job; without a secret store on the server a repository registered with a token is scanned inside the request.

| Parameter | In | Type | Required |
|---|---|---|---|
| `async` | query | boolean | no |

Request body:

| Field | Type | Required | Notes |
|---|---|---|---|
| `url` | string (optional) | no |  |
| `path` | string (optional) | no |  |
| `name` | string (optional) | no |  |
| `token` | string (optional) | no |  |
| `branch` | string (optional) | no |  |
| `kf_scope` | array (optional) | no | the Knowledge Fabric domain and product line(s) this repository serves (GET /api/v1/kf/scope-options) |
| `kf_nature` | string | no |  |
| `scanner` | boolean | no | cards come from the customer's Code Scanner; TIA never connects to the repository |

### `POST /api/v1/repositories/discover`

**Needs:** `repo_write` (`engineer`, `release_manager`, `administrator`).  List an organisation's repositories and (ingest) register them. async=true (what the web UI uses): each is registered at once and scanned in the background, so an organisation of hundreds of repositories is not one request.

| Parameter | In | Type | Required |
|---|---|---|---|
| `async` | query | boolean | no |

Request body:

| Field | Type | Required | Notes |
|---|---|---|---|
| `provider` | string | yes |  |
| `org` | string (optional) | no |  |
| `project` | string (optional) | no |  |
| `token` | string (optional) | no |  |
| `api_base` | string (optional) | no |  |
| `ingest` | boolean | no |  |
| `names` | array (optional) | no |  |

### `GET /api/v1/repositories/discovered`

**Needs:** `repo_write` (`engineer`, `release_manager`, `administrator`).  Repositories whose webhooks reached TIA although they are not registered (newest first). Registering one makes its pushes and pull requests analysed.

| Parameter | In | Type | Required |
|---|---|---|---|
| `status` | query | string | no |

### `POST /api/v1/repositories/discovered/decision`

**Needs:** `repo_write` (`engineer`, `release_manager`, `administrator`).  register: registers the repository from its clone URL (as POST /api/v1/repositories, async=true: its first scan runs in the background) and closes the entry; ignore: hides it (a new event does not bring it back; `status=ignored` lists it).

| Parameter | In | Type | Required |
|---|---|---|---|
| `async` | query | boolean | no |

Request body:

| Field | Type | Required | Notes |
|---|---|---|---|
| `provider` | string | yes |  |
| `full_name` | string | yes |  |
| `action` | string | yes |  |
| `name` | string (optional) | no | the name to register it under (default: from its URL) |

### `DELETE /api/v1/repositories/{name}`

**Needs:** `repo_delete` (`administrator`).  

| Parameter | In | Type | Required |
|---|---|---|---|
| `name` | path | string | yes |

### `GET /api/v1/repositories/{name}/cards`

**Needs:** `read` (`viewer`, `engineer`, `release_manager`, `auditor`, `administrator`).  What TIA keeps about a repository at a commit (default: its scanned head): the commit card - parents, time, subject line, issue keys, the file list (path -> git blob id) and a summary of the configuration snapshot (how many configuration files and reads; the fingerprints themselves are not shown) - and how many cards are kept. Never code (docs/CARD-FORMAT.md).

| Parameter | In | Type | Required |
|---|---|---|---|
| `name` | path | string | yes |
| `commit` | query | string|null | no |

### `PUT /api/v1/repositories/{name}/kf-scope`

**Needs:** `config_write` (`release_manager`, `administrator`).  Select the Knowledge Fabric domain(s) and product line(s) the repository serves, as Knowledge Fabric ingestion does: its code is linked only inside them on the next bridge run (an empty list: none, and it is not linked). Audited.

| Parameter | In | Type | Required |
|---|---|---|---|
| `name` | path | string | yes |

Request body:

| Field | Type | Required | Notes |
|---|---|---|---|
| `kf_scope` | array of KfScopeIn | no |  |
| `kf_nature` | string | no |  |

### `GET /api/v1/repositories/{name}/revisions`

**Needs:** `read` (`viewer`, `engineer`, `release_manager`, `auditor`, `administrator`).  

| Parameter | In | Type | Required |
|---|---|---|---|
| `name` | path | string | yes |
| `limit` | query | integer | no |

### `POST /api/v1/repositories/{name}/scan`

**Needs:** `repo_write` (`engineer`, `release_manager`, `administrator`).  Scan the repository's tracked head again (the Retry button of a failed scan), as a job; follow it with GET /api/v1/jobs/{id}.

| Parameter | In | Type | Required |
|---|---|---|---|
| `name` | path | string | yes |

### `POST /api/v1/repositories/{name}/sync`

**Needs:** `repo_write` (`engineer`, `release_manager`, `administrator`).  Fetch the tracked branch and rescan. async=true queues it as a job (the answer is the job; follow GET /api/v1/jobs/{id}).

| Parameter | In | Type | Required |
|---|---|---|---|
| `name` | path | string | yes |
| `async` | query | boolean | no |

Request body:

| Field | Type | Required | Notes |
|---|---|---|---|
| `token` | string (optional) | no |  |

### `PUT /api/v1/repositories/{name}/upload`

**Needs:** `repo_write` (`engineer`, `release_manager`, `administrator`).  One call for scripts: PUT the zip as the body; creates (or adds a revision to) the repository `name`.

| Parameter | In | Type | Required |
|---|---|---|---|
| `name` | path | string | yes |
| `strip_root` | query | string | no |


## Sign-in and session (/auth)

### `GET /auth/callback`

**Needs:** public.  

### `GET /auth/login`

**Needs:** public.  

### `POST /auth/logout`

**Needs:** any signed-in principal.  

### `GET /auth/me`

**Needs:** public.  Who am I? Never 401: the page asks this first to decide between the application and the sign-in screen.

### `GET /auth/options`

**Needs:** public.  The sign-in methods of an organisation. Unknown, inactive and offboarded organisations look the same: an empty list.

### `POST /auth/saml/acs`

**Needs:** public.  The identity provider's POST (via the user's browser): the signed assertion that proves who signed in.

### `GET /auth/saml/metadata`

**Needs:** public.  


## Tenant and configuration

### `GET /api/v1/config`

**Needs:** public.  

### `POST /api/v1/registry/import`

**Needs:** `config_write` (`release_manager`, `administrator`).  Owners and criticalities from the organisation's service catalog, saved as a new configuration version.

| Parameter | In | Type | Required |
|---|---|---|---|
| `format` | query | string | no |

### `GET /api/v1/tenant`

**Needs:** `read` (`viewer`, `engineer`, `release_manager`, `auditor`, `administrator`).  This tenant's own lifecycle status and storage use against its quota (approximate: row sizes plus workspace bytes).

### `GET /api/v1/tenant/config`

**Needs:** `read` (`viewer`, `engineer`, `release_manager`, `auditor`, `administrator`).  The configuration in force (defaults filled in), the built-in defaults, and who set it.

### `PUT /api/v1/tenant/config`

**Needs:** `config_write` (`release_manager`, `administrator`).  Save a new version (a no-op when identical to the current one). Invalid configurations are refused with every problem listed.

Request body:

| Field | Type | Required | Notes |
|---|---|---|---|
| `config` | object | yes |  |
| `comment` | string (optional) | no |  |
| `expected_version` | integer (optional) | no | the version you edited; a newer one answers 409 (nothing is saved) |

### `GET /api/v1/tenant/config/diff`

**Needs:** `read` (`viewer`, `engineer`, `release_manager`, `auditor`, `administrator`).  Setting-by-setting differences between two versions (0 = the built-in defaults).

| Parameter | In | Type | Required |
|---|---|---|---|
| `from_version` | query | integer | yes |
| `to_version` | query | integer | yes |

### `POST /api/v1/tenant/config/validate`

**Needs:** `read` (`viewer`, `engineer`, `release_manager`, `auditor`, `administrator`).  Dry run: every problem with a configuration, or what it would change. Saves nothing.

Request body:

| Field | Type | Required | Notes |
|---|---|---|---|
| `config` | object | yes |  |
| `comment` | string (optional) | no |  |
| `expected_version` | integer (optional) | no | the version you edited; a newer one answers 409 (nothing is saved) |

### `GET /api/v1/tenant/config/versions`

**Needs:** `read` (`viewer`, `engineer`, `release_manager`, `auditor`, `administrator`).  

| Parameter | In | Type | Required |
|---|---|---|---|
| `limit` | query | integer | no |

### `GET /api/v1/tenant/config/versions/{n}`

**Needs:** `read` (`viewer`, `engineer`, `release_manager`, `auditor`, `administrator`).  

| Parameter | In | Type | Required |
|---|---|---|---|
| `n` | path | integer | yes |

### `POST /api/v1/tenant/config/versions/{n}/restore`

**Needs:** `config_write` (`release_manager`, `administrator`).  Roll back by saving an old version's settings as a NEW version: history is never rewritten.

| Parameter | In | Type | Required |
|---|---|---|---|
| `n` | path | integer | yes |

### `GET /api/v1/usage`

**Needs:** `admin` (`administrator`).  PL-014: this organisation's metered usage and its plan (administrators).

| Parameter | In | Type | Required |
|---|---|---|---|
| `month` | query | string|null | no |


## Tester views

### `GET /api/v1/automation/api`

**Needs:** `read` (`viewer`, `engineer`, `release_manager`, `auditor`, `administrator`).  Every endpoint with its inputs (mandatory, multi-valued, allowed values, limits), generated valid and invalid values, a test matrix with expected outcomes, and the error statuses its handler answers with.

| Parameter | In | Type | Required |
|---|---|---|---|
| `repos` | query | string|null | no |

### `POST /api/v1/automation/script`

**Needs:** `read` (`viewer`, `engineer`, `release_manager`, `auditor`, `administrator`).  A Playwright test for a user flow from one screen to another: the screens on the way (from the links between them), each input filled with a valid value from its rules, the recommended locators, and a wait for each API the screens call. What the code cannot tell is listed in `unknowns` and marked TODO in the script.

Request body:

| Field | Type | Required | Notes |
|---|---|---|---|
| `repo` | string | yes | the repository whose front end the flow runs in |
| `from` | string | yes | route of the first screen, e.g. /login |
| `to` | string | yes | route of the last screen, e.g. /done |
| `base_url` | string | no |  |

### `GET /api/v1/automation/ui`

**Needs:** `read` (`viewer`, `engineer`, `release_manager`, `auditor`, `administrator`).  Every page (route) with its elements: a unique locator for each, mandatory flags, input rules, dropdown values, and the APIs the page calls.

| Parameter | In | Type | Required |
|---|---|---|---|
| `repos` | query | string|null | no |

### `GET /api/v1/coverage`

**Needs:** `read` (`viewer`, `engineer`, `release_manager`, `auditor`, `administrator`).  The technical aspects of every entry point and page, and which automated tests and written test cases address each.

| Parameter | In | Type | Required |
|---|---|---|---|
| `repos` | query | string|null | no |

### `POST /api/v1/coverage/test-case`

**Needs:** `read` (`viewer`, `engineer`, `release_manager`, `auditor`, `administrator`).  One test case as a query: the entry points it addresses, which of their technical aspects it covers and which it misses.

| Parameter | In | Type | Required |
|---|---|---|---|
| `repos` | query | string|null | no |

Request body:

| Field | Type | Required | Notes |
|---|---|---|---|
| `title` | string | no |  |
| `steps` | string | no |  |
| `expected` | string | no |  |
| `entry_point` | string | no |  |
| `id` | string (optional) | no |  |


## Uploads

### `POST /api/v1/uploads`

**Needs:** `repo_write` (`engineer`, `release_manager`, `administrator`).  

Request body:

| Field | Type | Required | Notes |
|---|---|---|---|
| `name` | string | yes |  |

### `DELETE /api/v1/uploads/{uid}`

**Needs:** `repo_write` (`engineer`, `release_manager`, `administrator`).  

| Parameter | In | Type | Required |
|---|---|---|---|
| `uid` | path | string | yes |

### `PUT /api/v1/uploads/{uid}/archive`

**Needs:** `repo_write` (`engineer`, `release_manager`, `administrator`).  The whole zip as the raw request body (streamed to disk, never held in memory).

| Parameter | In | Type | Required |
|---|---|---|---|
| `uid` | path | string | yes |
| `strip_root` | query | string | no |

### `POST /api/v1/uploads/{uid}/commit`

**Needs:** `repo_write` (`engineer`, `release_manager`, `administrator`).  

| Parameter | In | Type | Required |
|---|---|---|---|
| `uid` | path | string | yes |

### `POST /api/v1/uploads/{uid}/files`

**Needs:** `repo_write` (`engineer`, `release_manager`, `administrator`).  A batch of folder files: parts named 'files' (and, in the same order, 'paths' with each relative path).

| Parameter | In | Type | Required |
|---|---|---|---|
| `uid` | path | string | yes |


## Webhooks

### `POST /api/v1/webhooks/ado`

**Needs:** public.  Azure DevOps service hooks (pull request created / updated). Answers at once; the analysis is queued.

### `POST /api/v1/webhooks/bitbucket`

**Needs:** public.  Bitbucket Cloud and Data Center pull-request events (HMAC signature). Answers at once; the analysis is queued.

### `POST /api/v1/webhooks/github`

**Needs:** public.  GitHub pull_request and push events. Returns quickly: verification and matching happen here, the work is queued. A push to a registered repository's tracked branch rescans it (subscribe the App or webhook to `push`).

### `POST /api/v1/webhooks/gitlab`

**Needs:** public.  GitLab merge request events (secret token). Answers at once; the analysis is queued.

### `POST /api/v1/webhooks/kf-review`

**Needs:** public.  A decision made on a TIA item in Knowledge Fabric's review screen (docs/plans/KF-PRODUCTION-HARDENING-PLAN.md 1.3). Signed with the TENANT's own secret (python -m tia.kfadmin review-secret) over "<X-KF-Timestamp>." + body; a timestamp more than 5 minutes off is refused, and an event_id is applied once. Only an item TIA sent to Knowledge Fabric (same review id), of the customer this tenant is bound to, can be decided. The first decision recorded in TIA wins: a later one answers 409.


## Who am I

### `GET /api/v1/me`

**Needs:** any signed-in principal.  


## Web interface

### `GET /`

**Needs:** public.  

### `GET /analyses/{aid}`

**Needs:** `read` (`viewer`, `engineer`, `release_manager`, `auditor`, `administrator`).  The shareable report page (UC1-16) that the PR comment and check run link to. Same access rule as the JSON API.
