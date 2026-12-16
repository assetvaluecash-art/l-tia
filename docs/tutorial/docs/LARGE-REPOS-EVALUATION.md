# TIA on five very large repositories

12-13 December 2026. Harness: `tools/large_eval/` (built on `tools/banking_eval/evaluate.py`). Companion reports:
`BANKING-REPOS-EVALUATION.md` (20 banking applications) and `LANGUAGES-EVALUATION.md` (19 repositories across 20 languages).

## 1. What was done

Five large public repositories were cloned (shallow, git hooks off, nothing built or run) and run through TIA the way production
runs it: a cold ingest of the head commit, then two or three of the repository's own recent commits analysed with the per-file cache
(a commit re-reads only the files it touched), and each commit's agent plan checked against the repository by the independent
checks of the banking harness (every handler, line, test, run command and style reference it cites is looked up in the code).

| Repository | Files | Main languages |
|---|---|---|
| Sentry | 24,076 | Python, TypeScript/React |
| Grafana | 25,925 | Go, TypeScript |
| Keycloak | 13,740 | Java, TypeScript |
| Mattermost | 16,595 | Go, TypeScript |
| Elasticsearch | 53,558 | Java |

The first round ran on the code as it was on 12 December. It found the defects in section 3; each was fixed with a regression test
(`tests/test_large_repo_findings.py`, `tests/test_scale_guards.py`) and the five repositories were run again. Section 2 is that
final run.

## 2. Results (final code)

| Repository | Ingest | One commit's analysis | Agent plan page | Endpoints found (regex) | Tests found / linked | Schema violations |
|---|---|---|---|---|---|---|
| Sentry | 257 s | 52-56 s | 0.7-1.9 s | 1,008 (1,042 route declarations) | 66,341 / 41,684 | 0 |
| Grafana | 297 s | 147-177 s | 1.3-2.9 s | 424 code + 1,941 spec (815) | 49,526 / 11,817 | 0 |
| Keycloak | 79 s | 41-64 s | 0.5-15 s | 1,303 (1,209) | 14,014 / 11,586 | 0 |
| Mattermost | 149 s | 30-96 s | 0.6-1.1 s | 900 (1,269) | 26,020 / 5,758 | 1 |
| Elasticsearch | 402 s | 292 s and 956 s | 0.2-9 s | 0 (988) | 103,725 / 99,185 | 0 |

* **Every claim checked was right**: 60 of 60 cited handlers, 336 of 336 run commands and 98 of 98 style references; of 116 places to
  write a new test, 110 are existing test folders and 6 are proposed new ones. Plans were the same when built twice and valid against
  the published schema.
* Peak memory of the analysing process: 1.1 GB (Mattermost) to 2.2 GB (Keycloak); Elasticsearch 23.8 GB, measured before the last fix
  in 3.1 (not measured again after it).
* What one change reaches: from nothing outside the changed code (most commits) to 340 endpoints and 9,869 functions (a Keycloak change
  to the authorization filters that every client, group and user query applies) and 45,884 functions (an Elasticsearch change to
  `BytesRefArray`, a core utility class).

## 3. Defects found and fixed

### 3.1 Time

| Where | Before | After | Cause |
|---|---|---|---|
| Sentry, one commit's analysis | more than an hour, not finished | 52-56 s | the test recommendations searched a list of reasons for every new reason (quadratic in the entry points reaching a test); each node's tests were worked out again for each entry point |
| Grafana, each agent plan page | 38-49 s | 1.3-2.9 s | the API inventory rebuilt the table of every schema for each of 2,365 endpoints |
| Keycloak, the tester pack of a broad change | more than 45 min | under 2 min | the coverage check normalised a test's literals again for each field of each aspect, and walked each endpoint's dependencies twice |
| Elasticsearch, a change reaching 45,884 functions | 49 min | 16 min | per-entry test lists were capped only after the evidence of every listed test had been worked out |

### 3.2 Wrong results

* **Calls linked by name crossed languages and hit standard methods.** Python's built-in `str()` was a call to a TypeScript function
  named `str`; a TypeScript `set.has()` a call to a Python method; Python's `list()`, `click.echo()`, `logger.error()` and Java's
  `optional.isPresent()` reached repository functions of the same name. One nine-line Sentry change gave 30,504 findings and a 410 MB
  report, larger than PostgreSQL stores in one value, so it could not have been saved; it now gives 197 findings and 4.6 MB. Calls now
  stay in their language family; Python built-ins and calls into installed libraries link nothing; a call through an imported name
  links to that module's function; a standard type's method on a receiver of unknown type is not linked by name.
* **False breaking changes.** Every Elasticsearch commit reported 57 event-schema fields removed. Test resources were read as event
  schemas, many titled "Root", so they shared one id and each comparison took whichever came last.
* **Django** (Sentry 370 of about 1,000 routes): url lists declared with a type annotation, views made once with `as_view()`, and views
  re-exported by a package were not followed; models and serializers defining `delete()` or `create()` were taken for views; a view
  class's node was relabelled a type, which broke 3,797 relationships of the graph schema.
* **Go** (Mattermost): `.Methods(http.MethodPost)` was read as GET and handlers wrapped in middleware were not linked, so a change to a
  handler reached no endpoint (the drafts commit now reaches 5). Go tests were not linked to the package they test (Grafana: 1,944 of
  49,526 tests linked; 11,733 of 13,401 Go tests now). A test's own HTTP calls made relationships the schema does not allow (685).
* **Java** (Elasticsearch): JUnit 3 style tests (`public void testXxx()` without `@Test`) were not tests: 937 found, 103,725 now.
* **Python 3.12 syntax**: 8 Sentry files did not parse on the Python 3.11 TIA runs on (type parameters over several lines, f-strings
  that reuse their quote or hold a backslash). They parse now; a file that still fails says it may use newer syntax.

### 3.3 The harness

Two problems were the harness's, not TIA's: its independent route count opened 13,000 files one by one (minutes on Windows; it reads
blobs through one git process now), and its plan check scanned every path of the repository for each item (a set lookup now). One
stack-sampling tool crashed the process it sampled (Python's faulthandler dump); a sampler that reads `sys._current_frames` replaced it.

## 4. Still weak

* **Elasticsearch's REST routes are not found** (0 of 988): it declares them in its own framework (`new Route(GET, "/_cat/indices")`).
* **Sentry's front end calls the API through its own client** (`api.requestPromise`, `useApiQuery`); TIA reads fetch, axios and
  generated clients, so none of its 987 screens is linked to an endpoint.
* **Mattermost's route prefixes** are set on router fields in another file (`api.BaseRoutes.TeamForUser`); the endpoints are found with
  their handlers but without the prefix.
* **TypeScript tests** link only when they import the code by relative path: about 36,000 of Grafana's tests are not linked.
* **Very broad changes stay expensive**: 16 minutes and a 15,000-item plan for a change to a class used everywhere in Elasticsearch.
* **Python newer than 3.12** in customer code fails to parse unless the rewrite covers it. Running TIA on Python 3.12 or 3.13 is the real
  fix; the production images are `python:3.11-slim-bookworm` and were not changed, because the pinned dependencies (the tree-sitter
  grammar pack among them) were not verified on a newer Python.

## 5. Reproduce

```
cd development/tools/large_eval
bash clone.sh && python run_large.py && python summarize.py out
python dump_plan.py src/<repo> snap.pkl 1 dump.txt     # where one commit's analysis and plan spend their time (stack samples)
python report_sizes.py src/<repo> snap.pkl 1 rep.pkl  # the report's size by section
python inspect_reach.py rep.pkl                       # how the impact spreads
```
