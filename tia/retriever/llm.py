"""Optional language-model summary for the retriever (docs/plans/RETRIEVER-PLAN.md 7.7, phase 8, decision D5).

Off by default; on only where the organisation allowed the operator's model (the same switch and gateway as Ask TIA: tia.chat.llm). The
rules read every question and the named queries and routes supply every row: the model never reads a question, never writes Cypher, never
calls a route and never supplies a row. What it may do:

  summarise  write the answer's summary for a tester from TIA's answer (`answer_facts`: the question, each part's status and summary, its
             first rows and its value); shown only if `grounded()`: every number and every name in it is in TIA's answer, and it neither
             says TIA found nothing when TIA found rows nor the reverse. Otherwise TIA's own summary is shown. TIA's own summary always
             stays in the answer (`summary_rules`) and the parts keep theirs.

`Assistant(propose=True)` and `apply_proposals` (the model proposing the intent of a part the rules could not read) are kept for
measurement only: the API never turns them on. `measure()` is the per-organisation gate over the scored question set.
"""
from __future__ import annotations

import json
import re
from typing import Optional

from .catalogue import INTENTS

PROPOSE_SYSTEM = (
    "You classify ONE question about a software system into exactly one intent of a fixed catalogue. Answer with a JSON object "
    '{"intent": "<name>", "shape": "<shape>"} and nothing else. Use only these intents (name: example question):\n')
SUMMARY_SYSTEM = ("Below is TIA's answer to a tester's question. Write the answer for the tester in one to three plain sentences. Use only "
                  "what is written below: every name and number exactly as written, nothing added. If TIA found nothing, say so. Answer "
                  "with the sentences only.")
MAX_SUMMARY = 900
MAX_FACTS = 2000
WITH_A_CHANGE = frozenset({"owners"})   # the one landscape intent the rules give a question that names a change (who owns what it touches)
FOUND = frozenset({"ok"})               # a part that found what was asked
EMPTY = frozenset({"empty", "not_found", "not_tracked"})   # a part that found nothing
SUMMARISED = FOUND | EMPTY | {"partial"}  # asking back, refusing, pending or failing: TIA's own words stand, the model is not asked
_SCAFFOLD = re.compile(r"\brows:|\(of \d|^part \d|\bpart \d+ \(|tia's summary|^question:", re.I | re.M)
_NUMBER = re.compile(r"(?<![\w.])\d+(?:\.\d+)?(?![\w.])")
_EDGE = ".,;:!?\"'()[]"
_CODE = re.compile(r"[_/#{}@\\]|::|\(\)|[a-z][A-Z]|\w\.\w")
_NEGATION = re.compile(r"\b(?:no|not|none|nothing|never|without|cannot)\b|n't\b", re.I)
_QUANTIFIER = re.compile(r"\b(?:every|everything|everyone|all|only|always|each|entire|whole|any)\b", re.I)
# grammar words a summary may use freely; every other word must be a word of TIA's answer (plural and tense endings aside)
GRAMMAR = frozenset("""a an the is are was were be been being has have had it its it's this that these those there here which who whom
whose what when where how and or but so as of in on at by for with to from into than then also both either neither nor no not none nothing
found tia tia's i you we they them their our your can could would should will may might does do did""".split())


def _stem(w: str) -> str:
    for end in ("ies", "es", "ed", "ing", "s"):
        if len(w) > len(end) + 2 and w.endswith(end):
            return w[: -len(end)] + ("y" if end == "ies" else "")
    return w


_NOTHING = re.compile(r"\b(?:none|nothing|found no|no results?|not found)\b", re.I)


def _label(row: dict) -> str:
    for k in ("name", "change", "label", "title", "node", "id"):
        if row.get(k):
            return str(row[k])
    return ""


