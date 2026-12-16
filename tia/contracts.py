"""REST contract comparison (PRD FR-018 basic and full).

Basic (always breaking): removed endpoint, changed method/path, removed response field, field type change, request field becoming
required (including new required request fields).

Full, each classified by a compatibility rule the tenant can configure (compatibility.rules in the tenant configuration):
  request_enum_value_removed    an allowed value of a request field or parameter is removed (enum narrowing)
  response_enum_value_added     a response field may carry a value consumers have not seen (enum widening)
  request_constraint_tightened  a request field or parameter accepts less than before (shorter max length, higher minimum, new pattern)
  request_param_required        a query/header parameter becomes required, or a new required one is added
  response_shape_changed        a response changes between a single object and a list
  success_status_changed        the declared success status changes (201 -> 200)
  auth_added                    a route that had no authentication/authorisation requirement gets one
  auth_changed                  the authentication/authorisation requirement of a route changes
  auth_removed                  a route loses its requirement (not breaking for consumers; flagged for security review)
Anything else (headers, error response bodies) is reported as "compatibility not evaluated" - never as backward compatible.
"""
from __future__ import annotations

from .models import RepoExtract

NOT_EVALUATED = ["headers", "error response bodies of endpoints no specification documents"]
RULES = {"request_enum_value_removed": "breaking", "response_enum_value_added": "breaking", "request_constraint_tightened": "breaking",
         "request_param_required": "breaking", "response_shape_changed": "breaking", "success_status_changed": "breaking",
         "auth_added": "breaking", "auth_changed": "breaking", "auth_removed": "compatible",
         # plan B6 (10 Dec 2026): documented error responses, deprecation, removed or retyped parameters
         "error_status_removed": "breaking", "error_status_added": "compatible", "error_schema_field_removed": "breaking",
         "error_schema_field_type_changed": "breaking", "error_schema_field_added": "compatible", "endpoint_deprecated": "compatible",
         "request_param_removed": "compatible", "request_param_type_changed": "breaking",
         # 12 Dec 2026: an endpoint new in the change breaks no consumer (none can depend on it yet) but is the first thing to test
         "endpoint_added": "compatible"}


def _allowed(f: dict, enums: dict):
    a = (f.get("constraints") or {}).get("allowed")
    if a:
        return [str(x) for x in a]
    t = (f.get("type") or "").replace("Optional[", "").replace("List[", "").rstrip("]").split(".")[-1]
    return [str(x) for x in enums[t]] if t in enums else None


def _tightened(b: dict, h: dict) -> list:
    """How a field's constraints accept less than before."""
    bc, hc, out = b.get("constraints") or {}, h.get("constraints") or {}, []
    for k, cmp in (("max_length", lambda x, y: y < x), ("max_items", lambda x, y: y < x), ("maximum", lambda x, y: y < x),
                   ("exclusive_maximum", lambda x, y: y < x), ("min_length", lambda x, y: y > x), ("min_items", lambda x, y: y > x),
                   ("minimum", lambda x, y: y > x), ("exclusive_minimum", lambda x, y: y > x)):
        if k in hc and (k not in bc or cmp(bc[k], hc[k])):
            out.append(f"{k.replace('_', ' ')} {bc.get(k, 'none')} -> {hc[k]}")
    if hc.get("pattern") and hc.get("pattern") != bc.get("pattern"):
        out.append(f"pattern {bc.get('pattern') or 'none'} -> {hc['pattern']}")
    if hc.get("format") and hc.get("format") != bc.get("format"):
        out.append(f"format {bc.get('format') or 'none'} -> {hc['format']}")
    return out


def function_index(ex: RepoExtract) -> tuple:
    """(by id, by short name) of an extract's functions."""
    by_id = {f.id: f for f in ex.functions}
    by_name: dict = {}
    for f in ex.functions:
        by_name.setdefault(f.qualname.split(".")[-1], []).append(f)
    return by_id, by_name


def handler_statuses(index: tuple, handler_id: str) -> list:
    """Error statuses a handler answers with: its own, those of the functions it calls (resolved by unique name), and those of code the
    framework runs for it (a Spring @ExceptionHandler in a @ControllerAdvice, Function.invokes). The one walk; graphstructure uses it."""
    by_id, by_name = index
    seen, todo, out = {handler_id}, [handler_id], set()
    while todo:
        f = by_id.get(todo.pop())
        if f is None:
            continue
        out |= {int(s["status"]) for s in f.statuses if str(s.get("status", "")).isdigit()}
        for inv in getattr(f, "invokes", None) or []:
            if inv.get("function") and inv["function"] not in seen:
                seen.add(inv["function"])
                todo.append(inv["function"])
        for c in f.calls:
            cands = by_name.get(c, [])
            if len(cands) == 1 and cands[0].id not in seen:
                seen.add(cands[0].id)
                todo.append(cands[0].id)
    return sorted(out)


