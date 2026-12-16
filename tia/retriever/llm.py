"""Optional language-model assistance for the retriever (docs/plans/RETRIEVER-PLAN.md 7.7, phase 8, decision D5).

Off by default; on only where the organisation allowed the operator's model (the same switch and gateway as Ask TIA: tia.chat.llm). The
model may:

  propose   the intent of a part the phrase rules could not read (their reading fell back to the default): the proposal must name an intent
            of the catalogue and a shape that intent allows; anything else is ignored, and the rules' reading stands whenever they found one
  rephrase  the answer's combined summary from the parts' own summaries, marked as rephrased (the parts keep TIA's summaries); shown
            only if `faithful()`: the same meaning-carrying words in the same order, so a rephrasing can tidy but never change what is said

It never writes Cypher, never calls a route, never supplies a row, a number or a name: rows always come from the named queries and routes.
`measure()` runs the rules alone and the rules with proposals over a scored question set (tia.retriever.gold) so an organisation enables
it only if it raises accuracy without raising the false-confident rate.
"""
from __future__ import annotations

import json
import re
from typing import Optional

from .catalogue import INTENTS

PROPOSE_SYSTEM = (
    "You classify ONE question about a software system into exactly one intent of a fixed catalogue. Answer with a JSON object "
    '{"intent": "<name>", "shape": "<shape>"} and nothing else. Use only these intents (name: example question):\n')
REPHRASE_SYSTEM = ("Tidy the summary below for a tester: fix grammar and punctuation only. Keep every word that carries meaning (names, "
                   "numbers, statuses, verbs, prepositions, negations) exactly and in the same order; add no word and drop no word except "
                   "articles and the verbs is/are/was/were/has/have. Answer with the text only.")
MAX_SUMMARY = 1200
WITH_A_CHANGE = frozenset({"owners"})   # the one landscape intent the rules give a question that names a change (who owns what it touches)
# the only words a rephrasing may add or drop: none of them names, counts, negates, qualifies or gives a direction
GRAMMAR = frozenset("a an the is are be being has have it its this these those there which who also".split())
_CONTRACTION = {"can't": ["can", "not"], "won't": ["will", "not"], "cannot": ["can", "not"]}
_EDGE = ".,;:!?\"'()[]"                  # sentence punctuation around a word; anything inside a word ({}, /, -, _, ., case) is part of it


def _words(text: str) -> list:
    out = []
    for chunk in re.sub(r"[‘’]", "'", text).split():
        w = chunk.strip(_EDGE)
        if not any(ch.isalnum() for ch in w):
            continue                                     # a dash, a colon or a bullet on its own
        low = w.lower()
        if low in _CONTRACTION:
            out += _CONTRACTION[low]
        elif low.endswith("n't") and len(w) > 3:
            out += [w[:-3], "not"]
        else:
            out.append(w)
    return out


def meaning(text: str) -> list:
    """The words of a text that carry meaning, in order, each exactly as written (letter case and the characters inside it included); only
    sentence punctuation around a word and the GRAMMAR words (in any case) are left out."""
    return [w for w in _words(text) if w.lower() not in GRAMMAR]


def faithful(text: Optional[str], summary: str) -> bool:
    """A rephrasing is shown only if it says exactly what TIA's summary says: the same meaning-carrying words, written exactly the same, in
    the same order (so no added word, no dropped name, number, status, negation or preposition, no swapped subject and object, no change of
    tense, plural or letter case, no edited route or path, no number written as a word); only articles, a few auxiliaries, contractions
    and the punctuation between words may differ. Anything else and TIA's own summary is shown."""
    return bool(text) and meaning(text) == meaning(summary)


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
    """Wraps a tia.chat.llm.QuestionReader (its gateway, guard, metrics and call log)."""

    def __init__(self, reader, rephrase: bool = True):
        self.reader = reader
        self.rephrase_on = rephrase
        self.used: list = []

    @property
    def calls(self) -> list:
        return list(getattr(self.reader, "calls", []))

    def propose(self, text: str) -> Optional[dict]:
        raw = self.reader._ask("retriever_intent", PROPOSE_SYSTEM + _catalogue_text(), text[:500], 60)
        got = validate_proposal(_json(raw))
        if got:
            self.used.append("propose")
        return got

    def rephrase(self, summary: str) -> Optional[str]:
        if not self.rephrase_on or not summary:
            return None
        raw = self.reader._ask("retriever_rephrase", REPHRASE_SYSTEM, summary[:MAX_SUMMARY], 160)
        if not raw:
            return None
        text = " ".join(str(raw).split())[:MAX_SUMMARY]
        if not faithful(text, summary):                  # a rephrasing that changes what is said is not used: the words are TIA's
            return None
        if text == " ".join(summary.split()):            # the model gave TIA's summary back: nothing was rephrased, nothing is marked
            return None
        self.used.append("rephrase")
        return text


def apply_proposals(read: dict, assistant: Optional[Assistant], shape_of) -> int:
    """Replace the intent of parts whose rules fell back to the default with a validated proposal. -> parts changed."""
    if assistant is None:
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


def measure(entries: list, ask_rules, ask_assisted) -> dict:
    """Phase 8's gate: the same scored set with the rules alone and with proposals. ask_*(entry) -> scored part results
    ([{"intent_ok", "false_confident"}]). Enable per organisation only if intent accuracy rises and the false-confident rate does not."""
    def rate(fn):
        parts = [r for e in entries for r in fn(e)]
        n = max(1, len(parts))
        return {"parts": len(parts), "intent_accuracy": sum(1 for r in parts if r["intent_ok"]) / n,
                "false_confident_rate": sum(1 for r in parts if r["false_confident"]) / n}
    a, b = rate(ask_rules), rate(ask_assisted)
    return {"rules": a, "assisted": b,
            "enable": b["intent_accuracy"] > a["intent_accuracy"] and b["false_confident_rate"] <= a["false_confident_rate"]}


__all__ = ["Assistant", "apply_proposals", "faithful", "meaning", "measure", "validate_proposal"]
