# Performance (PRD section 12)

`python tools/benchmark.py --repos 500 --files 40 --prs 30 --burst 50 --workers 8 --report bench.json` generates a landscape of real git repositories (70 % Python /
30 % Java, FastAPI and Spring, each service calling three others), scans it, then measures through the production code paths and a real PostgreSQL.

## Result on the development machine (8 CPUs, one embedded PostgreSQL 16, Windows)

Landscape: **500 repositories, 19 798 files, 605 101 lines** (generated; not real customer code).

| PRD 12 requirement | Target | Measured | Met |
|---|---|---|---|
| Incremental PR analysis, graph already built | P95 <= 120 s (500 repositories) | P50 3.7 s, **P95 5.3 s**, max 5.4 s (30 analyses) | yes |
| Interactive report | P95 <= 5 s | **P95 0.07 s** (200 requests) | yes |
| Concurrent analyses / PR-comment latency | >= 50 concurrent; P95 <= 180 s from push | **50 jobs, 8 worker processes: all completed, P95 163 s, last after 167 s** | yes, with thin margin |
| Initial landscape scan | <= 4 h for 500 repositories / 20 M LOC | 500 repositories / 0.6 M LOC in **260 s** (register 86 s + extract and graph 173 s); peak 153 MB | not demonstrated at 20 M LOC |
| Determinism | same inputs, same findings | re-analysis on the evidence snapshot identical (checked on 5 in each run) | yes |
| Availability 99.9 %, RPO/RTO | proposed | not measured (needs an HA topology) | no |

## With the Release 2-4 work switched on (2026-11-08)

`python tools/benchmark.py ... --enterprise`: the same 500-repository landscape. For every repository the run holds CI results, coverage,
deployments to three environments and a runtime edge (3,000 evidence records). The tenant has an enforcing release policy (no breaking change,
tests passed, analysis complete, teams acknowledged), owners for every service and automatic team notification. So every timed analysis also
pins evidence, enriches tests, resolves deployments and runtime edges, and evaluates the policy.

| PRD 12 requirement | Target | Measured | Met |
|---|---|---|---|
| Incremental PR analysis | P95 <= 120 s | P50 6.4 s, **P95 8.9 s**, max 9.9 s (30 analyses) | yes |
| Interactive report | P95 <= 5 s | **P95 0.19 s** (200 requests) | yes |
| Concurrent analyses / PR-comment latency | >= 50 concurrent; P95 <= 180 s | **50 jobs, 8 workers: all completed, P95 147.5 s, last after 153 s** | yes |
| Initial scan | <= 4 h / 20 M LOC | 0.6 M LOC in **380 s**; peak 264 MB | not demonstrated at 20 M LOC |
| Determinism | identical | 5 of 5 | yes |

The generated changes rarely produce material findings (median 0 per analysis), so team notification was seldom triggered in the timed path.
SQL lineage, event lineage and the new language adapters are not part of this landscape; see the polyglot run below.

## Polyglot, with the Release 2-4 work switched on (2026-11-12)

`python tools/benchmark.py --repos 500 --files 40 --prs 40 --burst 50 --workers 8 --enterprise --polyglot`: Python, Java, Go, TypeScript, C# and
Kotlin services in turn (83-84 of each); the Python services also carry a table, a stored procedure, embedded SQL and Kafka producers and consumers.
Landscape: **500 repositories, 19 672 files, 269 659 lines**. Same evidence, policy, owners and notification as the run above.

| PRD 12 requirement | Target | Measured | Met |
|---|---|---|---|
| Incremental PR analysis | P95 <= 120 s | P50 5.7 s, **P95 8.4 s**, max 8.8 s (39 analyses) | yes |
| Interactive report | P95 <= 5 s | **P95 0.12 s** (200 requests) | yes |
| Concurrent analyses / PR-comment latency | >= 50 concurrent; P95 <= 180 s | 50 jobs, 8 workers: all completed, P95 188.2 s, last after 194.9 s | no (8 s over; fixed, see below) |
| Initial scan | <= 4 h / 20 M LOC | 0.27 M LOC in **379 s** (register 125 s + extract and graph 254 s); peak 252 MB | not demonstrated at 20 M LOC |
| Determinism | identical | 5 of 5 | yes |

That first run missed the burst target by 8 seconds. Profiling one job showed where the time went: every analysis re-read and re-decoded the
cached extract of all 500 repositories and the stored graph from the database, looked up each repository record separately (500 queries), and,
for cloned repositories, started a `git` process per repository to pin commits that were already pinned. Fixes: an in-process cache of extracts
and graph versions (`store.ROW_CACHE`, bounded by `TIA_CACHE_MB`; every use is validated against the row's current version, so a rewritten row is
never served stale, and each reader gets its own copy), one query for the repository records, and pins skipped when they already exist.
Re-run on the same landscape:

