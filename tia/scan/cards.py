"""Turning the code of a commit into cards while it is in a scan workspace (CARDS-AND-PR-TESTING-PLAN 1.1-1.4, 2.3).

For each commit:
  * file cards   - the facts of every source file (file_extracts, keyed by the file's git blob id: an unchanged file is never read again),
                   the configuration reads in every code file and the keyed fingerprints of every configuration file (also per blob);
  * the repository extract (extractions) - assembled from the file cards, one per set of exclude patterns the tenant uses;
  * the commit card - parents, time, the subject line and issue keys of its message, its file list (path -> blob id) and the configuration
                   snapshot (fingerprints, never values, and reads).
Nothing else is kept: not a line of code, not an author's name or e-mail address.
"""
from __future__ import annotations

import hashlib
from typing import Callable, Optional

from .. import EXTRACTOR_VERSION, configkeys, gitutil
from ..extraction import _file_key, batch_files, extract_commit, stop_if_asked

MAX_CHANGE_COMMITS = 500


def _meta(git_path: str, commit: str) -> dict:
    out = gitutil._git(git_path, "log", "-1", "--format=%P%x00%ct%x00%B", commit)
    parents, ct, msg = (out.split("\x00", 2) + ["", ""])[:3]
    from ..kfbridge import issue_keys
    msg = msg.strip()
    return {"parents": [p for p in parents.split() if p], "committed_at": float(ct) if ct.strip().isdigit() else None,
            "subject": msg.splitlines()[0][:200] if msg else "", "issue_keys": issue_keys(msg)}


def _key_id(key: bytes) -> str:
    return hashlib.sha256(b"key-id|" + key).hexdigest()[:12]


def snapshot_from_cards(store, repo: str, git_path: str, commit: str, tree: dict, service: str, strip: tuple, functions,
                        key: bytes, prefetch: Optional[Callable] = None, run=None) -> tuple:
    """configkeys.snapshot() of a commit, reading only the files whose card is missing (a file's reads and a configuration file's
    fingerprints are cached by blob id). The files are read in batches whose cards are saved as they are made (a retried scan continues
    after them); a file that cannot be read is reported as not understood and not kept (the next scan tries it again). -> (snapshot, files read)."""
    by_file: dict = {}
    for f in functions:
        by_file.setdefault(f.file, []).append(f)
    code = sorted(p for p in tree if configkeys.is_code_file(p))
    conf = sorted(p for p in tree if configkeys.is_config_file(p))
    kid = _key_id(key)
    rkeys = {p: _file_key(repo, service, strip, tree[p], p) + "#reads" for p in code}
    fkeys = {p: f"{repo}|cfgfp|{kid}|{tree[p]}|{p}" for p in conf}
    have = store.get_file_cards(list(rkeys.values()) + list(fkeys.values())) if store else {}
    need = [("reads", p) for p in code if rkeys[p] not in have] + [("fp", p) for p in conf if fkeys[p] not in have]
    fresh: dict = {}
    size = batch_files()
    for start in range(0, len(need), size):
        stop_if_asked()
        chunk = need[start:start + size]
        blob_ids = sorted({tree[p] for _, p in chunk})
        if prefetch and blob_ids:
            prefetch(blob_ids)
        raw = gitutil.read_blobs(git_path, blob_ids)
        made, keep = {}, {}
        for kind, p in chunk:
            k = rkeys[p] if kind == "reads" else fkeys[p]
            try:
                made[k] = (configkeys.reads_in_file(p, raw[tree[p]], by_file.get(p, [])) if kind == "reads"
                           else {"fp": configkeys.file_fingerprints(p, raw[tree[p]], key)})
                keep[k] = made[k]
            except Exception as e:                   # noqa: BLE001 - one file never stops a scan
                made[k] = {"direct": [], "module": []} if kind == "reads" else {"fp": None}
                if run is not None:
                    run.files["not_understood"].append({"path": p, "reason": f"configuration {'reads' if kind == 'reads' else 'keys'} "
                                                                            f"could not be read: {type(e).__name__}"})
        del raw
        if store:
            store.put_file_cards(keep)
        fresh.update(made)
        if run is not None:
            run.stage("creating_cards", done=min(start + size, len(need)), total=len(need))
            run.saved(len(keep))
    cards = {**have, **fresh}
    snap = {"version": configkeys.SNAPSHOT_VERSION, "files": {p: cards[fkeys[p]]["fp"] for p in conf},
            "reads": configkeys.merge_reads({p: cards[rkeys[p]] for p in code})}
    return snap, len(need)


