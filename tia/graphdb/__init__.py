"""TIA's graph store on Neo4j (docs/plans/RETRIEVER-PLAN.md sections 4 to 6): the landscape as versioned elements, every pull request's
analysis as an overlay next to it, and the named queries retrieval reads through.

PostgreSQL stays the operational store and the source Neo4j is rebuilt from (per-file facts, reports, heads, jobs, access). Neo4j is the
graph store retrieval reads: `TIA_GRAPH_BACKEND` chooses

  neo4j     reads go to Neo4j (the default whenever NEO4J_URI is set); while Neo4j is unreachable, reads fall back to the in-memory engine
            and the reports, and every answer says so (decision D4: fall back during the transition)
  shadow    reads are answered by the in-memory engine, Neo4j runs the same query beside it and every difference is audited (WP2.4)
  postgres  Neo4j is not read (the graph is still written when NEO4J_URI is set)

Modules: landscape (versioned delta writes, verify, flip, prune, undo), overlay (pull-request overlays and their life cycle), neograph (a
Graph-shaped view of one landscape version that loads only what a walk touches), queries (the named Cypher catalogue Q1 to Q23 and its
tenant lint), reads (the landscape and change questions on Neo4j, row for row equal to the in-memory references), parity (the equality
harness), subgraph (Q15: the part of the landscape a change reaches, as a Graph for the analysis engine), history (older kept versions).
"""
from __future__ import annotations

import os
import threading
import time
from typing import Optional

from ..neo4jgraph import Neo4jUnavailable, config_from_env, connect

BACKENDS = ("postgres", "shadow", "neo4j")


def backend(env=None) -> str:
    """postgres | shadow | neo4j (TIA_GRAPH_BACKEND; default neo4j when NEO4J_URI is set, else postgres)."""
    env = os.environ if env is None else env
    v = (env.get("TIA_GRAPH_BACKEND") or "").strip().lower()
    if v in BACKENDS:
        return v
    return "neo4j" if (env.get("NEO4J_URI") or "").strip() else "postgres"


def fallback(env=None) -> str:
    """Decision D4: memory (default: while Neo4j is unreachable or behind, answers come from the in-memory engine, which parity proves
    equal, and say so) or closed (graph answers are refused with 503 until Neo4j holds the current version). TIA_GRAPH_FALLBACK."""
    env = os.environ if env is None else env
    return "closed" if (env.get("TIA_GRAPH_FALLBACK") or "").strip().lower() == "closed" else "memory"


def keep_versions(env=None) -> int:
    """Landscape versions kept in Neo4j (decision D2b): the current one and the previous one by default (TIA_GRAPH_KEEP_VERSIONS)."""
    env = os.environ if env is None else env
    try:
        return max(1, min(int(env.get("TIA_GRAPH_KEEP_VERSIONS") or 2), 1000))
    except ValueError:
        return 2


READ_ATTEMPTS = 3


def read_rows(drv, query: str, params: dict, database: Optional[str] = None, timeout: Optional[float] = None) -> list:
    """One read as a single auto-commit query: one network round trip. A managed read transaction costs three (begin, run, commit): on
    Aura 140 ms against 43 ms, and a walk makes ten to twenty reads. Every read names the landscape version it reads (alive intervals),
    so it needs no transaction around it; and a read changes nothing, so a dropped connection or a transient error is retried here, as
    the driver retries a managed transaction. -> rows as dicts."""
    from neo4j import READ_ACCESS, Query
    from neo4j.exceptions import ServiceUnavailable, SessionExpired, TransientError
    q = Query(query, timeout=timeout) if timeout else query
    for attempt in range(READ_ATTEMPTS):
        try:
            with drv.session(database=database, default_access_mode=READ_ACCESS) as s:
                return [r.data() for r in s.run(q, params)]
        except (ServiceUnavailable, SessionExpired, TransientError):
            if attempt == READ_ATTEMPTS - 1:
                raise
            time.sleep(0.2 * 2 ** attempt)
    return []


class _Pool:
    """One verified driver per configuration, shared by the process; a failed connection is retried after a short pause instead of on
    every request, and the time Neo4j became unavailable is kept for the answers and the UI ("graph store unavailable since ...")."""

    def __init__(self):
        self._lock = threading.Lock()
        self._drv = None
        self._cfg = None
        self._down_since: Optional[float] = None
        self._error: Optional[str] = None
        self._retry_at = 0.0

    def get(self, cfg: Optional[dict] = None):
        cfg = cfg or config_from_env()
        if cfg is None:
            raise Neo4jUnavailable("Neo4j is not configured (NEO4J_URI)")
        key = (cfg["uri"], cfg["user"], cfg.get("database"))
        with self._lock:
            if self._drv is not None and self._cfg == key:
                return self._drv, cfg.get("database")
            if time.time() < self._retry_at and self._cfg == key:
                raise Neo4jUnavailable(self._error or "Neo4j is unavailable")
            if self._drv is not None:
                try:
                    self._drv.close()
                except Exception:
                    pass
                self._drv = None
            try:
                self._drv = connect(cfg)
            except Neo4jUnavailable as e:
                self._cfg, self._error, self._retry_at = key, str(e), time.time() + 5
                self._down_since = self._down_since or time.time()
                raise
            self._cfg, self._down_since, self._error = key, None, None
            return self._drv, cfg.get("database")

    def failed(self, error: Exception):
        """A query failed on a connection that had worked: drop it, so the next call reconnects (and records the outage if that fails)."""
        with self._lock:
            if self._drv is not None:
                try:
                    self._drv.close()
                except Exception:
                    pass
            self._drv = None
            self._error = str(error)[:300]
            self._down_since = self._down_since or time.time()
            self._retry_at = time.time() + 2

    def status(self) -> dict:
        return {"available": self._down_since is None, "down_since": self._down_since, "error": self._error}

    def reset(self):
        with self._lock:
            if self._drv is not None:
                try:
                    self._drv.close()
                except Exception:
                    pass
            self.__init__()


POOL = _Pool()


def driver(cfg: Optional[dict] = None):
    """(driver, database) for the configured Neo4j. Raises Neo4jUnavailable."""
    return POOL.get(cfg)


__all__ = ["BACKENDS", "POOL", "Neo4jUnavailable", "backend", "config_from_env", "driver", "keep_versions"]
