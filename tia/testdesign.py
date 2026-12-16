"""Test ideas generated from graph facts for the endpoints and functions a change reaches (docs/plans/AGENT-TEST-PLAN.md WP7).

Each idea is a pyramid item (tia.testpyramid adds them; build_pack computes them, so the stored pyramid, its exports and the agent plan
all have them). Every one names its technique and where its expected result comes from:

* security candidates (OWASP API Security Top 10 2023):
    API2 broken authentication   an endpoint with an auth marker or security requirement answers 401 without credentials
    API5 function authorisation  an endpoint with role markers answers 403 to a caller without the role
    API1 object authorisation    an authenticated endpoint with a path id: another caller's id answers 403 or 404     (confirm first)
    API3 property authorisation  server-controlled body fields (id, created_at, role, owner_id ...) are not taken     (confirm first)
    API4 resource consumption    strings without a maximum length, page sizes without a maximum                       (confirm first)
    API7 server-side request forgery   a URL input on a handler that calls out refuses an internal address      (confirm first)
* CRUD life cycle: a collection with create, read-one and update or delete: create, read, update, read, delete, read again (404);
* idempotency: PUT and DELETE repeated give the same answer and state (RFC 9110);
* decision table: a changed function with conditions on two or more fields: one row per combination (expected results needed).

Candidates whose intent TIA cannot know are "confirm_first": a person says whether the check applies before an agent writes it.
Built by rules, no model; the same change gives the same ideas.
"""
from __future__ import annotations

import re
from typing import Optional

MAX_PER_ENDPOINT = 6
MAX_ITEMS = 300
_ROLE = re.compile(r"""has(?:Any)?(?:Role|Authority)\(([^)]*)\)|RolesAllowed\(([^)]*)\)|Secured\(([^)]*)\)|roles?\s*=\s*\[?([^\])]*)""", re.I)
_SERVER_FIELDS = re.compile(r"^(?:id|uuid|created(?:_at|At|_on|On)?|updated(?:_at|At|_on|On)?|modified(?:_at|At)?|version|role|roles|is_?admin|"
                            r"admin|owner(?:_?id|Id)?|user(?:_?id|Id)|tenant(?:_?id|Id)|status|balance|permissions?)$", re.I)
_PAGE = re.compile(r"^(?:limit|size|page_?size|pageSize|per_?page|perPage|max_?results|maxResults|count|top)$", re.I)
_URL_NAME = re.compile(r"(?:url|uri|callback|webhook|redirect|link)$", re.I)


def roles_of(markers) -> list:
    """Role names in auth markers: @PreAuthorize("hasRole('ADMIN')"), @RolesAllowed({"admin"}), @Secured("ROLE_X"), roles=[...]."""
    out = []
    for m in markers or []:
        for g in _ROLE.findall(str(m)):
            for r in re.findall(r"""['"]?([A-Za-z_][\w.-]*)['"]?""", next((x for x in g if x), "")):
                r = re.sub(r"^ROLE_", "", r)
                if r and r.lower() not in ("hasrole", "hasanyrole") and r not in out:
                    out.append(r)
    return out


def _target(e) -> dict:
    return {"type": "endpoint", "node": e.id, "name": f"{e.method} {e.path}", "service": e.service, "repo": e.repo, "file": e.file, "line": e.line}


def _item(level, kind, key, e_or_target, check, *, technique, oracle, status="write", priority="should", owasp=None, why=None, inputs=None):
    t = _target(e_or_target) if not isinstance(e_or_target, dict) else e_or_target
    return {"level": level, "kind": kind, "_key": key, "priority": priority, "check": check, "target": t,
            "why": {"reason": why or check}, "existing_tests": [], "status": status, "source": "test_design",
            "technique": technique, "oracle": oracle, **({"owasp": owasp} if owasp else {}), **({"inputs": inputs} if inputs else {})}


def _inputs(e, schemas: dict) -> list:
    """(name, in, field) for every input of an endpoint: parameters and the body's fields."""
    out = [(p.get("name"), p.get("in"), p) for p in e.params or [] if p.get("name")]
    for n in e.request_schemas or []:
        s = schemas.get(n)
        if s is not None:
            out += [(name, "body", f) for name, f in (s.fields or {}).items()]
    return out


def _documented(e) -> set:
    return {x.get("status") for x in e.errors or []}


