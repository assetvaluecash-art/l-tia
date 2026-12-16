# TIA across languages: 19 repositories, 20 languages

13 December 2026. Harness: `tools/large_eval/` (the same independent checks as `BANKING-REPOS-EVALUATION.md` and
`LARGE-REPOS-EVALUATION.md`).

## 1. What TIA reads

* **Six full extractors**: Python, Java, Go, C#, Kotlin, JavaScript/TypeScript (React and Vue screens included). They find endpoints,
  outbound calls, schemas, data access, tests and the code between them.
* **Forty structure-only languages** (`tia/lang/generic.py`): C, C++, Rust, Ruby, PHP, Swift, Scala, Dart, Elixir, Erlang, Haskell,
  Lua, Perl, R, Julia, Objective-C, Fortran, Ada, Pascal, Bash, PowerShell, Solidity and others. They give functions, classes, calls,
  imports and tests, **not endpoints**: a change reaches functions and tests, never an API.
* **Not read: COBOL and the mainframe** (JCL, copybooks, CICS maps). The parser grammar for COBOL loops forever, so it was left out.

## 2. Results (final code; two or three of each repository's own recent commits replayed)

| Repository | Language | Files | Endpoints found (regex) | Tests found / linked | Plan items per commit |
|---|---|---|---|---|---|
| saleor/saleor | Python (Django, GraphQL) | 4,743 | 22 + 432 GraphQL | 13,229 / 12,977 | 3, 14 |
| netbox-community/netbox | Python (Django REST) | 2,329 | 928 (385 declarations) | 6,043 / 4,893 | 10, 3 |
| redis/redis | C | 1,962 | (not a web service) | 493 / 375 | 772, 779 |
| drogonframework/drogon | C++ | 597 | none read | 5 / 2 | 344, 322 |
| CrowCpp/Crow | C++ | 219 | none read | 173 / 164 | 29, 1 |
| excalidraw/excalidraw | React / TypeScript | 1,465 | (front end) | 2,720 / 1,643 | 9, 4 |
| react-redux-realworld-example-app | React / JavaScript | 45 | (front end) | 0 | 0, 0 |
| immich-app/immich | TypeScript (NestJS), Dart, Svelte | 3,805 | 331 (333) | 5,249 / 1,982 | 1, 3 |
| mastodon/mastodon | Ruby on Rails | 10,138 | 724, 682 with their handler (461 declarations) | 6,126 / 5,480 | 4, 2,094 |
| koel/koel | PHP (Laravel), Vue | 3,224 | 205, 165 with their handler (154) | 4,347 / 2,574 | 0, 4 |
| LemmyNet/lemmy | Rust | 1,490 | 0 (223) | 432 / 410 | 27, 3, 270 |
| vapor/vapor | Swift | 920 | 0 (117) | 751 / 610 | 0, 0 |
| lichess-org/lila | Scala | 16,727 | 0 (routes file) | 813 / 622 | 10, 1,734 |
| plausible/analytics | Elixir (Phoenix) | 2,206 | 201, 197 with their handler (220) | 7,000 / 6,560 | 2, 1 |
| Kong/kong | Lua | 2,534 | 147 from OpenAPI (74) | 5,992 / 4,485 | 1, 28 |
| PostgREST/postgrest | Haskell | 487 | (generated at run time) | 137 / 123 | 9, 1 |
| emqx/emqx | Erlang | 5,552 | 2 + 23 spec | 847 / 653 | 2, 22 |
| mojolicious/mojo | Perl | 409 | none read | 6 / 4 | 216, 214 |
| aws-mainframe-modernization-carddemo | COBOL, JCL, CICS | 329 | none | **0 functions, 0 tests** | 0, 0 |

* **No claim was wrong**: 133 of 133 run commands, 20 of 20 style references; of 34 places to write a new test, 20 are existing test
  folders and 14 proposed new ones. Every plan was the same when built twice. No graph schema violation in any repository.
