"""A short code snapshot from the TIA name index for the LLM.

The graph view is the only source: names, types, files and lines the caller can already read. We never send source bodies —
only the catalogue TIA already exposes — so the model can ground aliases in real identifiers instead of inventing them.

The full index is too large for a prompt, so we keep:
  - every endpoint / listener (usually few, high signal)
  - components whose name or path words overlap the question
  - a small fill of other functions / types / tables until a line budget
"""
from __future__ import annotations

from typing import Optional

from .text import ASKING, STOP, content_words, split_identifier, stem

# prompt budget: keep the user message comfortably under typical context limits
MAX_LINES = 100
MAX_CHARS = 6000
PRIORITY = ("endpoint", "listener", "function", "type", "test", "table", "schema", "topic", "entity", "service")


def _stems(question: str) -> list:
    words, _ = content_words(question)
    # also keep raw stems from tokens that content_words may drop when they are "asking" words used as names
    extra = []
    for tok in question.replace("?", " ").split():
        for w in split_identifier(tok):
            if w in STOP or w in ASKING or len(w) <= 1:
                continue
            s = stem(w)
            if s and s not in words and s not in extra:
                extra.append(s)
    return words + extra


def _overlap(entry, stems: list) -> float:
    if not stems:
        return 0.0
    bag = set(entry.name_words) | set(entry.qual_words) | set(entry.path_words)
    if entry.route:
        bag |= {stem(w) for w in split_identifier(entry.route)}
    hits = sum(1 for s in stems if s in bag)
    return hits / len(stems)


def _line(entry) -> str:
    where = f"  {entry.file}:{entry.line}" if entry.file and entry.line else (f"  {entry.file}" if entry.file else "")
    return f"{entry.label}\t[{entry.type}]{where}"


def snapshot(index, question: str = "", *, max_lines: int = MAX_LINES, max_chars: int = MAX_CHARS) -> str:
    """Compact catalogue excerpt for an LLM prompt. Empty string when the index has nothing useful."""
    if not index or not getattr(index, "entries", None):
        return ""
    stems = _stems(question)
    endpoints, scored, rest = [], [], []
    for e in index.entries:
        if e.type in ("endpoint", "listener"):
            endpoints.append(e)
            continue
        ov = _overlap(e, stems)
        if ov > 0:
            scored.append((ov, PRIORITY.index(e.type) if e.type in PRIORITY else 9, len(e.label), e))
        else:
            rest.append(e)
    scored.sort(key=lambda t: (-t[0], t[1], t[2], t[3].id))
    endpoints.sort(key=lambda e: (e.label, e.id))

    chosen = []
    seen = set()

    def add(e) -> bool:
        if e.id in seen:
            return True
        if len(chosen) >= max_lines:
            return False
        line = _line(e)
        if sum(len(_line(x)) + 1 for x in chosen) + len(line) + 1 > max_chars:
            return False
        seen.add(e.id)
        chosen.append(e)
        return True

    for e in endpoints:
        if not add(e):
            break
    for *_, e in scored:
        if not add(e):
            break
    # fill: prefer functions/types over tests when the question did not overlap much
    if len(chosen) < max_lines // 2:
        rest.sort(key=lambda e: (PRIORITY.index(e.type) if e.type in PRIORITY else 9, len(e.label), e.id))
        for e in rest:
            if e.type in ("test", "service"):
                continue
            if not add(e):
                break

    if not chosen:
        return ""
    by_type: dict = {}
    for e in chosen:
        by_type.setdefault(e.type, []).append(e)
    blocks = [f"Code snapshot from the TIA graph ({len(chosen)} of {len(index.entries)} nameable components"
              + (f", version {index.graph_version}" if index.graph_version else "") + ")."]
    blocks.append("Prefer aliases that appear below as exact labels. Do not invent names that are not listed.")
    for t in PRIORITY:
        group = by_type.get(t)
        if not group:
            continue
        blocks.append(f"[{t}]")
        blocks.extend(_line(e) for e in group)
    for t, group in by_type.items():
        if t in PRIORITY:
            continue
        blocks.append(f"[{t}]")
        blocks.extend(_line(e) for e in group)
    return "\n".join(blocks)


def labels_in_snapshot(text: str) -> set:
    """Parse labels back out of a snapshot block (for tests / validation)."""
    out = set()
    for line in (text or "").splitlines():
        if not line or line.startswith("[") or line.startswith("Code snapshot") or line.startswith("Prefer"):
            continue
        label = line.split("\t", 1)[0].strip()
        if label:
            out.add(label)
    return out
