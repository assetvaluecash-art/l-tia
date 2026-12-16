# Release note: Neo4j as the graph store, live pull requests in the graph, and the retriever (15 December 2026)

For administrators, testers and people building agents on TIA. Plan and design: `development/docs/plans/RETRIEVER-PLAN.md` (sections 7
to 11 and 15.0). Administration: admin guide, sections 18i and 18k. Scores: `development/docs/RETRIEVER-BASELINE.md`.

## What is new

- **`POST /api/v1/ask`** answers a question in plain words in one format, `tia.answer/1` (schema at `GET /api/v1/ask/schema`, intents at
  `GET /api/v1/ask/intents`). Also as the MCP tool `ask_tia`, the command `tia ask "..."` and `TiaClient.ask()` in the Python client.
- **Several questions in one message**: up to 4 questions as written and 8 parts. Each part has one intent and one of eight shapes: list,
  count ("how many"), yes_no ("does / is"), describe, explain (a path), compare, plan (the agent plan) and status.
- **45 intents** across code, API, one change, several changes and open pull requests, services and repositories, and tests. New ones
  include: how A reaches B, why X is affected by a pull request, what a pull request changes, adds or breaks, its risk and analysis
  status, overlap, conflicts and tests of several pull requests, which open pull requests touch a service, how two services are
  connected, which services or repositories use one, who owns X, who reads a table, who publishes a topic, how to call an endpoint, the
  endpoints of a service, whether the OpenAPI document matches the code, and how to run a test.
- **Live pull requests**: an answer about a pull request still being analysed waits up to `TIA_ASK_WAIT_MS` (15 s by default), then says
  `analysis_pending` with when to ask again. A failed analysis gives its reason, and a push newer than the analysed head is flagged.
  A number used in several repositories is asked back.
- **Every answer explains itself**: how each part was read, what TIA could not check, the sources of the rows, and how fresh the data is.
  Always HTTP 200 for a question TIA could read; clients act on `status`.
- **The Ask TIA panel** now uses the retriever and shows each part in its shape. Ask-back options, "Show more" and suggested follow-ups
  are buttons. Earlier conversations still open.

- **Neo4j is the graph store retrieval reads** (`TIA_GRAPH_BACKEND=neo4j`, the default when `NEO4J_URI` is set). Each landscape version
  is written as a delta and becomes readable only when verified; the current and previous versions are kept. Graph questions, the endpoint
  card, statistics, shared components and every retriever answer come from Neo4j through 23 named queries, equal row for row to the
  in-memory engine (`GET /api/v1/graph/store/parity`). If Neo4j is unreachable or behind, answers come from memory and say so.
- **Every pull request in the graph, live**: its newest analysis becomes an overlay next to the landscape, replaced whole by the next one,
  with its state (queued, running, failed, merged, closed). Merge commits are recorded from GitHub, GitLab, Bitbucket and Azure DevOps.
  A poller finds pull requests where no webhook reaches TIA (every 2 minutes; it publishes nothing unless `TIA_PR_POLL_PUBLISH=on`).
  Pull-request jobs run before baseline scans.
- **History**: "what changed in the landscape since version 3" and "what did X depend on a week ago" (`GET /api/v1/graph/store/versions`).
- **Follow-ups across turns** ("same for X", "its tests", "how many are there?"), the offer to analyse a pull request TIA has not seen
  (callers who may analyse), drafts listed only when asked, parts answered side by side within `TIA_ASK_BUDGET_MS`.
- **A scored question set** of 325 reviewed questions: the retriever meets the plan's gates on it from memory and from Neo4j (intent 100 %, answer
  100 %, false-confident 0 %).
- **Operations**: `tia graph status|parity|rebuild|versions|backfill`, `POST /api/v1/graph/store/rebuild` (from PostgreSQL alone),
  analysis on a Neo4j subgraph (`TIA_ANALYSIS_SUBGRAPH`), a bounded `graph_versions` cache (`TIA_GRAPH_CACHE_KEEP`).
- **Deployment**: the Compose stack runs Neo4j Community beside TIA; the Helm chart takes `graphStore.neo4jUri` (Aura or Enterprise);
  `NEO4J_PASSWORD` may come from a file or Vault.
- Optional: the organisation's language model may propose a part's intent when the rules found none and rephrase the summary (marked).

## Decisions taken

All decisions of the plan (section 14) are taken, each a setting: Neo4j hosting (Aura Professional for cloud, Enterprise self-hosted for
air-gapped installations, Community in the Compose stack for one organisation, Aura Free for demos), 30 days for merged and closed pull
requests, the current and previous landscape versions kept, answers from memory while Neo4j is down (`TIA_GRAPH_FALLBACK=closed` refuses
them instead), the poller on every 2 minutes. The question set's 325 entries are reviewed, every reference confirmed by an independent
method.

## Upgrade notes

- Migration 0036 (pull requests: merge commit, draft, analysis and overlay state; jobs: priority); no re-scan. With Neo4j configured, the next
  refresh writes the landscape (or run `tia graph rebuild`); `tia graph backfill` writes overlays for open pull requests already analysed.
- `POST /api/v1/chat` keeps its fields and adds `answer` (`tia.answer/1`).
- The new routes need the `read` permission.
