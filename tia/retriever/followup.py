"""Follow-ups across turns of one conversation (docs/plans/RETRIEVER-PLAN.md 9.1, 13.1 "follow-ups"): a short question that only makes
sense after the previous answer is rewritten into a whole question before it is read, and the answer says so.

  same for X / what about X / how about X / and X?      the previous question with its subject replaced by X
  a question with it / its / they                       the previous subject put in place of the pronoun ("its tests" -> "tests of S")
  a question with those / them / these                  asked as the second part of a message whose first part is the previous question,
                                                        so it reads that part's rows (the rows_of_part reference); only the new part is kept
  how many are there? / how many of them?               the previous question, answered as a count

"more" and "all" are paging (the API's next_cursor) and are not rewritten here.
"""
from __future__ import annotations

import re
from typing import Optional

_SAME = re.compile(r"^\s*(?:and\s+)?(?:same|the same|do the same|same question)\s+(?:for|with|about)\s+(.+?)\s*\??\s*$", re.I)
_ABOUT = re.compile(r"^\s*(?:and\s+)?(?:what|how)\s+about\s+(.+?)\s*\??\s*$", re.I)
_AND_X = re.compile(r"^\s*and\s+((?:pr|pull request|mr|merge request)\s*#?\d+|[\w./:{}-]+(?:\s+[\w./:{}-]+)?)\s*\?\s*$", re.I)
_COUNT = re.compile(r"^\s*(?:and\s+)?how many (?:are there|of them|in total|is that|are they)\s*\??\s*$", re.I)
_ITS = re.compile(r"\bits\s+(\w+(?:\s+\w+)?)", re.I)
_IT = re.compile(r"\b(?:it|they)\b", re.I)
_ROWS = re.compile(r"\b(?:those|them|these)\b", re.I)
_NAMES = re.compile(r"[\w.-]+(?:\.py|::\w+)|\b[a-z]+_[a-z_]+\b|(?i:\b(?:pr|pull request)\s*#?\d+)|\b[A-Z][a-z]+[A-Z]\w*\b|\b[a-z]+-[a-z-]+\b"
                    r"|\b(?:GET|POST|PUT|PATCH|DELETE) /")


def _subject(prev: dict) -> Optional[str]:
    """What the previous single-part question was about, as the person said it."""
    parts = prev.get("parts") or []
    if len(parts) != 1:
        return None
    q = str(prev.get("question") or "").lower()
    for t in parts[0].get("targets") or []:
        r = t.get("resolved") or {}
        for cand in (t.get("said"), r.get("name"), r.get("change"), str(r.get("node") or "").rsplit("::", 1)[-1]):
            if cand and str(cand).lower() in q:
                return str(cand)
    m = re.search(r"\b(?:pr|pull request)\s*#?\d+", q)              # a change named in the question itself
    return m.group(0) if m else None


def rewrite(question: str, prev: dict) -> Optional[dict]:
    """-> {"question": the whole question to read, "drop_parts": parts of the answer to drop, "shape": shape to force or None,
    "how": what was done} or None when the question stands on its own."""
    if not prev or not prev.get("question"):
        return None
    pq = str(prev["question"]).rstrip(" ?")
    subj = _subject(prev)
    m = _SAME.match(question) or _ABOUT.match(question) or _AND_X.match(question)
    if m and subj:
        new = m.group(1).strip()
        if re.search(re.escape(subj), pq, re.I):
            return {"question": re.sub(re.escape(subj), new, pq, count=1, flags=re.I) + "?", "drop_parts": 0, "shape": None,
                    "how": f"the previous question with {subj} replaced by {new}"}
    if _COUNT.match(question):
        return {"question": pq + "?", "drop_parts": 0, "shape": "count", "how": "the previous question, as a count"}
    if _NAMES.search(question):
        return None                                                     # it names its own subject
    if _ROWS.search(question):
        n = len(prev.get("parts") or [])
        if n:
            return {"question": f"{pq}, and {question}", "drop_parts": n, "shape": None, "how": "the rows of the previous answer"}
    if subj and (_ITS.search(question) or _IT.search(question)):
        q = _ITS.sub(lambda mm: f"{mm.group(1)} of {subj}", question)
        q = _IT.sub(subj, q)
        return {"question": q, "drop_parts": 0, "shape": None, "how": f"'it' read as {subj}"}
    return None


__all__ = ["rewrite"]
