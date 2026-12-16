"""Ranking the rows TIA returned for the resolved component(s).

    score = w_match * match + w_evidence * evidence + w_closeness * closeness + w_intent * intent_fit

  match        how well the question named the component the row belongs to (resolve.py)
  evidence     the row's evidence status as TIA reports it (never upgraded): source_confirmed 1.0 ... inferred 0.4, stale 0.2
  closeness    1 / depth: a direct caller is 1.0, two steps away 0.5
  intent_fit   1.0 when the row is the kind of thing the question asks for, else 0.5. For "what breaks if this changes" the rows
               asked for are entry points and other services; the others get `impact_off_fit` (settings.py)

Equal scores: a row in another service first (the wider impact), then by node id, so the order never changes between runs.
Every answer carries its four parts and one line saying why it is there.
"""
from __future__ import annotations

from .settings import EVIDENCE, Settings

ENTRY_TYPES = ("endpoint", "listener")
DATA_TYPES = ("entity", "table", "column", "procedure", "topic")
KIND = {"endpoint": "entry point", "listener": "entry point", "type": "class", "test": "test"}
WEAK = {"inferred": "; the link is inferred from a name match: a lead, not a fact", "unknown": "; the evidence for the link is unknown",
        "stale": "; the link is stale: it was seen in an older scan"}


def _other_service(row: dict, component: dict) -> bool:
    return bool(row.get("service")) and row.get("service") != component.get("service")


def intent_fit(intent: str, row: dict, component: dict, settings: Settings, focus: str | None = None) -> float:
    t = row.get("type")
    if intent == "consumers":            # what breaks: the entry points that reach it, and anything in another service
        wanted = t in ENTRY_TYPES or _other_service(row, component)
        return 1.0 if wanted else (settings.impact_off_fit if focus == "impact" else 0.5)
    if intent == "dependencies":         # what it rests on: data, and other services' endpoints
        return 1.0 if t in DATA_TYPES or (t in ENTRY_TYPES and _other_service(row, component)) else 0.5
    if intent == "tests":
        return 1.0 if t == "test" else 0.5
    if intent == "covers":               # what the test is attached to, and the entry points it reaches
        return 1.0 if row.get("depth") == 1 or t in ENTRY_TYPES else 0.5
    return 0.5


def why(intent: str, row: dict, component: dict) -> str:
    kind = KIND.get(row.get("type"), row.get("type") or "component")
    name, depth, rel = component.get("name"), row.get("depth") or 1, row.get("relationship")
    via = f" ({rel})" if rel else ""
    if intent == "tests":
        how = row.get("covers") or "directly"
        text = f"test attached to {name} directly" if how == "directly" else f"test that reaches {name} {how}"
    elif intent == "covers":
        text = f"{kind} the test is attached to{via}" if depth == 1 else f"{kind} that the tested code depends on, {depth} steps from the test"
    elif intent == "dependencies":
        text = f"{kind} that {name} uses directly{via}" if depth == 1 else f"{kind} that {name} reaches in {depth} steps"
    else:
        text = f"{kind} that uses {name} directly{via}" if depth == 1 else f"{kind} that reaches {name} in {depth} steps"
    if _other_service(row, component):
        text += f", in another service ({row.get('service')})"
    return text + WEAK.get(row.get("evidence_status"), "")


def score_rows(intent: str, match: float, rows: list, component: dict, settings: Settings, focus: str | None = None) -> list:
    """rows: TIA's rows for one component (graph/query). -> answers, unsorted."""
    out = []
    for r in rows:
        depth = max(int(r.get("depth") or 1), 1)
        parts = {"match": round(match, 3), "evidence": EVIDENCE.get(r.get("evidence_status"), EVIDENCE["unknown"]),
                 "closeness": round(1.0 / depth, 3), "intent_fit": intent_fit(intent, r, component, settings, focus)}
        score = (settings.w_match * parts["match"] + settings.w_evidence * parts["evidence"]
                 + settings.w_closeness * parts["closeness"] + settings.w_intent * parts["intent_fit"])
        a = {"score": round(score, 4), "parts": parts, "name": r.get("name"), "type": r.get("type"), "node": r.get("node"),
             "repo": r.get("repo"), "service": r.get("service"), "file": r.get("file"), "line": r.get("line"), "depth": depth,
             "evidence_status": r.get("evidence_status"), "component": component.get("name"), "component_node": component.get("node"),
             "why": why(intent, r, component), "_other": _other_service(r, component)}
        if r.get("relationship"):
            a["relationship"] = r["relationship"]
        if r.get("covers"):
            a["covers"] = r["covers"]
        if "tests_attached" in r:
            a["tests_attached"] = r["tests_attached"]
        out.append(a)
    return out


def top(answers: list, n: int) -> list:
    """The n best, in a stable order, numbered from 1."""
    ordered = sorted(answers, key=lambda a: (-a["score"], 0 if a.get("_other") else 1, str(a.get("node") or a.get("name") or "")))
    out = []
    for i, a in enumerate(ordered[:n], 1):
        out.append({"rank": i, **{k: v for k, v in a.items() if not k.startswith("_")}})
    return out
