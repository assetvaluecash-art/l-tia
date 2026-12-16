"""Several questions in one message (docs/plans/CONSUMER-VALUE-PLAN.md A.5): "who uses fetch_payments and what does statement_pdf depend on?"
is two questions; "who calls stop_job or DELETE /jobs?" is one question about two components (the resolver answers both).

A message is cut only where a new question clearly starts: after ";" or "?", or at "and" / "also" / "then" followed by a question word.
At most MAX_PARTS parts; anything after the last cut stays in the last part.
"""
from __future__ import annotations

import re

MAX_PARTS = 3
_QWORD = r"(?:who|what|which|where|when|how|is|are|does|do|did|can|could|show|list|give|tell|find)"
_CUT = re.compile(rf"\s*;\s*|\?\s+(?=\S)|\s+(?:and|also|and also|then|plus)\s+(?={_QWORD}\b)", re.I)


def split(question: str) -> list:
    """-> the parts of the message (one part when it is one question)."""
    q = " ".join(str(question or "").split())
    parts = [p.strip(" ,") for p in _CUT.split(q) if p and p.strip(" ,?")]
    if len(parts) <= 1:
        return [q]
    if len(parts) > MAX_PARTS:
        parts = parts[:MAX_PARTS - 1] + [" ".join(parts[MAX_PARTS - 1:])]
    return [p if p.endswith("?") else p + "?" for p in parts]
