"""Incremental extraction (UC1-11, AC-021): per-file facts are cached by git blob id, so a commit that changes one
file re-extracts only that file. The repository extract is assembled from per-file facts by the same function a full
rescan uses, so the incremental result equals a full rescan.

Very large repositories (docs/ADMIN-GUIDE.md 18j): the files whose facts are missing are read in batches (TIA_SCAN_BATCH_FILES, default
1000). Each batch is downloaded (the next one's download runs while this one is read), read in reader processes (readerproc: every core,
one file can never stop the scan) and its facts are saved before the next batch starts. Saved facts are the checkpoint: a scan that fails or
is stopped half way and is run again reads only the files it had not reached. Memory holds one batch of file contents at a time."""
from __future__ import annotations

import os
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Optional

from . import EXTRACTOR_VERSION, gitutil, telemetry, tracing
from .exclude import should_exclude
from .extract_python import (is_shared_config, assemble, is_extractable, is_python_project_file, is_service_config, read_service_map, with_docker_roots,
                             service_for)
from .jobctx import ScanStopped, current_job
from .models import RepoExtract
from .readerproc import ReaderPool
from .store import Store

# a file whose reader crashed or ran out of time is not kept with its card: the next scan reads it again (the cause may have passed)
NOT_KEPT = ("the reader process stopped on this file", "reading it took longer than")


def batch_files() -> int:
    try:
        return max(1, int(os.environ.get("TIA_SCAN_BATCH_FILES", "") or 1000))
    except ValueError:
        return 1000


def _file_key(repo: str, service: str, strip: tuple, blob: str, path: str, exclude: tuple = ()) -> str:
    return f"{repo}|{service}|{','.join(strip)}|{','.join(exclude)}|{EXTRACTOR_VERSION}|{blob}|{path}"


def _job():
    """The job this scan runs in (the worker sets it), or None."""
    return current_job()


def stop_if_asked() -> None:
    """Between batches: a scan whose job was cancelled, superseded or handed to another worker (lease lost, stalled) stops here. Its saved
    batches stay: the job's next attempt starts after them."""
    job = _job()
    stopped = getattr(job, "stopped", None)
    if callable(stopped) and stopped():
        raise ScanStopped("the scan was stopped (cancelled, superseded, or its job was handed to another worker); "
                          "what it had read is kept and the next attempt continues from there")


def isolate_readers() -> bool:
    """A job's second and later attempts read every file in reader processes, whatever the scan's size: a file that crashed the worker
    on the first attempt is then named, not met again."""
    job = _job()
    return bool(job is not None and (int(getattr(job, "attempts", 1) or 1) + int(getattr(job, "resumes", 0) or 0)) > 1)


def extract_commit(repo: str, path: str, commit: str, store: Optional[Store], strip: tuple = (), force: bool = False,
                   exclude: tuple = (), prefetch=None, on_file=None, on_saved=None):
    """Returns (RepoExtract, stats). Without a store nothing is cached and every file is parsed.
    force=True is the full-rescan path: the cache is ignored and every file fact is re-derived and stored again.
    exclude: the tenant's path globs; matching files are not analysed (they are counted in the stats).
    prefetch(blob_ids): called before blobs are read (a scan workspace downloads exactly those); on_file(done, total, path):
    progress of the files parsed (CARDS-AND-PR-TESTING-PLAN 2.3, 3.3); on_saved(n): a batch of n file cards was saved (the checkpoint)."""
    t0 = time.perf_counter()
    with tracing.span("extraction.run", repo=repo, force=force) as sp:
        ex, stats = _extract_commit(repo, path, commit, store, strip, force, exclude, prefetch, on_file, on_saved)
        sp.set(files=stats["files"], parsed=stats["parsed"], reused=stats["reused"], failed=len(ex.files_failed))
    telemetry.record_extraction(stats, len(ex.files_failed), time.perf_counter() - t0)
    return ex, stats