def security(e, ex, schemas: dict) -> list:
    out = []
    auth = list(e.auth or [])
    path_params = [p["name"] for p in e.params or [] if p.get("in") == "path" and p.get("name")]
    inputs = _inputs(e, schemas)
    if auth:
        doc401 = 401 in _documented(e)
        out.append(_item("api", "security_check", f"{e.id}#API2", e,
                         f"{e.method} {e.path} without credentials answers 401 and returns no data",
                         technique="security_candidate", owasp="API2:2023",
                         oracle={"source": "spec" if doc401 else "http_semantics", "expected": 401},
                         priority="must", why=f"the route requires authentication ({'; '.join(auth)[:120]})"))
        roles = roles_of(auth)
        if roles:
            out.append(_item("api", "security_check", f"{e.id}#API5", e,
                             f"{e.method} {e.path} answers 403 to a signed-in caller without the role {' or '.join(roles[:3])}",
                             technique="security_candidate", owasp="API5:2023",
                             oracle={"source": "code_rule", "expected": 403, "ref": "; ".join(auth)[:160]},
                             priority="must", why=f"the route is limited to {', '.join(roles[:3])}"))
        if path_params:
            out.append(_item("api", "security_check", f"{e.id}#API1", e,
                             f"{e.method} {e.path} answers 403 or 404 when a signed-in caller uses another caller's {path_params[0]}",
                             technique="security_candidate", owasp="API1:2023", status="confirm_first",
                             oracle={"source": "security_guidance", "expected": [403, 404]},
                             why=f"an authenticated route that takes an object id in the path ({path_params[0]}): confirm that objects "
                                 "belong to callers before writing this test"))
    if e.method in ("POST", "PUT", "PATCH"):
        server = sorted(n for n, where_, f in inputs if where_ == "body" and (_SERVER_FIELDS.match(n or "") or (f or {}).get("read_only")))
        if server:
            out.append(_item("api", "security_check", f"{e.id}#API3", e,
                             f"{e.method} {e.path} ignores or refuses {', '.join(server[:4])} sent by the caller",
                             technique="security_candidate", owasp="API3:2023", status="confirm_first",
                             oracle={"source": "security_guidance", "expected": "the stored values are not the ones sent"},
                             why="the request body has fields the server usually controls", inputs={"fields": server[:8]}))
    # sorted: stored extracts (jsonb) do not keep the declaration order, and the plan must not depend on where the extract came from
    unbounded = sorted(n for n, where_, f in inputs if isinstance(f, dict) and where_ in ("body", "query")
                 and ((str(f.get("type", "")).lower() in ("str", "string") and not (f.get("constraints") or {}).get("max_length")
                       and not (f.get("constraints") or {}).get("pattern") and not (f.get("constraints") or {}).get("format"))
                      or (_PAGE.match(n or "") and not (f.get("constraints") or {}).get("maximum"))))
    if unbounded:
        out.append(_item("api", "security_check", f"{e.id}#API4", e,
                         f"{e.method} {e.path} refuses or caps an oversized {unbounded[0]}",
                         technique="security_candidate", owasp="API4:2023", status="confirm_first", priority="could",
                         oracle={"source": "security_guidance", "expected": "400, 413 or 422, or a capped result"},
                         why="inputs without an upper limit", inputs={"fields": unbounded[:8]}))
    urls = sorted(n for n, where_, f in inputs if isinstance(f, dict) and (_URL_NAME.search(n or "") or
                                                                         str((f.get("constraints") or {}).get("format", "")).lower() in ("uri", "url")))
    if urls and any(c.function_id == e.handler_id for c in ex.callsites):
        out.append(_item("api", "security_check", f"{e.id}#API7", e,
                         f"{e.method} {e.path} refuses an internal address (http://169.254.169.254/) in {urls[0]}",
                         technique="security_candidate", owasp="API7:2023", status="confirm_first", priority="must",
                         oracle={"source": "security_guidance", "expected": "refused before any outbound call"},
                         why="a URL input on a handler that makes outbound HTTP calls", inputs={"fields": urls[:4]}))
    return out[:MAX_PER_ENDPOINT]


def _collection(norm_path: str) -> str:
    return norm_path[: -len("/{}")] if norm_path.endswith("/{}") else norm_path


