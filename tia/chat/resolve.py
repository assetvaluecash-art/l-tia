"""Which component does the question mean? Candidates from the name index, best kind of match first:

  1.00        node_id            the question contains a node id
  1.00        endpoint           METHOD /path equal to an endpoint's method and route
  0.90        route              /path alone: every method on that route
  0.95, 0.90  exact_name         a token typed like code equals a name (0.90: but for its capitals)
  0.60-0.85   identifier_words   the question's words are the words of the name ("job client" -> get_job_client)
  0.50-0.65   qualifier_words    only the class of a method is named ("document parser" -> DocumentParser._parse_pdf)
  0.50-0.70   path_words, path   only the file or folder is named
  <= 0.60     fuzzy              a typing mistake corrected by edit distance (stdlib difflib)

Identifier words are scored by two shares, both weighted so that rare words count more: how much of the question the name explains
(Q; words found only in the file path count 0.6) and how much of the name the question explains (N). The match is
Q * ((1 - p) + p * N), p = `precision_share`: a word of the question the name lacks costs in full, a word of the name the question
did not say ("get", "response") costs part.

Nothing is decided silently: candidates within `margin` of the best are all answered as alternatives; when there are more than
`max_resolved` of them the user is asked to choose.
"""
from __future__ import annotations

import difflib
import re
from dataclasses import dataclass, field
from typing import Callable, Optional

from . import actions
from .index import TYPE_ORDER, Entry, NameIndex
from .settings import Settings
from .text import ENDPOINT, content_words, is_code_like, norm_route, raw_tokens, similarity, stem

PATH_SHARE = 0.6            # a question word found only in the file path explains this much of it
TYPO_SHARE = 0.9            # a corrected typing mistake counts this much of its edit-distance ratio
TYPO_CUTOFF = 0.8
_FILE = re.compile(r"\.[A-Za-z0-9]{1,5}$")


@dataclass
class Candidate:
    entry: Entry
    score: float
    match: str
    detail: str

    def public(self) -> dict:
        return {**self.entry.public(), "match": self.match, "score": round(self.score, 3), "detail": self.detail}


@dataclass
class Resolution:
    status: str                                   # ok | ambiguous | needs_choice | not_found | none_named
    resolved: list = field(default_factory=list)          # answered
    alternatives: list = field(default_factory=list)      # listed, not answered
    words: list = field(default_factory=list)             # the words read as a component name
    unknown: list = field(default_factory=list)           # words no name or path in the code has
    hint: Optional[str] = None                            # the kind of component the question asked for
    notes: list = field(default_factory=list)
    close: int = 0                                        # how many candidates were about equally good
    action: Optional[str] = None                          # the action the question asks for, when no component has it
    listed: bool = False                                  # the question named these components one by one ("X and Y")


def _best(word: str, targets: tuple) -> float:
    return max((similarity(word, t) for t in targets), default=0.0)


def _typo(word: str, vocabulary: list) -> Optional[tuple]:
    """-> (the word of the code this was most likely meant to be, how alike they are), or None. Two letters swapped, or a letter
    dropped or added, is a typing mistake; one letter replaced in a short word is more often another word (touch / torch). A
    correction that changes the action is not a typing mistake: "activate" is never read as "deactivate" (actions.changes_meaning)."""
    for near in difflib.get_close_matches(word, vocabulary, n=3, cutoff=TYPO_CUTOFF):
        if actions.changes_meaning(word, near):
            continue
        ratio = difflib.SequenceMatcher(None, word, near).ratio()
        if sorted(word) == sorted(near) or ratio >= 0.85:
            return near, ratio
    return None


