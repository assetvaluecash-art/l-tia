"""Follow-ups: a question read against the previous answer of the same conversation (docs/plans/CONSUMER-VALUE-PLAN.md A.3).

  more          "more", "the rest", "continue", "next", "show all", "list all of them"  -> the next page (or every row) of the last list
  pick          "the first one", "the 2nd", "number 3", "#3", "that one", "the last one" -> a row of the last list becomes the subject
  same_question "same for X", "and X?", "what about X"                                  -> the last kind of question, about X
  (subject)     "it", "its", "that", "them" with no name of their own                   -> handled by the engine: the last components

No model is involved: these are phrase rules, like the intent rules (tia.chat.intent).
"""
from __future__ import annotations

import re
from typing import Optional

_ORDINALS = {"first": 1, "1st": 1, "second": 2, "2nd": 2, "third": 3, "3rd": 3, "fourth": 4, "4th": 4, "fifth": 5, "5th": 5, "sixth": 6,
             "6th": 6, "seventh": 7, "7th": 7, "eighth": 8, "8th": 8, "ninth": 9, "9th": 9, "tenth": 10, "10th": 10}
_ALL = re.compile(r"^(?:and |ok |please |so )*(?:show|list|give|display|see)(?: me)? (?:them )?all(?: of them| the rows| rows| results)?\b"
                  r"|^(?:and |ok |please )*(?:list |show )?(?:all of them|everything|the whole list|the full list|all rows|all results)\s*[.?!]*$"
                  r"|^(?:and |ok |please )*(?:show|list) (?:me )?(?:the )?(?:whole|full|complete|entire) (?:list|flow|set)\b")
_MORE = re.compile(r"^(?:and |ok |please |so )*(?:show (?:me )?|list |give me |what about |and )?(?:the )?(?:rest|remaining(?: ones| rows| items)?|"
                   r"others|other ones|next(?: page| ones| \d+)?|more|continue|go on|keep going|carry on)(?: please| of them| of the list)?\s*[.?!]*$")
_PICK = re.compile(r"\b(?:the )?(first|1st|second|2nd|third|3rd|fourth|4th|fifth|5th|sixth|6th|seventh|7th|eighth|8th|ninth|9th|tenth|10th|last)"
                   r"(?: one| row| item| result| entry| component| test| finding)?\b|\b(?:number|no\.?|row|item|#)\s?(\d{1,3})\b")
_SAME = re.compile(r"^(?:and |ok |so )*(?:(?:the )?same (?:for|with|about)|what about|how about|and for|and)\s+(.+?)\s*[?.!]*$")
_THAT = re.compile(r"^(?:and |ok |so )*(?:that|this) one\b")


def read(question: str) -> Optional[dict]:
    """-> {"act": "more"|"all"|"pick"|"same_question", ...} or None (not a follow-up of a list)."""
    q = " ".join(str(question or "").lower().split())
    if _ALL.search(q):
        return {"act": "all"}
    if _MORE.search(q):
        return {"act": "more"}
    m = _PICK.search(q)
    if m:
        word, num = m.group(1), m.group(2)
        rest = (q[:m.start()] + " " + q[m.end():]).strip()
        return {"act": "pick", "index": -1 if word == "last" else (_ORDINALS[word] if word else int(num)), "rest": rest, "said": m.group(0)}
    if _THAT.search(q):
        return {"act": "pick", "index": 1, "rest": q, "said": "that one"}
    m = _SAME.match(q)
    if m and m.group(1) and not re.match(r"^(?:its?|their|them|those|these|that|this)\b", m.group(1)):
        return {"act": "same_question", "text": m.group(1)}
    return None
