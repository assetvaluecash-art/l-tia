"""Everything a change reaches, with no depth or result limit (docs/ADMIN-GUIDE.md 18j: an analysis is complete whatever the size of the
repository).

The analysis needs, for every node the changed components (the seeds) reach:
  * one path from a changed component to it (shown as the finding's path), and
  * which changed components reach it (what kind of change it is affected by).
Done the obvious way - one breadth-first search per changed component - this costs (changed components x reachable graph): a change to 500
functions in a graph of 100,000 nodes is 50 million steps, each copying a path. Here it costs one pass over the reachable graph:
  * one breadth-first search from all changed components at once gives every reached node and a shortest path to it from the nearest
    changed component (ties: the earlier component);
  * which changed components reach each node is computed once on the graph's strongly connected components, as bitsets (SeedSet).
The reach is exactly that of one search per component, with the same rules: tests are leaves (never followed further), a component only
breaks writers (a new required column) follows WRITES and not READS, confirmed edges are followed first and inferred edges in a second pass,
and a component never reaches its own node.
"""
from __future__ import annotations

import time
from collections import deque
from typing import Callable, Optional

from .models import INFERRED


class SeedSet:
    """The changed components (indices into the analysis's seeds) that reach a node: a bitset that also behaves as a sorted list."""
    __slots__ = ("bits", "_list")

    def __init__(self, bits: int = 0):
        self.bits, self._list = bits, None

    def as_list(self) -> list:
        if self._list is None:
            b, out = self.bits, []
            while b:
                low = b & -b
                out.append(low.bit_length() - 1)
                b ^= low
            self._list = out
        return self._list

    def __iter__(self):
        return iter(self.as_list())

    def __len__(self) -> int:
        return bin(self.bits).count("1")

    def __contains__(self, i) -> bool:
        return isinstance(i, int) and i >= 0 and bool(self.bits >> i & 1)

    def __getitem__(self, k):
        return self.as_list()[k]

    def append(self, i: int) -> None:
        self.bits |= 1 << i
        self._list = None

    def __eq__(self, other) -> bool:
        return list(self) == list(other) if not isinstance(other, SeedSet) else self.bits == other.bits

    def __repr__(self) -> str:
        return f"SeedSet({self.as_list()})"


def bits_of(seeds_of_node) -> int:
    """A node's seeds (a SeedSet or a list of indices) as a bitset."""
    if isinstance(seeds_of_node, SeedSet):
        return seeds_of_node.bits
    b = 0
    for i in seeds_of_node:
        b |= 1 << i
    return b


def edge_rule(access: Optional[str], allow_inferred: bool) -> Callable:
    """The edges one changed component follows (see the module)."""
    def ok(e) -> bool:
        if e.status == INFERRED and not allow_inferred:
            return False
        return not (access and e.rel in ("READS", "WRITES") and e.rel != ("WRITES" if access == "write" else "READS"))
    return ok


def sccs(nodes: list, adj: dict) -> list:
    """Strongly connected components (Tarjan, iterative: a deep graph cannot overflow the stack), sinks first."""
    index: dict = {}
    low: dict = {}
    on: set = set()
    stack: list = []
    out: list = []
    counter = 0
    for root in nodes:
        if root in index:
            continue
        index[root] = low[root] = counter
        counter += 1
        stack.append(root)
        on.add(root)
        work = [(root, 0)]
        while work:
            v, pi = work[-1]
            succ = adj[v]
            if pi < len(succ):
                work[-1] = (v, pi + 1)
                w = succ[pi]
                if w not in index:
                    index[w] = low[w] = counter
                    counter += 1
                    stack.append(w)
                    on.add(w)
                    work.append((w, 0))
                elif w in on and index[w] < low[v]:
                    low[v] = index[w]
                continue
            work.pop()
            if work:
                u = work[-1][0]
                if low[v] < low[u]:
                    low[u] = low[v]
            if low[v] == index[v]:
                comp = []
                while True:
                    w = stack.pop()
                    on.discard(w)
                    comp.append(w)
                    if w == v:
                        break
                out.append(comp)
    return out