def _word_candidates(words: list, index: NameIndex, settings: Settings) -> tuple[list, list, dict, dict]:
    """-> (candidates, words unknown to the code, {mistyped word: the word it was read as}, {action word: the code's word for the
    same action})."""
    typos: dict = {}
    same: dict = {}
    unknown = []
    vocab = None
    vocabulary = {stem(k): stem(v) for k, v in (settings.vocabulary or ())}
    for w in words:
        if index.known(w):
            continue
        mine = vocabulary.get(w)
        if mine and index.known(mine):                              # the organisation's own word (configuration chat.vocabulary)
            typos[w] = (mine, 1.0 / TYPO_SHARE)
            same[w] = mine + " (your organisation's vocabulary)"
            continue
        alike = next((s for s in actions.same_action_words(w) if index.known(s)), None)
        if alike:                                                   # "activate" when the code says "enable": the same action
            typos[w] = (alike, 1.0 / TYPO_SHARE)
            same[w] = alike
            continue
        if len(w) >= 4:
            vocab = vocab or sorted(set(index.idf) | set(index.path_idf))
            near = _typo(w, vocab)
            if near:
                typos[w] = near
                continue
        unknown.append(w)
    read = {w: typos[w][0] if w in typos else w for w in words}
    factor = {w: TYPO_SHARE * typos[w][1] if w in typos else 1.0 for w in words}
    weight = {w: index.weight(read[w]) for w in words}
    total = sum(weight.values())
    out = []
    if not total:
        return out, unknown, {}, {}
    p = settings.precision_share
    for e in index.entries:
        # pair each question word with at most one word of the entry (and the reverse), best pairs first: one word of a name
        # cannot explain two words of the question
        pairs = []
        for w in words:
            for rank, (targets, share) in enumerate(((e.name_words, 1.0), (e.qual_words, 1.0), (e.path_words, PATH_SHARE))):
                for x in targets:
                    s = similarity(read[w], x)
                    if s:
                        pairs.append((-s * share, rank, w, x, s))
        if not pairs:
            continue
        pairs.sort(key=lambda t: t[:2])
        q_side = got = 0.0               # weighted share of the question explained, and of the name explained
        used_w, used_x = set(), set()
        by_name, by_qual, by_path = [], [], []
        for neg, rank, w, x, s in pairs:
            if w in used_w or (rank, x) in used_x:
                continue
            used_w.add(w)
            used_x.add((rank, x))
            q_side += weight[w] * -neg * factor[w]
            (by_name, by_qual, by_path)[rank].append(w)
            if rank < 2:
                got += index.weight(x) * s * factor[w]
        recall = q_side / total
        named = [w for w in words if w in by_name or w in by_qual]
        how = ", ".join(f"{w} (read as {read[w]})" if w in typos else w for w in named)
        where = f"; {', '.join(by_path)} in its path" if by_path else ""
        if by_name:
            # how much of the name the question explains; a qualifier (the class, the HTTP method) counts only when it is named
            size = sum(index.weight(x) for x in e.name_words) + sum(index.weight(x) for r, x in used_x if r == 1)
            precision = got / size if size else 0.0
            f1 = recall * ((1 - p) + p * precision)
            if f1 < settings.min_f1:
                continue
            if all(w in typos and w not in same for w in named):
                out.append(Candidate(e, min(0.60, 0.45 + 0.15 * f1), "fuzzy", f"{how} in {e.label}{where}"))
            else:
                out.append(Candidate(e, 0.60 + 0.25 * f1, "identifier_words", f"{how} in {e.label}{where}"))
        elif recall >= 0.5:
            if by_qual:
                out.append(Candidate(e, 0.50 + 0.15 * recall, "qualifier_words", f"{how} in the qualifier of {e.label}{where}"))
            else:
                out.append(Candidate(e, 0.50 + 0.20 * recall, "path_words", f"{', '.join(by_path)} in the path {e.file}"))
    return out, unknown, {w: v[0] for w, v in typos.items() if w not in same}, same


