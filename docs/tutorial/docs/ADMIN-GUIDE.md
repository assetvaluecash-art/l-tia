# TIA administrator guide

For the people who install, configure and operate TIA. Users read the [user guide](USER-GUIDE.md); programmers read the [API reference](API.md).
Everything here describes what the software does today; the last section lists what it does **not** do.

> **Verification status.** The features below are tested against a real PostgreSQL, real git repositories, and local stand-ins for GitHub,
> an OpenID Connect provider, a SAML identity provider, Vault and an OpenTelemetry collector. **No real GitHub App, identity provider,
> Vault or collector has been used**, and the CI workflow has never run on GitHub Actions. Expect to verify those integrations in your environment.

## 1. What you run

| Part | Command | Role |
|---|---|---|
| API server and web interface | `python -m tia.server` | Serves the UI and `/api/v1`, signs people in, receives GitHub webhooks, queues work |
| Worker | `python -m tia.worker` | Runs queued analyses and pull-request jobs, publishes PR comments and check runs |
| PostgreSQL | your database | The only store: graph, evidence snapshots, jobs, audit log, identities. Every tenant table has forced row-level security |
| Optional | Vault, an OTLP collector, a GitHub App | Key management, traces, GitHub integration |

Two database roles are created by the migration: `tia_app` (the server) and `tia_worker` (the worker). Neither is an owner and neither can bypass row-level security.
The **admin DSN** (an owner or superuser) is used only by `python -m tia.migrate` and `python -m tia.tenants`; never give it to the server or worker.

## 2. Install

Requirements: Python 3.10 or newer, `git` on the path, PostgreSQL 14 or newer (tested on 16).

```
python -m venv .venv
.venv/bin/pip install -e ".[api]"          # Windows: .venv\Scripts\pip
```

Third-party source code is only **read** (cloned and parsed). TIA never builds or runs it.

## 3. Create the schema

```
export TIA_ADMIN_DATABASE_URL='postgresql://owner:...@db.example.com/tia?sslmode=verify-full'
export TIA_APP_PASSWORD='<password for tia_app>'
export TIA_WORKER_PASSWORD='<password for tia_worker>'      # defaults to TIA_APP_PASSWORD
python -m tia.migrate
```

Migrations are numbered and idempotent; run `python -m tia.migrate` again after every upgrade, **before** restarting the server and worker.
A database that is not on this machine must demand TLS (`sslmode=require`, `verify-ca` or `verify-full`); `TIA_ALLOW_INSECURE_DB=true` accepts the risk.

## 4. Tenants (organisations)

One deployment serves many tenants; the credential on each request names the tenant. Tenants are managed with the admin DSN:

```
python -m tia.tenants create acme-bank --display-name "Acme Bank" --plan enterprise --quota-bytes 50000000000
python -m tia.tenants list
python -m tia.tenants show acme-bank
python -m tia.tenants suspend acme-bank --reason "contract lapsed"     # API answers 403 tenant_suspended; queued jobs are not claimed
python -m tia.tenants resume acme-bank
python -m tia.tenants quota acme-bank 100000000000                     # bytes, or "none"
python -m tia.tenants usage acme-bank --workspace /var/lib/tia/repos/<tenant id>
python -m tia.tenants events acme-bank                                 # lifecycle history (metadata only)
python -m tia.tenants offboard acme-bank --confirm acme-bank --workspace /var/lib/tia/repos/<tenant id>
python -m tia.tenants verify-deletion acme-bank
```

`offboard` is irreversible: it deletes every row of the tenant in every table and the listed workspace directories, then issues a deletion certificate
(row counts per table and a hash). A tenant name is never reused. Storage quota counts database rows plus workspace bytes (approximate); when it is
used up, calls that add data answer `403 storage_quota_exceeded`.

## 5. Run

```
export TIA_DATABASE_URL='postgresql://tia_app:...@db.example.com/tia?sslmode=verify-full'
export TIA_TENANT_ID='<id of the default tenant>'        # used for unauthenticated routes only (see below)
export TIA_AUTH_REQUIRED=true
export TIA_PUBLIC_URL='https://tia.example.com'
export TIA_AUDIT_KEY='file:/run/secrets/tia-audit-key'
export TIA_HOST=0.0.0.0 TIA_PORT=8080
python -m tia.server

export TIA_WORKER_DATABASE_URL='postgresql://tia_worker:...@db.example.com/tia?sslmode=verify-full'
python -m tia.worker
```

**Production checklist**

1. `TIA_AUTH_REQUIRED=true` and `TIA_PUBLIC_URL`. The server refuses to listen on a non-loopback address without authentication unless `TIA_INSECURE_NO_AUTH=true`.
2. Terminate TLS in front of TIA (or set `TIA_TLS_CERTFILE`/`TIA_TLS_KEYFILE`); HSTS is sent on https. SAML requires an https public URL.
3. `TIA_AUDIT_KEY`: a secret held outside the database makes the audit hash chain tamper-evident even against someone who can edit rows.
4. `TIA_MASTER_KEY` (or Vault Transit) if tenants will store secrets (identity-provider client secrets, a GitHub token).
5. `TIA_METRICS_TOKEN` if `/metrics` is scraped from another machine (otherwise it answers only on this machine).
6. Rate limiting: with authentication on, TIA limits requests per principal (`TIA_RATE_LIMIT_PER_MINUTE`, default 600), per tenant (`TIA_RATE_LIMIT_TENANT_PER_MINUTE`, 6000) and per client address for unauthenticated and failed-authentication requests (`TIA_RATE_LIMIT_ANON_PER_MINUTE`, 120), answering 429 with Retry-After; starting an analysis or pushing evidence costs 10. Limits are per API replica: set `TIA_RATE_LIMIT_REPLICAS` to the replica count. `TIA_RATE_LIMIT=false` turns it off, `true` forces it on. Behind a gateway set `TIA_TRUST_PROXY=true` so the client address comes from `X-Forwarded-For`. Keep a WAF and a global rate limit at the gateway as well (`deploy/terraform/azure`).
7. Several API instances can run behind a load balancer: sessions and queued work live in PostgreSQL, so any instance can serve any request.

The **default tenant** (`TIA_TENANT_ID`) serves requests that carry no credential: the web page shell, health checks and, when no GitHub App is configured, the GitHub webhook.
With a GitHub App, each webhook is processed for the tenant that owns its installation (section 9).

Every secret variable accepts a literal (development only), a file reference `file:/path`, a Vault reference `vault:mount/path#key`, or the `NAME_FILE=/path` form.

## 6. Signing in: identity providers, users, roles, tokens

### Roles

| Role | May |
|---|---|
| `viewer` | read reports, graph, evidence, repositories, jobs, configuration |
| `engineer` | viewer, plus run/reproduce/cancel analyses, publish to a PR, register/sync/upload repositories, rescan, push evidence (CI results, coverage, telemetry, deployments), record owner approvals, attach to a change record, decide Knowledge Fabric review items (`kf_review`) |
| `release_manager` | engineer, plus change the tenant configuration (including Knowledge Fabric product mappings and review decisions that add an alias) and refresh the repository-access mirror |
| `auditor` | viewer, plus read the audit log and verify its chain (cannot run analyses) |
| `administrator` | everything, plus identity providers, users, tokens, sessions, repository access, GitHub installations, deleting repositories |

Roles are additive. They come from the identity provider's groups through the provider's `role_map`, unless an administrator assigns roles to a person
(then the assignment wins; changing or removing roles, or disabling a person, ends their sessions at once). `default_role` may never be `administrator`.

### First identity provider (bootstrap)

The first provider is created from the command line, because the API needs a signed-in administrator. Put the settings in a file:

<!-- check: idp-oidc -->
```json
{
  "name": "corp",
  "protocol": "oidc",
  "config": {
    "issuer": "https://login.example.com/realms/acme",
    "audience": "tia-client-id",
    "groups_claim": "groups",
    "scm_login_claims": {"github": "preferred_username"},
    "role_map": {
      "tia-admins": "administrator",
      "tia-engineers": "engineer",
      "tia-release": "release_manager",
      "tia-audit": "auditor"
    },
    "default_role": "viewer"
  }
}
```

```
export TIA_ALLOW_PRIVATE_IDP_HOSTS=            # leave unset in production: provider URLs must be https on public addresses
python -m tia.tenants idp-set acme-bank --file idp.json --actor terraform
python -m tia.tenants idp-list acme-bank
```

* `issuer` + `audience` (the OAuth client id) must be unique across all tenants: they route a bearer token to its tenant.
* Discovery (`<issuer>/.well-known/openid-configuration`) is used unless you give `authorization_endpoint`, `token_endpoint` and `jwks_uri`.
* A confidential client's secret is **never** put in this file. Create the provider through the API with `client_secret` (it is stored encrypted) or store the secret yourself and reference it by name in `client_secret_ref`.
* Every problem in a configuration is listed at once, with "did you mean" hints. Unknown settings and secret-looking keys are refused.
* `scm_login_claims` says which claim holds the person's GitHub login; it links them to the repositories they may read (section 8).
* Redirect URI to register at the provider: `<TIA_PUBLIC_URL>/auth/callback`.

SAML 2.0 is configured the same way with `"protocol": "saml"`. Register the service provider metadata (`<TIA_PUBLIC_URL>/auth/saml/metadata`; ACS URL `<TIA_PUBLIC_URL>/auth/saml/acs`)
at the identity provider. The assertion **must be signed** by one of the certificates you list (list two during a rotation); unsigned or SHA-1-signed assertions,
encrypted assertions and IdP-initiated responses are refused.

<!-- check: idp-saml -->
```json
{
  "name": "corp-saml",
  "protocol": "saml",
  "config": {
    "entity_id": "https://idp.example.com/metadata",
    "sso_url": "https://idp.example.com/sso",
    "certificates": ["-----BEGIN CERTIFICATE-----\nMIIB...the identity provider's signing certificate...\n-----END CERTIFICATE-----"],
    "email_attribute": "email",
    "name_attribute": "displayName",
    "groups_attribute": "groups",
    "role_map": {"tia-admins": "administrator", "tia-engineers": "engineer"}
  }
}
```

