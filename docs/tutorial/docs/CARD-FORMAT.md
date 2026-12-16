# What TIA keeps: the card format

TIA stores no source code. It keeps **cards**: compact records of what the code contains. This document lists every kind of card and every
field, with an example and the reason TIA keeps it. It is written for a security team deciding whether TIA may be connected to a code base.

Code is read only during a scan: in a temporary workspace on a TIA server that is deleted when the scan ends, or by your own **TIA Code
Scanner** in your pipeline (then no code reaches TIA at all). After a scan, cards are the only thing any part of TIA reads. A missing card
means "scan needed", never "read the code".

## 1. Where cards live

| Table | One row per | Holds |
|---|---|---|
| `file_extracts` | source file version (keyed by its git blob id) | the facts of one file; the configuration reads in one code file; the fingerprints of one configuration file |
| `extractions` | repository and commit | the repository's facts at that commit, assembled from its file cards |
| `commit_cards` | repository and commit | the commit's parents, time, subject line, issue keys, file list and configuration snapshot |
| `change_records` | base and head commit | the commits in between: id, subject line, issue keys |
| `scan_records` | scan | what was scanned, when, how many files, and when the code was deleted |

All tables are isolated per organisation by PostgreSQL row-level security.

## 2. File facts (`file_extracts`, `extractions`)

| Field | Example | Why |
|---|---|---|
| endpoints: method, path, handler, file, line | `GET /payments/{id}/status`, `app.py:41` | which entry points a change reaches |
| schemas: name, fields (name, type, required) | `PaymentStatus {state: str, required}` | whether a change breaks a consumer |
| functions: id, name, file, first and last line, **hash of the body**, signature, calls | `payments:app.py:get_status`, `4f1c...` | what changed (a different hash) without keeping the body |
| functions: the receiver type of each call (`LoanService#read`), not its arguments | `LoanService#read`, `?#build` | a call reaches the declared type's methods, not every method of that name |
| endpoints: the OpenAPI operation id (`retrieveLoan`, `retrieveAll_1`) | `addLoanCharge_1` | a test calling a client generated from the specification is linked to the endpoint |
| functions: names they read (module constants, own fields) and code the framework runs for them | `app.core.config.LIMIT`, `self.rate`; `PetController.findOwner` (Spring `@ModelAttribute`) | a changed constant or field reaches exactly its readers; a framework-run method reaches every handler it runs for |
| file shape: names of module-level values, classes and fields, each with a **hash** of its value | `LIMIT: 9a2e...`, `PriceService.rate: 51c0...` | an edit outside functions is classified (no change / a constant / a field) without keeping the code |
| router includes and dependency aliases: router name, prefix, alias name, dependency function names | `users.router`, `/users`; `CurrentUser -> get_current_user` | FastAPI / Flask prefixes and dependencies declared in other files |
| service folders (a repository with several services) | `customers-service/ -> customers-service` | each folder of a monorepo is its own service |
| callsites: target URL template, method, file, line | `GET {PAYMENTS}/payments/{}` | which service calls which |
| entities, data access, migrations: table, column, operation | `orders.region`, `write` | data changes and who reads or writes the data |
| events: topic, produces/consumes, schema fields | `orders.created` | event contract changes |
| tests: name, file, line, what they call | `test_status_endpoint` | which tests address a change |
| UI pages: route, elements, locators, API calls | `#submit`, `POST /orders` | end-to-end checks |
| **rule conditions** (filters a function applies) | `status != "CLOSED"` | business rules and rule gaps between channels |
| **SQL** in code: target, columns, up to 120 characters with string values blanked | `select id from orders where region = ''` | data lineage |
| **test values** in written test cases and API examples | `amount: 0` | which written test cases cover an aspect |
| files not understood: path and reason | `build/release.groovy`, `unsupported language` | stating what was not analysed |

The three **bold** fields are the only ones that hold short code text, and they are kept on purpose: a rule is only useful with its
condition, lineage with its target, a test case with its values. Secret-like values found anywhere are withheld before a card is stored
(`secrets_withheld` counts them).

## 3. Commit cards (`commit_cards`)

| Field | Example | Why |
|---|---|---|
| `commit`, `parents` | `e4d20f27...`, `[f289df7a...]` | history, the merge-base, "since the last push" |
| `committed_at` | `2026-12-03T10:42:01Z` | ordering |
| `subject` | `PAY-4521 add settlement state` (first line only, 200 characters at most) | the change's purpose; issue keys |
| `issue_keys` | `["PAY-4521"]` | links to stories in Knowledge Fabric |
| `tree` | `{"app.py": "4a1d7447..."}` (path to git blob id) | which files changed between two commits |
| `config.files` | `{"config/app.yaml": {"keys": {"db.pool": "9c1e...32 hex"}, "strict": true}}` | which configuration keys were added, removed or changed |
| `config.reads` | `{"key": "DB_POOL", "function": "payments:db.py:connect", "file": "db.py", "line": 12}` | which functions read a changed key |

Never kept: the rest of a commit message, author and committer names and e-mail addresses, and **configuration values**. A value is kept
only as a keyed fingerprint (HMAC-SHA256, first 32 hex characters) under `TIA_CARD_KEY`, a secret held outside the database (with the Code
Scanner, held by you): two fingerprints show whether a value changed; neither shows the value, and a short value cannot be guessed from it
without the key.

## 4. Change records and scan records

A **change record** lists the commits between a pull request's base and head: commit id, subject line, issue keys. A **scan record** holds the
repository, commit, pull request number, trigger, mode (TIA's temporary workspace or your Code Scanner), the start and end of each stage, file
counts (listed, read, reused, downloaded), the files not understood (path and reason), card counts, `code_deleted_at`, `deletion_verified` and
the outcome. Neither holds code.

## 5. What leaves your network with the Code Scanner

Exactly the cards above. `python -m tia.scan ... --print-cards cards.json` writes them to a file and sends nothing, so you can read every byte
before anything leaves. The server refuses cards with unknown fields, over-long text, keys of another repository, configuration entries that
are not fingerprints, or another extractor version.
