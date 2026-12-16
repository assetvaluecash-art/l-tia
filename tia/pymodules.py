"""Which module an import refers to, and which of several candidates is nearest a test (plan Part C1/C2, 10 Dec 2026).

TIA names a Python module from the repository root: ``ingestion/KFabric-Ingestion-V6/kbfabric_ingest/ingest/kg_writer.py`` is
``ingestion.KFabric-Ingestion-V6.kbfabric_ingest.ingest.kg_writer``. Code imports it from its source root, as
``kbfabric_ingest.ingest.kg_writer``. So an import refers to a module when either name ends the other at a dot.

When a repository holds several modules that match (two copies of one service, or a vendored package), the ones nearest the test
are meant. "Nearest" counts the leading folders the two files share, then the other folder names they share: tests usually repeat
the package's folders under ``tests/`` (``tests/fabric_foundry/x/test_api.py`` for ``pkg/fabric_foundry/x/api.py``).

Everything here works on file paths already in the extract, so it needs no change to what the scanners extract.
"""
from __future__ import annotations

from typing import Callable, Iterable, TypeVar

T = TypeVar("T")

# a test file name alone (test_api.py) may name at most this many equally near modules; above it, nothing is linked by name
NAMING_MAX = 2


def import_matches(imp: str, mod: str) -> bool:
    """True when the import ``imp`` and the module ``mod`` name the same module (one ends the other at a dot)."""
    return bool(imp) and bool(mod) and (imp == mod or mod.endswith("." + imp) or imp.endswith("." + mod))


def _dirs(path: str) -> list[str]:
    return (path or "").replace("\\", "/").split("/")[:-1]


def closeness(a: str, b: str) -> tuple[int, int]:
    """How near two files are: (leading folders in common, other folder names in common)."""
    da, db = _dirs(a), _dirs(b)
    lead = 0
    for x, y in zip(da, db):
        if x != y:
            break
        lead += 1
    return lead, len(set(da[lead:]) & set(db[lead:]))


def nearest(cands: Iterable[T], test_file: str, file_of: Callable[[T], str] = lambda c: c) -> list[T]:  # type: ignore[assignment]
    """The candidates nearest ``test_file`` (all of them when they are equally near), in their original order."""
    cands = list(cands)
    if len(cands) < 2:
        return cands
    scored = [(closeness(test_file, file_of(c)), c) for c in cands]
    best = max(score for score, _ in scored)
    return [c for score, c in scored if score == best]
