# Neo4j sizing and timing (WP1.6, WP3.7)

Measured on 15 December 2026 for docs/plans/RETRIEVER-PLAN.md (sections 4.5, 5.8 and 13.5; decision D3, now taken). Harness: the session's `sizing.py`
(write a landscape, write the next version as a delta, ask Q1 to Q3 for 25 random functions and endpoints, delete) over `tia.graphdb`.

* **Local:** Neo4j 5.26 Community in Docker on the development laptop (1 GB heap), Bolt on localhost.
* **Aura:** the organisation's Aura Free instance (Neo4j 5, cloud), reached over the internet from the same laptop.

A "delta" is the next version written over the first: the repository's previous commit when the clone has it, otherwise a synthetic
change (one function removed, one added, one relationship's evidence changed, one node moved).

## Landscapes

| Landscape | Where | Nodes | Relationships in Neo4j | First write | Delta write (what changed) | Q1 / Q2 / Q3 p95 |
|---|---|---|---|---|---|---|
| lanes (demo) | local | 140 | 193 | 3.1 s | 1.4 s (synthetic) | 163 / 212 / 151 ms |
| payments (demo) | local | 44 | 62 | 2.9 s | 2.4 s (synthetic) | 767 / 227 / 133 ms |
| polyglot (demo) | local | 45 | 61 | 1.6 s | 1.6 s (synthetic) | 453 / 192 / 96 ms |
| showcase (demo) | local | 200 | 303 | 6.1 s | 4.6 s (synthetic) | 305 / 150 / 146 ms |
| bank-of-anthos (banking run) | local | 772 | 1,848 | 4.8 s | 2.4 s (previous commit: 1 node changed, 0 relationships) | 257 / 124 / 241 ms |
| NetBox (language run) | local | 37,893 | 654,971 | 252 s (+ 32 s projection in Python) | 7.2 s (previous commit: 1 node changed, 0 relationships; + 42 s projection) | 656 / 371 / 104 ms (memory: 1.4 / 2.7 / 2.2 ms; all 75 answers equal) |
| Mattermost (large run) | local | 83,450 | 514,369 | 230 s (+ 24 s projection) | 6.6 s (previous commit: 8 nodes changed, 6 removed, 2 relationships changed, 2 removed; + 28 s projection) | 1,173 / 840 / 379 ms |

| Landscape | Where | Nodes | Relationships in Neo4j | First write | Delta write (what changed) | Q1 / Q2 / Q3 p95 |
|---|---|---|---|---|---|---|
| lanes (demo) | Aura | 140 | 193 | 14.5 s | 5.1 s (synthetic) | 745 / 644 / 599 ms |
| showcase (demo) | Aura | 200 | 303 | 15.9 s | 5.3 s (synthetic) | 527 / 740 / 516 ms |
| bank-of-anthos (banking run) | Aura | 772 | 1,848 | 11.7 s | 4.0 s (previous commit: 1 node changed, 0 relationships) | 768 / 394 / 316 ms |

The Aura rows are the final code (one round trip per read, one transaction per kind of count and clean-up), re-measured at the end of the
day. Measured in the morning, before both fixes, the same landscapes answered at p95 1,178 to 1,995 ms; measured after the large-scale
writer fixes but before the second fix, their deltas took 14 to 19 s (a transaction per relationship type, see below).

Relationships in Neo4j include the `IMPACTS` copies (one per traversed pair) and `IN_REPOSITORY`, so they are 1.5 to 2.4 times the graph's
edges, as section 2.3 estimated.

## What the numbers say

* **Delta writes cost in proportion to the change.** These measurements found, and the numbers above are after fixing: an edge's position
  in the whole graph was part of its change check (now only its place among parallel edges is); every edge's evidence carried the
  repository's commit (now stored once per version and restored on read); every write read all alive elements back and counted the whole
  graph to verify (now each writer computes the delta from what it last wrote, verifies what the version added and closed through indexes
  on the alive intervals, and reads Neo4j only after a failure or when elements were removed behind its back). On bank-of-anthos a real
  one-commit delta went from 1,105 changed relationships to 0; on NetBox a one-commit delta went from 150 s to 7.2 s. Computing the
  projection (Python, in the worker) is now the larger part of a large landscape's write.
* **Walks read only what they need.** A walk loads adjacency in one direction (towards what a node depends on, or what a change to it
  reaches), in the order it finds nodes, 256 nodes per round trip, with neighbours known by their type only; rows are then loaded whole in
  one batch, and a walk stops when its row limit is reached. On NetBox this took the dependency questions' p95 from 165 s to 0.37 s.
* **On Aura the time is round trips, not data.** A managed transaction costs three network round trips (begin, run, commit: 140 ms
  from the laptop to this Aura instance), an auto-commit query one (43 ms). A walk (Q1 to Q3) reads one adjacency batch per depth plus the
  name lookups, each as one auto-commit query (next section: with a transaction per read the larger Aura landscape missed the gate). A
  write is about 12 transactions whatever the delta's size (read the head and what is alive, write, verify, flip, prune): 4 to 5 s on
  Aura. Verification and pruning first ran one transaction per relationship type (two counts and one clean-up each, about 60
  transactions), which put a one-node delta at 14 to 19 s on Aura; they now send every type's count, and every type's clean-up, as one
  statement each.
* **The latency gate holds at its full size.** A landscape of four large repositories registered together (Grafana, Sentry, Keycloak and
  Mattermost: 533,033 nodes, 2,951,778 relationships in Neo4j, on Neo4j 5.26 Community with a 2 GB heap in a 4 GB Docker VM):

  | Step | Result |
  |---|---|
  | first write of the whole landscape | 1,435 s (24 min), plus the four projections in Python (45 + 48 + 40 + 28 s) |
  | delta: Grafana at its previous commit | 20.7 s (1 node changed, 0 relationships), computed from the last write |
  | Q1 consumers, 60 questions | p50 69 ms, p95 595 ms |
  | Q2 dependencies, 60 questions | p50 79 ms, p95 899 ms |
  | Q3 tests, 60 questions | p50 64 ms, p95 421 ms |

  The gate (named-query p95 under 2 s on landscapes up to 500,000 nodes) is met. Getting there found four more defects, fixed before
  these numbers: a node id of 10,819 characters exceeded Neo4j's index entry limit (keys are now hashed past 4,000 bytes and ids and
  names are on TEXT indexes); batch lookups by id from a list did not use the TEXT index and scanned the tenant's nodes on every round
  trip, 0.6 s each (they now look nodes up by key, through the unique index); walks fetched every relationship's whole evidence (only
  the analysis engine's subgraph needs it now); and the cache of the last write was capped below this landscape's 3.5 million elements,
  so a delta re-read everything (468 s; the cap is now 10 million, about 350 bytes each).
  NetBox (37,893 nodes, 449,638 edges) and Mattermost alone stay well under the gate too.