def lifecycle(e, siblings: list) -> Optional[dict]:
    """A collection's create / read / update / delete endpoints in the same service: one life-cycle item."""
    col = _collection(e.norm_path)
    one = col + "/{}"
    have = {(x.method, x.norm_path): x for x in siblings}
    create, read = have.get(("POST", col)), have.get(("GET", one))
    update = have.get(("PUT", one)) or have.get(("PATCH", one))
    delete = have.get(("DELETE", one))
    if not (create and read and (update or delete)):
        return None
    steps = [f"POST {create.path}", f"GET {read.path}"] + ([f"{update.method} {update.path}", f"GET {read.path}"] if update else []) \
        + ([f"DELETE {delete.path}", f"GET {read.path} (expect 404)"] if delete else [])
    t = {"type": "endpoint", "node": create.id, "name": f"{col} life cycle", "service": e.service, "repo": e.repo, "file": create.file,
         "line": create.line}
    return _item("integration_data", "crud_lifecycle", f"{e.service}:{col}#crud", t,
                 f"A resource created with POST {create.path} can be read" + (", updated" if update else "")
                 + (", deleted, and is gone afterwards (GET answers 404)" if delete else ""),
                 technique="crud_lifecycle", oracle={"source": "http_semantics", "expected": "each step answers as its method promises"},
                 why="the change reaches an endpoint of this collection", inputs={"steps": steps})


def idempotency(e) -> Optional[dict]:
    if e.method not in ("PUT", "DELETE"):
        return None
    return _item("api", "idempotency", f"{e.id}#idempotent", e,
                 f"Sending the same {e.method} {e.path} twice leaves the same state, and the second answer is consistent with the first",
                 technique="idempotency", oracle={"source": "http_semantics", "ref": "RFC 9110 section 9.2.2"}, priority="could",
                 why=f"{e.method} is idempotent by definition")


def decision_table(fn, effect: Optional[str]) -> Optional[dict]:
    """A changed function with conditions on two or more fields: one row per combination; TIA cannot say the expected result."""
    fields = sorted({f for flt in fn.filters or [] for f in flt.get("fields") or []})
    if len(fields) < 2:
        return None
    exprs = [flt.get("expr") for flt in fn.filters if flt.get("expr")][:4]
    t = {"type": "function", "node": fn.id, "name": fn.qualname, "repo": fn.repo, "file": fn.file, "line": fn.line}
    return _item("unit", "decision_table", f"{fn.id}#decision", t,
                 f"{fn.qualname}: each combination of {', '.join(fields[:5])} in `{'; '.join(exprs)[:160]}` gives its intended result",
                 technique="decision_table", priority="must" if effect in ("breaking", "behaviour_change") else "should",
                 oracle={"source": "none", "note": "TIA reads the conditions, not the result each combination should give"},
                 why="a changed function whose rule depends on several fields", inputs={"fields": fields[:10], "expr": exprs})


def items(rep: dict, extracts: dict, g=None) -> list:
    """The generated items of one finished, already redacted report, over the readable extracts."""
    if not rep or rep.get("status") == "failed" or not extracts:
        return []
    ts = rep.get("test_scope") or {}
    nodes = {x.get("node") for x in ts.get("entry_points") or [] if x.get("type") in (None, "endpoint")}
    out, seen_crud = [], set()
    for repo, ex in sorted(extracts.items()):
        schemas = {s.name: s for s in ex.schemas}
        by_service: dict = {}
        for e in ex.endpoints:
            by_service.setdefault(e.service, []).append(e)
        for e in sorted((e for e in ex.endpoints if e.id in nodes and e.source == "code"), key=lambda e: e.id):
            out += security(e, ex, schemas)
            lc = lifecycle(e, by_service.get(e.service, []))
            if lc and lc["_key"] not in seen_crud:
                seen_crud.add(lc["_key"])
                out.append(lc)
            idem = idempotency(e)
            if idem:
                out.append(idem)
    ch = rep.get("change") or {}
    target = extracts.get(ch.get("repository"))
    if target is not None:
        fns = {f.id: f for f in target.functions}
        for c in ch.get("changed_components") or []:
            fn = fns.get(c.get("name")) if c.get("type") == "function" else None
            dt = decision_table(fn, c.get("effect")) if fn is not None else None
            if dt:
                out.append(dt)
    return out[:MAX_ITEMS]