def _error_statuses(index: tuple, e) -> dict:
    """{status: {description, schema, source}}: documented errors, and the statuses the code returns (plan B5/B6)."""
    out = {x["status"]: {"description": x.get("description"), "schema": x.get("schema"), "source": "openapi"} for x in (e.errors or [])}
    if e.source == "code":
        for st in handler_statuses(index, e.handler_id):
            out.setdefault(st, {"description": None, "schema": None, "source": "code"})
    return out


def _diff_errors(e, h, base: RepoExtract, head: RepoExtract, add, indexes: tuple) -> None:
    """A removed error status or a changed error body breaks consumers that handle it; a new one is listed (plan B6)."""
    be, he = _error_statuses(indexes[0], e), _error_statuses(indexes[1], h)
    for st in sorted(set(be) - set(he), key=str):
        desc = be[st].get("description")
        add("error_status_removed", "error_status_removed", e.id, [e.id], h.file, h.line,
            f"{e.method} {e.path}: error {st} removed" + (f" ({desc})" if desc else ""), status=st)
    for st in sorted(set(he) - set(be), key=str):
        desc = he[st].get("description")
        add("error_status_added", "error_status_added", e.id, [e.id], h.file, h.line,
            f"{e.method} {e.path}: new error {st}" + (f" ({desc})" if desc else ""), status=st)
    base_schemas, head_schemas = {s.name: s for s in base.schemas}, {s.name: s for s in head.schemas}
    for st in sorted(set(be) & set(he), key=str):
        bs, hs = base_schemas.get(be[st].get("schema") or ""), head_schemas.get(he[st].get("schema") or "")
        if bs is None or hs is None:
            continue
        for fname, bf in bs.fields.items():
            hf = hs.fields.get(fname)
            if hf is None:
                add("error_schema_field_removed", "error_schema_field_removed", e.id, [e.id], h.file, h.line,
                    f"{e.method} {e.path}: error {st} body field {bs.name}.{fname} removed", status=st)
            elif hf.get("type") != bf.get("type"):
                add("error_schema_field_type_changed", "error_schema_field_type_changed", e.id, [e.id], h.file, h.line,
                    f"{e.method} {e.path}: error {st} body field {bs.name}.{fname}: {bf.get('type')} -> {hf.get('type')}", status=st)
        for fname in hs.fields:
            if fname not in bs.fields:
                add("error_schema_field_added", "error_schema_field_added", e.id, [e.id], h.file, h.line,
                    f"{e.method} {e.path}: error {st} body field {hs.name}.{fname} added", status=st)