* **Aura Free fits landscapes up to about 90,000 nodes of ordinary density.** Its limits (about 200,000 nodes and 400,000
  relationships, the relationships binding first because of the `IMPACTS` copies) hold the banking repositories and the language-run
  repositories up to the set measured below; NetBox alone does not (37,893 nodes but 654,971 relationships), nor do the large
  repositories of LARGE-REPOS-EVALUATION.md (Sentry, Grafana, Keycloak, Mattermost, Elasticsearch): they need Aura Professional or a
  self-hosted Enterprise server (decision D3, section 4.5). A landscape of 500,000 nodes cannot be stored on Aura Free at all, so the
  gate's full size is measured on the local server above and the largest size Aura Free holds is measured on Aura below.

## The largest landscape Aura Free holds (on Aura)

Eight repositories of the languages run registered together in one tenant (Koel, Kong, Immich, Excalidraw, PostgREST, Vapor, Plausible,
Redis: PHP, Lua, TypeScript and Dart, React, Haskell, Swift, Elixir, C), chosen by adding repositories while the projection still fit
beside the GitHub test tenant: **92,022 nodes and 365,982 relationships**, 91 % of the instance's relationship limit. Harness: the
session's `aura_big.py` (write, Q1 to Q3 for the same 60 functions and endpoints each, every answer compared with the in-memory engine,
a delta, delete); the instance held only the GitHub tenant (309 nodes, 459 relationships) before and after.

| Step | First run (managed read transactions) | After the fix (one auto-commit query per read) |
|---|---|---|
| first write | 266 s | 236 s |
| Q1 consumers, 60 questions: p50 / p95 / max | 689 / 2,538 / 3,581 ms | 232 / 973 / 3,395 ms (round trips p50 4, p95 16) |
| Q2 dependencies, 60 questions | 842 / 3,213 / 3,921 ms | 242 / 1,512 / 1,837 ms (round trips p50 5, p95 17) |
| Q3 tests, 60 questions | 678 / 3,416 / 4,176 ms | 225 / 970 / 2,065 ms (round trips p50 4, p95 16) |
| answers equal to the in-memory engine | 180 of 180 | 180 of 180 |
| delta: Koel at its previous commit | 17.6 s (1 node changed) | 17.5 s (1 node changed), computed from the last write |
| delete of the tenant | 26.6 s | 28.6 s; the instance back to 309 nodes and 459 relationships |

