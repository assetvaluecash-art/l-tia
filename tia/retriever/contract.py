"""The answer format tia.answer/1 (docs/plans/RETRIEVER-PLAN.md section 10): one envelope for every question, one part per question asked,
each part in one of eight shapes whose rows are one of nine row kinds.

`json_schema()` is what GET /api/v1/ask/schema publishes. `validate(answer)` checks an answer against the same rules without a JSON Schema
library (TIA does not depend on one): the tests run every answer they produce through it.
"""
from __future__ import annotations

SCHEMA = "tia.answer/1"

SHAPES = ("list", "count", "yes_no", "describe", "explain", "compare", "plan", "status")
CARD_KINDS = ("component", "endpoint", "change", "service", "repository", "test")
PART_STATUSES = ("ok", "empty", "ambiguous", "partial", "needs_choice", "not_found", "analysis_pending", "analysis_failed",
                 "not_tracked", "refused", "error")
ANSWER_STATUSES = PART_STATUSES                    # one part: its status; several: ok, needs_choice, error or partial (10.7)
NULL_RESULT = ("needs_choice", "not_found", "not_tracked", "refused", "error", "analysis_pending")
INTENT_HOW = ("rule", "model", "given", "default", "follow_up")

_NODE = ("node", "type", "name", "repo", "service", "file", "line")
ROW_KINDS = {                                       # the fields every row of the kind has (more are allowed)
    "node": _NODE,
    "endpoint": _NODE + ("method", "path"),
    "test": _NODE,
    "change": ("change", "repo", "number", "state", "analysis_status"),
    "link": ("kind", "from_service", "to_service", "from_node", "to_node", "what", "evidence_status"),
    "dependency": ("other", "other_kind", "direction", "links", "strongest"),
    "conflict": ("node", "type", "name", "by_change"),
    "repository": ("name",),
    "business": ("kind", "name"),
}
RESULT_FIELDS = {
    "list": ("row_kind", "columns", "rows", "total", "hidden", "truncated", "at_least", "evidence"),
    "count": ("value", "unit", "by", "at_least", "row_kind", "sample"),
    "yes_no": ("answer", "row_kind", "because"),
    "describe": ("card_kind", "card"),
    "explain": ("found", "paths"),
    "compare": ("items", "sets", "at_least", "from_reports"),
    "plan": ("schema", "analysis_id", "plan", "next_cursor"),
    "status": ("subject", "state", "analysis_status", "head_commit", "analysed_head", "stale_head", "failure", "expected_ready_s",
               "updated_at"),
}
PART_FIELDS = ("part", "clause", "text", "intent", "intent_how", "matched", "shape", "targets", "filters", "status", "summary", "result",
               "limits", "sources", "next_cursor")
ANSWER_FIELDS = ("schema", "question", "status", "summary", "parts", "ask_back", "follow_ups", "freshness", "conversation_id", "turn_id",
                 "generated_at", "took_ms")
COMPARE_SETS = ("changed", "entry_points", "functions", "data", "tests", "services")


def answer_status(part_statuses: list) -> str:
    """10.7: one part -> its status; several -> ok when all are ok/empty/ambiguous, needs_choice when any needs a choice, error when all
    failed, otherwise partial."""
    if not part_statuses:
        return "error"
    if len(part_statuses) == 1:
        return part_statuses[0]
    if all(s in ("ok", "empty", "ambiguous") for s in part_statuses):
        return "ok"
    if "needs_choice" in part_statuses:
        return "needs_choice"
    if all(s == "error" for s in part_statuses):
        return "error"
    return "partial"


# ---- the published JSON Schema (2020-12) -----------------------------------------------------------------------------------------
def _row_schema(kind: str) -> dict:
    return {"type": "object", "required": list(ROW_KINDS[kind])}


