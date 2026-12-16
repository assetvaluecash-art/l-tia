"""Checks on cards a Code Scanner sends (CARDS-AND-PR-TESTING-PLAN 7.4): the card schema, no unknown fields, capped string lengths, the
key belongs to the scan's repository. A card that fails is refused with a reason; nothing of it is stored.
"""
from __future__ import annotations

import dataclasses
import re

from .. import EXTRACTOR_VERSION
from ..models import RepoExtract

HEX40 = re.compile(r"[0-9a-f]{40}")
HEX32 = re.compile(r"[0-9a-f]{32}")
MAX_STR = 20_000
MAX_KEY = 2_000
EXTRACT_FIELDS = {f.name for f in dataclasses.fields(RepoExtract)}
READ_FIELDS = {"key", "norm", "function", "file", "line", "via"}
COMMIT_FIELDS = {"commit", "parents", "committed_at", "subject", "issue_keys", "tree", "config"}
SNAPSHOT_FIELDS = {"version", "files", "reads"}


class CardRejected(ValueError):
    pass


def _strings_capped(x, where: str, depth: int = 0):
    if depth > 40:
        raise CardRejected(f"{where}: nested too deeply")
    if isinstance(x, str):
        if len(x) > MAX_STR:
            raise CardRejected(f"{where}: a text of {len(x)} characters (at most {MAX_STR})")
    elif isinstance(x, dict):
        for k, v in x.items():
            if not isinstance(k, str) or len(k) > MAX_KEY:
                raise CardRejected(f"{where}: a key that is not a short text")
            _strings_capped(v, where, depth + 1)
    elif isinstance(x, list):
        for v in x:
            _strings_capped(v, where, depth + 1)
    elif not (x is None or isinstance(x, (bool, int, float))):
        raise CardRejected(f"{where}: an unexpected value")


def _reads(lst, where: str):
    if not isinstance(lst, list):
        raise CardRejected(f"{where}: reads must be a list")
    for r in lst:
        if not isinstance(r, dict) or set(r) - READ_FIELDS:
            raise CardRejected(f"{where}: a configuration read with unknown fields")


def extract(data, repo: str, commit=None, where: str = "extract") -> RepoExtract:
    if not isinstance(data, dict):
        raise CardRejected(f"{where}: not an object")
    unknown = set(data) - EXTRACT_FIELDS
    if unknown:
        raise CardRejected(f"{where}: unknown field(s) {', '.join(sorted(unknown)[:5])}")
    _strings_capped(data, where)
    if data.get("repo") != repo:
        raise CardRejected(f"{where}: the card is for another repository")
    if data.get("extractor_version") != EXTRACTOR_VERSION:
        raise CardRejected(f"{where}: extractor version {data.get('extractor_version')} is not the server's ({EXTRACTOR_VERSION}): update the Code Scanner")
    if commit is not None and data.get("commit") != commit:
        raise CardRejected(f"{where}: the extract is for another commit")
    try:
        return RepoExtract.from_dict(data)
    except Exception as e:                         # noqa: BLE001
        raise CardRejected(f"{where}: not a valid extract ({type(e).__name__})")


def file_card(key: str, data, repo: str):
    """-> ("facts", RepoExtract) | ("raw", dict)."""
    if not isinstance(key, str) or len(key) > MAX_KEY or not key.startswith(repo + "|"):
        raise CardRejected("a card key that does not belong to this repository")
    if key.endswith("#reads"):
        if not isinstance(data, dict) or set(data) != {"direct", "module"}:
            raise CardRejected(f"{key[:80]}: reads must be {{direct, module}}")
        _reads(data["direct"], key[:80])
        _reads(data["module"], key[:80])
        _strings_capped(data, key[:80])
        return "raw", data
    if "|cfgfp|" in key:
        fp = data.get("fp") if isinstance(data, dict) and set(data) == {"fp"} else False
        if fp is False:
            raise CardRejected(f"{key[:80]}: a fingerprint card must be {{fp}}")
        if fp is not None:
            if not isinstance(fp, dict) or set(fp) != {"keys", "strict"} or not isinstance(fp["keys"], dict):
                raise CardRejected(f"{key[:80]}: a fingerprint card must be {{keys, strict}}")
            if any(not isinstance(v, str) or not HEX32.fullmatch(v) for v in fp["keys"].values()):
                raise CardRejected(f"{key[:80]}: fingerprints only (32 hex characters), never values")
            _strings_capped(fp, key[:80])
        return "raw", data
    return "facts", extract(data, repo, where=key[:80])


def commit_card(card, commit: str) -> dict:
    if not isinstance(card, dict):
        raise CardRejected("the commit card is not an object")
    unknown = set(card) - COMMIT_FIELDS
    if unknown:
        raise CardRejected(f"commit card: unknown field(s) {', '.join(sorted(unknown)[:5])}")
    if card.get("commit") != commit and not (isinstance(card.get("commit"), str) and HEX40.fullmatch(card["commit"])):
        raise CardRejected("commit card: not a commit id")
    tree = card.get("tree")
    if not isinstance(tree, dict) or any(not isinstance(v, str) or not HEX40.fullmatch(v) for v in tree.values()):
        raise CardRejected("commit card: the file list must map paths to git blob ids")
    if any(not isinstance(p, str) or not HEX40.fullmatch(p) for p in card.get("parents") or []):
        raise CardRejected("commit card: parents must be commit ids")
    cfg = card.get("config")
    if cfg is not None:
        if not isinstance(cfg, dict) or set(cfg) - SNAPSHOT_FIELDS:
            raise CardRejected("commit card: the configuration snapshot has unknown fields")
        for p, e in (cfg.get("files") or {}).items():
            if e is not None and (set(e) != {"keys", "strict"} or any(not HEX32.fullmatch(str(v)) for v in e["keys"].values())):
                raise CardRejected("commit card: configuration fingerprints only, never values")
        _reads(cfg.get("reads") or [], "commit card")
    if not isinstance(card.get("subject") or "", str) or len(card.get("subject") or "") > 200:
        raise CardRejected("commit card: the subject is at most 200 characters")
    _strings_capped(card, "commit card")
    return card
