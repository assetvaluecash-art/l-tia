"""Actions: the verb a question asks about decides which components can answer it (docs/plans/CONSUMER-VALUE-PLAN.md A.6.1).

"how do I activate a payment account?" must never be answered with deactivate_payment_account or DELETE /payment-accounts/{id}: the
words "payment" and "account" match both, but the action is the opposite (or another change altogether). Each group below is one action
with the words that say it; OPPOSITE pairs the groups that undo each other. Words are compared as stems (tia.chat.text.stem).

  * a component whose name (or HTTP method) has the OPPOSITE action is never answered nor offered;
  * a component with another state-changing action (delete for an activate question) is left out too;
  * a component that only reads or updates, or has no action word, can be an alternative but not the answer, when some component has
    the asked action;
  * a question word the code does not have is read as a word of the same action the code does have ("activate" -> "enable"); a typing
    correction may never turn a word into its opposite ("activate" -> "deactivate").
"""
from __future__ import annotations

import re
from typing import Iterable, Optional

from .text import similarity, split_identifier, stem

GROUPS = {
    "activate": ("activate", "enable", "reactivate", "unsuspend"),
    "deactivate": ("deactivate", "disable", "suspend", "inactivate"),
    "create": ("create", "add", "insert", "register", "onboard"),
    "delete": ("delete", "remove", "drop", "purge", "destroy", "erase", "deregister", "unregister", "offboard"),
    "open": ("open", "reopen"),
    "close": ("close",),
    "lock": ("lock", "block", "freeze"),
    "unlock": ("unlock", "unblock", "unfreeze"),
    "approve": ("approve", "accept", "authorize", "authorise"),
    "reject": ("reject", "decline", "deny"),
    "grant": ("grant",),
    "revoke": ("revoke",),
    "attach": ("attach",),
    "detach": ("detach",),
    "link": ("link",),
    "unlink": ("unlink",),
    "subscribe": ("subscribe",),
    "unsubscribe": ("unsubscribe",),
    "publish": ("publish",),
    "unpublish": ("unpublish",),
    "start": ("start",),
    "stop": ("stop", "halt"),
    "assign": ("assign",),
    "unassign": ("unassign",),
    "archive": ("archive",),
    "restore": ("restore", "unarchive", "undelete"),
    "read": ("get", "read", "list", "fetch", "load", "view", "find", "search", "query", "lookup"),
    "update": ("update", "edit", "modify", "patch", "set"),
}
_PAIRS = (("activate", "deactivate"), ("create", "delete"), ("open", "close"), ("lock", "unlock"), ("approve", "reject"),
          ("grant", "revoke"), ("attach", "detach"), ("link", "unlink"), ("subscribe", "unsubscribe"), ("publish", "unpublish"),
          ("start", "stop"), ("assign", "unassign"), ("archive", "restore"), ("delete", "restore"))
OPPOSITE: dict = {}
for _a, _b in _PAIRS:
    OPPOSITE.setdefault(_a, set()).add(_b)
    OPPOSITE.setdefault(_b, set()).add(_a)
PASSIVE = frozenset({"read", "update"})              # actions that change no state worth guarding: never "another change"
NEGATING_PREFIXES = ("de", "dis", "un", "in", "non", "re", "im", "ir", "il", "anti")
_STEMS = {g: tuple(stem(w) for w in ws) for g, ws in GROUPS.items()}
_METHOD = {"delete": "delete", "get": "read"}        # POST, PUT and PATCH say nothing on their own (POST /x/activate is activate)


def _is(word_stem: str, action_stem: str) -> bool:
    # a short action word must be the whole word ("list" is not "listener", "add" is not "address")
    return word_stem == action_stem or (len(action_stem) >= 5 and similarity(word_stem, action_stem) > 0)


def of_word(word_stem: str) -> set:
    """The actions a stemmed word says (usually none, sometimes one)."""
    return {g for g, stems in _STEMS.items() if any(_is(word_stem, s) for s in stems)}


def of_words(stems: Iterable[str]) -> set:
    out: set = set()
    for w in stems:
        out |= of_word(w)
    return out


def of_entry(entry) -> set:
    """The actions in a component's name; for an endpoint also its HTTP method (DELETE is delete, GET is read)."""
    acts = of_words(entry.name_words)
    if entry.type == "endpoint" and entry.method:
        m = _METHOD.get(entry.method.lower())
        if m:
            acts.add(m)
    return acts


def opposite(acts: set) -> set:
    out: set = set()
    for a in acts:
        out |= OPPOSITE.get(a, set())
    return out


def conflicts(asked: set, has: set) -> Optional[str]:
    """Why a component with actions `has` cannot answer a question about `asked`: "opposite", "other" (another change), or None."""
    if not asked or not has or has & asked:
        return None
    if has & opposite(asked):
        return "opposite"
    if (asked - PASSIVE) and (has - PASSIVE):
        return "other"
    return None


_IMPACT = re.compile(r"\b(?:break|breaks|broken|affect\w*|impact\w*|safe|risk\w*|regress\w*)\b", re.I)
_CODE_CHANGE = frozenset({"remove", "change", "modify", "rename", "refactor"})     # "what breaks if I remove X": a change to the code


def asked(text: str, words: Iterable[str]) -> set:
    """The action a question asks about. Read from every word of the question (also "remove", which the component words leave out),
    except: a past participle when a verb is there too ("restore an ARCHIVED invoice" asks restore); "remove"/"change" in an impact
    question (they mean changing the code); reading words when a state-changing action is asked ("show me how to activate")."""
    # a name typed as code (stop_job, cancelAll, /jobs/{id}) is the subject, never the action asked about
    plain = " ".join(t for t in str(text or "").split() if not re.search(r"[_/]|[a-z][A-Z]|::|\.\w", t))
    toks = [t.lower() for t in re.findall(r"[A-Za-z]+", plain)]
    if _IMPACT.search(text or ""):
        toks = [t for t in toks if stem(t) not in _CODE_CHANGE]
    verbs = of_words(stem(t) for t in toks if not (t.endswith("ed") and len(t) > 4))
    acts = verbs or of_words(stem(t) for t in toks)
    return acts - PASSIVE if acts - PASSIVE else acts


def same_action_words(word_stem: str) -> list:
    """Other words of the same action, as stems ("activate" -> enable, reactivate, unsuspend). Only for actions that change state:
    reading words ("list", "get") are too common in names to stand for one another."""
    out = []
    for g in of_word(word_stem) - PASSIVE:
        out += [s for s in _STEMS[g] if s != word_stem and s not in out]
    return out


def changes_meaning(word: str, near: str) -> bool:
    """A 'typing mistake' that would turn a word into another action: a negating prefix added or dropped (activate / deactivate,
    lock / unlock), or two words of opposite or different actions. Works on whole identifiers too (activate_payment_account)."""
    a, b = word.lower(), near.lower()
    if a == b:
        return False
    for p in NEGATING_PREFIXES:
        if a == p + b or b == p + a:
            return True
    wa, wb = of_words(stem(w) for w in split_identifier(a)), of_words(stem(w) for w in split_identifier(b))
    return bool(wa and wb and wa != wb and not (wa & wb))