def resolve(text: str, index: NameIndex, settings: Settings, *, only_tests: bool = False, prefer_type: Optional[str] = None,
            skip: tuple = (), semantic: Optional[Callable[[str], list]] = None) -> Resolution:
    """`text`: the question (or the part of it that names the component). `skip`: spans already understood as something else.
    `semantic(text) -> [(node id, score, detail)]`: an optional last tier, asked only when the lexical ones find nothing."""
    found: dict = {}

    def offer(e: Entry, score: float, match: str, detail: str) -> None:
        cur = found.get(e.id)
        if cur is None or score > cur.score:
            found[e.id] = Candidate(e, score, match, detail)

    for s in skip:
        text = text.replace(s, " ")
    consumed = []
    # ---- exact tiers ------------------------------------------------------------------------------------------------------------
    for m in ENDPOINT.finditer(text):
        method, route = m.group(1).upper(), norm_route(m.group(2))
        hits = [e for e in index.entries if e.type == "endpoint" and e.method == method and e.route == route]
        for e in hits:
            offer(e, 1.0, "endpoint", f"{method} {route}")
        if hits:
            consumed.append(m.group(0))
    for nid, e in index.by_id.items():
        if len(nid) >= 8 and nid in text:
            offer(e, 1.0, "node_id", "node id")
            consumed.append(nid)
    rest = text
    for s in consumed:
        rest = rest.replace(s, " ")
    quoted = set(re.findall(r"`([^`\s]+)`", rest))
    tokens = raw_tokens(rest)
    lower_names: Optional[dict] = None
    for tok in tokens:
        if tok.startswith("/") and len(tok) > 1 and not _FILE.search(tok):
            route = norm_route(tok)
            hits = [e for e in index.entries if e.type == "endpoint" and e.route == route]
            for e in hits:
                offer(e, 0.90, "route", f"route {route}")
            if hits:
                consumed.append(tok)
            continue
        if not (is_code_like(tok) or tok in quoted):
            continue
        hits = [e for e in index.entries if tok in (e.qualname, e.name, e.label)]
        for e in hits:
            offer(e, 0.95, "exact_name", f"the name {tok}")
        if not hits:
            low = tok.lower()
            hits = [e for e in index.entries if low in (e.qualname.lower(), e.name.lower(), e.label.lower())]
            for e in hits:
                offer(e, 0.90, "exact_name", f"the name {tok}, but for its capitals")
        if not hits and ("/" in tok or _FILE.search(tok)):
            hits = [e for e in index.entries if e.file and (e.file == tok or e.file.endswith("/" + tok.lstrip("/")))]
            for e in hits:
                offer(e, 0.70, "path", f"the file {e.file}")
        if hits:
            consumed.append(tok)
        elif len(tok) >= 5:
            if lower_names is None:
                lower_names = {}
                for e in index.entries:
                    lower_names.setdefault(e.name.lower(), []).append(e)
            near = _typo(tok.lower(), list(lower_names))
            if near:
                for e in lower_names[near[0]]:
                    offer(e, 0.60 * near[1], "fuzzy", f"{tok} read as {e.name}")

    # ---- word tiers ---------------------------------------------------------------------------------------------------------------
    words, hint = content_words(text, tuple(consumed))
    unknown: list = []
    notes: list = []
    exact = [c for c in found.values() if c.score >= 0.90]
    if not exact and words:
        cands, unknown, typos, same = _word_candidates(words, index, settings)
        for c in cands:
            offer(c.entry, c.score, c.match, c.detail)
        for w, as_ in typos.items():
            notes.append(f"'{w}' is not a word in the code: read as '{as_}'.")
        for w, as_ in same.items():
            notes.append(f"'{w}' is not a word in the code: read as '{as_}'" + ("." if "vocabulary" in as_ else ", a word for the same action."))
    elif len(exact) > 1 and words:
        # several components have the exact name: the other words (a class, a folder) put the one they describe first
        weight = {w: index.weight(w) for w in words}
        total = sum(weight.values()) or 1.0
        for c in exact:
            share = sum(weight[w] * max(_best(w, c.entry.qual_words), _best(w, c.entry.path_words)) for w in words) / total
            if share:
                found[c.entry.id] = Candidate(c.entry, min(0.99, c.score + 0.04 * share), c.match, c.detail + ", narrowed by the other words")

    cands = list(found.values())
    if not any(c.score >= settings.min_score for c in cands) and semantic is not None and (words or tokens):
        for nid, score, detail in semantic(text):
            if nid in index.by_id:
                cands.append(Candidate(index.by_id[nid], score, "semantic", detail))
    # ---- which action -------------------------------------------------------------------------------------------------------------
    cands = [c for c in cands if c.score >= settings.min_score]
    cands, related, missing = _by_action(cands, words, notes, text)
    asked = actions.asked(text, words)
    if not cands and not related and asked - actions.PASSIVE and not any(n.startswith("The opposite action") for n in notes):
        # nothing does the asked action; say so, and name (never answer) the opposite when the code has it for the same subject
        subject = [w for w in words if not actions.of_word(w)]
        opp = sorted({e.label for e in index.entries if actions.of_entry(e) & actions.opposite(asked)
                      and any(similarity(w, x) for w in subject for x in e.name_words)})
        missing = missing or (next((w for w in words if actions.of_word(w) & asked), None) or min(asked))
        if opp:
            notes.append("The opposite action is not answered: " + ", ".join(opp[:3]) + ".")
    # ---- which kind of component ----------------------------------------------------------------------------------------------------
    if only_tests:
        cands = [c for c in cands if c.entry.type == "test"]
    elif any(c.entry.type != "test" for c in cands):
        cands = [c for c in cands if c.entry.type != "test"]          # a function and its test share words: the code is meant
    cands.sort(key=lambda c: (-round(c.score, 6), TYPE_ORDER.get(c.entry.type, 9), len(c.entry.label), c.entry.id))
    if hint and any(c.entry.type == hint for c in cands):
        cands = [c for c in cands if c.entry.type == hint]                 # the question said "the ... endpoint": only endpoints
    elif prefer_type and cands:
        # the question type wants this kind (a flow starts at an entry point): taken when one is about as good as the best
        best = next((c for c in cands if c.entry.type == prefer_type), None)
        if best is not None and cands[0].score - best.score < settings.margin:
            cands = [c for c in cands if c.entry.type == prefer_type]
    if unknown and not exact:
        notes.append("No name or path in the code has the word" + ("s" if len(unknown) > 1 else "") + f": {', '.join(unknown)}.")
    base = dict(words=words, unknown=unknown, hint=hint, notes=notes, action=missing)
    related.sort(key=lambda c: (-round(c.score, 6), TYPE_ORDER.get(c.entry.type, 9), len(c.entry.label), c.entry.id))
    if not cands:
        named = bool(words or consumed or [t for t in tokens if is_code_like(t)])
        return Resolution("not_found" if named else "none_named", [], related[:settings.max_alternatives], **base)
    top = cands[0].score
    close = [c for c in cands if top - c.score < settings.margin]
    if len(close) == 1:
        return Resolution("ok", close, (cands[1:] + related)[:settings.max_alternatives], close=1, **base)
    if len(close) <= settings.max_resolved:
        return Resolution("ambiguous", close, (cands[len(close):] + related)[:settings.max_alternatives], close=len(close), **base)
    return Resolution("needs_choice", [], close[:settings.max_alternatives + 3], close=len(close), **base)


