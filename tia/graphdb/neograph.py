"""A Graph-shaped view of ONE landscape version in Neo4j that loads only what a walk touches (docs/plans/RETRIEVER-PLAN.md 6.5, 13.3).

The in-memory engine's walks (tia.graphquery breadth-first reach, tia.retriever.graphops paths and flows, tia.testscope dependencies)
read a graph through four things: `nodes[id]`, `id in nodes`, `impacted_by(id)` and `depends_on(id)`. NeoGraph answers them from Neo4j,
at the version asked for and only for the repositories the caller may read, so the same walk code returns the same rows, by
construction, with the data read from the graph store.

Loading is batched: every node seen as a neighbour joins a pending set, and the first adjacency miss loads the whole pending set in one
query. A breadth-first walk therefore costs about one round trip per depth, whatever the number of nodes at that depth. Adjacency lists
are ordered as the in-memory graph orders them (neighbour id, relationship type, then the edge's original position `ord`), so ties are
broken the same way.
"""
from __future__ import annotations

import functools
import json
import threading
from typing import Iterable, Optional

from ..graphschema import TRAVERSED_DST_TO_SRC, TRAVERSED_SRC_TO_DST
from ..models import Edge

TRAVERSED = sorted(set(TRAVERSED_SRC_TO_DST) | set(TRAVERSED_DST_TO_SRC))
_FWD, _REV = set(TRAVERSED_SRC_TO_DST), set(TRAVERSED_DST_TO_SRC)
ALIVE = "{x}.from_seq <= $s AND ({x}.to_seq IS NULL OR {x}.to_seq > $s)"
MAX_BATCH = 5000
ADJ_BATCH = 256          # adjacency loaded per round trip: the next nodes in the order the walk found them, not every node seen

# batches are looked up by key (the unique index): an id taken from an UNWIND list is not matched through the TEXT index on id
Q_NODES = ("UNWIND $keys AS k MATCH (n:TiaNode {key: k}) WHERE n.tenant = $t AND " + ALIVE.format(x="n") +
           " AND ($readable IS NULL OR n.repo IN $readable) RETURN n.id AS id, n.attrs AS attrs")
# a question needs a relationship's type, evidence status, file and line; the analysis engine's subgraph (tia.graphdb.subgraph) needs its
# whole evidence: NeoGraph(full_evidence=True) asks for it
_EDGE = ("{rel: type(x), status: x.status, strategy: x.strategy, file: x.file, line: x.line, ord: x.ord, pord: coalesce(x.pord, 0), "
         "xid: elementId(x), b: b.id, btype: b.type, out: %s}")
_EDGE_FULL = ("{rel: type(x), status: x.status, strategy: x.strategy, rule: x.rule, ev: x.ev, evc: x.evc, ord: x.ord, pord: coalesce(x.pord, 0), "
              "xid: elementId(x), b: b.id, btype: b.type, out: %s}")
_XOK = "x.tia = true AND x.ord IS NOT NULL AND " + ALIVE.format(x="x") + " AND ($readable IS NULL OR b.repo IN $readable)"
# one direction at a time: a walk towards what a node depends on never loads the thousands of callers of a hub it passes, and the other way
# round. `out` says whether the relationship leaves the node.
Q_ADJ_DIR = ("UNWIND $keys AS k MATCH (a:TiaNode {key: k}) WHERE a.tenant = $t AND " + ALIVE.format(x="a") +
             " AND ($readable IS NULL OR a.repo IN $readable) "
             "RETURN a.id AS id, a.type AS atype, "
             "[(a)-[x]->(b:TiaNode {tenant: $t}) WHERE type(x) IN $outs AND " + _XOK + " | " + (_EDGE % "true") + "] + "
             "[(a)<-[x]-(b:TiaNode {tenant: $t}) WHERE type(x) IN $ins AND " + _XOK + " | " + (_EDGE % "false") + "] AS adj")
Q_ADJ_FULL = ("UNWIND $keys AS k MATCH (a:TiaNode {key: k}) WHERE a.tenant = $t AND " + ALIVE.format(x="a") +
             " AND ($readable IS NULL OR a.repo IN $readable) "
             "RETURN a.id AS id, a.type AS atype, "
             "[(a)-[x]->(b:TiaNode {tenant: $t}) WHERE type(x) IN $outs AND " + _XOK + " | " + (_EDGE_FULL % "true") + "] + "
             "[(a)<-[x]-(b:TiaNode {tenant: $t}) WHERE type(x) IN $ins AND " + _XOK + " | " + (_EDGE_FULL % "false") + "] AS adj")
Q_ADJ = Q_ADJ_DIR