def answer_facts(answer: dict) -> str:
    """What the model is given: the question, TIA's summary, and each part's status, summary, first rows and value (the rows' labels only;
    nothing the caller could not already read in the answer)."""
    lines = [f"Question: {answer.get('question') or ''}", f"TIA's summary: {answer.get('summary_rules') or answer.get('summary') or ''}"]
    for p in answer.get("parts") or []:
        res = p.get("result") or {}
        lines.append(f"Part {p.get('part')} ({p.get('status')}): {p.get('summary') or ''}")
        labels = [x for x in (_label(r) for r in (res.get("rows") or [])[:10] if isinstance(r, dict)) if x]
        if labels:
            lines.append("  rows: " + "; ".join(labels) + (f" (of {res['total']})" if res.get("total") else ""))
        for k in ("value", "answer", "analysis_status"):
            if res.get(k) not in (None, "", [], {}):
                lines.append(f"  {k}: {res[k]}")
    return "\n".join(lines)[:MAX_FACTS]


def grounded(text: Optional[str], facts: str, statuses: list) -> bool:
    """A summary is shown only if (1) every number in it is a number of TIA's answer, (2) every name in it (anything written like code:
    a path, a route, an identifier with _ / . :: or camelCase, or a capitalised word inside a sentence) is in TIA's answer, and (3) it says
    TIA found nothing exactly when it did (every part empty, not found or not tracked: it must say so; every part ok: it must not), (4) it
    is a sentence (four words or more), keeps every count of TIA's summary and adds no every/all/only/always TIA did not say, and (5)
    uses no word TIA's answer does not use, grammar words and plural or tense endings aside (it may reorder, never add facts)."""
    if not text or len(text) > MAX_SUMMARY or len(text.split()) < 4:
        return False                                     # a sentence, not a bare value such as "cannot_tell"
    if _SCAFFOLD.search(text):
        return False                                     # the layout of what it was given ("rows:", "(of 5)"), not a summary
    if any(n not in set(_NUMBER.findall(facts)) for n in _NUMBER.findall(text)):
        return False
    m = re.search(r"^TIA's summary: (.*)$", facts, re.M)
    if m and any(n not in _NUMBER.findall(text) for n in _NUMBER.findall(m.group(1))):
        return False                                     # TIA's counts are kept ("14 components" never becomes "every component")
    words = {c.strip(_EDGE).lower() for c in facts.split()}             # whole words of the answer
    if any(q.lower() not in words for q in _QUANTIFIER.findall(text)):
        return False                                     # no "every", "all", "only", "always" TIA did not say
    stems = {_stem(w) for w in words}
    for chunk in text.split():                           # no word TIA's answer does not use ("email, social media" are refused)
        w = chunk.strip(_EDGE).lower()
        if w and not _NUMBER.fullmatch(w) and w not in GRAMMAR and w not in words and _stem(w) not in stems:
            return False
    start = True                                         # a name must be a whole word of the answer, not part of one
    for chunk in text.split():
        w = chunk.strip(_EDGE)
        if w and (_CODE.search(w) or any(c.isupper() for c in w[1:]) or (w[0].isupper() and not start)) and w.lower() not in words:
            return False
        start = chunk.endswith((".", "!", "?", ":"))
    if statuses and all(s in EMPTY for s in statuses) and not _NEGATION.search(text):
        return False                                     # TIA found nothing: the summary must say so
    if statuses and all(s in FOUND for s in statuses) and _NOTHING.search(text):
        return False                                     # TIA found something in every part: the summary must not say it found nothing
    return True


def _catalogue_text() -> str:
    return "\n".join(f"- {k}: {v['examples'][0]}" for k, v in INTENTS.items())


def _json(text: Optional[str]) -> Optional[dict]:
    if not text:
        return None
    m = re.search(r"\{.*\}", text, re.S)
    if not m:
        return None
    try:
        out = json.loads(m.group(0))
    except ValueError:
        return None
    return out if isinstance(out, dict) else None


def validate_proposal(proposal: Optional[dict]) -> Optional[dict]:
    """-> {"intent", "shape"} when the proposal names a catalogue intent and a shape it allows, else None."""
    if not proposal:
        return None
    intent = str(proposal.get("intent") or "").strip()
    if intent not in INTENTS:
        return None
    entry = INTENTS[intent]
    shape = str(proposal.get("shape") or entry["shape"]).strip()
    if shape != entry["shape"] and shape not in entry["also"]:
        shape = entry["shape"]
    return {"intent": intent, "shape": shape}