| PRD 12 requirement | Target | Measured after the fixes | Met |
|---|---|---|---|
| Incremental PR analysis | P95 <= 120 s | P50 4.3 s, **P95 6.0 s**, max 6.2 s (39 analyses) | yes |
| Interactive report | P95 <= 5 s | **P95 0.13 s** (200 requests) | yes |
| Concurrent analyses / PR-comment latency | >= 50 concurrent; P95 <= 180 s | **50 jobs, 8 workers: all completed, P95 139.8 s, last after 145.5 s** | **yes** |
| Initial scan | <= 4 h / 20 M LOC | 0.27 M LOC in **396 s**; peak 253 MB | not demonstrated at 20 M LOC |
| Determinism | identical | 5 of 5 | yes |

Before the run, a small polyglot landscape resolved **54 of 54** outbound calls across all six languages; getting there exposed and fixed three
extractor gaps (a Python base URL held in a local variable; C# client variables leaking across methods; C# URLs built by concatenation).

## What this does and does not show

* Linear extrapolation from 0.6 M to 20 M lines would be about 2.4 h for the scan, but that is an extrapolation, not a measurement; real code has larger files, more dependencies and deeper call graphs.
* The burst number is at the edge of its target: 8 workers on 8 cores with the database on the same machine. A production deployment with more workers and a separate database should have headroom; it has not been measured.
* The landscape is small, regular and generated; findings per analysis are few. Real landscapes with heavy fan-out will cost more per analysis.
* No customer SLA, availability or recovery objective was tested.

## What the benchmark found and fixed

The first full run showed **44 s per PR analysis at 500 repositories** (burst: only 36 of 50 jobs in 15 minutes). Profiling showed it was not extraction but one `git` process per repository
to resolve revisions (tens of milliseconds each, repeated three times per repository), plus three database round trips per repository. Fixes: read `HEAD` and branch refs from the repository's
files instead of starting git; skip re-resolving a commit whose extract is already cached; resolve revisions of different repositories side by side; fetch repository records in one query.
PR analysis P95 fell from 50 s to 5.3 s and the burst went from failing to meeting the target.

## Large repositories (Apache Fineract, 2026-12-04)

Apache Fineract (7,934 Java files, 35,338 functions, 984 JAX-RS endpoints, 8,983 tests) was used to find what does not scale:

| Step | Before | After | What changed |
|---|---|---|---|
| Graph build | never finished (over 45 min; 1.18 million name-only call edges) | 20 s | calls linked through receiver types; name-only links capped at 8 candidates; test linking and handler statuses indexed |
| Storing a graph (250,000 edges) | 150 s (`asdict` deep copies, 100 MB JSONB) | 6 s | plain dicts; graphs over 20,000 edges and extracts over 5,000 functions stored as compressed JSON |
| Assembling one commit from its 8,600 file cards | 10.5 s | 6.3 s (warm) | file cards cached per process (`TIA_FILE_CACHE_MB`), checked against each row's version |
| Registration (baseline scan + graph) | did not finish | 291 s | all of the above |
| One analysis of a commit not seen before (two commit scans, graph of the base built) | 200–300 s, then truncated by the time budget | about 110–130 s | the time budget covers the traversal only; the merge-base needs no history fetch when the change sits on the base |

The pull-request case (the base is the default branch, whose graph is already built) is measured in docs/REAL-REPO-TEST-REPORT.md.

## Very large repositories (2026-12-05)

A monorepo of six renamed copies of Fineract (56,610 files, 47,600 Java, 614 MB of source, 212,000 functions, a graph of 421,675 nodes and
1.6 million edges), served by a partial-clone git remote, on the same machine (8 CPUs, 32 GB, embedded PostgreSQL 16, Windows). Details and
the crash test: docs/REAL-REPO-TEST-REPORT.md, round 3.

| Step | Result | What made it possible |
|---|---|---|
| Registration | `202` at once (`?async=true`) | the first scan is a background job |
| First scan | 51,564 files in 11.9 min (about 72 files per second), one attempt | 7 reader processes; batches of 1,000 downloaded ahead and saved as they finish |
| Registration to graph ready | 13.6 min, peak 2.7 GB (all processes) | monorepo names resolved in their own service (the graph went from 5.7 to 1.6 million edges); documents written in pieces |
| A scan killed at 40% | resumed after the lease expired (about 5 min), read only the 31,564 files left, attempt count unchanged | saved batches are the checkpoint; an attempt that saved progress does not count |
| Analysis of a central change (11,041 nodes reached, 4,653 findings) | 360 s the first time, 207 s after; peak 5.7–6.8 GB | one-pass traversal; coverage only for the entry points reached; repeated strings shared when a stored graph is loaded |
| The same analysis before these changes | 1,055–1,110 s, peak 18.4 GB | |

Apache Fineract's six open pull requests now take 47–62 s each with no analysis limit (74–112 s with the old limits of depth 8 and 200
results, which made two of them `partial`).

