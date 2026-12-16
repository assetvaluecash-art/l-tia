# TIA release note: 10 December 2026

For administrators and testers. This release reads OpenAPI documents fully and makes pull-request results more accurate.

## Before you upgrade

- **Update the Code Scanner together with the server.** The extractor versions changed (`py-12`, `java-10`, `oa-1`), and the
  server refuses cards from an older scanner, asking for an update.
- **The first scan of each repository after the upgrade reads every file again**, like a first scan. Later pull requests read
  only changed files, as before.
- **The first analysis of an open pull request after the upgrade restarts its comparison.** "Since the last push" says so instead
  of listing TIA's own changes as changes in the pull request.
- **Service names can change** in a repository that holds several Python projects (folders with `pyproject.toml`, `setup.py` or
  `setup.cfg`): each project becomes its own service, named by the project. To keep one service for the repository, add
  `python_project_roots: false` to its root `tia-services.yaml`.

## What testers see

**OpenAPI documents:**
- **Any file name.** A specification is found by its content, so `docs/payments-api.yaml` and `docs/api/v1.yaml` are read too.
- **Summaries.** Each endpoint shows its one-line summary beside `METHOD /path`, in Ask TIA and in reports. A label you write
  in `tia-services.yaml` (`entry_points:`) still wins.
- **Error responses are part of the contract.** Each 4xx/5xx response, with its body fields, now counts. Removing a documented
  error, or changing an error body, is a contract change.
- **Consumers.** A consumer whose code checks the removed status (`resp.status_code == 409`,
  `HttpClientErrorException.Conflict`) gets a breaking finding. One that does not check it gets an informational one.
- **Deprecation.** Marking an endpoint deprecated is reported to its consumers.
- **Parameters.** Removing a request parameter, or changing its type, is now reported.
- **References to other files.** `$ref: common.yaml#/components/schemas/Error` works. A change to `common.yaml` alone is
  seen in every endpoint that uses it. References that leave the repository, or cannot be found, are listed as unknowns.
- **Specification drift.** Where the specification and the code disagree, a pull request is told only about what it adds (a low
  finding). Older differences are counted once. A documented error TIA does not see the code return is listed as unverified,
  never as a finding.
- **Tester pack.** It has one negative test per documented error, with the expected answer; you supply the input that triggers
  it. Errors that most endpoints of a service share (401, 500) are listed once for the service.

**Pull-request results:**
- **Tests found by import.** Python tests are linked to the code they import, even when the package sits in a sub-folder
  (`ingestion/<project>/kbf/...` imported as `kbf...`). Of several copies of a package, the nearest one is meant.
- **Name-only matches.** A test linked only by its file name (`test_api.py` to `api.py`) is marked "(by name)". It goes under
  "confirm first", not "run". When a name matches several equally near modules, nothing is linked, and the report says so.
- **Breaking endpoints with no known consumer.** A breaking change to an endpoint's own contract (its route, parameters,
  request or response body, or errors) that no analysed repository calls is now a High finding that needs attention, because callers outside the analysed repositories cannot be seen. Paths you list under
  `internal_paths:` in `tia-services.yaml` get Medium.
- **Outbound calls are counted honestly.** These are not counted as calls to other services: calls to the caller's own service,
  calls from test code, calls into the repository's own packages, and library calls (such as `docx`). The coverage line says
  what was left out and why. Two services that expose nearly the same endpoints (two versions of one service) are never
  linked by path.

## New settings in `tia-services.yaml`

| Key | Meaning |
|---|---|
| `internal_paths:` | Path prefixes of endpoints only your own systems call. A breaking change there with no known consumer is Medium, not High. |
| `python_project_roots: false` | Keep a repository with several Python projects as one service. |

## Severity rules added

`SEV-BREAKING-NO-KNOWN-CONSUMER` (High), `SEV-BREAKING-INTERNAL-NO-KNOWN-CONSUMER` (Medium), and `DRIFT-UNDOCUMENTED` /
`DRIFT-NOT-IN-CODE` (Low). Like the other rules, each can be overridden in the tenant configuration (`severity.overrides`).