class Assistant:
    """Wraps a tia.chat.llm.QuestionReader (its gateway, guard, metrics and call log). Summary only unless propose=True (measurement)."""

    def __init__(self, reader, rephrase: bool = True, propose: bool = False):
        self.reader = reader
        self.rephrase_on = rephrase
        self.propose_on = propose
        self.used: list = []

    @property
    def calls(self) -> list:
        return list(getattr(self.reader, "calls", []))

    def propose(self, text: str) -> Optional[dict]:
        if not self.propose_on:
            return None
        raw = self.reader._ask("retriever_intent", PROPOSE_SYSTEM + _catalogue_text(), text[:500], 60)
        got = validate_proposal(_json(raw))
        if got:
            self.used.append("propose")
        return got

    def rephrase(self, answer: dict) -> Optional[str]:
        """The model's summary of TIA's answer, or None (no model, refused by grounded(), or TIA's own summary given back)."""
        summary = answer.get("summary") or ""
        if not self.rephrase_on or not summary:
            return None
        if any(p.get("status") not in SUMMARISED for p in answer.get("parts") or []):
            return None                                  # a question back, a refusal, pending or failed: TIA's words, unchanged
        facts = answer_facts(answer)
        raw = self.reader._ask("retriever_rephrase", SUMMARY_SYSTEM, facts, 200)
        if not raw:
            return None
        text = " ".join(str(raw).split())
        if not grounded(text, facts, [p.get("status") for p in answer.get("parts") or []]):
            return None                                  # a number or a name TIA's answer does not have, or found/nothing contradicted
        if text == " ".join(summary.split()):
            return None                                  # TIA's own summary given back: nothing is marked
        self.used.append("rephrase")
        return text


def apply_proposals(read: dict, assistant: Optional[Assistant], shape_of) -> int:
    """Replace the intent of parts whose rules fell back to the default with a validated proposal (only with propose=True). -> parts changed."""
    if assistant is None or not assistant.propose_on:
        return 0
    changed = 0
    for p in read["parts"]:
        if p.get("intent_how") != "default":
            continue                                     # the rules found a reading: they win
        got = assistant.propose(p["text"])
        if not got or got["intent"] == p["intent"]:
            continue
        about_changes = INTENTS[got["intent"]]["group"] in ("change", "changes")
        if about_changes and not p.get("changes"):
            continue                                     # a change intent needs a change named in the question (never guessed)
        if p.get("changes") and not about_changes and got["intent"] not in WITH_A_CHANGE:
            continue                                     # a change the question names is never dropped for a landscape reading
        p.update(intent=got["intent"], intent_how="model", matched=None, shape=shape_of(got["intent"], p["text"].lower())
                 if got["shape"] == INTENTS[got["intent"]]["shape"] else got["shape"])
        changed += 1
    return changed


def measure(entries: list, ask_rules, ask_assisted, summaries_grounded: bool = True) -> dict:
    """Phase 8's gate: the same scored set with the model off and on. ask_*(entry) -> scored part results ([{"intent_ok",
    "false_confident"}]). Enable per organisation only if the model changes no reading for the worse (intent accuracy not lower, the
    false-confident rate not higher) and every summary it was allowed to show is grounded in TIA's answer."""
    def rate(fn):
        parts = [r for e in entries for r in fn(e)]
        n = max(1, len(parts))
        return {"parts": len(parts), "intent_accuracy": sum(1 for r in parts if r["intent_ok"]) / n,
                "false_confident_rate": sum(1 for r in parts if r["false_confident"]) / n}
    a, b = rate(ask_rules), rate(ask_assisted)
    return {"rules": a, "assisted": b, "enable": bool(summaries_grounded) and b["intent_accuracy"] >= a["intent_accuracy"]
            and b["false_confident_rate"] <= a["false_confident_rate"]}


__all__ = ["Assistant", "answer_facts", "apply_proposals", "grounded", "measure", "validate_proposal"]