def diff_contracts(base: RepoExtract, head: RepoExtract, rules: dict = None) -> list[dict]:
    rules = {**RULES, **(rules or {})}
    changes: list[dict] = []
    indexes = (function_index(base), function_index(head))       # built once: a repository may hold tens of thousands of functions

    def add(kind, rule, element, seeds, file, line, detail, **extra):
        changes.append({"kind": kind, "breaking": rules.get(rule, "breaking") == "breaking" if rule else True, "rule": rule,
                        "element": element, "seeds": seeds, "file": file, "line": line, "detail": detail, **extra})

    # ---- endpoints -------------------------------------------------------------------------------
    # one endpoint per (method, path) is the normal case; when a path is declared by more than one handler (an include prefix TIA cannot
    # read, two services of a monorepo before their folders were known) each base endpoint is paired with its own handler, never with
    # whichever declaration came last: a pair that cannot be told apart is not compared (it is reported as a route TIA cannot resolve)
    # endpoints are matched within their service (two services of a monorepo both serve GET /version); an endpoint whose whole service has no
    # counterpart at the other revision (a service renamed or moved) falls back to the path alone, as before services were told apart
    head_by_key: dict = {}
    head_by_path: dict = {}
    for e in head.endpoints:
        head_by_key.setdefault((e.service, e.method, e.norm_path), []).append(e)
        head_by_path.setdefault((e.method, e.norm_path), []).append(e)
    base_keys: dict = {}
    base_paths: dict = {}
    for e in base.endpoints:
        base_keys[(e.service, e.method, e.norm_path)] = base_keys.get((e.service, e.method, e.norm_path), 0) + 1
        base_paths[(e.method, e.norm_path)] = base_paths.get((e.method, e.norm_path), 0) + 1
    base_services, head_services = {e.service for e in base.endpoints}, {e.service for e in head.endpoints}
    handler_count: dict = {}
    for e in head.endpoints:
        handler_count[(e.service, e.handler)] = handler_count.get((e.service, e.handler), 0) + 1
    head_by_handler = {(e.service, e.handler): e for e in head.endpoints if handler_count[(e.service, e.handler)] == 1}     # per service: create_app.login exists in several
    # an endpoint that is new in this change: compatible (no consumer can depend on it yet), reached from nothing, and the first thing a
    # tester must cover. One whose handler already served another route is a moved route (reported below), not a new one.
    base_handler_ids = {b.handler_id for b in base.endpoints}
    for h in head.endpoints:
        key = (h.service, h.method, h.norm_path)
        known = key in base_keys if h.service in base_services else (h.method, h.norm_path) in base_paths
        if not known and h.handler_id not in base_handler_ids and len(head_by_key[key]) == 1:
            add("endpoint_added", "endpoint_added", h.id, [], h.file, h.line, f"{h.method} {h.path} added")
    for e in base.endpoints:
        if e.service in head_services:
            cands, n_base = head_by_key.get((e.service, e.method, e.norm_path), []), base_keys[(e.service, e.method, e.norm_path)]
        else:
            cands, n_base = head_by_path.get((e.method, e.norm_path), []), base_paths[(e.method, e.norm_path)]
        h = None
        if len(cands) == 1 and n_base == 1:
            h = cands[0]
        elif cands:
            same = [x for x in cands if x.handler_id == e.handler_id] or [x for x in cands if x.file == e.file]
            if len(same) != 1:
                continue
            h = same[0]
        if h is None:
            moved = head_by_handler.get((e.service, e.handler))
            if moved:
                add("endpoint_method_or_path_changed", None, e.id, [e.id], e.file, e.line, f"{e.method} {e.path} -> {moved.method} {moved.path}")
            else:
                add("endpoint_removed", None, e.id, [e.id], e.file, e.line, f"{e.method} {e.path} removed")
            continue
        if e.response_shape and h.response_shape and e.response_shape != h.response_shape:
            add("response_shape_changed", "response_shape_changed", e.id, [e.id], h.file, h.line,
                f"{e.method} {e.path}: response {e.response_shape} -> {h.response_shape}")
        if e.success_status and h.success_status and e.success_status != h.success_status:
            add("success_status_changed", "success_status_changed", e.id, [e.id], h.file, h.line,
                f"{e.method} {e.path}: success status {e.success_status} -> {h.success_status}")
        ba, ha = sorted(e.auth or []), sorted(h.auth or [])
        if ba != ha:
            rule = "auth_added" if not ba else "auth_removed" if not ha else "auth_changed"
            add(rule, rule, e.id, [e.id], h.file, h.line, f"{e.method} {e.path}: authorisation {', '.join(ba) or 'none'} -> {', '.join(ha) or 'none'}",
                **({"security_review": True} if rule == "auth_removed" else {}))
        bp, hp = {p["name"]: p for p in e.params}, {p["name"]: p for p in h.params}
        for n, p in hp.items():
            if p["in"] == "path":
                continue
            old = bp.get(n)
            if p.get("required") and (old is None or not old.get("required")):
                add("request_param_required", "request_param_required", e.id, [e.id], h.file, h.line,
                    f"{e.method} {e.path}: {p['in']} parameter '{n}' " + ("added (required)" if old is None else "is now required"))
            if old is not None:
                bal, hal = _allowed(old, base.enums), _allowed(p, head.enums)
                if bal and hal and set(bal) - set(hal):
                    add("request_enum_value_removed", "request_enum_value_removed", e.id, [e.id], h.file, h.line,
                        f"{e.method} {e.path}: parameter '{n}' no longer accepts {', '.join(sorted(set(bal) - set(hal)))}")
                t = _tightened(old, p)
                if t:
                    add("request_constraint_tightened", "request_constraint_tightened", e.id, [e.id], h.file, h.line,
                        f"{e.method} {e.path}: parameter '{n}' {'; '.join(t)}")
        # plan B6: a parameter removed or retyped (before, only the head's parameters were compared)
        for n, old in bp.items():
            if old.get("in") == "path":
                continue
            new = hp.get(n)
            if new is None:
                add("request_param_removed", "request_param_removed", e.id, [e.id], h.file, h.line,
                    f"{e.method} {e.path}: {old.get('in')} parameter '{n}' removed (consumers that send it lose its effect)")
            elif old.get("type") and new.get("type") and old["type"] != new["type"]:
                add("request_param_type_changed", "request_param_type_changed", e.id, [e.id], h.file, h.line,
                    f"{e.method} {e.path}: parameter '{n}': {old['type']} -> {new['type']}")
        if h.deprecated and not e.deprecated:
            add("endpoint_deprecated", "endpoint_deprecated", e.id, [e.id], h.file, h.line, f"{e.method} {e.path} is now deprecated")
        _diff_errors(e, h, base, head, add, indexes)

    # ---- schemas -------------------------------------------------------------------------------------
    head_schemas: dict = {}
    for s in head.schemas:
        head_schemas.setdefault(s.name, []).append(s)
    base_names: dict = {}
    for s in base.schemas:
        base_names[s.name] = base_names.get(s.name, 0) + 1
    for s in base.schemas:
        resp_eps = [e for e in base.endpoints if e.response_schema == s.name]
        req_eps = [e for e in base.endpoints if s.name in e.request_schemas]
        used = bool(resp_eps or req_eps)
        cands = head_schemas.get(s.name, [])
        if len(cands) == 1 and base_names[s.name] == 1:
            hs = cands[0]
        elif cands:                                  # the same name declared in several files (a front end and a back end): pair by file
            same = [x for x in cands if x.file == s.file]
            if len(same) != 1:
                continue
            hs = same[0]
        else:
            hs = None
        if hs is None:
            changes.append({"kind": "schema_removed", "breaking": used, "rule": None, "element": s.id, "seeds": [s.id],
                            "file": s.file, "line": s.line, "detail": f"schema {s.name} removed", "used_by_endpoint": used})
            continue
        for fname, bf in s.fields.items():
            hf = hs.fields.get(fname)
            if hf is None:
                changes.append({"kind": "schema_field_removed", "breaking": bool(resp_eps), "rule": None, "element": s.id,
                                "seeds": [s.id], "file": s.file, "line": s.line,
                                "detail": f"{s.name}.{fname} removed", "used_by_endpoint": used})
                continue
            if hf["type"] != bf["type"]:
                changes.append({"kind": "schema_field_type_changed", "breaking": used, "rule": None, "element": s.id,
                                "seeds": [s.id], "file": s.file, "line": s.line,
                                "detail": f"{s.name}.{fname}: {bf['type']} -> {hf['type']}", "used_by_endpoint": used})
                continue
            if hf["required"] and not bf["required"] and req_eps:
                changes.append({"kind": "request_field_became_required", "breaking": True, "rule": None, "element": s.id,
                                "seeds": [s.id], "file": s.file, "line": s.line,
                                "detail": f"{s.name}.{fname} is now required", "used_by_endpoint": used})
            bal, hal = _allowed(bf, base.enums), _allowed(hf, head.enums)
            if req_eps and bal and hal and set(bal) - set(hal):
                add("request_enum_value_removed", "request_enum_value_removed", s.id, [s.id], s.file, s.line,
                    f"{s.name}.{fname} no longer accepts {', '.join(sorted(set(bal) - set(hal)))}", used_by_endpoint=used)
            if resp_eps and bal and hal and set(hal) - set(bal):
                add("response_enum_value_added", "response_enum_value_added", s.id, [s.id], s.file, s.line,
                    f"{s.name}.{fname} may now be {', '.join(sorted(set(hal) - set(bal)))}", used_by_endpoint=used)
            t = _tightened(bf, hf) if req_eps else []
            if t:
                add("request_constraint_tightened", "request_constraint_tightened", s.id, [s.id], s.file, s.line,
                    f"{s.name}.{fname}: {'; '.join(t)}", used_by_endpoint=used)
        for fname, hf in hs.fields.items():
            if fname not in s.fields:
                new_required_req = hf["required"] and bool(req_eps)
                changes.append({"kind": "request_field_became_required" if new_required_req else "schema_field_added",
                                "breaking": new_required_req, "rule": None, "element": s.id, "seeds": [s.id],
                                "file": s.file, "line": s.line,
                                "detail": f"{s.name}.{fname} added ({'required' if hf['required'] else 'optional'})",
                                "used_by_endpoint": used})
    changes.sort(key=lambda c: (c["element"], c["kind"], c["detail"]))
    return changes