def _locked(fn):
    """The parts of a message run side by side (tia.retriever.engine._parallel) over one NeoGraph: its caches change under one lock."""
    @functools.wraps(fn)
    def run(self, *a, **k):
        with self._lock:
            return fn(self, *a, **k)
    return run


class _Light(dict):
    """A neighbour known only by its type (what a walk needs to decide where to go); the first read of any other attribute loads the node
    whole. Walks touch thousands of neighbours of a hub, rows need the attributes of at most `limit` of them."""

    def __init__(self, ng: "NeoGraph", nid: str, typ):
        super().__init__(type=typ)
        self._ng, self._nid = ng, nid

    def _full(self) -> dict:
        return self._ng._full(self._nid) or {}

    def get(self, key, default=None):
        if key == "type":
            return super().get("type", default)
        return self._full().get(key, default)

    def __getitem__(self, key):
        if key == "type":
            return super().__getitem__("type")
        return self._full()[key]

    def __contains__(self, key):
        return key in self._full()

    def items(self):
        return self._full().items()

    def keys(self):
        return self._full().keys()

    def values(self):
        return self._full().values()

    def __iter__(self):
        return iter(self._full())

    def __len__(self):
        return len(self._full())


class _Nodes:
    """dict-like access to the version's nodes; unknown ids are loaded on demand (a missing or unreadable id stays missing)."""

    def __init__(self, ng: "NeoGraph"):
        self._ng = ng

    def __contains__(self, nid) -> bool:
        return self._ng._node(nid) is not None

    def __getitem__(self, nid) -> dict:
        n = self._ng._node(nid)
        if n is None:
            raise KeyError(nid)
        return n

    def get(self, nid, default=None):
        n = self._ng._node(nid)
        return default if n is None else n

    def items(self):
        """Every node of the version (a full read: only for whole-landscape operations that cannot be expressed as a named query)."""
        self._ng.load_all()
        return self._ng._attrs.items()

    def values(self):
        return [v for _, v in self.items()]

    def keys(self):
        return [k for k, _ in self.items()]

    def __iter__(self):
        return iter(self.keys())

    def __len__(self):
        return len(self.keys())