def _result_schema(shape: str) -> dict:
    s = {"type": "object", "required": list(RESULT_FIELDS[shape])}
    if shape == "list":
        s["properties"] = {"row_kind": {"enum": list(ROW_KINDS)}, "rows": {"type": "array", "items": {"type": "object"}},
                           "total": {"type": "integer", "minimum": 0}, "hidden": {"type": "integer", "minimum": 0}}
    elif shape == "count":
        s["properties"] = {"value": {"type": "integer", "minimum": 0}, "row_kind": {"enum": list(ROW_KINDS)}}
    elif shape == "yes_no":
        s["properties"] = {"answer": {"enum": ["yes", "no", "cannot_tell"]}, "row_kind": {"enum": list(ROW_KINDS)}}
    elif shape == "describe":
        s["properties"] = {"card_kind": {"enum": list(CARD_KINDS)}, "card": {"type": "object"}}
    elif shape == "explain":
        s["properties"] = {"found": {"type": "boolean"}, "paths": {"type": "array", "items": {
            "type": "object", "required": ["hops", "steps"]}}}
    elif shape == "compare":
        s["properties"] = {"items": {"type": "array", "items": {"type": "string"}, "minItems": 2, "maxItems": 5},
                           "sets": {"type": "object", "propertyNames": {"enum": list(COMPARE_SETS)}}}
    elif shape == "plan":
        s["properties"] = {"schema": {"const": "tia.agent-plan/1"}}
    elif shape == "status":
        s["properties"] = {"subject": {"type": "object", "required": ["kind", "key"]}}
    return s


def json_schema() -> dict:
    part = {
        "type": "object", "required": list(PART_FIELDS),
        "properties": {"part": {"type": "integer", "minimum": 1}, "clause": {"type": "integer", "minimum": 1}, "intent": {"type": "string"},
                       "intent_how": {"enum": list(INTENT_HOW)}, "shape": {"enum": list(SHAPES)}, "status": {"enum": list(PART_STATUSES)},
                       "summary": {"type": "string", "minLength": 1}, "targets": {"type": "array"}, "filters": {"type": "array"},
                       "limits": {"type": "array", "items": {"type": "string"}}, "sources": {"type": "array"},
                       "retry_after_s": {"type": "integer", "minimum": 0}},
        "allOf": [{"if": {"properties": {"shape": {"const": sh}, "result": {"type": "object"}}},
                   "then": {"properties": {"result": {"$ref": f"#/$defs/result_{sh}"}}}} for sh in SHAPES],
    }
    defs = {f"result_{sh}": _result_schema(sh) for sh in SHAPES}
    defs.update({f"row_{k}": _row_schema(k) for k in ROW_KINDS})
    defs["part"] = part
    return {
        "$schema": "https://json-schema.org/draft/2020-12/schema", "$id": "https://tia/schemas/tia.answer/1", "title": SCHEMA,
        "description": "One answer to one question in plain words: an envelope, one part per question asked, each part in one of eight "
                       "shapes (docs/plans/RETRIEVER-PLAN.md section 10). Clients read status, then each part's status, then its shape; "
                       "an unknown shape is shown by its summary.",
        "type": "object", "required": list(ANSWER_FIELDS),
        "properties": {"schema": {"const": SCHEMA}, "question": {"type": "string"}, "status": {"enum": list(ANSWER_STATUSES)},
                       "summary": {"type": "string"}, "parts": {"type": "array", "items": {"$ref": "#/$defs/part"}, "maxItems": 8},
                       "ask_back": {"type": ["object", "null"], "required": ["part", "question", "options"]},
                       "follow_ups": {"type": "array", "items": {"type": "string"}}, "freshness": {"type": "object"},
                       "took_ms": {"type": "integer", "minimum": 0}},
        "$defs": defs,
    }


# ---- validation without a schema library -------------------------------------------------------------------------------------------
def _rows_of(result: dict, shape: str) -> list:
    if shape == "list":
        return result.get("rows") or []
    if shape == "count":
        return result.get("sample") or []
    if shape == "yes_no":
        return result.get("because") or []
    return []


