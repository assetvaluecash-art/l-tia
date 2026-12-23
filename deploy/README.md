# Deploying TIA

**Status (2026-11-06/08):**
- **Image:** built with Docker Desktop 29.9 (480 MB, non-root, read-only file system).
- **Compose:** run end to end on one machine:
  - migration of all 17 schema versions;
  - tenant creation with `tia.tenants`;
  - API and worker ready (`/readyz`: database, schema, workspace, worker heartbeat);
  - an authenticated service token uploading 6 repositories and analysing a breaking change (5 findings);
  - the audit chain verified;
  - the migration re-run on the live system (the upgrade path: nothing to apply);
  - an encrypted tenant backup restored into a second database and verified (26 tables, no mismatch).
- **Compose with Neo4j (2026-12-16):** the image built from the published code (l-tia commit 6ecbab2) and run with fresh secrets from
  `gen-secrets.sh`: 36 schema versions applied; Neo4j 5.26 Community, API and worker ready; a tenant and an engineer service token
  created with `tia.tenants`; a public GitHub repository registered through the API (graph written to Neo4j: 219 nodes, 130
  relationships); the pull-request poller found its 14 open pull requests (the same 14 GitHub lists) and analysed each; 19 questions
  and a follow-up through `POST /api/v1/ask` were all answered from Neo4j, every answer equal to the same test on Neo4j Aura.
- **Helm chart:** installed on Kubernetes 1.36 (Docker Desktop, kubeadm, one node) on 2026-11-08:
  - the migration ran as the pre-install hook; 2 API and 2 worker replicas became ready;
  - a tenant was created from a pod;
  - `helm upgrade` (revision 2) re-ran the migration hook and rolled the pods;
  - through the service: `/readyz` ready, an authenticated upload of 6 repositories and an analysis (5 findings), audit chain verified;
  - an API pod and a worker pod were deleted: health checks kept answering and both pods were replaced.
  - Fixed by this run: the migration job ignored `extraEnv` and had no `imagePullPolicy`.
- **Helm chart, multi-node (2026-12-16 to 12-23):** installed on a 4-node kind cluster (Kubernetes 1.36.1: 1 control plane, 3 workers;
  kindnet, which enforces network policies), with Neo4j 5.26 and PostgreSQL 16 in the cluster and ingress-nginx in front:
  - 2 API and 4 worker replicas spread over the 3 workers; `helm upgrade` (revision 2) re-ran the migration hook; jobs ran on all 3 nodes;
  - a ReadWriteMany workspace shared by every node (a file written by an API pod on one node was read by a worker pod on another);
  - through the ingress over TLS: `/readyz` ready (4 workers seen), a public GitHub repository registered, its 14 open pull requests
    polled and analysed, 19 questions and a follow-up answered from Neo4j, every answer equal to the same test on Neo4j Aura;
  - **node failure:** a worker node holding an API and a worker pod was stopped while a client in the cluster asked every 5 s for
    11 minutes: 127 of 127 answers correct (from Neo4j); for about 45 s, until the node was marked NotReady, answers took ~5.5 s
    instead of ~0.5 s (the ingress retried the dead pod first); the replacement pods started after Kubernetes' default 5-minute eviction.
  - **database restarts** (the same client, 5 minutes): Neo4j's pod and then PostgreSQL's were deleted and came back; 58 of 58 answers
    correct, none failed: the answer Neo4j died under was read again from the in-memory graph, the next ones came from memory (~5.7 s
    each: TIA tries to reconnect and gives up after 5 s) until Neo4j answered again; the PostgreSQL restart cost one answer 3 s.
  - Fixed by this run: before, a Neo4j restart failed one answer and held the next for 30 s (the driver's default connect timeout), and
    a PostgreSQL restart answered HTTP 500 (the pool handed out a closed connection). Now a part whose Neo4j read fails is read again
    from memory, Neo4j connections time out after `TIA_NEO4J_CONNECT_TIMEOUT_S` (5 s), and pooled connections are checked before use.
  - Fixed by this run: the network policy blocked Neo4j's Bolt port (7687), so TIA could not reach its graph store under an enforcing CNI
    (now allowed when `graphStore.neo4jUri` is set: `networkPolicy.graphStorePort`, `networkPolicy.graphStoreCidr`).
  - **Not verified:** a managed cloud cluster (AKS/EKS/GKE) with a cloud load balancer and network storage for the ReadWriteMany
    workspace (the test shared one host folder between the kind nodes), and PostgreSQL/Neo4j failover (both ran as single pods).
- **Azure Terraform** (`deploy/terraform/azure`): `terraform validate` passes (Terraform 1.9, 2026-12-16); **never applied** (needs an Azure subscription).

The test suite (`tests/test_deploy.py`, kept with the development tree) also checks statically: valid YAML, every secret from a file, non-root, read-only file systems, dropped capabilities, health probes on
the real endpoints, migration before the server, settings that exist in the code.

| File | For |
|---|---|
| `Dockerfile` | one image; `python -m <command>`: `tia.server` (default), `tia.worker`, `tia.migrate`, `tia.tenants` |
| `docker-compose.yml` | a single machine: PostgreSQL 16, the migration (once), the API and a worker |
| `helm/tia` | Kubernetes: API (2 replicas, PDB), workers (4), the migration as a pre-install/pre-upgrade hook, a shared workspace volume kept on uninstall, optional ingress, network policy |

## Secrets

Nothing secret is in these files. Compose reads them from `deploy/secrets/<name>`; the chart from a Kubernetes Secret (`existingSecret`, default `tia-secrets`) with keys:
`app-dsn`, `worker-dsn`, `admin-dsn`, `app-password`, `worker-password`, `audit-key`, `master-key`, `metrics-token` (and, when used, `github-webhook-secret`,
`github-app-private-key`, `ado-hook-password`, `ado-token`; point the matching `TIA_*_FILE` variables at them through `extraEnv`).
`master-key` is 32 random bytes in base64; DSNs must use `sslmode=verify-full` off-machine.

## First start

1. Build: `docker build -f deploy/Dockerfile -t tia:1.0.0 .` (from the repository root).
2. Create the secrets, start the database and run the migration (Compose does it before the API starts; the chart's hook does it before any pod).
3. Create the first tenant and its identity provider with the admin DSN: `docker compose run --rm migrate tia.tenants create acme-bank`, then `tia.tenants idp-set ...`
   (see [the administrator guide](../docs/tutorial/docs/ADMIN-GUIDE.md)). Put the tenant id in `TIA_TENANT_ID` / `defaultTenantId`.
4. Put a TLS-terminating reverse proxy in front of port 8080 (Compose binds it to 127.0.0.1 only). TIA rate-limits itself too (`tia/ratelimit.py`).
5. Compose keeps PostgreSQL on an internal-only network and sets `TIA_ALLOW_INSECURE_DB` for that hop; a database on another machine needs TLS (`sslmode=verify-full`). The backup key is the `backup_key` secret (`TIA_BACKUP_KEY_FILE`).

The workspace volume holds clones (re-fetchable) and **uploaded code (not re-fetchable)**: back it up with the database.
