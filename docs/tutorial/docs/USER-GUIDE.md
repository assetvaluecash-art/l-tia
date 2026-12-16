# TIA user guide

For engineers, testers and release managers who use TIA to understand what a change affects. Administrators read the [administrator guide](ADMIN-GUIDE.md);
programmers read the [API reference](API.md).

## What TIA tells you

For a proposed change to one repository, TIA answers: **what else may be affected** (other services, endpoints, tests, database tables), **why** (the evidence path),
**how sure it is** (the evidence class), and **what it does not know**. The answer is a *Change Impact Report*. It is advisory: it never blocks a merge.

Evidence classes, from strongest to weakest:

| Class | Meaning |
|---|---|
| `source_confirmed` | found in source code: an actual call to the changed endpoint, resolved to it |
| `contract_confirmed` | a declared consumer contract names the changed endpoint |
| `inferred` | a likely match (for example a unique path), always labelled, **never presented as confirmed** |
| `stale` | seen earlier, but the repository could not be re-read; the relationship may no longer hold |
| `unknown` | TIA could not tell; listed under *Unknowns* |

The report's status says whether to trust its completeness: `complete`, `complete_with_gaps` (finished, but there are unknowns), `partial` (incomplete: a limit your organisation set was reached, a file did not parse,
or a source was unreachable) or `failed`. By default there is no depth or result limit: the whole impact of a change is followed, however large the repository. **Read the unknowns.** A clean-looking report with unknowns about unparseable files or unreachable repositories is not a clean bill of health.

## Signing in

Open TIA's address. If your organisation requires sign-in you will see **Sign in**: type your organisation's name, choose the provider, and sign in there.
What you can do depends on your role (shown next to your name): *viewer* reads; *engineer* also analyses and ingests; *release manager* also changes the configuration; *auditor* reads the audit log;
*administrator* manages people and access. Buttons you may not use are disabled.

You only see repositories you are allowed to read on the source-code host. For everything else TIA behaves as if it did not exist, and a report shows
"N finding(s) in repositories you cannot access were omitted". If you see no repositories at all, ask an administrator whether your GitHub login is on your TIA profile.

## 1. Bring in repositories

* **Git URL** (GitHub, Azure DevOps or any git server): paste the URL (and a token for a private repository; it is used for the clone and not stored).
* **Whole project or organisation**: discover and ingest everything you can access.
* **Upload a zip or a whole folder** from your computer (up to 2 GiB). Each upload is stored as a revision. Upload the same name again with changed code and use **Analyse vs previous upload**;
  no git host is involved. Folders such as `.git`, `node_modules` and virtual environments are skipped.
* **Local path** (development setups only).

TIA reads the code; it never builds or runs it.

Each repository shows its latest **scan**: the stages Received, Fetching, Reading, Understanding, Creating cards, Removing code (and
Analysing for a pull request), the files read and reused, any file not understood and why, and when the code was deleted. A failed scan has a
**Retry** button. Repositories read by your organisation's **Code Scanner** say "scanned by your Code Scanner": TIA never connects to them.

## 2. Look at the graph

The graph shows the dependencies TIA extracted from every repository's default branch: services, endpoints and schemas, functions and call sites, tests, database tables and columns.
Edge colour is the evidence. Click a node for details; double-click to focus on its neighbourhood; search by name, path or file.

**Ask the graph** answers four questions about one component, with no change involved (`GET /api/v1/graph/query`):

| Question | Answer |
|---|---|
| Who depends on it? | the code and entry points that reach it, the other services involved, the tests attached |
| What does it depend on? | the code it calls, endpoints of other services, data and event topics |
| Which tests cover it? | tests attached to it directly, or to code that uses it (and through what) |
| What does this test cover? | what the test is attached to and the code that runs behind it |

* Name the component as its method and path (the way an entry point is written in the report), or by its function, test, service, table or topic name.
* If several components have that name, TIA lists them and asks you to choose: it never guesses. If none has, it says so.
* Each row carries its evidence: a row marked **inferred** rests on a name match and is a lead, not a fact.
* Every answer lists its limits: consumers outside the analysed repositories are not visible, unresolved calls may hide consumers, and test links are static (a test names or calls the code; it was not seen to run or pass).

## 3. Analyse a change

Choose the repository that contains the change and say what the change is: a **branch, tag or commit** (compared with the base, by default the default branch) or a **pull request number**.
Press **Run analysis**.

What TIA looks at: changed endpoints and their compatibility (removed or moved routes, schema fields added, removed, retyped or made required), changed functions,
changed database migrations and the tables and columns they touch, and then who depends on those things, across repositories.

## 4. Read the report