def validate(answer: dict) -> list:
    """-> the ways `answer` breaks tia.answer/1 (empty when it is valid)."""
    errs = []
    if not isinstance(answer, dict):
        return ["the answer is not an object"]
    for f in ANSWER_FIELDS:
        if f not in answer:
            errs.append(f"answer: missing {f}")
    if answer.get("schema") != SCHEMA:
        errs.append(f"answer: schema is not {SCHEMA}")
    if answer.get("status") not in ANSWER_STATUSES:
        errs.append(f"answer: unknown status {answer.get('status')!r}")
    parts = answer.get("parts")
    if not isinstance(parts, list):
        return errs + ["answer: parts is not a list"]
    if len(parts) > 8:
        errs.append("answer: more than 8 parts")
    for i, p in enumerate(parts, 1):
        where = f"part {i}"
        for f in PART_FIELDS:
            if f not in p:
                errs.append(f"{where}: missing {f}")
        if p.get("part") != i:
            errs.append(f"{where}: numbered {p.get('part')}")
        if p.get("shape") not in SHAPES:
            errs.append(f"{where}: unknown shape {p.get('shape')!r}")
            continue
        if p.get("status") not in PART_STATUSES:
            errs.append(f"{where}: unknown status {p.get('status')!r}")
        if p.get("intent_how") not in INTENT_HOW:
            errs.append(f"{where}: unknown intent_how {p.get('intent_how')!r}")
        if not p.get("summary"):
            errs.append(f"{where}: no summary")
        if not all(isinstance(x, str) for x in p.get("limits") or []):
            errs.append(f"{where}: limits must be strings")
        res = p.get("result")
        if res is None:
            if p.get("status") not in NULL_RESULT + ("analysis_failed",):
                errs.append(f"{where}: no result with status {p.get('status')}")
            if p.get("status") == "analysis_pending" and not isinstance(p.get("retry_after_s"), int):
                errs.append(f"{where}: analysis_pending without retry_after_s")
            continue
        if p.get("status") in NULL_RESULT:
            errs.append(f"{where}: a result with status {p.get('status')}")
        shape = p["shape"]
        for f in RESULT_FIELDS[shape]:
            if f not in res:
                errs.append(f"{where}: {shape} result missing {f}")
        kind = res.get("row_kind")
        if shape in ("list", "count", "yes_no"):
            if kind not in ROW_KINDS:
                errs.append(f"{where}: unknown row_kind {kind!r}")
            else:
                for j, row in enumerate(_rows_of(res, shape), 1):
                    miss = [f for f in ROW_KINDS[kind] if f not in row]
                    if miss:
                        errs.append(f"{where} row {j}: {kind} row missing {', '.join(miss)}")
        if shape == "list" and isinstance(res.get("rows"), list) and isinstance(res.get("total"), int) and res["total"] < len(res["rows"]):
            errs.append(f"{where}: total below the rows shown")
        if shape == "yes_no" and res.get("answer") not in ("yes", "no", "cannot_tell"):
            errs.append(f"{where}: answer must be yes, no or cannot_tell")
        if shape == "yes_no" and res.get("answer") == "yes" and not res.get("because"):
            errs.append(f"{where}: a yes without the rows that prove it")
        if shape == "describe" and res.get("card_kind") not in CARD_KINDS:
            errs.append(f"{where}: unknown card_kind {res.get('card_kind')!r}")
        if shape == "explain":
            for path in res.get("paths") or []:
                if len(path.get("steps") or []) != max(len(path.get("hops") or []) - 1, 0):
                    errs.append(f"{where}: a path needs one step between each pair of hops")
        if shape == "compare":
            if not 2 <= len(res.get("items") or []) <= 5:
                errs.append(f"{where}: compare needs 2 to 5 items")
            for name in res.get("sets") or {}:
                if name not in COMPARE_SETS:
                    errs.append(f"{where}: unknown set {name}")
        if shape == "plan" and res.get("schema") != "tia.agent-plan/1":
            errs.append(f"{where}: plan schema is not tia.agent-plan/1")
    if answer.get("status") in ANSWER_STATUSES and parts and answer["status"] != answer_status([p.get("status") for p in parts]):
        errs.append("answer: status does not follow from the parts (10.7)")
    ab = answer.get("ask_back")
    if ab is not None and not (isinstance(ab, dict) and {"part", "question", "options"} <= set(ab)):
        errs.append("answer: ask_back needs part, question and options")
    return errs