class NeoGraph:
    def __init__(self, drv, tenant: str, seq: int, readable: Optional[Iterable[str]] = None, database: Optional[str] = None,
                 unresolved: int = 0, commits: Optional[dict] = None, full_evidence: bool = False):
        self.drv, self.tenant, self.seq, self.database = drv, tenant, seq, database
        self.readable = sorted(readable) if readable is not None else None
        self._attrs: dict = {}
        self._light: dict = {}                             # node -> type, for neighbours seen in an adjacency but not loaded whole
        self._missing: set = set()
        self._impact: dict = {}
        self._deps: dict = {}
        self._pending: dict = {}                           # nodes seen, impact adjacency not loaded yet, in the order the walk found them
        self._pending_deps: dict = {}                      # the same for the depends-on direction
        self._all = False
        self.nodes = _Nodes(self)
        self.unresolved = [{} for _ in range(int(unresolved or 0))]
        self.queries = 0                                   # round trips made (latency metrics, tests)
        self._commits = commits                            # {repository: commit} of this version: evidence commits restored from it
        self.full_evidence = full_evidence
        self._lock = threading.RLock()

    # ---- reads ---------------------------------------------------------------------------------------------------------------------
    def _run(self, q: str, **params) -> list:
        from . import read_rows
        self.queries += 1
        return read_rows(self.drv, q, {"t": self.tenant, "s": self.seq, "readable": self.readable, **params}, self.database)

    @_locked
    def _node(self, nid):
        if not isinstance(nid, str):
            return None
        if nid in self._attrs:
            return self._attrs[nid]
        if nid in self._light:
            return _Light(self, nid, self._light[nid])
        if nid in self._missing or self._all:
            return None
        self.load_nodes([nid])
        return self._attrs.get(nid)

    def _key(self, nid: str) -> str:
        from .landscape import node_key
        return node_key(self.tenant, nid)

    @_locked
    def _full(self, nid):
        if nid not in self._attrs and nid not in self._missing:
            self.load_nodes([nid])
        return self._attrs.get(nid)

    def prefetch_nodes(self, ids: Iterable[str]) -> None:
        """Load these nodes whole in one batch (the rows a walk returns): tia.graphquery.query calls it before building rows."""
        self.load_nodes([i for i in ids if i in self._light and i not in self._attrs])

    @_locked
    def load_nodes(self, ids: Iterable[str]):
        want = [i for i in dict.fromkeys(ids) if i not in self._attrs and i not in self._missing]
        for i in range(0, len(want), MAX_BATCH):
            chunk = want[i:i + MAX_BATCH]
            got = {r["id"]: json.loads(r["attrs"]) for r in self._run(Q_NODES, keys=[self._key(x) for x in chunk])}
            self._attrs.update(got)
            self._missing.update(x for x in chunk if x not in got)

    @_locked
    def load_all(self):
        if self._all:
            return
        rows = self._run("MATCH (n:TiaNode {tenant: $t}) WHERE " + ALIVE.format(x="n") +
                         " AND NOT n:TiaTestCase AND ($readable IS NULL OR n.repo IN $readable) RETURN n.id AS id, n.attrs AS attrs")
        self._attrs.update({r["id"]: json.loads(r["attrs"]) for r in rows})
        self._all = True

    @_locked
    def _load_adjacency(self, nid: str, direction: str = "impact"):
        """Adjacency in one direction for `nid` and the next pending nodes: impact = what a change to the node reaches (impacted_by),
        deps = what the node depends on (depends_on)."""
        cache, pending = (self._impact, self._pending) if direction == "impact" else (self._deps, self._pending_deps)
        batch = [nid] + [p for p in pending if p != nid and p not in cache][:ADJ_BATCH - 1]
        fwd, rev = sorted(_FWD), sorted(_REV)
        outs, ins = (fwd, rev) if direction == "impact" else (rev, fwd)
        rows = self._run(Q_ADJ_FULL if self.full_evidence else Q_ADJ_DIR, keys=[self._key(x) for x in batch], outs=outs, ins=ins)
        found = set()
        key = lambda t: (t[0], t[1].rel, t[1].__dict__.get("_pord", 0))        # noqa: E731
        for r in rows:
            a = r["id"]
            found.add(a)
            if a not in self._attrs and a not in self._light:
                self._light[a] = r.get("atype")
            lst, seen = [], set()
            for x in r["adj"]:
                if x["xid"] in seen:
                    continue
                seen.add(x["xid"])
                b = x["b"]
                if b not in self._attrs and b not in self._light:
                    self._light[b] = x.get("btype")
                src, dst = (a, b) if x["out"] else (b, a)
                ev = self._evidence(x.get("ev"), x.get("evc")) if self.full_evidence else \
                    {k: x[k] for k in ("file", "line") if x.get(k) is not None}
                e = Edge(src, x["rel"], dst, x["status"], x.get("strategy"), x.get("rule"), ev)
                e.__dict__["_ord"] = x["ord"]
                e.__dict__["_pord"] = x["pord"]
                lst.append((b, e))
                if b not in cache:
                    pending.setdefault(b, None)
            cache[a] = sorted(lst, key=key)
        for b in batch:
            pending.pop(b, None)
            if b not in found:                                 # not alive at this version, or not readable
                cache.setdefault(b, [])
                if b not in self._attrs and b not in self._light:
                    self._missing.add(b)

    @_locked
    def _evidence(self, ev_json, evc) -> dict:
        from .landscape import restore_ev, version_commits
        if evc and self._commits is None:
            self._commits = version_commits(self.drv, self.tenant, self.seq, self.database)
        return restore_ev(ev_json, evc, self._commits or {})

    @_locked
    def impacted_by(self, nid: str):
        if nid not in self._impact:
            self._load_adjacency(nid, "impact")
        return self._impact.get(nid, [])

    @_locked
    def depends_on(self, nid: str):
        if nid not in self._deps:
            self._load_adjacency(nid, "deps")
        return self._deps.get(nid, [])

    @_locked
    def prefetch(self, ids: Iterable[str]):
        """Load the adjacency of these nodes in as few round trips as possible."""
        want = [i for i in ids if i not in self._impact]
        for i in want:
            self._pending.setdefault(i, None)
        while any(i not in self._impact for i in want):
            self._load_adjacency(next(i for i in want if i not in self._impact), "impact")

    @_locked
    def _test_ids(self) -> dict:
        """{(repo, file, name): test node id} in one query (tia.retriever.changes.test_rows)."""
        if self.__dict__.get("_tests") is None:
            from .queries import CATALOGUE
            out: dict = {}
            for r in self._run(CATALOGUE["tests_by_key"], lim=10 ** 9):
                out.setdefault((r["repo"], r["file"], r["name"]), r["id"])
            self.__dict__["_tests"] = out
        return self.__dict__["_tests"]

    @property
    def edges(self):
        raise AttributeError("NeoGraph has no edge list: use a named query (tia.graphdb.reads) for whole-landscape questions")


__all__ = ["NeoGraph", "TRAVERSED"]
