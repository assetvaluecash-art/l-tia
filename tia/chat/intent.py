"""What kind of question is it? Phrase rules, most specific first; the answer says which phrase decided.

  consumers      who uses it, what breaks if it changes          -> TIA graph question `consumers`
  dependencies   what it uses, calls, reads, writes             -> `dependencies`
  tests          which tests exercise it                        -> `tests`
  covers         what one test exercises                        -> `covers`
  flow           what an entry point runs, step by step         -> GET /api/v1/graph/flows
  coverage       what is tested and what is not                 -> GET /api/v1/coverage
  hotspots       the components most entry points share         -> GET /api/v1/graph/shared-components
  change         the impact of a named change (PR, commit, key) -> POST /query/tia  (decided by anchors.py: the change must be named
                 exactly. A phrase such as "what changed last week" is recognised only to say that no change is named)

When no rule matches, the question is treated as `consumers` and the answer says so (`how: default`): shown, not hidden.
"""
from __future__ import annotations

import re
from typing import Optional

INTENTS = ("consumers", "dependencies", "tests", "covers", "flow", "coverage", "hotspots", "change",
           "landscape", "profile", "contains", "freshness", "file")        # the last five: tia.chat.landscape (A.12)
EXPANDABLE = ("consumers", "dependencies", "tests", "covers", "flow")      # question types one message may ask together about the same code
COMPONENT_INTENTS = ("consumers", "dependencies", "tests", "covers")          # the four questions of GET /api/v1/graph/query
DEFAULT = "consumers"

_USE = r"(?:uses?|calls?|depends? on|relies on|rely on|consumes?|references?|imports?|needs?|invokes?|reaches|reach|touch(?:es)?|hits?)"
_RULES = (
    ("hotspots", r"\bhot ?spots?\b|\bmost (?:widely |commonly |heavily )?(?:shared|used|reused|depended[ -]on|depended upon|called|central|critical)\b"
                 r"|\b(?:shared|common) (?:components?|code|functions?|helpers?)\b|\briskiest\b|\bmost risky\b|\bwidest testing\b"),
    ("coverage", r"\b(?:test )?coverage\b|\buntested\b|\bnot (?:been )?(?:tested|covered)\b|\b(?:no|without|missing|lacks?|lacking) (?:any )?tests?\b"
                 r"|\buncovered\b|\bgaps? in (?:the |our )?tests?\b"),
    ("flow", r"\bflows?\b|\bwalk me through\b|\bstep by step\b|\bwhat happens (?:when|if|after|in|on|during)\b|\bhow does .+ work\b"
             r"|\bsequence of calls\b|\bexecution path\b|\btrace (?:of|through|for)\b"
             r"|\bhow (?:do|can|would|should|could) (?:i|we|you|one|a user|users)\b|\bhow to\b"),      # "how do I activate ...": its steps
    ("covers", r"\bwhat (?:does|do|did) .+ (?:cover|exercise|test|verify)\s*$|\bwhat (?:is|are|gets) (?:tested|covered|exercised|verified) by\b"),
    ("tests", r"\b(?:which|what|any|list|show|are there|is there|do we have|have we) .{0,40}?\btests?\b|\btests? (?:for|of|on|that|which|covering|exercising|cover|exercise|hit|touch)\b"
              r"|\b(?:is|are|was|were) .+ (?:tested|covered|exercised)\b|\bwho tests\b|\bunit tests?\b|\bretest\b|\bregression\b|\btested by\b"
              r"|\b(?:its|their|those|these) tests?\b"),
    ("consumers", r"\b(?:is|are|gets?|being|was|were) (?:used|called|consumed|referenced|imported|invoked|needed|required) (?:by|from|in)\b"
                  r"|\bwhere (?:is|are) .+ (?:used|called|referenced|imported|invoked)\b"),
    ("dependencies", r"\bwhat (?:does|do|did|will|would|can) .+ (?:depend on|rely on|call|use|need|require|invoke|talk to|read|write|import|consume|reach|touch)s?\b"
                     r"|\bdependenc(?:y|ies)\b|\bdepends? on what\b|\bdownstream\b|\bcallees?\b|\boutgoing calls?\b"),
    ("consumers", r"\b(?:who|what|which(?: [a-z]+){0,4}?|anything|anyone|where) (?:else )?(?:is |are )?" + _USE + r"\b"
                  r"|\b(?:used|called|consumed|referenced|imported|invoked) (?:by|from)\b|\bcallers?\b|\bconsumers?\b|\busages?\b|\bupstream\b|\bdependents?\b"
                  r"|\busers\b|\bincoming calls?\b|\b(?:what|which .*?) (?:breaks?|(?:is|are|gets?|would be|will be|could be|might be) (?:affected|impacted|broken))\b"
                  r"|\bimpact(?:s|ed)?\b|\bblast radius\b|\baffect(?:s|ed)?\b|\bsafe to (?:change|modify|remove|delete|rename|refactor)\b"
                  r"|\bblows? up\b|\bfalls? over\b|\bgoes wrong\b"
                  r"|\bif (?:i|we|someone|you) (?:change|modify|remove|delete|rename|touch|refactor|break)\b|\bdepend(?:s|ing)? on\b"),
)
RULES = tuple((name, re.compile(rx)) for name, rx in _RULES)
# a question about a change that is not named exactly ("what changed last week", "my PR"). TIA answers for a change only when it is
# named (pull request number, commit, issue key), so such a question is told so instead of being read as a component name
_CHANGE = re.compile(r"\bwhat (?:has |have |was |were |got )?changed\b|\brecent(?:ly)? chang(?:es?|ed)\b"
                     r"|\b(?:last|latest|recent|this|my|our) (?:commit|pull request|pr|merge request|mr|release|deployment|diff|branch)s?\b")
