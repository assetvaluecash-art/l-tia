# TIA release note: 11 December 2026

For administrators and testers. This release joins OpenAPI documents to the code they describe, and gives testers and testing agents
everything TIA knows about one endpoint in one answer.

## Before you upgrade

- **Update the Code Scanner together with the server.** The extractor versions changed (`py-13`, `java-11`, `oa-2`, `go-4`).
- **The first scan of each repository after the upgrade reads every file again**, like a first scan.
- **Endpoint ids can change** where an OpenAPI 3 document has a `servers:` URL with a path: `/owners` documented under
  `url: http://host/clinic/api` is now `/clinic/api/owners`, the path its callers use.

## What testers see

**The document and the code are one endpoint:**
- **By route.** The same method and path, counting the `servers:` URL path and a Spring `server.servlet.context-path`.
- **By operation id**, when the framework routes the document: Connexion (`operationId: app.get_pets`, or
  `x-openapi-router-controller` with a bare id) and openapi-generator "API first" controllers that implement the generated `*Api`
  interface. A change to that function now reaches the endpoint, its callers and its tests. An operation id that matches several
  functions is listed as an unknown, never guessed.
- **The document is a node of the graph** (`specification`, with its title and version) that describes its endpoints.
- **Each operation has its own line** in the document (`get:` under `/pets:`). Before this, `/pets` could be found inside
  `/owners/{id}/pets`.

**Specification drift covers whole endpoints:** an endpoint the code serves but the document does not list, an endpoint the document
lists that TIA does not find in the code, and an operation the code serves at another path (both paths named). This applies only to a
service where the document and the code already agree on at least one endpoint.

**Everything about one endpoint**: `GET /api/v1/graph/endpoint?endpoint=POST /owners`, the MCP tool `describe_endpoint`, and
`describe_endpoint` in the Python client. One answer gives:
- the handler (file:line) and the document's operation (file:line), and the documentation status;
- inputs with rules, descriptions, examples, defaults, and valid and invalid values;
- the request body, the response fields, and every documented response with its headers;
- errors: documented, returned by the code (with the line), or both;
- security schemes, servers, content types, and a sample request ready to send;
- drift, the tables and columns the handler reads and writes, other services it calls, consumers, screens, tests, and generated test cases.

**More errors are seen in the code:** Flask and Connexion `return body, 404` and `abort(404)`, and Spring
`new ResponseEntity<>(HttpStatus.NOT_FOUND)`. Fewer documented errors are left "unverified".

**Generated test values for inputs read from OpenAPI:** the types `string` and `integer` were not recognised, so such inputs had only a
"left out" case. They now get length, pattern and range cases. Where TIA cannot make a value from a pattern, the document's example is
used.

**Go:** a route registered on a gin group without a leading slash (`Group("/customers").GET(":id")`) is `/customers/:id`, not
`/customers:id`.

## Checked on public repositories

| Repository | Endpoints joined to the document | Drift found |
|---|---|---|
| spring-petclinic/spring-petclinic-rest (Java, API first) | 36 of 38 (0 before), through `*Api` interfaces | `/oops` documented, not in the code; 6 list endpoints return 404 the document does not list |
| hjacobs/connexion-example (Python, Connexion, Swagger 2) | 4 of 4 (0 before) | none |
| a Connexion OpenAPI 3 example | 1 of 1 (0 before), through the servers path | none |
| a gin + swaggo example (Go) | 6 of 7 (3 before, wrong paths) | none (the handlers are stubs: documented errors are unverified) |

On petclinic, a pull request that only makes a query parameter required in `openapi.yml` is a breaking finding on `GET /owners`. One that
only changes the controller to answer 410 instead of 404 is breaking (404 removed), and the new 410 is reported as drift.