After the first administrator has signed in, use the web interface (section 6 "Administration") or the `/api/v1/admin` endpoints (see the [API reference](API.md#administration-apiv1admin)) for everything else.

### Service-account tokens

For CI and scripts. Created by an administrator (UI, `POST /api/v1/admin/tokens`, or the CLI), shown **once**, only a hash is stored:

```
python -m tia.tenants token-create acme-bank --name ci-bot --roles engineer --repos payments-service,orders-service --days 90
python -m tia.tenants token-list acme-bank
python -m tia.tenants token-revoke acme-bank <token id>
```

A token has roles and either `"*"` (every repository) or a list of repository names. It cannot be an administrator (least privilege); for a break-glass token an
operator can add `--allow-administrator` on the command line. Use it as `Authorization: Bearer tia_...`.

### Sessions

Browser sessions last 8 hours and expire after 30 minutes idle (`TIA_SESSION_TTL_S`, `TIA_SESSION_IDLE_S`). Administrators can list and revoke sessions.
A session cookie is `HttpOnly`, `SameSite=Lax` and `Secure` on https; every state-changing call also needs the CSRF value the page gets from `/auth/me`.

## 7. Tenant configuration

Per-tenant behaviour is configured as JSON. Every save is a new immutable version (`GET /api/v1/tenant/config/versions`), identical saves are no-ops,
any version can be restored (as a new version), and reports record which configuration produced them. Needs `release_manager` or `administrator`.

<!-- check: tenant-config -->
```json
{
  "limits": {"max_depth": 6, "max_results": 200, "time_budget_seconds": 60, "max_concurrent_jobs": 2},
  "paths": {"strip_prefixes": ["/api/gateway"], "exclude_patterns": ["vendor/**", "*.min.js"]},
  "tests": {"naming_convention": true},
  "severity": {"overrides": {"SEV-BREAKING-CRITICAL": "high"}, "inferred_cap": "medium", "stale_cap": "low"},
  "materiality": {"severities": ["high", "critical"], "breaking_on_path": true},
  "criticality": {"payments-service": "critical"},
  "comments": {"audience": "target"}
}
```

* `limits`: by default there are none (`0`): an analysis follows the whole impact of a change, whatever the size of the repository (section 18j).
  A limit the organisation sets is a **ceiling**: a caller may ask for a smaller one, never a larger one, and an analysis that reaches it is `partial`
  and names the limit it reached. `max_concurrent_jobs` can only lower the worker's per-tenant cap.
* `paths.strip_prefixes` lists URL prefixes that are not part of a service's own routes (an API gateway, or **servlet context paths set in external configuration**).
  A front end that calls `/knowledge/jobs` through a gateway in front of a service routed at `/jobs` needs `/knowledge` here; list the longer
  prefix first when one extends another (`["/knowledge/foundry", "/knowledge"]`).
  TIA does not read context paths from configuration files: if a Feign or WebClient call says `/accounts/{name}` while the controller maps `/{name}`, list `/accounts` here.
* `paths.exclude_patterns` (up to 100 globs) are files TIA does not analyse at all: vendored code, generated or minified files. `*` stays within one folder, `**` crosses folders,
  and a pattern without a folder also matches the file name anywhere (`*.min.js`). Other characters are literal. Excluding files only shrinks what is analysed: anything defined in an
  excluded file is invisible, so a change to it reaches nothing. Every report records the patterns it ran with, and a different list is a different cache entry.
* A severity override never hides anything: the finding keeps its rule id and records the override.
* `comments.audience`: `target` (the default) names only the pull request's own repository in its comment; `readers` also names repositories that every reader of the pull request is provably allowed to read
  (needs the repository-access mirror); `all` shows everything (with authentication on it is treated as `readers`).
* Validate before saving: `POST /api/v1/tenant/config/validate`, or the **Validate** button.
* `compatibility.rules` (rule id -> `breaking` | `compatible`) changes how a contract change is classified: REST rules `request_enum_value_removed`,
  `response_enum_value_added`, `request_constraint_tightened`, `request_param_required`, `response_shape_changed`, `success_status_changed`,
  `auth_added`, `auth_changed`, `auth_removed`; event rules `event_field_removed`, `event_field_type_changed`, `event_enum_value_added`,
  `event_enum_value_removed`, `event_field_added`, `event_required_field_added`, `event_schema_removed`, `event_topic_no_longer_produced`.
* `ownership` (service -> team) and `criticality` can be filled from a service catalog: `POST /api/v1/registry/import?format=backstage|csv|json`
  (a Backstage `catalog-info.yaml`, a CSV `service,owner,criticality`, or JSON). It saves a new configuration version. A repository's own `catalog-info.yaml`
  is also read as a fallback for its `tia-services.yaml`.
* `policies` holds the release policy (section 16) and `itsm` the change-management integration (section 17).
* `chat.llm` (`true` | `false`, default `false`) lets Ask TIA use the language-model gateway the operator configured (section 18f). Without an
  operator gateway it changes nothing; when it is `false` the setting is left out of the saved configuration, so it never changes an identity.
* `chat.vocabulary` (word -> word of the code, at most 500) teaches Ask TIA the organisation's own words: `{"terminate": "cancel"}`. It is
  usually filled from the list of words people asked that matched nothing (section 18f).
* `scan.schedule_minutes` (default 1440, minimum 15, `null` = off): how often every remote repository is checked for new commits on its
  tracked branch (section 18g). Like `chat`, it is saved only when it differs from the default.

From the command line: `python -m tia.tenants config-show acme-bank` and `python -m tia.tenants config-set acme-bank --file config.json --comment "why" --actor terraform`.

## 8. Repository access

Who may read which repository is decided per repository (`GET /api/v1/admin/repo-access`):

| Mode | Readers | Default for |
|---|---|---|
| `scm` | the people the source-code host lists (collaborators, teams, organisation members; Azure DevOps: its Git repository permissions), matched by the login on their profile for that host | repositories hosted on GitHub, GitLab, Bitbucket, Azure DevOps |
| `restricted` | people explicitly granted by an administrator | - |
| `tenant` | every member of the tenant | uploads and local paths |

* The host's list is **mirrored**: `POST /api/v1/admin/repo-access/sync` (needs `release_manager`, or `administrator`; the token needs push access to list collaborators). Run it on a schedule with a
  `release_manager` service token, e.g. hourly from cron. A mirror older than `TIA_ACCESS_MAX_AGE_S` (default 3600 seconds) **grants nothing**, so a failing sync fails closed.
* A person with no GitHub login on their profile sees no `scm` repository. Set the login from a claim (`scm_login_claims`) or by hand in the people table.
* A repository a person may not read answers `404`; reports are redacted for them and say how many findings were omitted.
* Administrators are **not** exempt: they can change modes and grants (audited) but see nothing they are not allowed to read.

## 9. GitHub

**With a GitHub App (recommended)**

1. Create a GitHub App with a webhook (URL `<TIA_PUBLIC_URL>/api/v1/webhooks/github`, a secret, event *Pull request*) and repository permissions Contents: read, Pull requests: write, Checks: write, Metadata: read.
   Quicker: `python tools/github_app.py manifest --url <TIA_PUBLIC_URL> --org <org> --out register.html`, open the page, confirm on GitHub, then
   `python tools/github_app.py convert --code <code from the redirect> --out <secure folder>` writes the App id, key and secrets to files.
   To mirror repository access, GitHub requires more (listing collaborators needs push or administration rights); the sync reports exactly what GitHub refuses.
2. Give TIA the App: `TIA_GITHUB_APP_ID`, `TIA_GITHUB_APP_PRIVATE_KEY` (a secret reference to the PEM), `TIA_GITHUB_WEBHOOK_SECRET`; for self-service linking also `TIA_GITHUB_APP_CLIENT_ID` and `TIA_GITHUB_APP_CLIENT_SECRET`.
3. Link each customer's installation to its tenant, either as the operator: `python -m tia.tenants map-installation acme-bank github <installation id> --account acme`,
   (list them with `python -m tia.tenants installations acme-bank`, release one with `python -m tia.tenants unmap-installation acme-bank github <installation id>`),
   or as the tenant's administrator through `POST /api/v1/admin/github/installations` with GitHub's user-authorisation `code` (proof that they can see the installation: knowing an id is not enough).
4. Register repositories: **Discover** with `provider: "github-app"` lists and ingests the repositories the customer gave the installation.

Each webhook is then processed for the tenant that owns its installation; installation tokens (1 hour) are used for clone/fetch, the comment and a real check run.
If an installation is removed or suspended, or a repository is outside it, the API answers `424` and the job fails permanently with that reason.

**Interim: a personal token** (`TIA_GITHUB_TOKEN`, or a tenant's stored `github/token`) with `TIA_GITHUB_WEBHOOK_SECRET`. Comments work; check runs need an App token and are skipped.

Comments are **advisory**: they are one comment per pull request, updated in place, and never block a merge. The check run always concludes `neutral`.

**Azure DevOps** (cloud or Azure DevOps Server)

1. In the project's *Service hooks*, add a *Web Hooks* subscription for **Pull request created** and another for **Pull request updated**, URL `<TIA_PUBLIC_URL>/api/v1/webhooks/ado`,
   with basic-authentication user name and password; give TIA the same values in `TIA_ADO_HOOK_USERNAME` / `TIA_ADO_HOOK_PASSWORD`.
2. A personal access token with *Code: read* and *Pull request threads: read & write* in `TIA_ADO_TOKEN` (or each tenant's stored secret `ado/token`). Azure DevOps Server: `TIA_ADO_API_URL`.
   The token is only ever sent to `dev.azure.com`, `*.visualstudio.com` or that configured host.
3. Register the repositories (Git URL, or **Discover** with provider `ado`). Events of an organisation that the operator mapped with
   `python -m tia.tenants map-installation <tenant> ado <collection id>` go to that tenant. Once **any** organisation is mapped, an event from an unmapped one
   is ignored (answered 202 with the reason), never routed to the default tenant; with no mapping at all (a single-tenant install) events go to the default tenant.
4. **Access mirror.** `POST /api/v1/admin/repo-access/sync` reads the *Git Repositories* permissions of each repository: the access control lists at all-repositories,
   project and repository level (the most specific explicit setting wins; a deny beats an allow), with groups expanded to their users. Read = `pull`,
   Contribute = `push`, Manage permissions = `admin`. For the mirror the token also needs *Identity: Read* and *Security: Manage* (Azure DevOps puts reading
   access control lists under that scope; TIA only reads them, and this has not been checked against a real organisation). People are matched by
   their Azure DevOps account (user principal name or e-mail): add `"ado": "<claim>"` to `scm_login_claims` (usually `upn` or `email`).

Each pull request gets **one comment thread**, updated in place and created *closed* so a "resolve all comments" policy is never blocked, and a pull-request **status**
(`tia/impact-analysis`) whose state is always `notApplicable`: advisory, never a gate. Azure DevOps repositories are governed by the mirror (`scm`) like GitHub ones.

**Knowledge Fabric V2.5 agents** can read finished reports through `POST /query/tia`; see [the adapter page](KF-ADAPTER.md).

## 10. Secrets and encryption

* In transit: the database connection must use TLS off-machine; outbound calls that carry credentials (GitHub, Vault) must be https unless the host is this machine.
* At rest, tenant secrets (an identity provider's client secret, a GitHub token) are encrypted with AES-256-GCM under a per-tenant key, which is itself wrapped by a key-encryption key
  held **outside** the database: `TIA_MASTER_KEY` (+ `TIA_MASTER_KEY_ID`; keep the old one in `TIA_MASTER_KEY_PREVIOUS` while rotating), or Vault Transit (`TIA_KEK_PROVIDER=vault-transit`, `VAULT_ADDR`, `VAULT_TOKEN`/`VAULT_TOKEN_FILE`, `TIA_KEK_TRANSIT_KEY`).
  Deleting a tenant's keys (offboarding does) makes every copy of its secrets, backups included, unreadable.
* Manage them with `python -m tia.secretstore` (values are read from standard input, never from arguments).
* Credentials that appear in source code, SQL, logs, audit records, job errors or reports are detected and withheld; a report says how many were withheld.

## 11. Observability

| Endpoint | Meaning |
|---|---|
| `GET /healthz` | liveness: the process is serving |
| `GET /readyz` | readiness of the platform: database, schema version, workspace, queue consumers (not about analysis results) |
| `GET /metrics` | Prometheus text; needs `TIA_METRICS_TOKEN` (bearer) when scraped from another machine |

Logs are JSON lines on stderr (`TIA_LOG_FORMAT=json|text`, `TIA_LOG_LEVEL`); every request carries `X-Request-ID`, and W3C trace context is accepted and propagated through the queue into the worker.
`TIA_OTLP_ENDPOINT` (with `TIA_OTLP_HEADERS`, `TIA_TRACE_SAMPLE`) exports traces as OTLP/HTTP. The worker serves the same probes on `TIA_WORKER_METRICS_PORT`.
No dashboards or alert rules are shipped.

## 12. Operations

* **Upgrade:** stop the worker, run `python -m tia.migrate`, start the server and worker. A new extractor version invalidates cached evidence for that language automatically.
* **Backup:** back up PostgreSQL with your usual tooling: it holds everything TIA keeps, cards included. TIA keeps **no repository code**
  (section 18h): the workspace (`TIA_WORKSPACE`) only stages uploads while they arrive, and scan workspaces (`TIA_SCAN_DIR`) exist only while
  one scan runs. Do not back up either; put `TIA_SCAN_DIR` on a local, non-shared disk (an `emptyDir` in Kubernetes).
* **Audit:** `GET /api/v1/audit` (auditor/administrator) and `GET /api/v1/audit/verify`. Entries are hash-chained; with `TIA_AUDIT_KEY` the chain is also keyed. Every authenticated action records who did it.
* **Capacity:** `TIA_DEFAULT_STORAGE_QUOTA_BYTES`, per-tenant quotas, `TIA_MAX_UPLOAD_BYTES` (default 2 GiB), `TIA_MAX_UPLOAD_FILES`, `TIA_ALLOW_UPLOADS`, the tenant's `limits`.

## 13. Troubleshooting

| Symptom | Likely cause |
|---|---|
| Every call answers `401 authentication_required` | no credential sent, or `TIA_AUTH_REQUIRED=true` and the page was opened without signing in |
| Sign-in page says "No sign-in method is available" | wrong organisation name, tenant suspended, or no enabled identity provider |
| Sign-in fails with `idp_unreachable` / `idp_misconfigured` | provider URL not https or not on a public address, discovery issuer differs from `issuer`, or a client secret is missing from the secret store |
| SAML sign-in says it needs an https public URL | `TIA_PUBLIC_URL` is http |
| `403 no_role` after a successful sign-in | none of the person's groups is in `role_map` and there is no `default_role` |
| A person sees no repositories | no GitHub login on their profile, the mirror was never synced or is older than `TIA_ACCESS_MAX_AGE_S`, or they are not listed on GitHub |
| `424` on sync/publish | the GitHub App installation was removed or suspended, or does not cover that repository |
| An analysis comes back `partial` or `complete_with_gaps` | read the report's **unknowns**: unparseable files, unreachable repositories, unsupported clients; they say what is missing |
| Cross-service calls are not linked | a context path or gateway prefix is missing from `paths.strip_prefixes` |
| `/readyz` is not ready | database unreachable, migrations not applied, workspace not writable, or no worker heartbeat |

## 14. What TIA does not do

* No WAF and no account lockout (use the gateway; `deploy/terraform/azure` puts Front Door's WAF in front). Rate limiting is per API replica, not global.
* The Azure DevOps connector, including its permission mirror, has only been tested against a stand-in of the Azure DevOps REST API.
* Group changes at the identity provider reach a signed-in person at their next sign-in; an administrator's edits reach bearer-token users within 30 seconds.
* It never queries CI, telemetry or deployment systems during an analysis: evidence is pushed to TIA first (section 15).
* Events are analysed for Kafka only (code and declarations); other messaging is reported as an unknown.
* The ServiceNow integration and the MCP server are tested against stand-ins only; real identity-provider, GitHub App and ServiceNow interoperability is untested.
* Scans fetch by commit id with partial clone (`--filter=blob:none`); this is tested against git's own server only. A host that refuses
  partial clone still works (everything of the commit is fetched, then deleted); a host that refuses fetching by commit id falls back to refs.

## 15. Evidence: CI results, coverage, runtime, deployments

Evidence is **pushed** to TIA (from a CI step, a telemetry export or a deployment pipeline) and kept per tenant; an analysis reads what is held and records
which records it used, so a reproduction gives the same result. Use a service token with the `engineer` role.

| Endpoint | Body |
|---|---|
| `POST /api/v1/evidence/test-results?repo=R&revision=SHA&build_id=B&environment=E` | JUnit XML (`format=junit`, default) or JSON (`format=json`: pytest-json-report, or `[{name, classname, result}]`) |
| `POST /api/v1/evidence/coverage?repo=R&revision=SHA` | Cobertura XML, JaCoCo XML, or coverage.py JSON (`coverage json --show-contexts` also says which test executed each line) |
| `POST /api/v1/evidence/runtime?format=otlp` | OpenTelemetry traces as OTLP/JSON (or `format=edges`: `[{from_service, to_service, method, path, environment, from_ts, to_ts, count}]`) |
| `POST /api/v1/evidence/deployments` | `[{repo or service, environment, revision, artifact, deployed_at, rollback}]`; `rollback: true` marks an explicit rollback (a return to an earlier revision is recognised anyway) |
| `POST /api/v1/evidence/builds` | `[{repo or service, revision, build_id, pipeline, status: succeeded / failed / cancelled / running, artifacts: [{name, version, digest}], finished_at, url}]` |
| `POST /api/v1/incidents` | an incident; with `error` (its error text) it carries a **failure signature**, and test failures with the same signature are linked to it |

A deployment whose `artifact` names a built artifact (`name`, `name:version`, `name@version` or the digest) is linked to that build in the report, and flagged when
the build was of another revision. Failure signatures group test failures across the ingested runs by their first message line with ids, numbers, values and paths
removed; the report says whether a failure already happened on the base revision. Bodies are capped at 25 MB; XML with a DOCTYPE is refused. `GET /api/v1/evidence?kind=...` lists records, `DELETE /api/v1/evidence/{rid}` removes one,
`GET /api/v1/environments` shows what runs where.

## 16. Release policy

`policies` in the tenant configuration (section 7):

```json
{"policies": {"mode": "enforcing", "rules": [
  {"id": "no-breaking-critical", "type": "no_breaking_change", "applies_to": {"criticality": ["critical"]}},
  {"id": "tests-pass", "type": "tests_passed", "params": {"max_priority": 2}},
  {"id": "owners", "type": "owner_approval", "mandatory": false}]}}
```

Rule types: `no_breaking_change`, `tests_passed`, `contract_validated`, `owner_approval`, `no_unresolved_dependencies`, `analysis_complete`, `production_evidence`.
Each yields `pass`, `fail`, `not_evaluated` (a data source is missing: never a pass) or `requires_review`.

* `advisory` (the default) never blocks: the GitHub check is `neutral` and the Azure DevOps status `notApplicable`.
* `enforcing`: a failed **mandatory** rule makes the check `failure` (Azure DevOps `failed`); `not_evaluated` or `requires_review` on a mandatory rule gives
  `action_required` (`pending`). Whether that blocks a merge is decided by **your** branch protection: TIA never changes it.

Owners approve with `POST /api/v1/impact-analyses/{aid}/approvals`; `GET /api/v1/impact-analyses/{aid}/policy` re-evaluates with the approvals recorded since.

## 17. ServiceNow change records

Set `"itsm": {"provider": "servicenow", "instance_url": "https://acme.service-now.com"}` and store the credentials as tenant secrets
`itsm/servicenow/username` and `itsm/servicenow/password` (or `itsm/servicenow/token`). `POST /api/v1/impact-analyses/{aid}/change-record` attaches the
report summary to the analysis's change record (or the one given). It reads the record and adds ONE attachment per analysis; it never creates,
updates, approves or transitions a change record. The account needs read access to `change_request` and the right to add attachments.
`TIA_ALLOW_PRIVATE_ITSM_HOSTS` lets it reach a private address (laboratories only).

## 18. MCP for coding assistants

`POST /mcp` is a read-only Model Context Protocol server (streamable HTTP). Configure the assistant with the URL `https://<tia>/mcp` and a `viewer` service token.
Tools: `get_impact_report`, `find_impact_report`, `get_test_scope`, `get_policy_outcome`. There is no write tool. The assistant sees only what the token may read.

## 18f. Ask TIA (chat)

`POST /api/v1/chat` (and the "Ask TIA" panel of the web UI) answers a question in plain words from the views a person may already read:
who uses a component, what it depends on, which tests exercise it, what one test covers, the flow of an entry point, technical coverage, the
most shared components, or a change named exactly (pull request, commit, issue key). Permission `read`; one question costs 5 rate-limit
tokens. By default it uses **no language model**: phrase rules, a name index and TIA's own views answer it, and every answer says how the
question was read.

A language model can help (reading a question no phrase rule recognised, suggesting names when none matched, wording the summary) only
when **both** of these are set:

1. the operator sets `TIA_CHAT_LLM_URL` (an OpenAI-compatible API base, for example `https://llm-gateway.internal/v1`) and
   `TIA_CHAT_LLM_MODEL` on the API, with `TIA_CHAT_LLM_KEY` (or `TIA_CHAT_LLM_KEY_FILE`) when the gateway needs a key. https is required;
   `TIA_CHAT_LLM_ALLOW_PRIVATE=true` allows plain http to a private address inside your network. There is no default gateway;
2. the organisation switches it on in its configuration: `"chat": {"llm": true}` (`config_write`, versioned like every setting).

`GET /api/v1/chat/status` shows `available` (1), `enabled` (2) and `active` (both). Rules come first: the model is asked only when no phrase
rule read the question. It may then (a) read the question, (b) suggest names, (c) propose a **plan** with TIA's tools (`graph_query`,
`flow`, `coverage`, `shared_components`, `change`, with filters), which TIA runs with its own permission checks, and (d) write the final
summary of **every** response (single answers, several-part answers, pages, "not understood" replies) for the question as asked; a summary
that names something written like code, or uses a number, absent from TIA's findings is refused (`ungrounded`).
Every row of an answer comes from TIA; a worded summary that names something TIA did not return is dropped ("ungrounded"). The gateway
needs OpenAI-compatible tool calling for (c); without it the plan step reports `unusable` and the rules answer. What is sent: the question,
the conversation's last six questions with TIA's one-line answers, and a catalogue of up to 100 names, types, files and line numbers from the
asking person's own readable index; never source code or evidence. Run a model inside your own network (for example behind
`TIA_CHAT_LLM_ALLOW_PRIVATE=true`) if nothing may leave it. The calls go through the same outbound guard as other connectors (no redirects, a
size cap, a 20-second deadline) and are refused under air gap unless the gateway host is in `TIA_AIRGAP_ALLOWED_HOSTS`. A failure falls back
to the rules. Each question that used the model writes the audit event `chat_llm_used` (model, gateway host, purposes, outcomes and
characters sent; the question only as its SHA-256 and length). An unusable reply records why (`not_json`, `missing_fields`, `empty`,
`bad_plan`, `ungrounded`), never the reply itself. Metrics: `tia_chat_questions_total`, `tia_chat_llm_calls_total`.

**Conversations.** Each answer belongs to a conversation of the person who asked (`GET /api/v1/chat/conversations`, one with
`GET /api/v1/chat/conversations/{cid}`, `DELETE` to forget it now). Its rows are kept so that *show me the rest*, *the second one* and the
CSV export (`GET /api/v1/chat/conversations/{cid}/turns/{seq}/rows.csv`) never query the graph again; every page is filtered again through
the reader's current access. Conversations are deleted `retention.chat_days` after their last question (default 30, even when retention is
not configured; the API also removes them as it reads).

**Vocabulary without a model.** `GET /api/v1/chat/unread-words` (`config_write`) lists the words of questions that matched nothing in the
code, the most asked first (words and counts only, never a question). `POST /api/v1/chat/vocabulary` with `{"word": "payout", "means":
"payments"}` adds the organisation's word (a new configuration version, `chat.vocabulary`); `"means": null` removes it.

## 18i. The retriever: one answer format for every question

`POST /api/v1/ask` (the "Ask TIA" panel, the MCP tool `ask_tia`, `tia ask "..."` and `TiaClient.ask`) answers questions in plain words in
one format, `tia.answer/1` (schema: `GET /api/v1/ask/schema`; intents: `GET /api/v1/ask/intents`; design: docs/plans/RETRIEVER-PLAN.md):

* **Several questions in one message.** Up to 4 questions as written and 8 parts: "does PR 12 change Payment, and which tests should I run
  for it?" gives a yes/no part and a test list. "Those" and "its" refer to the part before.
* **Code, one change, several changes, services.** Everything Ask TIA answered, plus: how A reaches B, who owns X, who reads a table, who
  publishes a topic, how to call an endpoint, the endpoints of a service, the OpenAPI check, what a pull request changes, adds, breaks or
  reaches, why X is affected, its risk and analysis status, whether two pull requests overlap or conflict, the tests for several, which open
  pull requests touch a service, and how two services are connected (HTTP, gRPC, events, shared tables, direct calls).
* **Each part says** how it was read (intent, the words that decided it, its targets), its status, its shape (list, count, yes_no,
  describe, explain, compare, plan, status), what TIA could not check and where each row came from.
* **Live pull requests.** A pull request still being analysed is waited for up to `TIA_ASK_WAIT_MS`, then answered `analysis_pending` with
  `retry_after_s`; a failed analysis says why; a newer push than the analysed head is said; a pull request TIA has not seen is `not_tracked`.
  A number several repositories share is asked back (`needs_choice`; send `choice`).
* **Permissions.** Every read is one of TIA's routes for the caller, so repository visibility and report redaction apply; the routes need
  `read`. Conversations are kept in the same tables, with the same retention, as Ask TIA's.
* **Always HTTP 200** for a question TIA could read: clients act on `status`. Rules by default; where the organisation allowed the
  operator's language model (the same switch as Ask TIA), the model only summarises TIA's answer, marked in `assisted`
  (`summary_rules` keeps TIA's own summary, the parts keep theirs). The rules read every question and the named queries supply every
  row: the model is never asked what a question means and never supplies a row. Its summary is shown only if it is a sentence, every number and
  every name in it is in TIA's answer, it keeps TIA's counts, adds no "every", "all" or "only" TIA did not say, and says TIA found
  nothing exactly when TIA found nothing; otherwise TIA's own summary is shown. Before
  switching the model on for an organisation, measure it on the scored question set: run
  `tests/test_retriever_gold.py::test_phase8_the_organisations_model_is_measured_on_the_question_set` with the test-only settings
  TIA_TEST_LLM_URL and TIA_TEST_LLM_MODEL (and TIA_TEST_LLM_KEY) pointing at the gateway; `TIA_WRITE_BASELINE=1` writes the result to
  `docs/RETRIEVER-MODEL.md`, whose gate says enable only if no answer gets worse and every summary shown is grounded.
* **Follow-ups across turns.** "same for X", "what about X", "and PR 11?", "its tests", "who owns those?" and "how many are there?" are
  read against the previous answer of the conversation; each part says how it was read. Parts that depend on no other part run side by side
  within `TIA_ASK_BUDGET_MS`.
* **Untracked and draft pull requests.** A pull request TIA has not seen is offered for analysis (an ask-back option) to a caller with the
  `analyze` permission, never analysed on its own (decision D6). Drafts are analysed and marked, and listed only when asked for (D9).
* **History.** With the graph store, "what changed in the landscape since version 3 / last week" and "what did X depend on a week ago"
  read the kept landscape versions (`TIA_GRAPH_KEEP_VERSIONS`).

## 18k. The graph store on Neo4j

Neo4j is TIA's graph store for retrieval (design: docs/plans/RETRIEVER-PLAN.md sections 4 to 6). PostgreSQL stays the operational store
and the source Neo4j is rebuilt from (per-file facts, reports, heads, jobs, access, audit).

* **What is written.** Each landscape version, as a delta: a component is one node for its whole life with an alive interval
  (`from_seq`, `to_seq`); a version becomes readable only after its counts are verified, in one flip; a write that dies is undone by the
  next one; versions beyond `TIA_GRAPH_KEEP_VERSIONS` (current and previous by default) are pruned. Every pull request's newest analysis is
  written next to it as an overlay (`TiaChange` and `CHANGES`, `ADDS`, `REACHES`, `RECOMMENDS`, `AFFECTS_SERVICE`), replaced whole by the
  next analysis, with its live state (queued, running, failed, merged, closed); merged and closed ones stay `TIA_CHANGE_RETENTION_DAYS`
  (30). Reached functions are capped at `TIA_CHANGE_REACH_MAX` (5,000; the report keeps them all).
* **Who answers.** `TIA_GRAPH_BACKEND`: `neo4j` (the default when `NEO4J_URI` is set) answers graph questions, the endpoint card's graph
  part, statistics, shared components and the retriever from Neo4j through named queries (Q1 to Q23, read-only, with timeouts and the
  caller's repositories). `shadow` answers from memory and audits every difference (`graph_shadow_difference`). `postgres` does not read
  Neo4j. While Neo4j is unreachable or behind PostgreSQL's head, answers come from the in-memory engine and say why (`graph_store` in
  each answer's freshness; decision D4); with `TIA_GRAPH_FALLBACK=closed` they are refused with 503 instead.
* **Live pull requests without a webhook.** A `pr_poll` job lists open pull requests of every remote repository every
  `TIA_PR_POLL_SECONDS` (120) through GitHub, GitLab, Bitbucket or Azure DevOps (`TIA_PR_POLL=off` stops it); repositories that sent a
  webhook within `TIA_PR_POLL_WEBHOOK_QUIET_S` are left to their events. A head seen by a webhook and by the poller is analysed once.
  Polled analyses publish nothing to the pull request unless `TIA_PR_POLL_PUBLISH=on`. Merge commits are recorded from all four hosts'
  webhooks and from the poller; a merged change is linked to the landscape version that contains its merge commit.
* **Queue priorities.** Pull-request analyses and overlay jobs run before landscape work, which runs before baseline scans and rebuilds.
* **Operations.** `GET /api/v1/graph/store` (state, head against PostgreSQL's, query latency), `GET /api/v1/graph/store/versions`
  (kept versions and what changed between two), `GET /api/v1/graph/store/parity` (every landscape query against the in-memory engine,
  row for row), `POST /api/v1/graph/store/rebuild` (the whole graph from PostgreSQL alone, overlays included), `POST
  /api/v1/graph/store/backfill` (overlays for open pull requests analysed before the store); the CLI has `tia graph status|parity|rebuild`.
* **Analysis on a subgraph.** With `TIA_ANALYSIS_SUBGRAPH=on`, an analysis whose graph is the landscape version Neo4j holds reads only
  the part a change reaches (plus its repository, every HTTP consumer link and the rules) instead of loading the whole graph.
* **Cost of a write.** A worker computes the next delta from the version it last wrote (up to `TIA_GRAPH_MANIFEST_MAX` elements) and
  verifies only what the version added and closed; after a failure, a version written elsewhere or elements removed outside TIA, it reads
  what Neo4j holds instead. Measurements: docs/NEO4J-SIZING.md.
* **Cache.** PostgreSQL's `graph_versions` keeps the newest `TIA_GRAPH_CACHE_KEEP` versions (20) and the heads; older ones are rebuilt
  from facts when asked for.
* **Access.** Neo4j does not apply TIA's per-repository visibility: TIA's queries do (rows of unreadable repositories are left out). Grant
  direct access to the database only to administrators.

## 18g. Keeping the graph current

Every answer is only as current as the graph. TIA keeps it current in three ways:

1. **Push events.** Subscribe the GitHub App (or repository webhook) to `push` as well as `pull_request`; GitLab `Push events`; Bitbucket
   `repo:push` (Cloud) or `repo:refs_changed` (Data Center); Azure DevOps `Code pushed` (`git.push`). The same receivers and secrets as for
   pull requests are used. A push to a registered repository's tracked branch (its default branch, or the branch chosen at registration)
   queues a `repo_sync` job 60 seconds later; a burst of pushes is one sync (the newest wins). Other branches and tags are ignored.
2. **A scheduled sweep.** Every `scan.schedule_minutes` (default daily) the worker asks each remote repository where its tracked branch is
   (`git ls-remote`, nothing is fetched) and syncs only those that moved. The worker re-creates the schedule within 10 minutes if it is ever
   lost.
3. **By hand.** `POST /api/v1/repositories/{name}/sync?async=true` and `POST /api/v1/graph/rescan?async=true` queue the work and answer with
   the job (follow `GET /api/v1/jobs/{job_id}`); without `async` they run in the request as before.

`GET /api/v1/freshness` (`read`) says per readable repository which commit the graph holds, how old that scan is, whether the branch moved on
since (a push or the sweep saw a newer commit), and which scans failed; Ask TIA, the graph view and the web report show its one-line summary.
Repositories that send events without being registered are listed by `GET /api/v1/repositories/discovered` and registered or ignored with
`POST /api/v1/repositories/discovered/decision` (`repo_write`); nothing is registered automatically. Metrics: `tia_repo_sync_total`,
`tia_graph_age_seconds`, `tia_discovered_repositories`.

## 18h. No stored code: scans, cards and the Code Scanner

TIA keeps **cards**, never code (docs/CARD-FORMAT.md lists every field). Code is read only during a scan, in one of two places:

* **A temporary workspace on a TIA server** (`TIA_SCAN_DIR`, default `<TIA_WORKSPACE>/.scan`). Registering a remote repository scans its
  default branch's head (the baseline); a push, a pull request or an analysis of a commit not seen yet scans just that commit. TIA fetches
  the file lists first and then only the files whose cards are missing, in one request; the workspace is deleted when the scan ends and the
  deletion is checked. A worker that died mid-scan leaves a directory the next worker start (or the 15-minute sweep) removes. Size the
  directory for the largest repository's code (each scan is one workspace; `deploy/helm` uses an `emptyDir` with `worker.scanDirSizeLimit`).
* **The TIA Code Scanner**, for organisations that allow no code reading at all: `python -m tia.scan` (image `deploy/Dockerfile.scanner`)
  runs in your own pipeline, reads the checkout there and sends only cards. Register the repository with `scanner: true` (web UI: section 1,
  "Code Scanner"), create a service token with the role `scanner` (add `viewer` for `--wait`), and run `baseline` once, `push` on the tracked
  branch and `pr --base origin/<target> --pr <n>` on pull requests (examples in `deploy/scanner-examples/`). Its environment: `TIA_URL`,
  `TIA_SCANNER_TOKEN`, and `TIA_CARD_KEY`, the key of the configuration fingerprints, which stays with you. `--print-cards FILE` writes
  exactly what would be sent and sends nothing, for your security team to read first. Cards are checked on arrival (schema, no unknown fields,
  capped lengths, the server's extractor version); a refused card refuses its batch.

Every scan writes a scan record (`GET /api/v1/scans`, `GET /api/v1/scans/{scan_id}`, CSV export, Administration > Scans): commit, trigger,
files read and reused, files not understood, cards made, and when the code was deleted. `GET /api/v1/jobs/{job_id}` carries the running
scan's progress (Received, Fetching, Reading, Understanding, Creating cards, Removing code, Analysing, Complete). `TIA_CARD_KEY` keys the
configuration fingerprints on the server too: set it to a long random secret held outside the database; changing it makes the next scans
fingerprint differently (configuration values then show as changed once).

**Upgrading an installation that kept clones:** `GET /api/v1/admin/stored-code` lists the clones and upload repositories still on disk;
`POST /api/v1/admin/remove-stored-code` (administrators) makes cards of each one's head and deletes them, then records
`stored_code_removed` in the audit log. Uploaded revisions older than the cards cannot be rescanned afterwards. `POST /api/v1/admin/cards/prune`
removes commit cards no longer needed (it keeps the newest tracked heads, open pull requests' heads and every commit an analysis refers to)
and the file cards no commit card refers to. Metrics: `tia_scans_total`, `tia_scan_seconds`.

## 18e. Knowledge Fabric bridge

Connects the tenant's software graph to its customer in Knowledge Fabric 2.5, so reports list the business test cases a change reaches. Full description: [KF-BRIDGE.md](KF-BRIDGE.md).

1. Point `NEO4J_URI`, `NEO4J_USER`, `NEO4J_PASSWORD` (and `NEO4J_DATABASE` if needed) of the API **and the worker** at Knowledge Fabric's Neo4j.
2. **The operator binds the tenant to its Knowledge Fabric customer** (one deployment's Neo4j holds several Knowledge Fabric customers, so a tenant can never choose its own):
   ```
   python -m tia.tenants kf-bind acme-bank "Pulse AI_Acme_<uuid>" [--kf-tenant <kf tenant id>]
   python -m tia.tenants kf-bindings                 # every binding; "unconfirmed" ones were copied from a configuration by migration 0024
   python -m tia.tenants kf-confirm acme-bank        # confirm a copied binding (the bridge stays off until then)
   python -m tia.tenants kf-unbind acme-bank
   ```
   `GET /api/v1/kf/customers` then lists the bound customer only; `knowledge_fabric.customer_id` and `kf_tenant_id` in the tenant configuration are ignored, and a change naming another customer is refused (422). Changing the binding removes every link TIA wrote to the earlier customer on the next run.
3. **Each repository is scanned under a Knowledge Fabric domain and product line**, chosen by a person exactly as in Knowledge Fabric's Ingestion Studio: `GET /api/v1/kf/scope-options` lists the customer's configured choices (from Knowledge Fabric's own ingestion-context endpoint, the list its Ingestion Studio shows, when `TIA_KF_INGESTION_URL` and `TIA_KF_INGESTION_TOKEN` are set on the API, `TIA_KF_INGESTION_ALLOW_PRIVATE=true` inside a private network; otherwise from its business tree in Neo4j). Give `kf_scope` (and `kf_nature`: `technology_artifacts` or `qe_assets`) when registering (`POST /api/v1/repositories`, or the select under the Git URL form), or set it later with `PUT /api/v1/repositories/{name}/kf-scope` (`config_write`, audited as `repository_kf_scope_changed`). A repository without a scope is scanned but **not linked** (gap `unscoped_repositories`); `knowledge_fabric.scope_required_at_registration: true` refuses registration without one. Code is linked only to Knowledge Fabric nodes ingested under the selected product line (`scope_match: product_line`, the default; `domain` also allows the rest of the domain, as guesses for review). TIA's nodes in Neo4j carry the same `customer_id`, `domain`, `ingestion_product_line_ids` and `document_nature` as Knowledge Fabric's own.
   **Existing tenants** (configured with `repository_products` before this): run `python -m tia.kfadmin scope-migrate acme-bank` (a dry run that reports what it would set and what it could not match), then `--apply`. `knowledge_fabric.scope_policy: legacy` keeps the older linking in every domain while moving; it is not for production use.
4. **In the web UI** (section 5c, tab *Connect & settings*, needs `config_write`): the options, aliases and turning off. Nothing needs typing as JSON.
5. **Or through the API**: `PATCH /api/v1/kf/settings` changes part of the setting (it needs every repository readable) (`{"set": {...}, "add_aliases": [...], "remove_aliases": [...], "expected_version": N, "comment": "..."}`; 409 when someone saved since version N, 422 with every problem). The keys of `knowledge_fabric`: `enabled: true`, `customer_id`, optionally `domains` (default `auto`: every domain of the customer; TIA itself has no business domain), `system_aliases` (service → System names), `link_name_matches`, `auto_relink`, `poll_minutes` (5-1440), `max_context_items` (10-500), `kf_tenant_id` (only when the customer has several tenant ids), `screen_aliases` and `data_aliases` (route, component, entity or table name → Knowledge Fabric FormCapture or DataEntity names), `propose_rules` and `link_issue_keys` (both on by default). An alias value written `id:<64-hex entity id>` names one Knowledge Fabric node exactly (it settles a name that matches two). `PUT /api/v1/tenant/config` still replaces the whole configuration.
6. `POST /api/v1/kf/relink` runs the first link (`?async=true` queues it); `GET /api/v1/kf/status` shows the state, `GET /api/v1/kf/gaps?suggest=true` what to fix with suggested names. Afterwards it relinks by itself when the graph or the setting changes and polls Knowledge Fabric every `poll_minutes`.
7. Review the proposed business-rule pairs and guessed links in the *Review* tab of section 5c (or the API); deciding needs `kf_review`.
8. **Turning off**: *Turn the bridge off* in the *Connect & settings* tab. By default it first removes TIA's links from Knowledge Fabric's graph (`DELETE /api/v1/kf/links`, `config_write`, audited as `kf_links_removed`); Knowledge Fabric's own nodes and TIA's mirror stay.
9. **Products** ([KF-BRIDGE.md section 11](KF-BRIDGE.md)): `GET /api/v1/kf/catalog` lists the customer's business tree (domain > product line > function > sub-function); map each repository with `PUT /api/v1/kf/products/{repository}` (or the *Products* panel in section 5c of the web UI, or `business_products` in the repository's `tia-services.yaml`). The setting keys are `repository_products` and `service_products`. A mapped repository's services are linked only inside the mapped domains, and reports say which products a change affects. Nothing is mapped automatically: suggestions wait in the review queue.
10. **Review** ([KF-BRIDGE.md section 12](KF-BRIDGE.md)): every bridge run puts the links it is not sure of in a queue (`GET /api/v1/kf/reviews`, section 5c of the web UI). Engineers decide them (`kf_review`); a decision that adds an alias or changes a product place also needs `config_write`. `review_policy: two_person` makes every positive decision wait for a second, different person. `GET /api/v1/kf/review-measures` (and the *Status* tab) shows open items by kind and age, the time to a decision, the share of confirmed links and the rejection rate of name matches; when most name matches are rejected, switch `link_name_matches` off.
11. **Knowledge Fabric's review screen** (optional, `review_inbox: tia_and_kf`): set `TIA_KF_REVIEW_URL` (Knowledge Fabric's ingestion service), `TIA_KF_REVIEW_TOKEN` (its service token) and `TIA_KF_REVIEW_WEBHOOK_SECRET` (the HMAC secret it signs callbacks to `POST /api/v1/webhooks/kf-review` with) on the API and the worker; `TIA_KF_REVIEW_ALLOW_PRIVATE=true` when it is inside a private network. Items of mapped services are sent on each bridge run and poll; `review_inbox_detail: minimal` (the default) sends names but no file paths. **Each tenant signs with its own secret**: `python -m tia.kfadmin review-secret acme-bank` prints it (derived from `TIA_KF_REVIEW_WEBHOOK_SECRET` and the tenant id; give it to the Knowledge Fabric team for that customer only). A callback is signed over `X-KF-Timestamp` + body, refused when more than 5 minutes off, applied once per `event_id`, must name the bound customer, and can decide only an item TIA sent; a decision made there counts as one approval at most under `two_person`. `TIA_KF_REVIEW_ACCEPT_SHARED_SECRET=true` (development only) also accepts the master secret. **Knowledge Fabric 2.5 does not have the routes this needs yet**: the contract is in [KF-BRIDGE.md section 12](KF-BRIDGE.md) and is tested only against a stand-in.

Operations:
- One bridge run per tenant at a time (a PostgreSQL advisory lock); a manual relink during a run answers 409. Workers renew job leases while they work. The poll is re-scheduled after any failure (backing off up to 4x `poll_minutes`), and the worker re-creates a missing poll chain every 10 minutes; finished bridge and poll jobs are purged after 30 days.
- A run that finds exactly what the previous one found records nothing new; the newest 50 runs and contexts are kept, plus every context an analysis pinned.
- Ask the Knowledge Fabric team to keep an index on `customer_id` for the content labels (System, TestCase, Requirement, UserStory, Process, Defect, Incident, FormCapture, DataEntity, Rule) and the business tree (DomainRoot, ProductLine, Function, SubFunction): the change check counts them every `poll_minutes`.

Security:
- **Knowledge Fabric's retriever does not filter its graph search by customer.** When several customers share one Knowledge Fabric database, agents querying Knowledge Fabric directly can see other customers' nodes. TIA's own queries always filter by customer. Use one database per customer, or have the retriever fixed, before sharing.
- The mirror and the bridge cover every repository of the tenant: relink, links, gaps, `PATCH /api/v1/kf/settings` and `POST /api/v1/graph/kf-links` need a principal who can read all of them; `kf/customers` and `graph/kf-links` need `config_write`, `relink` needs `repo_write`. `graph/kf-links` reads and links only Knowledge Fabric content labels of the bound customer.
- A reader limited to some repositories sees, in reports, the review queue, the decisions and `GET /api/v1/tenant/config`, nothing of the other repositories (names, counts and headlines are computed from what they may read).
- Knowledge Fabric's `reset_datastores` wipes the whole Neo4j database, TIA's mirror included; the next poll restores it (`kf_mirror_restored` in the audit log).

## 18a. Plans, regions and customer-managed keys

```
python -m tia.tenants limits-set acme-bank '{"max_repositories": 200, "max_users": 500, "max_analyses_per_month": 20000, "max_evidence_records_per_month": null}'
python -m tia.tenants region-set acme-bank eu           # or none
python -m tia.tenants key-set acme-bank aws-kms:arn:aws:kms:eu-west-1:111122223333:key/<id>   # or azure-kv:https://<vault>.vault.azure.net/keys/<name>, vault-transit:<name>, none
python -m tia.tenants meter acme-bank --month 2026-10 --format csv
```

* **Limits** (`null` = unlimited): a request over a limit answers `402 plan_limit`; adding a user over `max_users` refuses that sign-in. `GET /api/v1/usage` shows the month's usage.
* **Region**: each deployment declares its region in `TIA_REGION` (`deploy/helm/tia/values-region-eu.yaml`). A tenant pinned to another region is answered `421 wrong_region` and its jobs
  are not claimed there, so its data is processed only where it is pinned. Regions: eu, us, apac, uk, ca, au, in, jp, ch, sa.
* **Customer-managed key**: `key-set` re-wraps the tenant's data keys under the new key; revoking the key at the customer's KMS makes the tenant's secrets unreadable.
  AWS KMS uses `TIA_AWS_ACCESS_KEY_ID`, `TIA_AWS_SECRET_ACCESS_KEY`, `TIA_AWS_SESSION_TOKEN` (optional), `TIA_AWS_KMS_ENDPOINT` (optional, e.g. a VPC endpoint);
  Azure Key Vault uses `TIA_AZURE_TENANT_ID`, `TIA_AZURE_CLIENT_ID`, `TIA_AZURE_CLIENT_SECRET` (`TIA_AZURE_LOGIN_URL` and `TIA_AZURE_KEYVAULT_TEST_URL` exist for stand-ins in tests only).
* **Dedicated deployment**: one tenant per installation with `deploy/helm/tia/values-dedicated.yaml`.
* **Tenant backup**: `python -m tia.backup export|restore|verify`; exports are encrypted with AES-256-GCM under `TIA_BACKUP_KEY` (base64, 32 bytes) and bound to the tenant id.

## 17a. GitLab and Bitbucket

| | GitLab (gitlab.com or self-managed) | Bitbucket (Cloud or Data Center) |
|---|---|---|
| Server URL | `TIA_GITLAB_URL` (default `https://gitlab.com`) | `TIA_BITBUCKET_URL` (default `https://bitbucket.org`) |
| Webhook | project/group webhook to `https://<tia>/api/v1/webhooks/gitlab`, *Merge request events*, secret token = `TIA_GITLAB_WEBHOOK_SECRET` | repository webhook to `https://<tia>/api/v1/webhooks/bitbucket`, pull request created/updated (Data Center: opened, source branch updated, modified), secret = `TIA_BITBUCKET_WEBHOOK_SECRET` |
| Token | `TIA_GITLAB_TOKEN` or the tenant secret `gitlab/token` (scopes `api`, `read_repository`) | `TIA_BITBUCKET_TOKEN` or the tenant secret `bitbucket/token` (repository read, pull-request write, repository admin to read permissions) |
| Published | one merge-request note, updated in place, and a commit status `tia/impact-analysis` | one pull-request comment, updated in place, and a build status `tia-impact-analysis` |
| Access mirror | project members with Reporter or higher (`POST /api/v1/admin/repo-access/sync`) | repository and project user permissions |

Register repositories by their clone URL; the provider is recognised from the host (gitlab.com, bitbucket.org, or the configured server). People are matched
by their login on that host: add `"gitlab": "<claim>"` or `"bitbucket": "<claim>"` to `scm_login_claims`. The status is advisory (success) unless the
policy is enforcing. Tested against stand-ins only.

**Which tenant an event belongs to.** Map each customer's namespace to its tenant: the GitLab top-level group, the Bitbucket Cloud workspace or the Data Center
project key, e.g. `python -m tia.tenants map-installation acme-bank gitlab acme-group` or `... bitbucket PAY` (stored lower-case). Events are then processed for
that tenant. Once any namespace of a provider is mapped, an event from an unmapped namespace is ignored, never routed to the default tenant.

## 17b. Team coordination

Material findings can be sent to the owning team of each affected component (owners come from `ownership`, `tia-services.yaml` or the registry import):

```json
{"coordination": {"auto_notify": true,
  "channels": {"team-payments": {"type": "slack"}, "team-ledger": {"type": "email", "to": "ledger-oncall@bank.example"},
               "team-cards": {"type": "servicenow_task", "assignment_group": "Cards Engineering"}},
  "default": {"type": "teams"}}}
```

* `slack`, `teams`, `webhook`: the incoming-webhook URL is the tenant secret `coordination/<team>/webhook` (or `coordination/default/webhook`).
* `email`: SMTP from `TIA_SMTP_HOST`, `TIA_SMTP_PORT` (587), `TIA_SMTP_USER`, `TIA_SMTP_PASSWORD`, `TIA_SMTP_FROM`; STARTTLS is required off this machine.
* `servicenow_task`: a task in the instance of the `itsm` setting, one per analysis and group (this is the only record TIA creates in ServiceNow).
* `TIA_ALLOW_PRIVATE_NOTIFY_HOSTS` lets webhooks reach a private address (laboratories only).

Each team is notified once per analysis (a failed delivery is retried by the next `POST /api/v1/impact-analyses/{aid}/notifications`); teams acknowledge with
`POST /api/v1/impact-analyses/{aid}/acknowledgements`; `GET /api/v1/impact-analyses/{aid}/coordination` shows the status. The policy rule type
`teams_acknowledged` passes when every affected team has acknowledged.

## 17c. Calibration and trends

Reviewers record verdicts on findings (`POST /api/v1/impact-analyses/{aid}/verdicts`: confirmed, false_positive, irrelevant). `GET /api/v1/calibration`
gives precision per severity rule, inference rule, resolution strategy, evidence status, impact type and configuration version; incidents that name a
change, or that a person linked to one, confirm the findings about the incident's service. Use it to tune `severity.overrides` and the caps: a
change applies to new analyses only, stored reports are never re-scored. `GET /api/v1/trends?group=application|team&period=week|month|quarter` reports
change volume, breaking share, unresolved-dependency share, missing-verification share and incident associations: descriptive figures, not predictions.

## 18b. Retention, backup and audit reporting

Retention is a tenant setting (section 7), applied by a job the operator schedules (daily is enough) with the admin DSN:

```json
{"retention": {"graph_days": 90, "analysis_days": 730, "runtime_days": 180, "incident_days": 1095, "audit_days": 2555, "chat_days": 30}}
```

```
python -m tia.retention enforce                    # every active tenant; --tenant acme-bank for one
```

A missing or `null` value keeps data forever (the default), except Ask TIA conversations, which are kept 30 days unless `chat_days` says
otherwise. Minimums: 30 days for analyses and incidents, 365 for audit, 1 for conversations. Removing audit entries keeps an
**anchor** (the last removed entry's sequence number and hash), so `GET /api/v1/audit/verify` still verifies the remaining chain and reports the anchor;
the purge itself is the first entry written after it. `GET /api/v1/audit/report?start=...&end=...` summarises a period by event and by actor.

Tenant backup (in addition to the database's own point-in-time recovery, see [OPERATIONS.md](OPERATIONS.md)):

```
python -m tia.backup export acme-bank --out acme.tiabak        # encrypted with TIA_BACKUP_KEY
python -m tia.backup restore acme.tiabak                       # into the database of --admin-dsn; never merges into an existing tenant
python -m tia.backup verify acme-bank acme.tiabak              # row counts and digests of every table
```

## 18c. Air-gapped installations

Set `TIA_AIRGAPPED=true`. Every outbound connection (GitHub, Azure DevOps, git remotes, identity-provider discovery, ServiceNow, cloud KMS,
trace export) is then refused unless its host is this machine or is listed in `TIA_AIRGAP_ALLOWED_HOSTS` (for example
`git.bank.internal,*.corp.example`). A refused call fails with an error naming the host; nothing is silently skipped. Register repositories from
internal remotes or by upload, push evidence to TIA, and use Vault Transit or `TIA_MASTER_KEY` rather than a cloud KMS.
Install from a wheel bundle built on a connected machine (`pip download . -d bundle/`, copied in, then `pip install --no-index -f bundle/ tia`) or from
the container image loaded with `docker load`.

## 18d. Language adapters

Built in: Python, Java, Go, C#/.NET, Kotlin, TypeScript/JavaScript (see [ADAPTER-SDK.md](ADAPTER-SDK.md) for what each recognises). Further languages
are installed as Python packages that declare a `tia.adapters` entry point; install them on the server and the worker and restart both.

**Python versions.** TIA reads Python with the interpreter it runs on. Syntax added after it (Python 3.12 `type X = ...` aliases and
`def f[T]` type parameters, Python 3.14 `except A, B:` without brackets) is rewritten line by line into an equivalent older form just for
reading, so such files are analysed, not reported as failed. Syntax that cannot be rewritten that way (some Python 3.12 f-string forms) still
fails the file, and the report says so: run TIA on the newest Python your repositories use to remove that case.

**Java routes.** Spring MVC (`@GetMapping`, `@RequestMapping`, ...) and JAX-RS (`@Path` with `@GET` / `@POST` / ..., `@PathParam`,
`@QueryParam`, `@HeaderParam`, `@DefaultValue`; Jersey, RESTEasy, Quarkus) are both read. A JAX-RS application's `@ApplicationPath`, or
Spring Boot's `spring.jersey.application-path`, and the servlet context path prefix every resource; a property written `${VAR:default}`
counts with its default. The OpenAPI operation id of each endpoint (`@Operation(operationId = ...)`, else the method name) is kept, so a test
calling a client generated from the specification (`fineractClient().loans().retrieveLoan(id)`) is linked to the endpoint (inferred).

**Calls.** A Java call is linked through its receiver's declared type (a field, a parameter, a local): `loans.read(id)` on a
`LoanService` reaches `LoanServiceImpl.read`, and a call on a type the repository does not declare (`String`, `List`, a framework class)
links nothing. A call whose receiver type is unknown is linked by name only when at most 8 functions carry that name; above that it is not
linked and the report counts it (*calls too ambiguous to link*). Python `self.x()` calls resolve to the enclosing class the same way.

**Other route prefixes.** Go route groups (`v1 := r.Group("/api")`, `users.Register(v1.Group("/users"))`) are followed into the functions
they are passed to, across packages; NestJS `app.setGlobalPrefix('api')` applies to every controller; Django `include([path(...), ...])`
with an inline list, and `urlpatterns = [...] + static(...)`, are read.

**Code the framework runs.** Spring `@ModelAttribute`, `@InitBinder` and `@ExceptionHandler` methods (and those of a `@ControllerAdvice`,
within its `basePackages`) are linked to every handler they run for, and FastAPI dependencies (`Depends(...)`, `Annotated[..., Depends(...)]`
aliases such as `CurrentUser`, `APIRouter(dependencies=[...])`) to the endpoints that declare them. A change to one reaches those endpoints
and their tests (relationship `CALLS`, strategy `framework`). FastAPI `include_router(..., prefix=)` and Flask `register_blueprint(...,
url_prefix=)` prefixes are applied to the included routes; a prefix TIA cannot read (`settings.API_V1_STR`) adds nothing, and a path then
declared by two handlers is reported under *routes not resolved* instead of being compared as one endpoint.

## 18i. Repositories that hold several services (monorepos)

A repository is one service by default, named by its root `tia-services.yaml`, its Backstage `catalog-info.yaml`, its Spring
`spring.application.name` or the repository name. When **two or more sub-folders name different services** (each with its own
`<folder>/tia-services.yaml` `service:` or `<folder>/src/main/resources/application.yml` `spring.application.name`), each such folder is its
own service: its endpoints, outbound calls, functions and tests carry that service's name, calls between the folders resolve like calls
between repositories, and Spring context paths apply per folder. Files outside every service folder belong to the repository's service.
A class, function or test name that several services declare resolves in the caller's own service; another service's code of the same
name is linked only when the caller's service has none (code shared between the services). Without this, services that each have a
`DateUtils` were linked to every other service's `DateUtils` and tests.
Nothing to configure for Spring monorepos; for other languages add a `tia-services.yaml` with `service:` to each service folder.
Limitation: the services of one repository are treated as sharing one database (the root `tia-services.yaml` `database:`, or one private
database for the repository), so two of them mapping a table of the same name are linked through it; criticality and owners also come from
the root declaration.

## 18j. Very large repositories: complete scans and analyses, and what happens when something fails

TIA reads every file of a repository and follows the whole impact of every change, whatever the size of the repository. Nothing is sampled
and nothing is cut short by default; the measured numbers are in [PERFORMANCE.md](PERFORMANCE.md) (a 56,610-file monorepo of 210,000 functions).

**Registering a large repository.** Register it in the background: `POST /api/v1/repositories?async=true` (the web UI always does). The
repository is registered at once (git ls-remote reads its branches), its first scan runs as a job, and the answer is `202` with the job to
follow (`GET /api/v1/jobs/{id}`: stage, files read so far). Until the first scan finishes the repository shows *first scan running* and the
graph and the freshness line say so. Without `async=true` the first scan runs inside the request, which suits small repositories only. A token
given at registration is kept, encrypted, in the organisation's secret store for the background job; a server without a secret store scans a
repository registered with a token inside the request instead (the answer says so).

**How a scan reads a large repository.**

* Files are read in **batches** (`TIA_SCAN_BATCH_FILES`, default 1000). Each batch is downloaded (the next one downloads while this one is
  read), read, and its cards are **saved before the next batch starts**. Memory holds one batch of file contents at a time.
* Files are read in **reader processes** (`TIA_SCAN_PROCESSES`, default: the cores less one, at most 8), so a large scan uses every core. A
  scan of fewer than `TIA_SCAN_POOL_MIN_FILES` files (default 200) is read in the worker itself.
* One file can never stop a scan. A file that makes a reader fail, crash or run longer than `TIA_READ_FILE_TIMEOUT_S` (default 120 s) is
  listed as *not understood* with the reason, and every other file is read; the reader that crashed or hung is replaced. Files that crashed or
  timed out are not remembered as failed: the next scan tries them again. On Linux `TIA_READER_MEMORY_MB` caps each reader's memory, so a
  huge file fails alone instead of exhausting the server.

**When something fails: the fallbacks, in order.**

| What fails | What TIA does |
|---|---|
| A file | listed as not understood (with the reason); the scan goes on |
| A reader process (crash, out of memory, hang) | that file is listed; a new reader takes over the rest |
| Reader processes cannot be started at all | the files are read in the worker (each still contained) |
| The network or the git host, briefly (dropped connection, timeout, 5xx, 429) | the git operation is tried again after 5, 20 and 60 s (`TIA_GIT_RETRIES`, default 3); a download that still fails is split in smaller requests |
| The git host refuses (no access, no such repository) | reported at once, not retried: nothing would change |
| A long git operation | may run for `TIA_GIT_TIMEOUT_S` (default 3600 s) |
| The scan job (any error) | retried with growing delays, up to 5 attempts; **an attempt that saved batches before failing does not use an attempt**, and the next one continues after the saved batches |
| The worker dies (crash, restart, out of memory, a deploy) | the job's lease runs out (5 minutes); another worker (or the same one, restarted) takes it and continues after the saved batches; this does not use an attempt either when batches were saved |
| A scan stops making progress (a hang) | after `TIA_JOB_STALL_S` (default 1800 s) without progress the worker gives the job back; another worker takes it. A git operation that has its own time limit is waited for |
| The job is cancelled or superseded by a newer push | the scan stops between batches; what it saved stays |

So a scan of a very large repository that is interrupted again and again still finishes: every attempt adds the batches it saved, and only
attempts that saved nothing count against the 5 (at most 50 resumptions per job). A failed repository shows *Failed* with a **Retry** button
in **Repositories**; the retry, too, starts after the batches already saved.

**Analyses are complete.** The impact of a change is followed to its end: there is no depth or result limit unless the organisation sets one
(`limits`, section 7), and then an analysis that reaches it is `partial` and says which limit. The traversal costs one pass over the part of the
graph the change reaches, however many components the change touches. So that a report stays readable (and storable) when a central change
reaches thousands of tests, a finding's reason names at most eight of the changes that reach it and counts the rest, its "Run:" step names ten
tests, and a finding, an entry point or a test pyramid check lists at most 50 tests (confirmed links first; fewer when a section has
thousands of items: about 20,000 per section, at least 5 per item) with the number it has in each repository (`tests_by_repo`,
`existing_tests_by_repo`). Every test the change reaches is listed once, in the report's test recommendations.

**The Code Scanner** (section 18h) reads large repositories the same way (batches, reader processes) in the customer's pipeline, sends only
the cards TIA does not hold yet, and tries a call again when the network or TIA's gateway fails for a moment (429, 5xx, no connection).

## 19. Environment reference

| Variable | Meaning |
|---|---|
| `TIA_DATABASE_URL` | server DSN for role `tia_app` (required) |
| `TIA_WORKER_DATABASE_URL` | worker DSN for role `tia_worker` |
| `TIA_ADMIN_DATABASE_URL` | owner DSN for `tia.migrate` / `tia.tenants` only |
| `TIA_APP_PASSWORD`, `TIA_WORKER_PASSWORD` | passwords `tia.migrate` sets for the two roles |
| `TIA_ALLOW_INSECURE_DB` | accept a non-TLS database connection off-machine |
| `TIA_ALLOW_INSECURE_OUTBOUND` | accept plain http for outbound calls that carry credentials |
| `TIA_ALLOW_PRIVATE_ITSM_HOSTS` | let the ServiceNow integration reach a private address (laboratories only) |
| `TIA_GITLAB_URL`, `TIA_GITLAB_WEBHOOK_SECRET`, `TIA_GITLAB_TOKEN` | GitLab connector (section 17a) |
| `TIA_BITBUCKET_URL`, `TIA_BITBUCKET_WEBHOOK_SECRET`, `TIA_BITBUCKET_TOKEN` | Bitbucket connector (section 17a) |
| `TIA_SMTP_HOST`, `TIA_SMTP_PORT`, `TIA_SMTP_USER`, `TIA_SMTP_PASSWORD`, `TIA_SMTP_FROM` | e-mail notifications (section 17b) |
| `TIA_ALLOW_PRIVATE_NOTIFY_HOSTS` | let notification webhooks reach a private address (laboratories only) |
| `TIA_RATE_LIMIT`, `TIA_RATE_LIMIT_PER_MINUTE`, `TIA_RATE_LIMIT_TENANT_PER_MINUTE`, `TIA_RATE_LIMIT_ANON_PER_MINUTE`, `TIA_RATE_LIMIT_REPLICAS` | request rate limits (section 5) |
| `TIA_TRUST_PROXY` | take the client address from `X-Forwarded-For` (only behind your gateway) |
| `TIA_AIRGAPPED`, `TIA_AIRGAP_ALLOWED_HOSTS` | refuse every outbound connection except to the listed internal hosts (section 18c) |
| `NEO4J_URI`, `NEO4J_USER`, `NEO4J_PASSWORD`, `NEO4J_DATABASE` | the Neo4j database the graph is mirrored into for Knowledge Fabric ([NEO4J.md](NEO4J.md)); no default password |
| `TIA_NEO4J_AUTO_SYNC` | `true`: mirror the landscape graph into Neo4j every time it advances to a new version |
| `TIA_KF_REVIEW_URL` | Knowledge Fabric's ingestion service, for TIA's review items in its review screen (`knowledge_fabric.review_inbox: tia_and_kf`); unset: the queue stays in TIA |
| `TIA_KF_REVIEW_TOKEN` | the service token TIA sends to `TIA_KF_REVIEW_URL` (Bearer) |
| `TIA_KF_REVIEW_WEBHOOK_SECRET` | the HMAC-SHA256 secret Knowledge Fabric signs its decision callbacks with (`X-KF-Signature` on `POST /api/v1/webhooks/kf-review`); unset: callbacks answer 503 |
| `TIA_KF_REVIEW_ALLOW_PRIVATE` | `true`: `TIA_KF_REVIEW_URL` may be a private address and plain http (inside a private network only) |
| `TIA_CHAT_LLM_URL`, `TIA_CHAT_LLM_MODEL` | the OpenAI-compatible language-model gateway Ask TIA may use (section 18f); unset: rules only |
| `TIA_ASK_BUDGET_MS` | the time one message's parts may take together in `POST /api/v1/ask` (section 18i); default 30000 |
| `TIA_GRAPH_BACKEND` | `neo4j` (default when `NEO4J_URI` is set), `shadow` or `postgres`: which store answers graph questions (section 18k) |
| `TIA_GRAPH_FALLBACK` | `memory` (default): while Neo4j is unreachable or behind, graph answers come from the in-memory engine and say so; `closed`: they are refused with 503 (section 18k) |
| `TIA_GRAPH_KEEP_VERSIONS` | landscape versions kept in Neo4j (section 18k); default 2 (current and previous) |
| `TIA_NEO4J_CONNECT_TIMEOUT_S` | seconds to open a connection to Neo4j (default 5, 1 to 60): a restarting server fails fast and the answer comes from the in-memory engine; if Neo4j fails during an answer, the rest of that answer is read from memory and says so (section 18k) |
| `TIA_CHANGE_REACH_MAX` | reached functions written into a pull request's overlay, nearest first (section 18k); default 5000 |
| `TIA_CHANGE_RETENTION_DAYS` | days a merged or closed pull request stays in the graph store (section 18k); default 30 |
| `TIA_PR_POLL` | `off` stops the pull-request poller (section 18k); on by default |
| `TIA_PR_POLL_SECONDS` | seconds between pull-request polls (section 18k); default 120, at least 30 |
| `TIA_PR_POLL_WEBHOOK_QUIET_S` | a repository that sent a webhook within this many seconds is not polled (section 18k); default 3600 |
| `TIA_PR_POLL_PUBLISH` | `on` lets polled analyses publish their comment to the pull request (section 18k); off by default |
| `TIA_ANALYSIS_SUBGRAPH` | `on` lets an analysis read only the subgraph a change reaches from Neo4j (section 18k); off by default |
| `TIA_GRAPH_MANIFEST_MAX` | elements of the last written landscape version a worker keeps in memory to compute the next delta without reading Neo4j back (section 18k); default 10000000 (about 350 bytes each), 0 always reads Neo4j |
| `TIA_GRAPH_CACHE_KEEP` | graph versions kept in PostgreSQL's cache per organisation (section 18k); default 20, 0 keeps all |
| `TIA_ASK_WAIT_MS` | how long `POST /api/v1/ask` waits for a pull request that is being analysed before it answers `analysis_pending` (section 18i); default 15000, at most 60000, 0 answers at once |
| `TIA_CHAT_LLM_KEY` (or `TIA_CHAT_LLM_KEY_FILE`) | the key sent to that gateway (Bearer) |
| `TIA_CHAT_LLM_ALLOW_PRIVATE` | `true`: the gateway may be a private address over plain http (inside a private network only) |
| `TIA_REGION` | this deployment's hosting region (section 18a) |
| `TIA_BACKUP_KEY` (or `TIA_BACKUP_KEY_FILE`) | key for encrypted tenant backups (section 18a) |
| `TIA_AWS_ACCESS_KEY_ID`, `TIA_AWS_SECRET_ACCESS_KEY`, `TIA_AWS_SESSION_TOKEN`, `TIA_AWS_KMS_ENDPOINT` | AWS KMS for customer-managed keys |
| `TIA_AZURE_TENANT_ID`, `TIA_AZURE_CLIENT_ID`, `TIA_AZURE_CLIENT_SECRET`, `TIA_AZURE_LOGIN_URL`, `TIA_AZURE_KEYVAULT_TEST_URL` | Azure Key Vault for customer-managed keys |
| `TIA_SCAN_PROCESSES` | reader processes a scan uses (default: the cores less one, at most 8; `1`: read in the worker) (section 18j) |
| `TIA_SCAN_BATCH_FILES` | files per scan batch: downloaded, read and saved together (default 1000) |
| `TIA_SCAN_POOL_MIN_FILES` | smaller scans are read in the worker itself (default 200) |
| `TIA_READ_FILE_TIMEOUT_S` | a file that takes longer is listed as not understood and its reader replaced (default 120) |
| `TIA_READER_MEMORY_MB` | Linux: the memory each reader process may use (default: no limit) |
| `TIA_GIT_TIMEOUT_S` | how long one git operation may run (default 3600) |
| `TIA_GIT_RETRIES` | how often a git operation that failed for a passing reason is tried again (default 3; at most 5) |
| `TIA_JOB_STALL_S` | a scan without progress for this long is given back to the queue (default 1800) |
| `TIA_READER_TEST_HOOKS` | the test suite only: lets a test make a reader process crash or hang on purpose; never set it on a server |
| `TIA_TENANT_ID` | default tenant (unauthenticated routes, webhook without an App) |
| `TIA_AUTH_REQUIRED` | require a credential on every protected route |
| `TIA_INSECURE_NO_AUTH` | allow listening on a network address without authentication |
| `TIA_PUBLIC_URL` | externally reachable base URL: sign-in redirects, links in comments and check runs |
| `TIA_SESSION_TTL_S`, `TIA_SESSION_IDLE_S` | browser session lifetime / idle timeout (28800 / 1800) |
| `TIA_ALLOW_PRIVATE_IDP_HOSTS` | development: allow identity-provider endpoints on http or private addresses |
| `TIA_IDP_CA_FILE` | CA bundle for identity providers behind a private authority |
| `TIA_ACCESS_MAX_AGE_S` | freshness limit of the repository-access mirror (3600) |
| `TIA_CACHE_MB` | per-process memory for cached repository extracts and graph versions (256; `0` turns the cache off). Each use is checked against the row's current version, so it is never stale |
| `TIA_FILE_CACHE_MB` | per-process memory for cached per-file cards (256; `0` turns it off): every commit of a repository is assembled from all its file cards (Apache Fineract: 8,600), so a worker keeps them; each use is checked against the row's current version |
| `TIA_HOST`, `TIA_PORT` | bind address (127.0.0.1:8080) |
| `TIA_WORKSPACE` | upload staging (`./.tia-data/repos`); no repository code is kept there |
| `TIA_SCAN_DIR` | where scan workspaces are made (`<TIA_WORKSPACE>/.scan`); each exists only while one scan runs (section 18h) |
| `TIA_CARD_KEY` | the secret that keys configuration fingerprints (server and Code Scanner); never stored in the database |
| `TIA_URL`, `TIA_SCANNER_TOKEN` | Code Scanner only: TIA's address and its service token (role `scanner`) |
| `TIA_URL`, `TIA_TOKEN` | the `tia ask` command only: the TIA server to ask (default http://127.0.0.1:8000) and the bearer token it sends (section 18i) |
| `TIA_ALLOW_LOCAL_PATHS` | allow registering local paths and `file://` URLs (development) |
| `TIA_ALLOWED_GIT_HOSTS` | comma-separated host allow-list for cloning |
| `TIA_ALLOW_UPLOADS`, `TIA_MAX_UPLOAD_BYTES`, `TIA_MAX_UPLOAD_FILES`, `TIA_UPLOAD_SESSION_TTL_S` | code upload switch, size cap (2 GiB), file cap (200000), staged-upload lifetime (24 h) |
| `TIA_DEFAULT_STORAGE_QUOTA_BYTES` | quota for tenants without one (unlimited) |
| `TIA_TENANT_STATE_TTL` | seconds a tenant's status/quota is cached (5): how fast a suspension takes effect |
| `TIA_AUDIT_KEY` | secret for the keyed audit chain |
| `TIA_GITHUB_TOKEN`, `TIA_GITHUB_WEBHOOK_SECRET`, `TIA_GITHUB_API_URL` | interim GitHub token, webhook secret, API base (GitHub Enterprise) |
| `TIA_GITHUB_APP_ID`, `TIA_GITHUB_APP_PRIVATE_KEY`, `TIA_GITHUB_APP_CLIENT_ID`, `TIA_GITHUB_APP_CLIENT_SECRET`, `TIA_GITHUB_WEB_URL` | the GitHub App; web base for GitHub Enterprise |
| `TIA_ADO_HOOK_USERNAME`, `TIA_ADO_HOOK_PASSWORD`, `TIA_ADO_TOKEN`, `TIA_ADO_API_URL` | Azure DevOps service-hook credentials, personal access token, Azure DevOps Server base URL |
| `TIA_COMMENT_AUDIENCE` | default comment audience: `target`, `readers`, `all` |
| `TIA_CHECK_RUN` | publish a neutral check run (true) |
| `TIA_MASTER_KEY`, `TIA_MASTER_KEY_ID`, `TIA_MASTER_KEY_PREVIOUS` | key-encryption key for tenant secrets, its id, the previous key during rotation |
| `TIA_KEK_PROVIDER`, `TIA_KEK_TRANSIT_KEY` | `vault-transit` and the Transit key name |
| `TIA_TLS_CERTFILE`, `TIA_TLS_KEYFILE`, `TIA_TLS_KEYFILE_PASSWORD`, `TIA_TLS_CA_CERTS` | terminate TLS in the process |
| `TIA_HSTS` | send HSTS behind a TLS-terminating proxy |
| `TIA_LOG_FORMAT`, `TIA_LOG_LEVEL` | log format (`json`) and level (`INFO`) |
| `TIA_METRICS_TOKEN`, `TIA_METRICS_ALLOW_ANY`, `TIA_METRICS_CACHE_TTL` | `/metrics` access and cache |
| `TIA_OTLP_ENDPOINT`, `TIA_OTLP_HEADERS`, `TIA_TRACE_SAMPLE`, `TIA_SERVICE_NAME` | trace export, sampling and the service name reported |
| `TIA_WORKER_METRICS_HOST`, `TIA_WORKER_METRICS_PORT` | the worker's probe and metrics listener |
| `VAULT_ADDR`, `VAULT_TOKEN`, `VAULT_TOKEN_FILE`, `VAULT_NAMESPACE`, `VAULT_CACERT` | Vault access |
