"""The rules planner: multi-step questions with no language model (docs/plans/CONSUMER-VALUE-PLAN.md A.8).

A plan is "the view that answers the question" plus filters on its rows. Phrase rules choose both, so an organisation that allows no model
still gets "which endpoints reached by PR 12 have no tests?" or "which users of list_payments are not tested?". A language model, where
allowed, may propose the same structure (tia.chat.llm); TIA's views always supply the rows.

  filter            phrases (examples)                                      keeps rows where
  untested          without tests, not tested, untested, no tests, uncovered   no test is attached (tests == [] / tests_attached False)
  other_service     another/other service, cross-service, outside <repo>       the row's service is not the component's own
  severity          critical, high (severity), breaking                        the finding's severity / the entry point's change effect
"""
from __future__ import annotations

import re
from typing import Optional

_UNTESTED = re.compile(r"\b(?:without (?:any )?tests?|not (?:been )?(?:tested|covered)|untested|uncovered|no tests?|(?:have|has) no tests?"
                       r"|lacks? tests?|missing tests?)\b", re.I)
_OTHER = re.compile(r"\b(?:another|other|different) services?\b|\bcross[- ]service\b|\boutside (?:its|the|their) (?:own )?(?:service|repo)", re.I)
_SEVERITY = re.compile(r"\b(critical|high|breaking)\b(?! level)", re.I)
_USERS = re.compile(r"\b(?:users?|callers?|consumers?|dependents?|who (?:uses|calls|depends on)|used by|called by)\b", re.I)
_DEPS = re.compile(r"\b(?:dependencies|depends on|calls|uses)\b", re.I)


def read(question: str) -> dict:
    """-> {"filters": [...], "intent": an intent the template implies or None}."""
    q = " ".join(str(question or "").split())
    filters = []
    if _UNTESTED.search(q):
        filters.append({"kind": "untested", "said": _UNTESTED.search(q).group(0)})
    if _OTHER.search(q):
        filters.append({"kind": "other_service", "said": _OTHER.search(q).group(0)})
    m = _SEVERITY.search(q)
    if m:
        filters.append({"kind": "severity", "value": m.group(1).lower(), "said": m.group(0)})
    intent = None
    if filters and _USERS.search(q):
        intent = "consumers"          # "which users of X are not tested": consumers, then a filter (the coverage rule would win alone)
    return {"filters": filters, "intent": intent}


def _tested(row: dict) -> Optional[bool]:
    if "tests_attached" in row:
        return bool(row["tests_attached"])
    if isinstance(row.get("tests"), list):
        return bool(row["tests"])
    return None


def apply(rows: list, filters: list, own_services: set) -> tuple[list, list]:
    """-> (rows kept, notes saying what was filtered). A filter that cannot be judged on these rows is reported, not applied."""
    notes = []
    for f in filters:
        before = len(rows)
        if f["kind"] == "untested":
            judged = [r for r in rows if _tested(r) is not None]
            if not judged:
                notes.append(f"\"{f['said']}\": these rows do not say which tests they have, so nothing was filtered.")
                continue
            rows = [r for r in rows if _tested(r) is False]
            notes.append(f"Only rows without tests are shown (\"{f['said']}\"): {len(rows)} of {before}.")
        elif f["kind"] == "other_service":
            rows = [r for r in rows if r.get("service") and r.get("service") not in own_services]
            notes.append(f"Only rows in another service are shown (\"{f['said']}\"): {len(rows)} of {before}.")
        elif f["kind"] == "severity":
            v = f["value"]
            keep = (lambda r: r.get("severity") == v or v in str(r.get("type") or "")) if v != "breaking" else \
                (lambda r: "breaking" in str(r.get("type") or "") or r.get("change_effect") == "breaking" or r.get("severity") == "critical")
            judged = [r for r in rows if r.get("severity") or "finding" in str(r.get("type") or "") or "entry point" in str(r.get("type") or "")]
            if not judged:
                continue
            rows = [r for r in rows if keep(r)]
            notes.append(f"Only {v} rows are shown: {len(rows)} of {before}.")
    return rows, notes