def card_commit(store, repo: str, git_path: str, commit: str, strip: tuple = (), excludes: tuple = ((),), key: bytes = b"",
                run=None, prefetch: Optional[Callable] = None, parents: Optional[list] = None, source: str = "temporary",
                subject: Optional[str] = None, force: bool = False) -> dict:
    """Cards of one commit (see the module). excludes: the exclude-pattern sets to assemble a repository extract for (the first is the
    one the configuration snapshot's functions come from). parents/subject: given for an upload, whose commits have no real history.
    -> {"commit", "files", "parsed", "reused", "not_understood": [...], "nodes", "edges"}."""
    tree = gitutil.list_tree(git_path, commit)
    meta = _meta(git_path, commit)
    if parents is not None:
        meta["parents"] = list(parents)
    if subject is not None:
        meta["subject"], meta["issue_keys"] = subject[:200], []
    if run:
        run.files["listed"] = len(tree)
        run.stage("reading", done=0, total=len(tree))
    first, stats_all, parsed, reused = None, None, 0, 0
    for excl in excludes or ((),):
        if first is not None and store and not force and store.has_extract(repo, commit, EXTRACTOR_VERSION, tuple(strip), tuple(excl)):
            continue                                     # this exclude set's extract is there already
        ex, stats = extract_commit(repo, git_path, commit, store, tuple(strip), force=force, exclude=tuple(excl), prefetch=prefetch,
                                   on_file=run.on_file if run else None, on_saved=run.saved if run else None)
        if store:
            store.put_extract(ex)
        parsed += stats["parsed"]
        reused += stats["reused"] if first is None else 0
        if first is None:
            first, stats_all = ex, stats
    if run:
        rs = run._get("reading")
        if rs is not None:
            rs["done"] = rs.get("total")                 # every listed file was read or already had its card
        run.files["read"] += parsed
        run.files["reused"] += reused
        run.files["not_understood"] += [{"path": f.get("file"), "reason": f.get("error")} for f in first.files_failed][:200]
        run.stage("creating_cards")
    snap, read_cfg = snapshot_from_cards(store, repo, git_path, commit, tree, first.service, tuple(strip), first.functions, key,
                                         prefetch, run)
    card = {"repo": repo, "commit": commit, **meta, "tree": tree, "config": snap, "source": source}
    if store:
        store.put_commit_card(card)
    nodes = len(first.functions) + len(first.endpoints) + len(first.schemas) + len(first.entities)
    edges = sum(len(f.calls or []) for f in first.functions)
    if run:
        run.cards["commits"] += 1
        run.cards["new"] += parsed
        run.cards["nodes"], run.cards["edges"] = nodes, edges
    return {"commit": commit, "files": len(tree), "parsed": parsed, "reused": reused, "config_files_read": read_cfg,
            "not_understood": len(first.files_failed), "nodes": nodes, "edges": edges, "extract": first}


def record_changes(store, repo: str, git_path: str, base: str, head: str) -> list:
    """The commits in base..head as a change record (newest first): sha, subject line, issue keys. The rest of a message is not kept."""
    from ..kfbridge import issue_keys
    try:
        out = gitutil._git(git_path, "log", f"--max-count={MAX_CHANGE_COMMITS}", "--format=%H%x00%B%x1e", f"{base}..{head}")
    except gitutil.GitError:
        return []
    rows = []
    for rec in out.split("\x1e"):
        rec = rec.strip("\r\n")
        if "\x00" in rec:
            sha, msg = rec.split("\x00", 1)
            msg = msg.strip()
            rows.append({"commit": sha.strip(), "subject": msg.splitlines()[0][:200] if msg else "", "issue_keys": issue_keys(msg)})
    if store:
        store.put_change_record(repo, base, head, rows)
    return rows