* **Severity** combines the kind of change with how critical the affected service is. **Material** findings are the ones worth your attention; the others are listed for completeness.
* **Evidence** shows the class and how the link was resolved: R1 a shared or generated client, R2 a call whose host or configuration key resolves to a service (through the service map `tia-services.yaml`, or because the host is the service's name), R3 a declared consumer contract, R5 inferred from a unique path.
* **Tests** lists the tests that exercise the affected code, found by static association; it does not say they pass. A test the change itself
  adds is listed too, marked **added by this change**; a caller or test the change deletes is not listed (it no longer exists at the proposed
  revision).
* A test that calls a client generated from the OpenAPI specification (`fineractClient().loans().retrieveLoan(id)`) is linked to the
  endpoint of that operation id, as an *inferred* association (association `test-client-operation`). Helpers in test code are followed to
  find tests, but never reported as affected components.
* Calls are linked through the receiver's declared type where the code states it (Java fields, parameters, locals; Python `self`). A call
  whose receiver type is unknown and whose name is shared by more than 8 functions is not linked; the report counts these under *calls too
  ambiguous to link*.
* **What changed** is read symbol by symbol. An edit that touches no function is classified: comments, docstrings, formatting and imports
  are *no functional change* (nothing to retest); a changed module constant or class field reaches only the functions that read it; a
  changed class declaration reaches its methods and subclasses. Code the framework runs without being called (Spring `@ModelAttribute`,
  `@InitBinder`, `@ExceptionHandler`, FastAPI dependencies) reaches every endpoint it runs for. *File-level* analysis is left for files TIA
  cannot read symbol by symbol, and then the report says the impact is unknown, not none.
* **Unknowns** lists everything TIA could not see or evaluate: unreachable or stale repositories, files that did not parse, unsupported HTTP clients, consumers outside the analysed repositories,
  event consumers, compatibility aspects not evaluated, call sites it could not resolve, and credentials it withheld.
* The **What to do** column gives each finding's suggested remediation and a plain explanation of its severity rule; the PR comment lists the remediations under *Required verification*.
* **Architecture and structure** (derived context computed from the graph, not extracted evidence; it never adds or removes a finding):
  * a diagram of the services involved: the changed service outlined in red, affected services in amber, evidence links between them (dashed when inferred). Services you cannot access are left out and counted. The PR comment carries the same diagram in Mermaid, which GitHub draws;
  * in the changed repository: circular dependencies between files, highly connected files, and calls that go upward across folder layers (for example `lib/` calling `services/`). Each list says what to do; items touching your change are marked **on your change** and opened. Layers are guessed from folder names;
  * groups of files in the changed repository that call each other heavily, and the most connected files.
* A call whose function name matches several functions in the same repository is kept as an **inferred** link (rule `INF-CALL-AMBIGUOUS`) to each candidate, so it can still reach a finding; inferred links cap severity. On the graph (Functions level) these are orange dashed lines. Class inheritance is followed too (`INHERITS`, drawn with a hollow arrow from subclass to base class): changing a base class reaches its subclasses.
* The PR comment is shown as plain text; **Markdown (for GitHub)** shows what is posted, and **Copy for PR (markdown)** copies it. The page remembers your last analysis in this browser and shows it again when you come back.
* **Show on graph** draws the impact paths; **Show full JSON** shows everything. Every material finding links to its evidence; `GET /api/v1/impact-analyses/{id}/evidence` returns the evidence snapshot.
* A report is **reproducible**: the same revisions, extractor versions and configuration give the same report; re-running it on its evidence snapshot gives an identical result even after the repositories have moved on.
* Each analysis has a shareable page, `/analyses/<id>`, which pull-request comments link to. Opening it needs the same permission as the rest of TIA.

## 4a. What to test (for testers)

In the web UI the tester's view is in two places:
* the **What to test** block at the top of each analysis report;
* section **5. Tester views**, with these tabs:
  * *Common components & rule gaps*;
  * *Technical coverage*;
  * *Automation: APIs*;
  * *Automation: pages & locators*;
  * *Check one test case*.

The same information is available from the API and the command line described below.

### Which of my test cases to run again (regression selection)

If your written test cases are kept in a repository, the report opens with **Regression-test N of your M test case(s)**. Keep them in
`testcases/*.csv`, `*.yaml` or `*.json`, the export format of most test-management tools. Each case lands in exactly one list:

| List | Meaning |
|---|---|
| **Test case to run again** | the case names an API endpoint the change reaches, or a screen (page route) that calls one. The *why* names the endpoint, the change effect and the chain from the change. |
| **Not affected by this change** | the case names endpoints or screens the change does not reach. |
| **Could not be mapped - review by hand** | the case names nothing TIA can match: no *Entry point* column, and no route or plain-language name in its text. It is never treated as unaffected. |
| **Added or edited by this change** | the tester's new cases for the change itself: not regression. |

For the best matches, fill the *Entry point* column with the HTTP method and the route as the code declares them, or with the
screen's route.
The selection is static: *run again* means the change reaches what the case tests, not that the case will fail.

### Configuration and environment variables

The change may only change a setting, or start reading a new one. TIA reports both under **Configuration**:
* **A configuration file changes a key.** TIA reads `.env`, `.properties`, YAML (including docker-compose `environment:` and Kubernetes `env:`), INI, TOML and `appsettings`/`config`/`settings` JSON. Every function that reads the key is reached, so its entry points and test cases are selected.
* **The code starts reading a key.** TIA tells you which key, whether any configuration file in the repository sets it, and which other functions already read it. If no file sets it, the value must come from the environment, so make sure it is set in Dev before you test.

Keys match regardless of case and separators (`payments.base-url` = `PAYMENTS_BASEURL`). Values are never shown, only *added*,
*removed* or *changed*. Reads are found for Python, Java/Kotlin (`System.getenv`, `@Value`, `getProperty`), JavaScript/TypeScript
(`process.env`, Vite `import.meta.env`), Go and .NET.

### Entry points

After the regression list, **What to test** shows the things you can test without reading code. It has four parts.

* **Entry points to test**: every API endpoint the change reaches, in the changed service and in every analysed service that calls it. Each row gives:
  * the plain-language name its owners gave it, if any (see below);
  * **why** it is reached (the chain of code from the change to it);
  * the **change effect**;
  * the **tests found** for it and for the code between it and the change.

  Code that the change reaches but no analysed endpoint calls is listed separately, under *no analysed API endpoint*. It may be used by a screen, a job or a channel TIA does not analyse.
* **Change effect** of each changed function, and so of each entry point (the strongest on its path):

  | Effect | Meaning |
  |---|---|
  | `breaking` | a contract breaks (removed route or field, changed type, new required field), a removed function is still called, or a function's signature changed and its callers were not updated |
  | `behaviour change` | the logic changed (or the signature changed and its callers were updated): retest |
  | `compatible change` | a compatible addition (optional field, new function, removed code nothing calls) |
  | `no functional change` | documentation only (docstrings, comments, formatting): nothing to retest |
  | `unknown` | a file TIA could only compare as a whole |

* **Consistency checks**: two or more services in other repositories take data from the same changed endpoint. Call them for the same input and check they show the same records.
* **Possible rule gaps**: a shared endpoint's consumers do not all apply the same rule to its data.
  * Example: the statement PDF leaves out disputed payments (`not p['disputed']`) and the payments screen does not.
  * TIA names the shared endpoint, the rule, where it is applied (function, file and line) and where it is missing.
  * If the rule should apply everywhere, this is a defect; if not, confirm the difference is intended.
  * When the change moves the rule into the shared service itself, it says **Rule moved into the shared service**: test every consumer, including those that already applied it.
  * A rule counts only when it tests a field of the shared endpoint's **declared response schema**. Only confirmed relationships are used.

To give entry points plain-language names, add them to the owning repository's `tia-services.yaml`. Each key is the HTTP method (any case) and the route as declared in the code:

```yaml
entry_points:
  get /statements/{account_id}/pdf: Monthly statement PDF
```

**Before any change**, `GET /api/v1/graph/shared-components` (or `tia shared-components --repo NAME=PATH ...`) lists:
* the endpoints and functions most entry points depend on, so a change to them needs the widest testing;
* every rule gap in the landscape.

### Business test cases from Knowledge Fabric

When your administrator has connected TIA to Knowledge Fabric ([KF-BRIDGE.md](KF-BRIDGE.md)), the report also has a **Business impact** section (web UI under *What to test*, the report page, the PR comment, MCP `get_business_impact`):
- the business systems the change affects (the changed service and every service with a material finding), each with its requirements, processes, open defects and incidents from Knowledge Fabric;
- the **Knowledge Fabric test cases** that cover those requirements, with the requirement each one covers and whether it is also in your repository suite. A test case marked *not in your repository suite* is one only the business testers hold: plan it with them;
- how each system was linked: *declared* (by an owner or administrator), *ID match*, or *name match (inferred)*. Treat inferred links with care until someone confirms them;
- the forms, data entities and business rules the change touches (a dropped column shows the data entity it stores and the test cases on its requirements), and the **user stories** named by issue keys (`PAY-4521`) in the change's commit messages, or in the pull request's title and branch when the host sent them;
- the **products affected**, when your administrator has mapped repositories to Knowledge Fabric's business tree (domain > product line > function): one row per product line, with the services that reach it, the entry points to test and the business test cases. The headline starts with them ("Affects Retail Cards (consumer_retail)."). A product reached only because a linked business system sits there is marked *inherited*, which is *inferred*.

In the report, **Only test cases not in your repository suite** hides the ones you already hold, and **Export business test cases (CSV)** gives the list to hand to business testers. Each business system name opens the Links tab of section 5c filtered to it.

Every report also records the issue keys its change names (`change.issue_keys`), so a Knowledge Fabric question about a story finds its analyses.

### 5c. Knowledge Fabric

**Which business area your code belongs to.** As in Knowledge Fabric's Ingestion Studio, each repository is scanned under a domain and
product line you choose: when you register a repository (section 1), pick *Knowledge Fabric domain › product line* (the list is exactly what
Knowledge Fabric offers for your organisation). Its code is then linked only to the business systems, forms, data entities, rules and test
cases Knowledge Fabric ingested under that product line. A repository with no choice yet is scanned but not linked; it is listed in the
*Gaps* tab. An administrator can set or change the choice later (`PUT /api/v1/repositories/{name}/kf-scope`).

The section shows and runs the bridge without JSON or the API. A **status strip** is always visible:
- the state: *Off*, *Not bound* (the operator has not connected your organisation to its Knowledge Fabric customer yet), *Never run*,
  *Running*, *Failed* or *Connected*;
- the customer and the domains;
- the time and reason of the last run;
- how many links of each kind there are, with links to the items to review and the gaps;
- **Relink now** (engineers). While a bridge job runs, the page follows it and reloads when it ends.

Seven tabs (arrow keys move between them; the page remembers the last one):

| Tab | What you do there | Who |
|---|---|---|
| **Status** | the last run in detail: how long it took, links added, kept and removed, warnings, the last failure, the next automatic check; whether Neo4j is configured on the server. *How the review is going*: open items by kind and age, the time to a decision, the share of links confirmed versus guessed, and how often links found by name are rejected (with advice to switch name matching off when most are) | everyone |
| **Connect & settings** | the four-step setup when the bridge is off: (1) check the connection, (2) choose the customer, (3) all domains or some, (4) options, then *Save and run the first link*. When it is on: the same form, the **aliases** (code name → Knowledge Fabric name, or `id:<entity id>` to name one of two items with the same name), and **Turn the bridge off** (by default it also removes TIA's links from Knowledge Fabric's graph) | release managers, administrators |
| **Links** | every link of the last run with its evidence (*source-confirmed*, *contract-confirmed*, *inferred: please confirm*) and how it was found; filters by kind, evidence, way found, domain and text; *Export CSV*. A guessed link has **Confirm** / **Reject**; a link from a tenant alias has **Remove alias**; a reviewed one has **Undo**; *details* shows the entity id and the id check | everyone; decisions by engineers |
| **Gaps** | one card per kind of gap, each in a sentence, with the fix next to the row: *Link to …* (suggested names first), a typed name, *Use this one* for a name that matches several items, *Fix alias*, *Fix domains*. A fix saves an alias as a new configuration version; the bridge relinks when automatic relink is on | fixes by release managers, administrators |
| **Review** | the review queue (below), with tick boxes and **Confirm ticked** for many at once, keyboard shortcuts (*j*/*k* next/previous, *c* confirm, *r* reject, *l* later, *x* tick), and **Decided**: every decision with who, when and why, and *Undo* | everyone; decisions by engineers |
| **Products** | which domain and product line each repository serves (also reachable with **Product…** in the repository list of section 1) | release managers, administrators |
| **Ontology** | TIA's software ontology and the bridge ontology, readable, with *Download YAML* / *Download JSON* | everyone |

The views come from the last bridge run TIA stored, so they work even when Knowledge Fabric's database is down; only connecting, relinking and turning off reach it. A person who cannot read every repository sees the counts but not the names, and the Links and Gaps tabs explain why they are empty for them.

Links TIA is not sure of wait in the **Review** tab: links found by name, names that match several business items, suggestions, business rule pairs, product places, issue keys without a user story, and decisions whose business item disappeared. Engineers decide them (*Confirm*, *Choose*, *Reject*, *Later*, *Undo*); each decision is recorded with who made it and applies on the next bridge run.

**In the code graph (section 2)**, *Show Knowledge Fabric links* adds the business items next to the code: purple boxes (business system, form, data entity, business rule), joined by purple lines that are solid when confirmed and dashed when inferred. More than five items on one node become one "+N in Knowledge Fabric" box. Services have links at every level of detail; entities and tables at *Functions*. Clicking a node shows its Knowledge Fabric block at the top of the side panel: the linked items, their requirements, processes, open defects, incidents and test cases (marked *also in your repository suite*). *Product (Knowledge Fabric)* narrows the graph to the repositories of one product.

If the section is missing, the unknowns say why: the bridge has not run yet (`kf_context_unavailable`), or a service affected by the change is not linked to any Knowledge Fabric system (`kf_systems_unmapped`). The business context is the one captured by the last bridge run and is pinned in the analysis, so a reproduction shows the same list.

## 4b. Automation inventory (for automation testers)

`GET /api/v1/automation/api` (or `tia automation --repo NAME=PATH ...`) lists every API endpoint, as TIA reads it from the code. For each endpoint:
* **Inputs:** each path, query and header parameter and each request-body field. For each input:
  * mandatory or optional, and multi-valued (a list) or not;
  * the values it allows (enums, `Literal`, Java enums);
  * its limits: lengths, ranges, patterns, e-mail format.
* **Valid and invalid values** generated from those rules, including boundaries such as the lowest and highest allowed amount.
  * A pattern too complex to generate a value for is stated, not guessed.
* **Test matrix:**
  * one valid baseline request;
  * one case per invalid value (expected: rejected, 422 for FastAPI, 400 for Spring);
  * one case per boundary or allowed value (expected: accepted).
* **Error statuses** the handler answers with (for example 404 unknown account, 409 duplicate reference).

`GET /api/v1/automation/ui` (or `tia automation --ui ...`) lists every page of the front ends TIA can read (Angular, React, Vue, plain HTML). For each page:
* **Route.**
* **Elements**, each with:
  * a **locator** checked to be unique on the page, best first: test id, id, name, form control, aria label, label, text, placeholder. It comes in CSS, XPath and Playwright form;
  * whether it is **mandatory** (a `required` attribute or `Validators.required`);
  * its input rules, with valid and invalid values;
  * for a dropdown, its **values**: static, from a literal list in the component, or "dynamic" when they are loaded at run time.
  * An element that has no unique locator is flagged `position (fragile)`. An element repeated for each row of a list is flagged too.
* **APIs the page calls**, linked to the analysed endpoints.

**Expected responses.** Each endpoint's response in the graph ([GRAPH-SCHEMA.md](GRAPH-SCHEMA.md)) carries:
* its success status, the error statuses its code answers with, and its fields;
* **examples**, from two sources:
  * the OpenAPI specification (`example` / `examples`), for success and error responses alike;
  * what the repository's tests assert, for example `assert r.json()["status"] == "PENDING"`. These are marked *partial* when only some fields are checked.

### Automation script for a user flow

Tab **Automation script** in section 5 (or `POST /api/v1/automation/script`, or `tia script --repo ... --app web-portal --from /login --to /done`)
writes a Playwright test for a flow from one screen to another. To do so, it:
* finds the screens on the way from the links between them (`<Link to>`, `href`, `routerLink`, and `navigate(...)` / `router.push(...)` in code);
* fills every input with a valid value from its rules, using the recommended locator;
* clicks the button or link that moves on, waits for each API call the screen makes, and checks its success status.

What the code cannot tell is listed under *To review* and marked `TODO` in the script, for example:
* a route parameter's value;
* dropdown values loaded at run time;
* an element with only a position-based locator.

Review the script before running it with `npx playwright test`.

### Execution flow and design

Tab **Execution flow** in section 5 (or `GET /api/v1/graph/flows?endpoint=...`, or `tia flows --repo ... --endpoint "METHOD /route"`)
shows what an entry point runs, each step with its role in the design:
* the controller that handles it;
* the services and data access it calls;
* the other services it calls;
* the tables and entities it reads or writes;
* the topics it publishes to, and the business rules it applies.

Roles come from the folder (`controllers/`, `services/`, `repositories/`, `models/`), the class name (`...Controller`, `...Service`,
`...Repository`), or what the code does (reads data, publishes events, calls another service).

Below the flows, the **design** of each service lists its controllers, the models its API uses, and its main entities with the entry
points that read or write them. The order of calls inside one function is not recorded, so steps under one function are listed by name.

## 4c. Technical coverage: are my test cases enough?

`GET /api/v1/coverage` (or `tia coverage --repo ...`) lists the **technical aspects** each endpoint and page implies:
* it is exercised at all;
* each mandatory input left out is rejected;
* each input that breaks its rule is rejected;
* each allowed value is accepted;
* each error status is answered;
* each data rule on its path holds (for example, disputed payments left out).

For each aspect it lists which tests address it. Two kinds of test count:
* **automated tests** in the repositories: what they call, the request bodies and values they send, and the statuses they assert;
* **written test cases** kept in a repository under `testcases/` as CSV (a test-management export), YAML or JSON.
  * Columns are matched loosely: *ID*, *Title*/*Summary*, *Steps*, *Expected result*, *Entry point* (an API given as method and path, such as `POST` `/accounts/{id}/payments`; a page route such as `/accounts/:id/payments`; or an entry point's plain name), *Priority*.

Each aspect is `covered`, `partial` (some allowed values tested) or `missing`. Each endpoint and the whole landscape get a percentage. Written test cases that match nothing are listed.

**One test case as a query:** `POST /api/v1/coverage/test-case` with `title`, `steps`, `expected` and `entry_point` (or `tia coverage --test-case FILE`). It returns what that test case covers in its area and what it misses.

Coverage here is **static**. "Covered" means a test addresses the aspect, not that it passes.
* A written test case is matched by its text: it must name the field and use words such as "missing" or "invalid".
* Functional coverage against business requirements is a separate tool.

## 4c2. Tester pack for one change

Sections 4b and 4c cover every repository. The **Tester pack for this change** block of a report gives the same three answers for one change, limited to the entry points it reaches and the pages that call them:

1. **Retest and coverage gate.** Each entry point and page with a verdict: `covered` (every technical aspect is addressed by a test), `gaps` (the aspects not covered are listed) or `not evaluated` (TIA has no analysed entry point to measure, for example a consumer seen only in production traffic). The overall gate is `gaps` if any entry point has gaps, otherwise `not evaluated` if any could not be measured, otherwise `covered`. Linked tests that failed in the last CI run are named. Rule gaps and consistency checks are repeated here.
2. **UI locator pack.** The pages that call a touched endpoint, with each element's locator, mandatory flag, rules and dropdown values.
3. **API test matrix.** The touched endpoints with their inputs, valid and invalid values, generated cases and error statuses.

* The pack describes the changed repository **at its proposed revision** and the others at the revisions the analysis used.
* "Covered" means a test addresses the aspect, not that it passes. "Not evaluated" does not mean safe.
* **Show pack JSON** shows the pack (`GET /api/v1/impact-analyses/{id}/tester-pack`). **Show agent response** shows what an AI testing agent receives for this analysis (`POST /query/tia`, see KF-ADAPTER.md).
* You see only repositories you can read: entry points, pages and tests of the others are neither shown nor counted.

## 4c3. One plan per change for a test agent

A test automation agent gets everything it needs for one change in **one call**: the `get_change_test_plan` MCP tool,
`GET /api/v1/impact-analyses/{id}/agent-plan`, `GET /api/v1/agent-plan` with `repository` and `pull_request` (the newest analysis of
that pull request), or `get_change_test_plan` in the Python client. The plan (schema `tia.agent-plan/1`, published at
`GET /api/v1/agent-plan/schema`) starts with what to decide on and ends with the long lists:

* **summary**, **risk** (likelihood and impact, each with the reasons behind it), **selection** and **completeness** (what was analysed,
  what could not be read);
* **blind spots**: what could hide impact, such as a Go handler TIA could not find, an API document in a format TIA does not read yet
  (`.proto`, `.graphql`, AsyncAPI, WSDL, Postman ...), HTTP clients or data access it does not analyse, files that did not parse;
* the **blast radius** by kind (endpoints, screens, tables, consumers), each node with its distance from the change and its confidence;
* the **items**, in priority order. They are the test pyramid's items (section 5), each with what an agent would otherwise have to
  fetch or guess:

| Field | What it holds |
|---|---|
| `confidence` | `exact` (TIA read the link), `probable` (seen only at run time, or matched by a unique name), `heuristic` (inferred): a path is as strong as its weakest link |
| `check` | One action and one outcome where TIA knows them (for an endpoint: "with a valid request answers 200 with id, item, qty") |
| `endpoint` | The endpoint's inputs with their rules and valid and invalid values, success status, response fields, errors (documented, returned by the code with the line) and a request to send |
| `assertions` | Each expected result with its **source**: `spec`, `code_rule`, `code_status`, `business_test_case`, `http_semantics`, `framework_default` (a status TIA assumes), `regression_observed` (today's behaviour, which may hide a bug) ... |
| `preconditions`, `auth`, `side_effects` | Resources the request refers to, rows the handler reads, the caller's credentials as a reference (`TEST_CREDENTIAL_...`, an environment variable name, never a value), tables written and other services called |
| `existing_tests` | Each test with the command that runs it alone (`python -m pytest tests/test_app.py::TestWrites::test_create_order -q`, `mvn -q test -Dtest=...`, `go test ./pkg -run ...`, `npx playwright test ...`), from the runner configured in the repository |
| `write` | For a test to write: the file to put it in, the runner, and an existing test to copy the style of |
| `acceptance` | Whether the new test should fail before the change and pass after it, how many clean runs, the lines to cover |

**New endpoints.** An endpoint that is new in the change (a route nothing called before) is reported as a compatible change and becomes an
API item of its own (`new_endpoint`, priority must) with the full endpoint details: it is the first thing to cover, and nothing else in
the analysis reaches it. A route whose path changed is reported as a moved route, not a new one.

**Authentication.** An endpoint that needs credentials (a security scheme, an authorisation marker, a `current_user` dependency, or a
handler that takes an `Authorization` header) has an `auth` block: `credential_ref` (an environment variable name, never a value), the
roles it names, and `obtain_via`, the sign-in endpoints of the same service (`POST .../login`, `.../authenticate`, `.../token`) with the
fields they take. They are candidates: TIA does not know which the code accepts. The sample request sends `Authorization: Bearer <token>`.

**What the plan leaves out on purpose.** Limits true of every analysis (events over Kafka only, no consumers outside the analysed
repositories) are listed once as `standing_limits`. `blind_spots` are specific: the count of ambiguous calls, the files in unsupported
languages, API documents TIA does not read, and one line for configuration keys that changed but that no analysed code reads (the keys
are listed there; a deployment, a framework or another service may read them). Minified or oversized files (a vendored bundle) are
not analysed and are counted as not analysed, not as failures. `completeness` is `partial` only when something relevant is missing:
a file that did not parse, an unreadable repository, an unresolved handler or a truncated analysis.

**Statuses to leave to a person:** `confirm_first` (the link is inferred, or a generated candidate may not apply) and `needs_oracle` (TIA
sees that the behaviour changed, not what it should now be: the expected result comes from the pull request, its issue or the
specification).

**Generated test ideas.** Besides what the change reaches, TIA adds items from graph facts: security candidates from the OWASP API
Security Top 10 (a protected endpoint answers 401 without credentials; a role-limited one 403 without the role; another caller's id in
the path is refused; server-controlled body fields such as `owner_id` are not taken; inputs without an upper limit; a URL input on a
handler that calls out), the life cycle of a collection (create, read, update, delete, read again expecting 404), repeated PUT and
DELETE (idempotency), and a decision table for a changed function whose rule depends on several fields. They are pyramid items too, in
every export.

**Size.** `response_format=concise` (the default) stays under 30,000 characters, `detailed` under 48,000; the rest is behind
`page.next_cursor`. A concise plan leaves out the input checks of endpoints whose contract the change did not touch and counts them in
`page.folded`. `levels` and `min_confidence` narrow the plan.

**Results back.** Post them per item (`POST .../test-pyramid/results`) or as a CTRF test report (`POST .../test-pyramid/results/ctrf`),
each test naming its item's `result_key` in `extra.tia_item_id` or a tag `@tia-<result_key>`. The newest result decides: passed is
`covered_passing`, failed `covered_failing`, written `covered`; a skipped test covers nothing. The same report twice, or the same
`Idempotency-Key`, is stored once.

## 4d. Evidence beyond the code (CI, coverage, runtime, deployments)

When your pipelines push evidence to TIA (see the [administrator guide](ADMIN-GUIDE.md#15-evidence-ci-results-coverage-runtime-deployments)), the report also says:

* **For every relevant test**, these states, never merged into one another:
  * it exists;
  * it is associated (and how);
  * it `passed` / `failed` / was `skipped` in a named CI build, and whether that build was of the analysed revision;
  * it `executed` the component (per-test coverage);
  * it `validated_contract` (it calls the affected endpoint and passed on the analysed revision).
  * Without CI results it says `no_ci_results`; without per-test coverage, whether a test executed a component is *unknown*, not "no".
* **Recommended tests**, each with the reason it is relevant: priority 1 executed the changed code, 2 is associated with an affected component, 3 by
  naming only. Tests not listed are **not** shown to be safe to skip.
* **Without test evidence**: affected entry points and material findings for which no relevant test evidence was found in the analysed sources.
* **Observed at runtime**: a relationship seen in telemetry is `corroborated` (source and runtime agree) or `runtime_observed` (only seen at runtime, for
  example a caller outside the analysed repositories), with the environments, time window and versions. A dependency **not** observed is still reported:
  absence of an observation is not proof.
* **Deployments**: per environment, the revision deployed and whether it is the analysed, the base or the proposed revision. A consumer running an older
  revision in production is called out on its finding. A **rollback** (an explicit one, or a return to a revision deployed before) is shown with when and to
  what, and so is the **build that produced the deployed artifact**, flagged when that build was of another revision.
* **Builds**: the build of the proposed and of the base revision (and of each consumer's analysed revision): status, pipeline and the artifacts it produced.
  "No build recorded for this revision" means exactly that: it is not assumed to build.
* **Failure signatures**: test failures grouped across the ingested runs by what failed (the first line of the message with ids, numbers, values and paths
  removed). Each says how often it occurred, on which revisions, which incidents carry the same signature, and the assessment: *already failing on the base
  revision* (so not introduced by this change), *new on the proposed revision*, *recurring* or *seen once*. A signature says failures look alike, not that they
  have one cause.

## 4e. Contracts and events

* **REST contracts** are compared in full:
  * removed or moved routes;
  * removed or retyped fields;
  * fields or parameters that became required;
  * allowed values removed from a request (narrowing) or added to a response (widening);
  * tightened limits (shorter maximum length, higher minimum, a new pattern);
  * a response that changes between an object and a list;
  * the success status;
  * authentication and authorisation requirements.

  Your organisation can set each rule to *breaking* or *compatible*. OpenAPI/Swagger files in a repository count like code; where the code declares the
  same endpoint, the code wins.
* **Events (Kafka)**:
  * Producers and consumers are found in Python and Java code, or declared in `tia-services.yaml`.
  * Avro and JSON Schema files are tied to their topic.
  * A removed or retyped field, a new enum value or a topic no longer produced reaches every known consumer, with the evidence (`E1` code, `E2` declaration).
  * A topic that no analysed repository consumes is reported as an unknown.

### An OpenAPI document and the code it describes

TIA joins each operation of an OpenAPI or Swagger file (any name: `docs/api.yaml`, `src/main/resources/openapi.yml`) to the endpoint the
code serves, so the document and the code are one endpoint in the graph:

* **By route.** The same method and path. The path of the document's `servers:` URL counts (`url: http://host/clinic/api` serves
  `/owners` at `/clinic/api/owners`), and so does a Spring `server.servlet.context-path`.
* **By operation id, when the framework routes the document.** Connexion: `operationId: app.get_pets` (or
  `x-openapi-router-controller: handlers.pets` with `operationId: remove`) is that Python function. openapi-generator "API first": the
  controller that implements the generated interface (`OwnerRestController implements OwnersApi`) and has the method of the operation id.
  The endpoint is marked *routed by the specification*, and a change to that function reaches it. An operation id that matches several
  functions is listed as an unknown, never guessed.

The document is a node of the graph (`specification`, with its title and version) that describes its endpoints. Where the document and the
code disagree, the pull request is told what it adds (low findings): a parameter, response field or error status on one side only, **an
endpoint the code serves that the document does not list**, **an endpoint the document lists that the code does not serve**, and an
operation the code serves **at another path** (both paths are named). Routes that serve the documentation itself (`/swagger/*`) do not count.

**Everything about one endpoint** (`GET /api/v1/graph/endpoint` with `endpoint` set to the method and path, the `describe_endpoint` MCP tool, or
`describe_endpoint` in the Python client) gives a tester or a testing agent both sides in one answer:

* where it is: the handler (file and line) and the operation in the document (file and line), and whether the document is followed:
  *documented*, *undocumented*, *no_specification* or *specification_only*;
* the inputs: for each one, its type, whether it is mandatory and its rules, plus the document's description, example and default, and
  valid and invalid values (the document's example is used where TIA cannot make a value from a pattern);
* the request body, the response and its fields (with descriptions), and every documented response with its headers;
* the errors: each status, whether the document lists it and whether the code returns it (with the code line);
* how to call it: security schemes, servers, content types, and a **sample request** to send as it is;
* drift for this endpoint;
* what it runs on: the tables and columns its handler reads and writes, other services' endpoints it calls, the functions on the way;
* who uses it: consumers, screens and tests;
* the generated test cases.

Sample values are TIA's, not business data. A documented error the code is not seen to return is *unverified*, not wrong: it may come from
an exception handler or the framework.

### gRPC, GraphQL and AsyncAPI documents

Besides OpenAPI, TIA reads three more kinds of API document, recognised by name and content wherever they are in the repository:

* **Protocol Buffers (`.proto`)**: each `rpc` of a `service` is an endpoint `GRPC /package.Service/Method` with its request and response
  messages (fields, repeated, optional, enum values) and whether it streams. An `option (google.api.http)` rule, including
  `additional_bindings`, also gives the HTTP endpoint it is served on, with its path, query and body inputs. TIA links the method to
  the code that implements it: a Python class deriving from the generated `<Service>Servicer`, a Java class extending
  `<Service>Grpc.<Service>ImplBase`, or a Go struct embedding `Unimplemented<Service>Server`. Generated files (`*_pb2_grpc.py`,
  `*.pb.go`) never count as the implementation; vendored `google/` and `third_party/` protos are not read.
* **GraphQL schemas** (`.graphql`, `.graphqls`, `.gql`, or an introspection `.json`): each field of `Query`, `Mutation` and
  `Subscription` is an endpoint (`QUERY /graphql/Query.user`) with its arguments as inputs (mandatory for non-null arguments without a
  default, allowed values for enums) and its return type; object and input types are schemas; `@deprecated` is kept. TIA links the
  field to its resolver: graphene `resolve_<field>`, Strawberry and Ariadne methods, gqlgen `queryResolver.<Field>`, a Spring or
  kickstart method named after the field, an Apollo resolver map in a resolvers file. A file holding only client queries is not a
  schema.
* **AsyncAPI 2.x and 3.x**: each operation is an event the service produces or consumes on a topic (3.x `send` / `receive`; in 2.x
  `subscribe` means the service publishes and `publish` means it listens), and each message payload is an event schema. They meet the
  producers and listeners TIA finds in the code on the same topic, so a changed message reaches its consumers.

Each link is made only when exactly one implementation matches; several candidates are reported as a route TIA could not resolve,
never guessed. An endpoint no code implements stays "specification only", like an OpenAPI operation. WSDL, RAML, API Blueprint,
Postman collections, HAR, Arazzo, TypeSpec and Smithy files are not read yet: the agent plan lists them as blind spots.

### A front end and its back end

Register the front end and the back end (as separate repositories or one). TIA links each call the front end makes to the back-end route
it reaches: `fetch`, axios and request wrappers (`request({ url, method })`), with the address built from `import.meta.env.VITE_X` or
`process.env.X`, directly, through a constant (also one imported from another module, such as `API_BASE_URL` in `constants/index.js`) or
through a local variable. A default address keeps its path (`process.env.API || 'http://localhost:8080/api'` puts `/api` in front of every
call). When the front end and the back end live in one repository (a `client/` and a `server/` folder), the front end's calls are linked to
the back end next to it. Then a change on either side shows on the other:

* **The back end changes a route or a field** a page uses: the front-end call is a finding (contract impact), and the pages and handlers that
  use it are on the test pyramid.
* **The back end moves a route its own front end still calls** (one repository): the call is a breaking finding (*castVote still calls
  `/api/polls/{}/votes`, which no analysed service provides any more*).
* **The front end changes a call**: the report says what that call reaches now. A call that **reaches nothing any more**
  (*getJobs no longer reaches the service's jobs list: it now calls `/jobs/history`, which no analysed service provides*) is a breaking finding, because
  it will fail when the page runs. A call that **now reaches another endpoint** names it, so that endpoint is retested with this front end,
  and the endpoint it **no longer calls** is listed too. The front-end code that uses the changed call is reached as usual.

If the front end reaches the back end through a gateway that adds a prefix (`/knowledge/jobs` in the browser, `/jobs` in the service), the
administrator lists the prefix in the configuration (`paths.strip_prefixes`). A call is linked by its path alone (*inferred*) unless the
front end's `tia-services.yaml` says which service its base address points to (`config_keys: {VITE_PULSE: knowledge-service}`), which makes
the link *confirmed*. A call whose address is computed at run time (`fetch(buildUrl())`) is listed as unresolved, with the reason.

## 4f. Release policy

If your organisation configured a release policy, the report, the PR comment and the check run show each rule's outcome:
* `pass`;
* `fail` (with the failing requirement and its evidence);
* `not_evaluated` (a data source such as CI results is missing: never treated as a pass);
* `requires_review`.

In *advisory* mode nothing is blocked. In *enforcing* mode a failed mandatory rule makes the TIA check fail, and your branch protection decides what that blocks.
An owning team approves with `POST /api/v1/impact-analyses/{aid}/approvals`.

## 4g. Assistants (MCP)

Coding and testing assistants read TIA through its MCP server (`POST /mcp`). Every tool is read-only and shows what your token may see.

| Tool | What it answers |
|---|---|
| `get_impact_report` / `find_impact_report` | the report of one analysis, by id or by repository plus pull request or revision |
| `get_test_scope` | what to test for one analysis |
| `get_policy_outcome` | the release-policy outcome of one analysis |
| `get_tester_pack` | for one analysis: coverage gate, UI locator pack and API test matrix of what the change reaches (4c2) |
| `get_coverage` | technical coverage of the test repository, with no change (4c) |
| `get_api_inventory` / `get_ui_inventory` | the automation inventories (4b) |
| `check_test_case` | what one test case covers and misses |
| `get_shared_components` | components many entry points depend on, and rule gaps |
| `query_graph` | a direct question about one component (section 2, *Ask the graph*) |
| `describe_endpoint` | everything about one endpoint: code and OpenAPI document side by side, inputs, errors, a sample request, data, consumers, tests (4e) |
| `get_change_test_plan` | the plan of one change for a test agent: risk, blind spots, blast radius and the items with everything needed to act on each (4c3) |
| `get_business_impact` | for one analysis: the products, Knowledge Fabric systems and business test cases it reaches (4a, *Business test cases*) |

* An assistant should cite the analysis id and narrate only what the answer contains, including its unknowns and limits.
* The same calls exist in the REST API and in the Python client (`tia_client`): `tester_pack`, `coverage`, `api_inventory`, `ui_inventory`, `check_test_case`, `shared_components`, `consumers_of`, `dependencies_of`, `tests_covering`, `covered_by_test`, `describe_endpoint`, `get_change_test_plan`, `post_ctrf_results`, `agent_answer`.

## 4g2. Ask TIA (chat)

The **Ask TIA** button at the top of the page opens a side panel. Ask in plain words about the code you can read:

| You ask | TIA answers with |
|---|---|
| *who uses fetch_payments?*, *what breaks if I change ordered?* | the components and entry points that use it, other services first |
| *what does statement_pdf depend on?* | what it calls, reads and writes, and other services' endpoints it uses |
| *which tests cover list_payments?*, *is list_payments tested?* | the tests that exercise it, directly or through its callers |
| *what does test_list_payments cover?* | what one test is attached to and what it reaches |
| *show the flow of statement_pdf* | the steps an entry point runs (for code that is not an entry point: the entry points that reach it) |
| *what is not tested?* | technical coverage, the largest gaps first |
| *which components are most shared?* | the components the most entry points depend on |
| *what does PR 12 break?*, *what does commit a31c7f78 break?* | the finished report of that analysed change (TIA never guesses a change) |

* Name a component as it is written in the code (a function, a class, a test, a file), or an endpoint by its HTTP method and route; plain
  words such as *job client* or *payment fetcher* also work, and small typing mistakes are corrected (the answer says so).
* **The action you ask about decides.** *How do I activate a payment account?* is answered with the code that activates (or enables) one,
  never with the code that deactivates or deletes it; when nothing does what you asked, TIA says so and names the opposite in one line.
* Each answer says how the question was read (*Read as ...*) and which component it is about. When two components fit about equally, both
  are answered; when more fit, TIA asks you to choose one of the buttons.
* **It is a conversation.** TIA remembers the answers of the panel's conversation, so you can go on with:

  | You say next | TIA |
  |---|---|
  | *show me the rest*, *continue*, *show all* | the next rows of the last list, or all of them |
  | *who uses the second one?*, *the first one's tests?* | asks about that row of the last list |
  | *same for load_payments*, *and its tests?* | the same question about another component, or another question about the same one |
  | after a change: *which tests should I rerun?*, *which entry points should I test?*, *and the business impact?*, *what could not be checked?* | answered from that change's finished report |

  Several questions or question types in one message are answered in turn: *who uses X and what does Y depend on?*, *show the users and
  tests of X*, *who uses list_payments and which tests cover it?* (the second part is about the same component), *which tests cover X and
  Y?* (each component answered). *In payments-service, who uses X?* answers within that repository only.
* Questions about the whole landscape or one repository work too: *how many repositories are ingested?*, *how many services / endpoints
  are there?*, *what languages are used?*, *tell me about statement-service*, *which endpoints does statement-service have?*, *when was
  payments-service last scanned?*. A question TIA cannot read is said so, with suggested questions, instead of a guess.
* Every list shows how many rows there are (*1-10 of 34*), with **Show more**, **Show all** and **CSV**. Each row has buttons for the next
  question about it (who uses it, its tests, what it depends on, its flow).
* Filters in plain words work without any language model: *which users of list_payments are not tested?*, *which endpoints reached by PR 12
  have no tests?*, *is X used in another service?*
* A component that was removed since the last scan is explained (*stop_job is not in the current code ... in the previous version it was
  used by ...*) instead of "not found".
* The line under each answer says **how current the graph is**: how old the oldest scan is, a repository whose branch moved on since its
  scan, a failed scan, repositories that send events to TIA but are not registered. When such a gap exists, an empty answer says so: "used by
  0 components" is only "nobody" when TIA saw everything.
* Answers are ranked by how well the question named the component, the evidence for each link, how close it is, and whether it is the
  kind of thing asked. Each line says why it is there; inferred links are marked as leads, not facts. Read the notes and limits.
* Everything above works with **no language model**. If your organisation switched one on, it writes the summary at the top of **every**
  answer for the question you asked, from TIA's findings only (a summary naming something, or using a number, TIA did not give is
  dropped and TIA's own summary shown); TIA's own summary is one click away. The model also reads wording the rules could not and proposes
  which of TIA's views to use; TIA runs them, and every row comes from TIA. The line under the answer says what the model did.
* Conversations are yours only and are kept 30 days after the last question (the organisation can change this). **Earlier conversations**
  reopens one; **New conversation** starts again.
* The same is available to tools as `POST /api/v1/chat` (send back `conversation_id`); `GET /api/v1/chat/conversations` lists yours.

## 4g3. Business impact paths and how current the graph is

When the Knowledge Fabric bridge is on, a report's business impact starts with **what this change means for the business**: one row per
path *changed code -> entry point (its change effect) -> service -> business system or item*, with the user stories and requirements on it,
the business test cases (marked *not in your suite* or *selected* for regression) and the open defects and incidents. The strongest change
effect comes first. A link TIA found by name and nobody confirmed yet says so. **Show path** draws only that path in the graph. The same rows
are in the shared report page, the top five in the pull-request comment, and the list in the change-record attachment.

In the graph view, a code node with Knowledge Fabric links shows *[N KF]* at every level (a service counts what is inside it); the full
overlay (**Show Knowledge Fabric links**) is still there for people who check the bridge.

Under the repository list and the graph, one line says how current the graph is (`GET /api/v1/freshness`). Repositories that send events to
TIA without being registered are listed under **Seen but not registered**, with **Register** and **Ignore** (permission `repo_write`).

## 4h. Releases, environments and incidents

* **Releases**: `POST /api/v1/releases` with `{"name": "2026.11", "revisions": {"orders-service": "v4.2", ...}}` records a release (commits, tags or branches,
  resolved to commits) and the dependency graph at exactly those revisions.
  * `GET /api/v1/releases/compare?base=2026.10&head=2026.11` lists the dependencies **introduced**, **removed** and **modified** (same two ends, different evidence) between them.
  * `GET /api/v1/releases/{name}/consumers?component=GET%20/prices/{}` answers "who was known to use this API, schema or topic in that release".
* **What ran where**: `GET /api/v1/environments/at?at=2026-10-20T12:00:00Z` gives, per repository and environment, the revision deployed at that moment (from deployment records).
* **Incidents**: push an incident with `POST /api/v1/incidents`, link a change you have validated with `POST /api/v1/incidents/{iid}/links`, and open
  `GET /api/v1/incidents/{iid}/investigation`. Each candidate change says **how** it is associated:
  * `directly_recorded` (the incident names it);
  * `time_correlated` (deployed to the incident's service and environment shortly before; 72 hours by default, `window_hours` to change);
  * `dependency_derived` (deployed to a service the incident's service depends on);
  * `manually_validated` (a person linked it, with who and when).

  TIA never names a root cause: the candidates are leads for your investigation, not a conclusion.

## 4i. Teams, verdicts and trends

* **Coordination**: when a change materially affects components other teams own, those teams are notified (chat, e-mail or a ServiceNow task, as your
  organisation configured). Acknowledge for your team with `POST /api/v1/impact-analyses/{aid}/acknowledgements`; `GET /api/v1/impact-analyses/{aid}/coordination`
  shows who was told and who has acknowledged. A release policy can require every affected team's acknowledgement.
* **Verdicts**: if a finding was right, wrong or not worth the attention, say so with `POST /api/v1/impact-analyses/{aid}/verdicts`
  (`confirmed`, `false_positive`, `irrelevant`). Verdicts measure each rule's precision (`GET /api/v1/calibration`); they never change the report.
* **Trends**: `GET /api/v1/trends` shows, per application or team and month, how many changes were analysed, how many were breaking, and how often
  dependencies were unresolved or affected components had no test. These are past figures, not a forecast.

## 5. Pull requests

When your organisation has connected GitHub, GitLab, Bitbucket or Azure DevOps, opening or updating a pull (merge) request makes TIA analyse it automatically and post **one comment**, updated in place on every push,
plus a **neutral** check run. A newer push supersedes an older run; an old run never overwrites a newer result. The comment links to the full report.
By default the comment names only the pull request's own repository; whether it may mention other repositories is a setting your organisation chooses.

You can also publish an existing analysis to a pull request by hand: `POST /api/v1/impact-analyses/{id}/publish`.

### The Pull requests section and the test pyramid

TIA stores no source code. Every pull request is scanned when it arrives (only its changed files are read, in a temporary workspace that is
deleted afterwards) and compared with the commit it branched from on its target branch. The **Pull requests** section (before "3. Analyse a
change") lists them with their scan, effect, findings that need attention, and the **test pyramid**: what to test at five levels (unit, API,
contract, integration and data, end-to-end and business). Each item says what to check, why, which tests already address it and its status:

* **run**: an existing automated test addresses it; **write**: no test does; **written_case**: a written test case covers it;
* **confirm first**: reached only through an inferred link: confirm the link before writing a test (agents must not write one alone);
* **covered** / **covered and passing**: an agent or tester reported a test for it (and a passing run).

Open a pull request to see its progress bar, "Since the last push" (what changed since the previous analysis of the same pull request: files,
functions, findings added or resolved, tests to write), the pyramid chart and one tab per level. Export the pyramid as JSON, Gherkin (an
outline, not a runnable test) or CSV: `GET /api/v1/impact-analyses/{aid}/test-pyramid?format=json`. Testing agents read it with the MCP
tool `get_test_pyramid` and report what they did with `POST /api/v1/impact-analyses/{aid}/test-pyramid/results` (the MCP tools stay
read-only).
A merged or closed pull request is kept in the list and not analysed again.

## 6. Configuration (release managers and administrators)

The **Configuration** section edits the organisation's limits, severity overrides, service criticality, URL prefixes to ignore and comment audience. *Validate* lists every problem without saving;
*Save as new version* records who changed what and why; any earlier version can be restored. See the [administrator guide](ADMIN-GUIDE.md#7-tenant-configuration) for each setting.
Two settings matter most for accuracy:

* **Criticality** of a service (`critical`) raises the severity of anything that affects it.
* **URL prefixes**: if a service is called through a gateway or a servlet context path set in external configuration, list the prefix so calls and routes line up.

## 7. Limits to keep in mind

* TIA analyses what is **in the repositories you connected**. Consumers outside them are reported as an unknown, not as absent.
* A large repository's first scan runs in the background after you register it (**first scan running** in **Repositories**); analyses that
  need it before then read the rest themselves, reusing what the first scan already saved. A scan that fails or is interrupted is
  retried and continues from what it had already read.
* HTTP clients it does not understand are listed, not guessed.
* Languages: Python, Java, Go, C#/.NET, Kotlin and TypeScript/JavaScript (Express, NestJS) back ends; Angular, React and Vue front ends.
* A repository holding several services is split by its service folders (each with its own `spring.application.name` or
  `tia-services.yaml`); those services share the repository's database identity.
* A file that does not parse makes an analysis *partial* when it is in the changed repository, in a repository the change reaches, or
  anywhere when the change reaches an endpoint, contract, event or table (it could hide a consumer); otherwise it is listed under
  *parse failures elsewhere* and does not lower the status.
* Compatibility is evaluated for routes, fields, constraints, enums, success status codes, response shape and authentication; headers and error response bodies are listed as *not evaluated*.
* Runtime behaviour and deployed versions come only from the evidence pushed to TIA; a dependency not observed in that window may still exist.
* An *inferred* finding is a lead, not a fact: check it.
* **What to test**:
  * Screens are named through the labels you declare, or found in the front-end code you connected.
  * Tests are found by static association and are not run by TIA; their results come from the CI results you push.
  * Rule gaps cover item filters in Python (comprehension conditions, `filter`, loops that skip or collect items) and Java (stream `filter`, `removeIf`). Other ways of applying a rule (SQL `WHERE` clauses, validation annotations, `if` branches that return early) are not compared.