EXACT = ("node_id", "endpoint", "route", "exact_name", "path", "chosen", "follow_up")     # named by the user: never filtered by action


def _by_action(cands: list, words: list, notes: list, text: str = "") -> tuple[list, list, Optional[str]]:
    """The action the question asks about decides (actions.py). -> (candidates that may answer, related ones that may only be
    offered, the asked action word when no component has it)."""
    asked = actions.asked(text, words)
    if not asked:
        return cands, [], None
    keep, related, opposite, other = [], [], [], []
    for c in cands:
        why = None if c.match in EXACT else actions.conflicts(asked, actions.of_entry(c.entry))
        (opposite if why == "opposite" else other if why == "other" else keep).append(c)
    if opposite:
        notes.append("The opposite action is not answered: " + ", ".join(sorted({c.entry.label for c in opposite})[:3]) + ".")
    if other:
        notes.append("Components that do another change are left out: " + ", ".join(sorted({c.entry.label for c in other})[:3]) + ".")
    if asked & actions.PASSIVE == asked:
        return keep, [], None                                       # a read or an update question: nothing more to decide
    doing = [c for c in keep if c.match in EXACT or actions.of_entry(c.entry) & asked]
    if doing:
        return doing, [c for c in keep if c not in doing], None
    word = (next((w for w in words if actions.of_word(w) & asked), None) or min(asked))
    if keep or opposite or other:
        notes.append(f"No component in the code you can read has the action '{word}' (or another word for it)"
                     + (": the closest are offered as related, not as the answer." if keep else "."))
    return [], keep, word