# a `consumers` question that asks what a change would break, rather than who the callers are: the entry points matter most
_IMPACT = re.compile(r"\bbreaks?\b|\bbroken\b|\baffect(?:s|ed)?\b|\bimpact(?:s|ed)?\b|\bblast radius\b|\bsafe to\b|\bretest\b|\bblows? up\b"
                     r"|\bif (?:i|we|someone|you) (?:change|modify|remove|delete|rename|touch|refactor|break)\b")
# "which endpoints call X": the kind of row wanted, named right after the question word
_ANSWER_TYPE = re.compile(r"^(?:and |so |ok |then )?(?:which|what|list|show|name)(?: me)?(?: all| the| other)*"
                          r" (endpoints?|routes?|entry points?|apis?|functions?|methods?|class(?:es)?|tables?|schemas?)\b", re.I)
_TYPES = {"endpoint": "endpoint", "route": "endpoint", "entry point": "endpoint", "api": "endpoint", "function": "function",
          "method": "function", "class": "type", "table": "table", "schema": "schema"}


def answer_type(question: str):
    """-> (the type of row the question asks for, the words that said so) or (None, None)."""
    m = _ANSWER_TYPE.match(" ".join(str(question or "").split()))
    if not m:
        return None, None
    word = m.group(1).lower()
    for w in (word, word[:-1], word[:-2]):
        if w in _TYPES:
            return _TYPES[w], m.group(0)
    return None, None


def _clean(question: str) -> str:
    # a route is a name, not a phrase: "GET /security/coverage" does not ask about coverage
    return " ".join(t for t in str(question or "").lower().replace("?", " ").split() if "/" not in t)


def _rule(q: str):
    for name, rx in RULES:
        m = rx.search(q)
        if m:
            return name, m.group(0).strip()
    return None, None


def aspect(question: str) -> str:
    """What is asked about a change that is named exactly ("which tests for PR 12" -> tests): the phrase rules without `change`."""
    return _rule(_clean(question))[0] or DEFAULT


def classify_all(question: str) -> list:
    """Every question type a message asks, in order: "show the users and tests of X" -> [consumers, tests]. Each clause (cut at "and", ",",
    "plus", "as well as") is read with the phrase rules; a clause no rule reads adds nothing."""
    q = _clean(question)
    if _CHANGE.search(q):
        return []
    out = []
    for clause in re.split(r",|\band\b|\bplus\b|\bas well as\b", q):
        name, _ = _rule(clause)
        if name and name not in out:
            out.append(name)
    return out


def classify(question: str, given: Optional[str] = None) -> dict:
    """-> {"value", "how": given | rule | default, "matched"[, "focus": "impact"]}. `given` wins when it is one of INTENTS."""
    q = _clean(question)
    change = _CHANGE.search(q)
    if given and given in INTENTS:
        out = {"value": given, "how": "given", "matched": None}
    elif change:
        out = {"value": "change", "how": "rule", "matched": change.group(0).strip()}
    else:
        name, matched = _rule(q)
        out = {"value": name, "how": "rule", "matched": matched} if name else {"value": DEFAULT, "how": "default", "matched": None}
    if out["value"] == "consumers" and _IMPACT.search(q):
        out["focus"] = "impact"
    return out