def read_missing(repo: str, path: str, tree: dict, svc: dict, keys: dict, missing: list, store: Optional[Store], strip: tuple,
                 force: bool = False, prefetch=None, on_file=None, on_saved=None) -> tuple:
    """Read the files whose facts are missing, batch by batch (see the module). -> ({key: RepoExtract}, reader stats)."""
    fresh: dict = {}
    info = {"batches": 0, "readers_replaced": 0, "reader_processes": 0}
    if not missing:
        return fresh, info
    size = batch_files()
    batches = [missing[i:i + size] for i in range(0, len(missing), size)]
    ahead = None
    pre = ThreadPoolExecutor(1, thread_name_prefix="tia-prefetch") if prefetch and len(batches) > 1 else None
    done = 0
    try:
        with ReaderPool.for_files(len(missing), isolate=isolate_readers()) as pool:
            info["reader_processes"] = 0 if pool.in_process else pool.processes
            for b, batch in enumerate(batches):
                stop_if_asked()
                blob_ids = sorted({tree[p] for p in batch})
                if prefetch:
                    if ahead is not None:
                        ahead.result()                   # this batch's download (started while the last one was read); raises if it failed
                    else:
                        prefetch(blob_ids)
                    ahead = pre.submit(prefetch, sorted({tree[p] for p in batches[b + 1]})) if pre and b + 1 < len(batches) else None
                blobs = gitutil.read_blobs(path, blob_ids)
                tasks = [(repo, svc[p], p, blobs[tree[p]], strip) for p in batch]
                del blobs
                got: dict = {}
                for i, part in pool.read(tasks):
                    got[keys[batch[i]]] = part
                    if on_file:
                        on_file(done, len(missing), batch[i])
                    done += 1
                del tasks
                keep = {k: v for k, v in got.items() if not any(str(f.get("error", "")).startswith(NOT_KEPT) for f in v.files_failed)}
                if store:
                    store.put_file_extracts(keep, overwrite=force)
                fresh.update(got)
                info["batches"] += 1
                if on_saved:
                    on_saved(len(keep))
            info["readers_replaced"] = pool.replaced
            info["readers_fell_back"] = pool.fell_back
    finally:
        if pre is not None:
            pre.shutdown(wait=True, cancel_futures=True)
    return fresh, info


def _extract_commit(repo: str, path: str, commit: str, store: Optional[Store], strip: tuple, force: bool,
                    exclude: tuple = (), prefetch=None, on_file=None, on_saved=None):
    tree = gitutil.list_tree(path, commit)
    wanted = [p for p in tree if p in ("tia-services.yaml", "tia-services.yml", "catalog-info.yaml", "catalog-info.yml") or is_service_config(p) or is_shared_config(p)
              or is_python_project_file(p)                                         # a Python project folder is a service (plan C6)
              or p.endswith(("/tia-services.yaml", "/tia-services.yml"))              # a service folder's own declaration (a monorepo)
              or (p.startswith("contracts/") and p.endswith(".json"))]
    if prefetch:
        prefetch(sorted({tree[p] for p in wanted}))
    raw = gitutil.read_blobs(path, [tree[p] for p in wanted])
    small = {p: raw[tree[p]].decode("utf-8", "replace") for p in wanted}
    smap = with_docker_roots(read_service_map(small), list(tree))        # + Dockerfile-and-build-file folders of a monorepo
    service = smap.get("service", repo)
    roots = smap.get("service_roots") or {}
    svc = {p: service_for(p, roots, service) for p in tree}                       # each file's own service (one, unless a monorepo)

    excluded = sorted(p for p in tree if is_extractable(p) and should_exclude(p, exclude))
    py = sorted(p for p in tree if is_extractable(p) and not should_exclude(p, exclude))
    keys = {p: _file_key(repo, svc[p], strip, tree[p], p, exclude) for p in py}
    have = store.get_file_extracts(list(keys.values())) if store and not force else {}
    missing = [p for p in py if keys[p] not in have]
    fresh, info = read_missing(repo, path, tree, svc, keys, missing, store, strip, force, prefetch, on_file, on_saved)
    per_file = {p: have.get(keys[p]) or fresh[keys[p]] for p in py}
    # assemble still walks the tree; omit excluded extractable paths so they are not analysed
    skip = set(excluded)
    def read_texts(paths):
        """Files an OpenAPI document refers to, read from the commit at assembly (plan B3); never stored."""
        have = [p for p in paths if p in tree]
        raw = gitutil.read_blobs(path, [tree[p] for p in have]) if have else {}
        return {p: raw[tree[p]].decode("utf-8", "replace") for p in have if tree[p] in raw}

    ex = assemble(repo, commit, [p for p in tree if p not in skip], smap, service, per_file, small, strip, read_texts=read_texts)
    ex.exclude_patterns = list(exclude)
    stats = {"files": len(py), "reused": len(py) - len(missing), "parsed": len(missing)}
    if info["batches"] > 1 or info["reader_processes"]:
        stats["reading"] = info                          # a large scan: its batches and reader processes
    if exclude:
        stats.update(excluded=len(excluded), excluded_paths=excluded[:50])
    return ex, stats