def reaching_seeds(g, seeds: list, idx: list, ok: Callable, nodes: set) -> dict:
    """node -> bitset of the seeds (indices idx) with a path of one edge or more to it, over edges ok() accepts, through nodes that are not
    tests. `nodes`: every node any of them reaches, and their own nodes."""
    own: dict = {}
    for i in idx:
        n = seeds[i]["node"]
        if n in nodes:
            own[n] = own.get(n, 0) | (1 << i)
    order = sorted(nodes)
    adj = {u: ([] if g.nodes[u]["type"] == "test" else [v for v, e in g.impacted_by(u) if v in nodes and ok(e)]) for u in order}
    comps = sccs(order, adj)
    comp_of = {n: k for k, c in enumerate(comps) for n in c}
    inb = [0] * len(comps)
    out: dict = {}
    for k in range(len(comps) - 1, -1, -1):              # sources first: every component's predecessors are done before it
        c = comps[k]
        own_k = 0
        for n in c:
            own_k |= own.get(n, 0)
        give = inb[k] | own_k
        if give:
            for u in c:
                for v in adj[u]:
                    kv = comp_of[v]
                    if kv != k:
                        inb[kv] |= give
        cyclic = len(c) > 1
        for n in c:
            out[n] = inb[k] | ((own_k & ~own.get(n, 0)) if cyclic else 0)
    return out


def _path(parent: dict, n, root_node) -> tuple:
    nodes, edges = [n], []
    while n != root_node:
        prev, e, _ = parent[n]
        nodes.append(prev)
        edges.append(e)
        n = prev
    nodes.reverse()
    edges.reverse()
    return nodes, edges


class Budget(Exception):
    pass


def reach_all(g, seeds: list, reached: dict, t0: Optional[float] = None, budget_s: float = 0) -> Optional[str]:
    """Fill `reached` (node -> {"path", "edges", "seeds": SeedSet}) with everything the seeds reach (see the module): confirmed edges first,
    then inferred ones (a node first reached through an inferred edge keeps that path; one reached before only gains seeds). budget_s > 0:
    stop when the time since t0 exceeds it. Returns the reason it stopped early, or None."""
    t0 = time.monotonic() if t0 is None else t0
    classes: dict = {}
    for i, s in enumerate(seeds):
        classes.setdefault(s.get("access"), []).append(i)
    ticks = [0]

    def tick():
        ticks[0] += 1
        if budget_s and ticks[0] % 2048 == 0 and time.monotonic() - t0 > budget_s:
            raise Budget()

    try:
        for allow_inferred in (False, True):
            found: dict = {}                              # node -> (parent pointers of the class that reached it, root seed index)
            bits: dict = {}
            for access, idx in classes.items():
                ok = edge_rule(access, allow_inferred)
                parent: dict = {}
                queued: set = set()
                dq: deque = deque()
                for i in idx:
                    n = seeds[i]["node"]
                    if n in g.nodes and n not in queued:
                        queued.add(n)
                        dq.append((n, i))
                while dq:
                    node, root = dq.popleft()
                    tick()
                    if g.nodes[node]["type"] == "test":
                        continue                          # tests are leaves
                    rn = seeds[root]["node"]
                    for nxt, e in g.impacted_by(node):
                        if nxt in parent or nxt == rn or not ok(e):
                            continue
                        parent[nxt] = (node, e, root)
                        if nxt not in queued:
                            queued.add(nxt)
                            dq.append((nxt, root))
                if not parent:
                    continue
                for n, b in reaching_seeds(g, seeds, idx, ok, set(parent) | queued).items():
                    if b:
                        bits[n] = bits.get(n, 0) | b
                for n, (_, _, root) in parent.items():
                    if n not in found or root < found[n][1]:
                        found[n] = (parent, root)
            for n in sorted(bits):
                tick()
                if n in reached:
                    cur = reached[n]["seeds"]
                    if isinstance(cur, SeedSet):
                        cur.bits |= bits[n]
                        cur._list = None
                    else:
                        for i in SeedSet(bits[n] & ~bits_of(cur)):
                            cur.append(i)
                    continue
                if n not in found:
                    continue
                parent, root = found[n]
                path, edges = _path(parent, n, seeds[root]["node"])
                reached[n] = {"path": path, "edges": edges, "seeds": SeedSet(bits[n])}
    except Budget:
        return "analysis time budget exceeded"
    return None