The first run missed the gate (p95 2.5 to 3.4 s): a walk of 16 reads paid three round trips per read. Every read on the answer path
(`tia.graphdb.read_rows`: the lazy graph view, the named queries, the head and version reads, the overlay reads) is now one auto-commit
query in read mode, retried on a dropped connection or a transient error as the driver retries a managed transaction; writes keep their
transactions. With that, the named-query p95 on Aura is 0.97 to 1.5 s at 92,022 nodes, under the 2 s gate, and the median fell from
about 0.7 s to 0.23 s. (Its delta, 17.5 s, was measured before verification and pruning became one statement each; the demo landscapes'
deltas fell from 14 to 19 s to 4 to 5 s with that change.)

## Whole messages on Aura (the scored question set)

The 325 questions of `tests/retriever_gold/` asked through `POST /api/v1/ask` with Aura as the graph store (the gates test of
`tests/test_retriever_gold.py` pointed at Aura; its tenant written and deleted by the test), after the read fix:

| | In-memory engine | Graph store on Aura |
|---|---|---|
| intent (single / multi-part), answer, false-confident | 1.0 / 1.0, 1.0, 0.0 | 1.0 / 1.0, 1.0, 0.0 |
| message latency p50 / p95, all 325 | 142 / 269 ms | 487 / 1,244 ms |
| messages of several parts (40, up to 4 clauses): p50 / p95 / max | 190 / 387 / 420 ms | 580 / 1,707 / 2,916 ms |

The gate of 13.5 for whole messages (p95 under 5 s for 4 clauses) is met on Aura, and the answers are the same as from memory.

## The live GitHub test (pull requests in the graph, on Aura)

`gothinkster/flask-realworld-example-app` (Python, Flask; 19 endpoints) registered on a new, empty TIA with Aura as the graph store
(`TIA_GRAPH_BACKEND=neo4j`), no webhook, the poller every 60 s without a GitHub token, nothing published to GitHub:

| Step | Result |
|---|---|
| first scan (background job) to landscape version 1 in Aura | 218 nodes, 314 relationships; Neo4j's head equals PostgreSQL's |
| parity on the real repository (`GET /api/v1/graph/store/parity`) | 2,143 checks, 0 differences |
| the poller's first poll | the 14 open pull requests found through GitHub's API, 14 analyses queued with the webhooks' job keys |
| event to overlay readable (one dev worker, analyses in sequence) | first 33 s; median 149 s; p95 250 s; the last 275 s (queue wait included) |
| all 14 overlays written | about 5 minutes from registration, no failure |
| questions answered from Neo4j | open pull requests, what a pull request changes or reaches (equal to its report), its tests, risk, status, comparisons and conflicts, endpoints, consumers, untested endpoints, shared components; every answer's freshness says `graph_store: neo4j` and pull-request rows `overlay` |
| a pull request TIA did not track (#45, closed on GitHub) | offered for analysis (D6), accepted, analysed and written as an overlay, then answered from it |
| a number that is an issue, not a pull request (#53) | first run: queued, then `analysis_failed` ("refs/pull/53/merge not found") and an open record left behind. Fixed: the offer now asks the host first (git ls-remote) and answers "flask-realworld has no pull request 53 on its Git host: nothing was analysed or recorded"; the poller removed the earlier record from PostgreSQL and Aura within 15 s of its next poll (the host answered 404) |
| `POST /api/v1/graph/store/rebuild` after upgrading the code (WP1.5) | the tenant's 310 elements removed and the landscape and 16 pull requests rewritten from PostgreSQL alone in 68 s, no error; parity again 2,143 checks, 0 differences |
| GitHub's limit for calls without a token (60 an hour) | used up by a 60 s poll; the poller now backs off a host that answers 403 or 429 for 15 minutes; the default interval (120 s) or a token avoids it |
| re-check on 16 December with the final code (single-round-trip reads), the server restarted on the same data | the same 19 questions and a follow-up all answered from Neo4j on Aura (0.1 to 2.1 s per message); open pull requests: 14, the same 14 numbers GitHub's API lists that day (the 15 December run listed 15; its saved output does not show which); every other answer the same as on 15 December |

Answer latency on Aura for those questions: 0.3 to 1.3 s per message (a list of 14 pull requests: 6.5 s before reading their overlays in
two queries instead of three per pull request, 1.5 s after).
