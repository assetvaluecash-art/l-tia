# TIA on real repositories: test report (2026-12-04, round 3 on 2026-12-05)

TIA was run on 5 public GitHub repositories it had never seen, and each result was checked against git and the code itself.
The answers were computed independently: changed functions with tree-sitter, endpoints by reading the annotations, tests and
locations by opening the files. Scripts and raw results: `development/tools/realrepos/`.

| Repository | Language / framework | Why chosen |
|---|---|---|
| spring-projects/spring-petclinic | Java, Spring MVC, JPA | P0 language (AC-023) |
| spring-petclinic/spring-petclinic-microservices | Java, 8 Spring services in one repository, Feign / RestClient | services calling each other |
| fastapi/full-stack-fastapi-template | Python, FastAPI, SQLModel, Alembic + a TypeScript front end | P0 language |
| expressjs/express | JavaScript | outside P0: structure-only languages |
| psf/requests | Python library (no endpoints) | many callers, no API |

What was run:
- Registration by GitHub URL.
- 25 real commits: 20 code changes and 5 documentation-only changes.
- One open GitHub pull request (spring-petclinic #2759).
- The same 25 commits on a second TIA that read the code directly, for comparison.
- The web UI.

## Round 3: very large repositories, complete results, restarts (2026-12-05)

The requirement for this round: TIA must work on very large repositories, scan and analyse them **completely** (never partially), and
**restart a scan that fails** without losing what it had done. Every fix is general. The tests are in
`development/tests/test_scale_full.py` (25 tests, one of them run on 40 random graphs); the scripts and raw results are in `development/tools/realrepos/`.

Two systems were used:

- **Apache Fineract**: its six open pull requests again.
- **A very large monorepo**: six copies of Fineract, each in its own folder and declared as its own service, with the Java packages renamed
  so that no two copies share a class. It has 56,610 files (47,600 Java), 614 MB of source and 212,000 functions; the graph has 421,675 nodes.
  The change analysed edits one central method, `DateUtils.getBusinessLocalDate`, which 443 files of its service use. The monorepo is
  served over a partial-clone git remote, as GitHub serves repositories.

### What did not meet the requirement, and how it was fixed

| Area | Problem | Fix |
|---|---|---|
| Partial analyses | By default an analysis stopped at depth 8, 200 results or 60 s. Two of Fineract's six PRs were `partial` (183 and 198 findings). | No limit by default. An organisation may still set limits; then an analysis that reaches one is `partial` and says which. |
| Analysis cost | One breadth-first search per changed component: cost grows as (components × reachable graph). | One search from all changed components at once, then one pass over the graph's strongly connected components to find which changes reach each node. On 40 random graphs it gives exactly the old reach; 2,000 changes over a 200,000-node graph take 8 s. |
| Registration | The first scan ran inside the HTTP request, and the repository was saved only if it succeeded. | `POST /repositories?async=true` (the web UI and Discover use it) registers at once and scans in a background job. |
| Lost progress | File cards were saved only when the whole scan ended, so a scan that failed at 90% started again from 0%. | Files are read in batches of 1,000 and each batch is saved before the next. A retried scan reads only what is left. |
| One file stopped a scan | An unexpected error in one file (outside the language adapters) failed the scan, and every retry failed the same way. | Files are read in reader processes. A file that raises, crashes or hangs its reader (120 s) is named as not understood and the scan goes on. A reader that crashed is replaced. If readers cannot be started at all, the worker reads the files itself. |
| Retries | Each failure used one of 3 attempts, so a long scan interrupted 3 times failed for good. | An attempt that saved batches does not use an attempt (at most 50 such resumes). Scans get 5 attempts. A worker that died is detected when its lease runs out (5 minutes). |
| Hung scans | A scan that hung kept its job forever. | A stall watchdog gives the job back after 30 minutes without progress. Git downloads, which have their own time limit, are waited for. |
| Network | One git failure failed the scan; downloads were one request. | Failures that pass (dropped connection, timeout, 5xx, 429) are retried after 5, 20 and 60 s. Downloads go in requests of 5,000 files, split in half when a request fails. |
| Stale records | A scan whose worker died stayed "running" forever. | The next attempt closes it as interrupted, and the worker's watchdog closes any left over. |
| Monorepo links | Calls and test names resolved by simple class name across the whole repository: six services each with a `DateUtils` were linked to all six, and a recursive call reached every service's copy. The graph had 5.7 million edges. | A name resolves in the caller's own service, and in other services only when its own has none. The graph now has 1.6 million edges, and the change's findings stay in its own service. |
| Memory | The analysis peaked at 18.4 GB: graphs loaded from JSON held a separate copy of every repeated string, and storing one built the whole JSON string. | Repeated strings are shared on load, large documents are written in pieces, and the row cache no longer serialises rows it cannot keep. |
| Speed | The test pyramid computed coverage for every entry point of the repository (315 million checks); a "do the cards exist?" check decoded the whole extract. | Coverage only for the entry points the change reaches, and an existence query. |
| Report size | A Fineract report was 77 MB: the same tests were listed under every finding, entry point and pyramid check. | Each item lists at most 50 tests (fewer in a section of thousands of items) and counts all of them per repository. Every test is listed once, in the test recommendations. The web UI shows findings 300 at a time; a report page shows 1,000. |

### Results

**Apache Fineract**, its six open pull requests (each analysis now also builds the test pyramid):

| | Round 2 | Now |
|---|---|---|
| Status | 4 `complete_with_gaps`, **2 `partial`** (limits) | **6 `complete_with_gaps`, none partial** |
| PR 7161 | 183 findings (cut off) | all **339** findings |
| PR 7156 | 198 findings (cut off) | all **1,259** findings (6,715 nodes reached, 390 entry points) |
| Time per PR | 74–112 s | **47–62 s** |
| PR 7156 report | (cut off) | 38.6 MB (77 MB before the test-list changes) |

**The 56,610-file monorepo** (8 CPUs, 32 GB, one embedded PostgreSQL):

| Step | Result |
|---|---|
| Registration | `202` at once; the first scan runs as a job |
| First scan, uninterrupted | **51,564 files read in one attempt in 11.9 minutes** (7 reader processes, about 72 files per second including download), 6 not understood (the same Bash script in each copy) |
| Registration to graph ready | **13.6 minutes**, peak memory **2.7 GB** (all processes) |
| Crash test | the server was **killed** at 21,000 of 51,564 files. It was started again; the job came back when its lease ran out (about 5 minutes), **still on attempt 1** (the crash did not use one), and read **31,564 files**: the 20 saved batches were not read again. It finished. |
| Analysis of the central change | **complete**: 11,041 nodes reached, 4,653 findings and 875 entry points, all in the changed service; 2,567 tests to run |
| Analysis time | 360 s the first time (fetches the change, builds its graph), **207 s** after that; peak 5.7–6.8 GB |
| Before this round's fixes | the same analysis took 1,055–1,110 s and peaked at 18.4 GB; with only the first half of the monorepo fix, a recursive call still spread 2,975 findings into the other five services (now none) |

**The five new repositories of round 2**, again with the final code (25 commits):

| Check | Result |
|---|---|
| Status | **25 `complete_with_gaps`, none partial**: the jhipster commit that was `partial` at the old 200-result limit (164 findings) now gives all 4,526 |
| Changed functions, tests named, locations cited, reproducibility | the same as round 2: no production function missed, no test or location wrong, 25/25 reproduce identically |
| Cards and code give the same report | **25/25** (once the code instance's jhipster clone was brought to GitHub's head: jhipster-sample-app had a new commit upstream) |
| Code stored | **0 of 660** sampled code lines |
| Time | median 12.9 s, P95 32.1 s per commit |

### What is still limited

- A change that reaches thousands of components gives a large report (84 MB for the monorepo's central change). The web UI and the report
  page show it in pages, and the full JSON is kept.
- An analysis of a very large repository holds its extracts and graph in memory: about 6–7 GB for 212,000 functions. A worker for such
  repositories needs that much RAM.
- The structural overlays (cycles, coupling, communities) are computed once per graph version in each worker process, not stored. The
  first analysis in a new worker pays about a minute for them on the monorepo.
- `TIA_READER_MEMORY_MB` (each reader's memory cap) works on Linux only.

## Round 2: Apache Fineract and five more repositories (same day)

TIA was then run on **Apache Fineract**, a large banking system: 7,934 Java files, 35,338 functions, 984 JAX-RS endpoints and 8,983
tests. The test covered registration by GitHub URL, 5 historical commits, and **6 open pull requests**. Then 5 repositories TIA had not
seen were added:

| Repository | Stack |
|---|---|
| jhipster/jhipster-sample-app | Spring Boot, JPA, Liquibase, Angular |
| miguelgrinberg/microblog | Flask blueprints, SQLAlchemy |
| HackSoftware/Django-Styleguide-Example | Django, DRF |
| lujakob/nestjs-realworld-example-app | NestJS (TypeScript) |
| gothinkster/golang-gin-realworld-example-app | Go, gin |

Every fix is general, not specific to one repository. Each one has a regression test in
`development/tests/test_real_repo_regressions.py` (33 tests in all).

### What did not meet the requirements, and how it was fixed

| Found on | Problem | Fix |
|---|---|---|
| Fineract | **JAX-RS was not read**: 0 of its 949 endpoints were found (AC-023) | `@Path` / `@GET` ..., `@PathParam` / `@QueryParam` / `@HeaderParam` / `@DefaultValue`, the entity parameter, `@ApplicationPath`, `spring.jersey.application-path`, context paths written `${VAR:default}`; resources in test code are not endpoints. **Now 949 / 949, none missed** |
| Fineract | **Registration never finished** (over 45 min): every call linked by name to every method of that name (1.18 million edges); test linking and handler statuses quadratic | calls linked through the receiver's declared type (interfaces reach their implementations, library types nothing); name-only links capped at 8; indexes. **Graph build 23 s, registration 278 s** |
| Fineract | Implemented interfaces were never read (`implements X` is nested in a type list) | read, so an interface call reaches its implementations |
| Fineract | **Analyses took 200–300 s, were cut short by the 60 s time budget, and were therefore not reproducible** (AC-015) | the budget covers the traversal only; graphs and extracts stored as compressed JSON instead of a 100 MB JSONB (`asdict` deep copies replaced); file cards cached per process; graph-only overlays cached per graph version; the merge-base comes from the head's card. **Open PRs 74–112 s; every analysis reproducible** |
| Fineract | **No endpoint had a test** (0 of 984): its integration tests call a client generated from the OpenAPI specification | each endpoint keeps its operation id; a test calling that operation is linked (inferred, `test-client-operation`) |
| Fineract | One shell script that does not parse made **every** analysis partial | a structure-only file (never read for routes, calls or data) that does not parse matters only when the change edits it |
| Fineract | Test helpers were reported as affected components; 34 "field added, read by 0 methods" lines for one class | helpers in test code are traversed but not reported; added fields are one line per class |
| microblog | Blueprint routes lost their `register_blueprint(url_prefix=)` when the blueprint was imported from its package | the router is identified where it is defined, not where it is used |
| microblog | `tests.py` was not a test file | `test*.py` (unittest's own pattern) |
| Django | `include([path(...), ...])` could not be followed; `urlpatterns = [...] + static(...)` lost the `api/` prefix | both read |
| NestJS | `app.setGlobalPrefix('api')` ignored | applied to every controller |
| NestJS | An import's quote style counted as a code change | JavaScript / TypeScript formatting (quotes, semicolons, trailing commas) is not a change |
| gin | Routes on a `*gin.RouterGroup` parameter had no prefix; test routes counted as endpoints; inline handlers named by their whole source | group prefixes followed across packages; `*_test.go` routes are not endpoints; an inline handler belongs to the function registering it. **20 / 20 endpoints** |
| gin | Comment-only `doc.go` files gave 29 findings | every tree-sitter language now records its shape outside functions (Go, C#, Kotlin and the 39 structure-only languages) |

### Final results

| | Fineract | 5 new repositories |
|---|---|---|
| Registration (scan + graph) | 278 s | 7–17 s each |
| Endpoints vs source | 949 / 949 JAX-RS | jhipster 38, microblog 35, Django 21, NestJS 21, gin 20 (all checked by hand against the source) |
| Analyses | 6 open PRs: 74–112 s; 5 historical commits: 95–116 s (an old commit with 2,233 files never read before: 196 s) | 25 commits: median 14 s, P95 53 s |
| Exact revisions (AC-001), reproducible (AC-015) | all | 25 / 25 |
| Production functions missed | 0 | 0 |
| Tests or locations named that do not exist | 0 | 0 |
| Cards equal code | — | 25 / 25 identical |
| Stored code (sampled lines found) | 0 / 660 | 0 / 660 |
| Status | partial only where the configured depth or result limit was reached, which is reported (AC-012) | 24 complete with gaps, 1 partial (result limit) |

Still limited:
- A change to central code in a very large system (Fineract's command bus, its loan schedule) reaches more than the default 200 results, so the analysis is `partial` by design. Raise `max_results` for such repositories if a complete list is wanted. *(Round 3 removed the default limits: these analyses are now complete.)*
- The first analysis of an old revision pays for reading that revision once (196 s here). Pull requests on a current base do not.

## 0. After the fixes (same day, same 25 commits and PR)

Every problem in section 3 is fixed, the limitations included. Each fix has a regression test
(`development/tests/test_real_repo_regressions.py`, 19 tests). The whole check was then run again on fresh installations.

| | Before | After |
|---|---|---|
| Findings in an unrelated repository (3.7) | on every `/owners` change | **none** |
| requests 2144213c30, an annotation change (3.3) | 99 findings | **0** |
| FastAPI 08dd87d0f2, a comment removed (3.1, 3.3) | 4 invented breaking API changes, 5 findings | **0** |
| express 8c2fcfcb7d, JSDoc typos (3.3) | 2 findings | **0** |
| express 89f198c6a5, `req.socket` over `req.connection` (3.9) | file-level, 0 findings | **`protocol` and `host` modified** |
| spring-petclinic PR #2759, `@ModelAttribute` (3.2) | 0 entry points, "no existing tests" | **4 entry points, 8 API checks to run with their tests; the PR's 3 new tests marked "added by this change"** |
| spring-petclinic 1a87d2987d, `@InitBinder` methods changed | 0 findings | **13 handlers affected**, which is correct: Spring runs those methods before every request |
| microservices a3f9d06d36, `@Valid` added to customers-service `POST /owners/{id}/pets` | 0 findings (all 8 services were "api-gateway") | **genai-service's call found** (fully resolved, source-confirmed) |
| Tests or locations named that do not exist at the new revision (3.5) | 1 test, 3 locations | **0** |
| Unparsed files (3.6) | 1 (Python 3.14 syntax) | **0** |
| Status | 22 `partial`, 3 `complete_with_gaps` | **24 `complete_with_gaps`, 1 `partial`** (a genuine traversal depth limit, AC-012) |
| Cards equal code | 24 / 25 (Windows long path, 3.8) | **25 / 25** |
| Reproducible (AC-015), exact revisions (AC-001) | 25 / 25 | **25 / 25** |
| No stored code | 0 of 300 sampled lines | **0 of 300** |
| Analysis time (median / P95 / max) | 15.6 s / 17.7 s / 18.6 s | 19.4 s / 22.2 s / 40.6 s (the 40.6 s run included downloading two commits) |

Also changed during the fixes:
- **Tests are no longer counted towards the 200-result limit.** In requests b294b08fe3, 234 tests linked by naming filled the limit and marked the analysis partial. Tests are leaves, so they now have their own limit.
- **Each entry point lists its own tests,** not every test reached through shared code.
- **A changed constant, field or class gets a unit check** in the test pyramid.
- **The report page shows these changes with their effect.**

How each problem was fixed:
- **3.1** Endpoints and schemas are paired per handler. A path declared twice is never compared as one endpoint; it is listed under "routes not resolved" instead. FastAPI `include_router(prefix=)` and Flask `register_blueprint(url_prefix=)` prefixes are applied across files.
- **3.2** These are now linked to every handler they run for:
  - Spring `@ModelAttribute`, `@InitBinder` and `@ExceptionHandler` methods, and `@ControllerAdvice` methods within their `basePackages`;
  - FastAPI `Depends`, `Annotated` dependency aliases and `APIRouter(dependencies=)`.
- **3.3** An edit outside functions is classified from the file's shape (names and hashes, no code):
  - comments, formatting, docstrings, imports and plain annotations change nothing;
  - a module constant reaches only the functions that read it;
  - a class field reaches only the methods that read it;
  - a class declaration reaches its methods and subclasses.
  JavaScript functions are read in the Express style too: assigned, passed by name, or registered under a name.
- **3.4** A call counts as HTTP only if it has a URL-like argument, or uses a receiver that is not an ORM session. Relative imports, the standard library and the repository's own package are not "generated clients".
- **3.5** What the change deletes is dropped from the impact, and tests the change adds are listed.
- **3.6** Python 3.12–3.14 syntax is read. A parse failure elsewhere makes an analysis `partial` only when the change reaches something another repository could use; otherwise it is listed under "parse failures elsewhere".
- **3.7** Each sub-folder with its own `spring.application.name` or `tia-services.yaml` is its own service.
- **3.8** Every git call passes `core.longpaths`.
- **3.9** Routes in `test/` folders are tests. Coverage says `files_analysed`. The Scan column shows the scan of the current commit and names its trigger in words. A file-level-only change says its impact is *unknown*, not none.

Still a limitation:
- Services of one monorepo share the repository's database identity (ADMIN-GUIDE section 18i).
- Python syntax that cannot be rewritten line by line (some 3.12 f-string forms) still fails a file, and the report says so.

## 1. Requirements met (first run)

| Requirement | Result |
|---|---|
| Fetching from a real host (plan S1) | All 5 registered by `https://github.com/...` URL. **50 scans; 47 complete, 3 complete with gaps (they finished, with gaps listed)**; median 3.2 s, longest 6.1 s. |
| No stored code ("zero means zero") | 300 real code lines sampled from the 5 repositories: **none** found in any of the 2,876 database rows (44 tables) or any data file. No code was left behind (`stored-code` and `workspace_leftovers` empty, the scan folder is empty). |
| Cards equal code | **24 of 25 reports identical** to the code-based ones. The one difference is a Windows long-path failure on the code side, and there the cards were the correct ones (see 3.8). |
| AC-001 exact revisions | 25/25 |
| AC-015 reproducible | 25/25 reproduce identically |
| FR-012 changed functions (production code) | Every function TIA reported as changed was really changed, and TIA reported every production function that changed in Java and Python. The only functions it left out are test methods: changed test code is not reported as a changed component. |
| AC-023 Spring endpoints with locations | spring-petclinic 17/17, microservices 16/16 (class-level `@RequestMapping` prefixes applied, lines correct) |
| Python endpoints | FastAPI template 23/23 |
| AC-017 no invented entities | requests (a library): 0 endpoints, correctly |
| AC-006 tests | Every test TIA named exists and contains that name. The one exception: a test file deleted by the same change (3.5) |
| AC-018 resolution transparency | Every call site TIA could not resolve is listed with file, line and a reason, and the rate is reported. Some of the listed calls are not real HTTP calls (3.4) |
| AC-019 inference labelling | The inferred finding is labelled `inferred`, names its rule and is capped at Medium |
| AC-009 failed parser | The one file TIA could not read is reported, never hidden (but see 3.6 on its effect) |
| Performance (P95 ≤ 2 min per PR) | Analysis median 15.6 s, P95 17.7 s, max 18.6 s; registration 7 to 9 s per repository |
| Real GitHub PR | PR #2759 fetched, analysed and recorded. Its eight scan stages, the pyramid, the three exports and the UI all work |
| Web UI on real data | Repositories, Scan column, Pull requests list and detail, level tabs, keyboard, exports, Administration › Scans ("No repository code is kept", 82 rows): no console errors |

## 2. Database size (plan S2, small landscape)

After 52 commits were analysed, the database was **36 MB**:

| Table | Size | Rows | Size per row |
|---|---|---|---|
| graph_versions | 17 MB | 52 | about 330 KB per analysed commit |
| file_extracts (file cards) | 3.6 MB | 2,324 | about 1.6 KB |
| extractions | 2.9 MB | 52 | |
| commit_cards | 1.2 MB | 52 | about 22 KB |

Graph versions are the part to watch at 500 repositories, not the cards.

## 3. Problems found (by importance)

### 3.1 Invented breaking API changes when two endpoints share a path (bug)
- **Seen in:** FastAPI template, commit 08dd87d0f2 "Remove unnecessary comment". It removes one comment line in `db.py`.
- **What TIA reported:** 4 *breaking* API changes ("authorisation none -> superuser" on `GET /`, `POST /`, `DELETE /{id}`, and "required parameter `user_in` added") plus 5 findings.
- **Cause 1:** [contracts.py](../../../tia/contracts.py) `diff_contracts` builds `head_by_key = {(method, path): endpoint}`, which keeps only the last endpoint per key. Each base endpoint is then compared with a different router's endpoint.
- **Cause 2:** In that version of the template, router prefixes come from `include_router(users.router, prefix="/users")`. TIA does not apply them, so `items` `GET /` and `users` `GET /` get the same key.
- **Fix:**
  - Compare endpoints by (handler, method, path), or detect duplicate keys and report them as an unknown.
  - Apply `include_router(prefix=...)` (and Flask blueprint prefixes).

### 3.2 Methods Spring calls implicitly are not linked to endpoints (false negative)
- **Seen in:** spring-petclinic PR #2759. It changes `PetController.findOwner` / `findPet`, which are `@ModelAttribute` methods. Spring runs them before **every** handler in the controller, so all four `/owners/{ownerId}/pets/...` endpoints change behaviour (an error page becomes 404).
- **What TIA reported:**
  - 0 entry points, 0 findings, 0 API tests.
  - "Existing tests: none, write" for both methods, although `PetControllerTests` tests those endpoints and the PR adds 30 lines of tests there.
- **Fix:** link `@ModelAttribute`, `@InitBinder` and `@ExceptionHandler` methods to every handler of their controller, and `@ControllerAdvice` methods to every handler.

### 3.3 Any edit that is not inside a function becomes a "file-level change" and floods the report (noise)
- **What happens:** [impact.py](../../../tia/impact.py) counts a file as covered only when one of its functions changed. Any other edit marks **every function in the file**, and all their callers, as impacted:
  - a comment
  - a whitespace change
  - a type annotation on a class attribute
- **Seen in:**
  - requests 2144213c30: `reason: str | None` → `reason: str` gave **99 findings** of unknown severity.
  - FastAPI 08dd87d0f2: a comment inside `init_db` gave 5 findings.
  - express 8c2fcfcb7d: JSDoc typo fixes gave 2 findings.
- **Fix:**
  - Treat a file that parsed and whose functions are all unchanged as "no functional change". Comments and whitespace change nothing.
  - Report a changed class attribute or annotation as a change to that class, not to the whole file.

### 3.4 Database calls counted as outbound HTTP calls (noise, lowers the reported resolution rate)
- **FastAPI:** `session.get(Item, id)` (SQLModel) is listed as an unresolved HTTP call (9 call sites, "URL expression not statically resolvable: Item").
- **requests:** calls between the library's own modules are listed too (37 call sites).
- **Effect:** the reported resolution rate is 5.7% (3 of 53), while the real HTTP calls resolve much better.
- **Fix:** treat a call as HTTP only when the receiver is a known HTTP client (`requests`, `httpx`, `aiohttp`, `RestTemplate`, `WebClient`, `RestClient`, Feign), not any `.get(`.

### 3.5 Callers and tests deleted by the change are still reported (bug)
- **Seen in:** FastAPI f8dd304eeb. It deletes `tests_pre_start.py` and `test_backend_pre_start.py`.
- **What TIA reported:** `main` in `tests_pre_start.py` as an impacted caller, and recommended running `test_init_successful_connection`. Both no longer exist at the proposed revision.
- **Fix:** take impacted callers and recommended tests from the proposed revision. A caller deleted by the change is not impacted.

### 3.6 One unreadable file anywhere marks every analysis `partial` (noise)
- **What happened:** one FastAPI file uses Python 3.14 syntax (`except A, B:` without brackets). TIA's Python reader runs on Python 3.11 and cannot parse it.
- **Effect:** after that, **every** analysis in the landscape was `partial`, including all Java ones that have nothing to do with it ([impact.py](../../../tia/impact.py), `parse_failures` in the status rule).
- **Why it matters:** in a landscape of 500 repositories, `partial` would almost never mean anything.
- **Fix:**
  - Count only parse failures in repositories the analysis reached.
  - Run TIA on Python 3.14, or read Python with tree-sitter when `ast` fails.

### 3.7 One service per repository: monorepos are mislabelled (limitation, not documented)
- **What happens:** TIA names a repository's service from one `tia-services.yaml` or one `spring.application.name`. In spring-petclinic-microservices, all 8 services are labelled `api-gateway`.
- **Effect:**
  - genai-service's call to customers-service's `/owners` looks like a call to itself.
  - TIA then matches the only other `/owners` it knows, in the **unrelated** spring-petclinic repository, as an inferred "unique path match". That false finding appears on every change touching `/owners`.
- **Fix:** one service per folder that has its own `spring.application.name` (or `tia-services.yaml`); document the limitation until then.

### 3.8 Code reader fails on long paths on Windows (minor, affects local paths only)
- **Cause:** [gitutil.py](../../../tia/gitutil.py) `read_file` runs `git show rev:path` without `core.longpaths`. It fails ("Filename too long") for this path in the microservices repository, which is 200+ characters.
- **Effect:** this was the only difference between cards and code; the card side was right.
- **Fix:** pass `-c core.longpaths=true` to git.

### 3.9 Smaller points
- **Express (JavaScript):**
  - Only file-level analysis, and TIA says so ("Symbol-level comparison unavailable").
  - A real change (`req.protocol` now reads `socket` instead of `connection`) gave 0 findings and the standard "No downstream impact identified … not proof" message. That wording is easy to misread when nothing could be compared.
- **Express test routes:** 148 of its 200 inventory "endpoints" are routes declared in `test/` files. Java leaves `src/test` out; JavaScript `test/` folders should be left out too. `test/req.protocol.js` was also counted as a changed product file.
- **Coverage label:** coverage says `python_files_analysed` for Java and JavaScript repositories too.
- **Scan column:** in section 1 it shows the latest scan (often a `merge_base` scan of an older commit), not the repository's current commit. It looks as if the repository is at that older commit.

## 4. Not covered by this run
- **Other hosts:** GitLab, Bitbucket and Azure DevOps fetching (only GitHub was used).
- **Large repositories and 500-repository scale:** not measured.
- **PR follow-ups:** a second push to a PR (`since_last_push`) and the PR comment being posted. The PRs are not ours to push to or comment on.
- **The Code Scanner CLI:** not used against these repositories.
