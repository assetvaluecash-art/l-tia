# TIA - Technical Impact Analysis

TIA analyses a pull request across repositories and answers: what does this change reach, what can break, which tests to run, and
who to tell. Every answer is evidence-backed (file and line), states what TIA could not resolve, and never guesses.

This repository holds the product only: the `tia` package, its packaging and its deployment.

| Path | What it is |
|---|---|
| [`tia/`](tia/) | The product: extraction (Python, Java, Go, C#, Kotlin, TypeScript, 39 structural languages, OpenAPI, AsyncAPI, GraphQL, Protobuf, SQL), the landscape graph, impact analysis, reports, the HTTP API and web interface, the worker, the Neo4j graph store (`tia/graphdb`) and the question retriever (`tia/retriever`, `POST /api/v1/ask`) |
| [`tia/migrations/`](tia/migrations/) | PostgreSQL schema (multi-tenant, forced row-level security), applied by `python -m tia.migrate` |
| [`deploy/`](deploy/README.md) | Dockerfile, Docker Compose, Helm chart, Azure Terraform, CI scanner examples |
| [`docs/`](docs/README.md) | Administrator and user guides, API reference, architecture as built, OpenAPI / Swagger, tutorial |

## Install and run

```bash
pip install ".[api,neo4j]"                 # Python 3.10+
python -m tia.migrate                      # create or upgrade the schema (admin DSN; see the administrator guide)
python -m tia.tenants create acme-bank     # the first tenant
export TIA_DATABASE_URL='postgresql://tia_app:...@db.example.com/tia?sslmode=verify-full'
export TIA_TENANT_ID=<tenant id>
python -m tia.server                       # the HTTP API and web interface
python -m tia.worker                       # analyses, scans and graph writes
```

Or with containers: `docker build -f deploy/Dockerfile -t tia:1.0.0 .` and [`deploy/README.md`](deploy/README.md) (Compose or Helm).
Every setting, secret and operation is in the [administrator guide](docs/tutorial/docs/ADMIN-GUIDE.md); the HTTP API is in
[API.md](docs/tutorial/docs/API.md) and [`docs/openapi/`](docs/openapi/README.md).

## Graph store: Neo4j

With `NEO4J_URI`, `NEO4J_USER` and `NEO4J_PASSWORD` set, Neo4j is the graph store and answers graph questions
(`TIA_GRAPH_BACKEND=neo4j`, the default when `NEO4J_URI` is set); PostgreSQL stays the operational store. Each landscape version is
written as a delta with alive intervals, verified, then made the head; open pull requests are written as overlays. Sizing and timing,
including Neo4j Aura: [NEO4J-SIZING.md](docs/tutorial/docs/NEO4J-SIZING.md); the store: [GRAPH-STORE.md](docs/tutorial/docs/GRAPH-STORE.md).

## Asking questions

`POST /api/v1/ask` answers a question in plain words ("what does PR 12 reach?", "which tests should I run for PR 12?", "who calls
render_pdf?") with one structured answer (`tia.answer/1`): a summary, the rows for that question, how it was read and how fresh the
data is. It is rule-based; an operator's language model is optional, off by default, and can never supply a row, a number or a name.
Measured on 325 scored questions: [RETRIEVER-BASELINE.md](docs/tutorial/docs/RETRIEVER-BASELINE.md),
[RETRIEVER-MODEL.md](docs/tutorial/docs/RETRIEVER-MODEL.md).

## Known limits

- Static resolution only: dynamic URLs, hosts not in the service map and wrapper clients stay *unresolved* (listed with file and line)
  or *inferred*, never guessed.
- Test association is static unless CI results and coverage are ingested.
- External systems (identity providers, GitHub App, Azure DevOps, ServiceNow, Knowledge Fabric) are verified against stand-ins unless
  the guides say otherwise; the Helm chart and Terraform are not deployed to a production cluster or subscription.