* Ingest took under a minute for all but Immich (132 s); one commit's analysis took seconds to a minute.
* In the structure-only languages most listed tests have no run command (999 of 1,132): TIA knows the test runners of its six full
  languages, not of Ruby, PHP, Elixir, Rust or C.

## 3. Defects found and fixed (each with a test in `tests/test_large_repo_findings.py`)

* **Django (NetBox: 0 of about 900 routes found).** The whole site is mounted under `path(settings.BASE_PATH, include(...))`, a prefix
  set at run time; the API uses NetBox's own router class; the API url modules import nothing from Django (`urlpatterns =
  router.urls`). All three are followed now: 928 endpoints with their viewset handlers.
* **C headers (Redis: 130 files failed).** A header of declarations whose braces open in one preprocessor branch (`#ifdef __cplusplus
  extern "C" {`) has a small parse error and nothing to extract; it failed, and every Redis analysis was "partial". A file now fails
  only when most of it does not parse (16 left, which genuinely do not).
* **C++ Catch2 and Boost.Test (Crow: 0 tests).** `TEST_CASE("name", "[tag]") { ... }` is a test now: 173 found, 164 linked.
* **TypeScript tests (Excalidraw: 0 of 2,720 linked).** A test is linked to the functions it calls in the modules it imports by
  relative path: 1,643 now.
* **Graph schema**: a test class in C++ made an inheritance relationship from the test node (drogon); PL/pgSQL functions calling one
  another (Lemmy, PostgREST) were not allowed. Both fixed.
* The harness itself only picked commits touching its own list of source extensions, so the C, C++, Rust and Swift repositories had no
  commit replayed in the first round; fixed and run again.

## 4. Still weak, by language

* **Mainframe / COBOL: nothing is read.** For CardDemo (39 COBOL programs, 62 copybooks, 47 JCL jobs, 21 BMS maps) TIA finds no
  function, no call and no test, and every change is "a file-level change of unknown effect". Supporting it needs a COBOL reader of
  its own (paragraphs and sections as functions, `PERFORM` and `CALL` as calls, `COPY` as imports, `EXEC CICS LINK/XCTL` and `EXEC SQL`
  as program and table access, JCL steps as entry points), not the grammar that was left out.
* **No endpoints for actix/axum (Rust), Vapor (Swift) or Mojolicious (Perl)**: these are structure-only, so a change never reaches an
  API there. Rails, Laravel and Phoenix were in the same position and have route-file readers since 13 December (section 5).
* **A change outside any function** in a structure-only language (a Scala class header, a Ruby module constant) is a file-level change:
  every function of the file is treated as changed, so an exception class used everywhere reaches thousands of functions (Lila: 1,734
  items) - honestly labelled "unknown, confirm first", but noisy.
* **Calls are linked by name** in the structure-only languages, so a change to a widely used C or Perl function reaches hundreds of
  items (Redis 772, Mojo 216).
* **Perl tests**: `.t` scripts made of `ok()` / `is()` calls give almost no tests (6 in Mojo).
* **TypeScript tests importing workspace packages by alias** (`@excalidraw/common`) and **front ends calling the API through their own
  client** are not linked.

## 5. Rails, Laravel and Phoenix endpoints (added 13 December 2026)

Route files are read now (`tia/extract_routes.py`; what is followed: `ADAPTER-SDK.md`, "Route files"), and each route is linked to the
controller method that handles it, inherited actions included, so a change to the method reaches the endpoint.

| Application | Endpoints before | Endpoints now | With their handler | Without one, and why |
|---|---|---|---|---|
| Mastodon (Rails) | 4 | 724 | 682 | 17 actions with no method (Rails renders a template for them), the rest redirects |
| Koel (Laravel) | 0 | 205 | 165 | 34 actions `apiResource` declares that the controllers do not define, 6 closures |
| Plausible (Phoenix) | 0 | 201 | 197 | 4 LiveViews whose `mount` a macro defines |

Counts differ from the regular-expression column of section 2 because one `resources` line declares up to seven routes.
