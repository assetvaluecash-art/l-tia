"""Specification drift: where an OpenAPI document and the code disagree about the same endpoint (TODO-UPGRADE.md / plan B8, 10 Dec 2026).

Only code endpoints that a specification also documents are compared (``Endpoint.spec_contract``, kept by the assembly merge). Direction
matters:

* the code accepts or returns something the specification does not document (a parameter, a response field, an error status, another
  success status): reliable, the code is the evidence -> ``DRIFT-UNDOCUMENTED``;
* the specification documents a parameter or response field the code's own schema does not have -> ``DRIFT-NOT-IN-CODE``;
* the specification documents an error status TIA does not see the code return -> ``DRIFT-UNVERIFIED`` (information only): TIA does not
  see every way code returns a status (custom exception handlers, exception classes mapped elsewhere), so this is never a finding.

Whole endpoints are compared too (11 Dec 2026), only in a service where the specification and the code already agree on at least one
endpoint (so both describe the same API, at the same paths):

* a code endpoint the specification does not document -> ``DRIFT-UNDOCUMENTED`` (kind ``endpoint``); routes that serve the documentation
  itself (/swagger/*, /api-docs, /openapi.json) are not API;
* a documented endpoint the code does not declare -> ``DRIFT-NOT-IN-CODE`` (kind ``endpoint``); when the code serves the same operation
  (the handler named like its operation id, same method) at another path, the detail says where (kind ``route``).

A pull request is told only about drift it adds; drift that already existed at the base is counted, not repeated (``compare``).
"""

from __future__ import annotations

import re

from .models import RepoExtract

RULES = ("DRIFT-UNDOCUMENTED", "DRIFT-NOT-IN-CODE", "DRIFT-UNVERIFIED")
_DOC_ROUTE = re.compile(r"(?i)(swagger|api-docs|openapi|redoc)")


def _endpoints(ex: RepoExtract) -> list[dict]:
    """Endpoint-level drift, per service where the specification and the code agree on at least one endpoint."""
    out: list[dict] = []
    joined = {e.service for e in ex.endpoints if e.source == "code" and e.spec_file}
    for e in sorted(ex.endpoints, key=lambda x: x.id):
        if e.service not in joined:
            continue
        where = {"endpoint": e.id, "method": e.method, "path": e.path, "file": e.file, "line": e.line}
        if e.source == "code" and not e.spec_file and not _DOC_ROUTE.search(f"{e.path} {e.handler}"):
            out.append({**where, "spec_file": None, "spec_line": None, "rule": "DRIFT-UNDOCUMENTED", "kind": "endpoint", "item": e.id,
                        "detail": f"{e.method} {e.path} is served by the code ({e.handler}) but no specification of the service documents it"})
        elif e.source == "openapi":
            op = (e.operation or "").lower()
            moved = sorted(x.path for x in ex.endpoints if x.source == "code" and x.service == e.service and x.method == e.method
                           and op and x.handler.rsplit(".", 1)[-1].lower() == op)
            out.append({**where, "spec_file": e.file, "spec_line": e.line, "rule": "DRIFT-NOT-IN-CODE",
                        "kind": "route" if moved else "endpoint", "item": e.id,
                        "detail": (f"the specification documents {e.method} {e.path}; the code serves operation '{e.operation}' at "
                                   f"{e.method} {moved[0]}" if moved else
                                   f"the specification documents {e.method} {e.path}, which TIA does not find in the code")})
    return out


def drift(ex: RepoExtract) -> list[dict]:
    """Every disagreement between the code and its specification in one extract."""
    from .graphstructure import _statuses
    schemas = {s.name: s for s in ex.schemas}
    out: list[dict] = []
    for e in sorted(ex.endpoints, key=lambda x: x.id):
        sc = e.spec_contract
        if e.source != "code" or not sc:
            continue
        where = {"endpoint": e.id, "method": e.method, "path": e.path, "file": e.file, "line": e.line,
                 "spec_file": e.spec_file, "spec_line": e.spec_line}

        def add(rule, kind, item, detail):
            out.append({**where, "rule": rule, "kind": kind, "item": str(item), "detail": f"{e.method} {e.path}: {detail}"})

        def key(p):                                                 # HTTP header names are case-insensitive
            return (p.get("in"), p["name"].lower() if p.get("in") == "header" else p["name"])
        code_params = {key(p): (p.get("in"), p.get("name")) for p in e.params if p.get("in") != "path" and p.get("name")}
        spec_params = {key(p): (p.get("in"), p.get("name")) for p in sc.get("params") or [] if p.get("in") != "path" and p.get("name")}
        for where_, name in sorted((code_params[k] for k in code_params.keys() - spec_params.keys()), key=str):
            add("DRIFT-UNDOCUMENTED", "parameter", f"{where_}:{name}", f"{where_} parameter '{name}' is not in the specification")
        for where_, name in sorted((spec_params[k] for k in spec_params.keys() - code_params.keys()), key=str):
            add("DRIFT-NOT-IN-CODE", "parameter", f"{where_}:{name}", f"the specification documents {where_} parameter '{name}', "
                                                                      "which the code does not declare")
        if e.success_status and sc.get("success_status") and e.success_status != sc["success_status"]:
            add("DRIFT-UNDOCUMENTED", "success_status", e.success_status,
                f"the code answers {e.success_status}, the specification documents {sc['success_status']}")
        code_resp = schemas.get(e.response_schema or "")
        spec_resp = sc.get("response_fields") or {}
        if code_resp is not None and spec_resp:
            for name in sorted(set(code_resp.fields) - set(spec_resp)):
                add("DRIFT-UNDOCUMENTED", "response_field", name, f"response field '{name}' is not in the specification")
            for name in sorted(set(spec_resp) - set(code_resp.fields)):
                add("DRIFT-NOT-IN-CODE", "response_field", name, f"the specification documents response field '{name}', which the "
                                                                 "code's response model does not have")
        documented = {x["status"] for x in e.errors or []}
        returned = set(_statuses(ex, e.handler_id))
        for st in sorted(returned - documented, key=str):
            add("DRIFT-UNDOCUMENTED", "error_status", st, f"the code returns {st}, which the specification does not document")
        for st in sorted(documented - returned, key=str):
            if isinstance(st, int):
                add("DRIFT-UNVERIFIED", "error_status", st, f"the specification documents {st}; TIA does not see the code return it "
                                                            "(it may be returned by an exception handler TIA cannot follow)")
    return out + _endpoints(ex)


def _key(d: dict) -> tuple:
    return d["endpoint"], d["kind"], d["item"], d["rule"]


def compare(base: RepoExtract | None, head: RepoExtract) -> dict:
    """What the change adds (new), what it fixes (resolved) and how much drift already existed (existing)."""
    b = {_key(d): d for d in (drift(base) if base is not None else [])}
    h = {_key(d): d for d in drift(head)}
    new = [h[k] for k in sorted(set(h) - set(b))]
    return {"new": [d for d in new if d["rule"] != "DRIFT-UNVERIFIED"],
            "new_unverified": [d for d in new if d["rule"] == "DRIFT-UNVERIFIED"],
            "resolved": [b[k] for k in sorted(set(b) - set(h))],
            "existing": len(set(h) & set(b))}
