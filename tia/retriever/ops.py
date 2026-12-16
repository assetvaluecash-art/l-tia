"""Where the retriever's graph and change rows come from (docs/plans/RETRIEVER-PLAN.md 6.5, 7.5).

`MemoryOps` / `ReportChanges`: the in-memory graph and the stored reports (the references, and the fallback while Neo4j is unavailable,
decision D4). `NeoOps` / `OverlayChanges`: the graph store, i.e. named queries over the landscape version and the pull requests' current
overlays. Both expose the same functions with the same signatures, so the engine reads `self.go.<fn>(g, ...)` and `self.chg.<fn>(rep, ...)`
without knowing which store answers; every answer's freshness names the store (`graph_store`).
"""
from __future__ import annotations

from typing import Optional

from . import changes as chg
from . import graphops as go


class MemoryOps:
    """tia.retriever.graphops over the in-memory Graph."""
    store = "memory"
    EVIDENCE_RANK = go.EVIDENCE_RANK
    confidence = staticmethod(go.confidence)
    label = staticmethod(go.label)
    node_row = staticmethod(go.node_row)
    path = staticmethod(go.path)
    flow_paths = staticmethod(go.flow_paths)
    service_links = staticmethod(go.service_links)
    dependencies = staticmethod(go.dependencies)
    services = staticmethod(go.services)
    data_access = staticmethod(go.data_access)
    event_flow = staticmethod(go.event_flow)
    endpoints_of = staticmethod(go.endpoints_of)
    component_card = staticmethod(go.component_card)
    test_card = staticmethod(go.test_card)
    service_card = staticmethod(go.service_card)
    find = staticmethod(go.find)

    @staticmethod
    def endpoints_named(g, norm, ep: str) -> list:
        return [n for n in g.nodes if g.nodes[n].get("type") == "endpoint" and norm(go.label(g, n)) == norm(ep)]


class NeoOps:
    """The same functions on the graph store (tia.graphdb.reads, row for row equal: tia.graphdb.parity). `g` is the request's NeoGraph."""
    store = "neo4j"
    EVIDENCE_RANK = go.EVIDENCE_RANK
    confidence = staticmethod(go.confidence)
    label = staticmethod(go.label)
    node_row = staticmethod(go.node_row)
    path = staticmethod(go.path)
    flow_paths = staticmethod(go.flow_paths)

    def __init__(self, ctx):
        from ..graphdb import reads
        self.ctx, self._r = ctx, reads

    def service_links(self, g, a, b):
        return self._r.service_links(self.ctx, a, b)

    def dependencies(self, g, name, direction, level="service"):
        return self._r.dependencies(self.ctx, name, direction, level)

    def services(self, g):
        return self._r.services(self.ctx)

    def data_access(self, g, target):
        return self._r.data_access(self.ctx, target)

    def event_flow(self, g, topic):
        return self._r.event_flow(self.ctx, topic)

    def endpoints_of(self, g, service=None, repo=None):
        return self._r.endpoints_of(self.ctx, service, repo)

    def component_card(self, g, nid, owners):
        return self._r.component_card(self.ctx, nid, owners)

    def test_card(self, g, nid, extracts):
        return self._r.test_card(self.ctx, nid, extracts)

    def service_card(self, g, name, owners, extracts):
        return self._r.service_card(self.ctx, name, owners, extracts)

    def find(self, g, name, types=()):
        return self._r.find_ci(self.ctx, name, types)

    def endpoints_named(self, g, norm, ep: str) -> list:
        rows = self._r.endpoints_of(self.ctx)
        return [r["node"] for r in rows if norm(r["name"]) == norm(ep)]


class ReportChanges:
    """Change rows from the stored reports (tia.retriever.changes)."""
    store = "report"
    resolve = staticmethod(chg.resolve)
    why_path = staticmethod(chg.why_path)
    DEFAULT_READY_S = chg.DEFAULT_READY_S

    def __init__(self):
        self.used: dict = {}
        self.graph = None                      # the request's graph (Sources sets it): rows are named from it, whoever asks first

    def rows(self, rep: dict, g=None) -> dict:
        key = rep.get("analysis_id") or id(rep)
        if key not in self.used:
            from ..graphdb.overlay import rowset_from_report
            if g is None and self.graph is not None:
                g = self.graph()
            self.used[key] = {"source": "report", **rowset_from_report(rep, g)}
        return self.used[key]

    def changed_rows(self, rep, g=None):
        return self.rows(rep, g)["changed"]

    def reached_rows(self, rep, g=None):
        return self.rows(rep, g)["reached"]

    def test_rows(self, rep, g=None):
        return self.rows(rep, g)["tests"]

    def service_rows(self, rep, owners: dict, include_own: bool):
        rows = self.rows(rep)["services" if include_own else "services_other"]
        return [{**r, "owner": owners.get(r["name"])} for r in rows]

    def business_rows(self, rep):
        return self.rows(rep)["business"]

    def sets_of(self, rep, g=None):
        return chg.sets_from_rows(self.rows(rep, g))

    def compare(self, items, reps, g=None):
        return chg.compare_rows(items, [self.rows(r, g) for r in reps])

    def conflicts(self, items, reps, g=None):
        return chg.conflicts_rows(items, [self.rows(r, g) for r in reps])

    def combined_tests(self, items, reps, g=None, mode="union"):
        return chg.combined_tests_rows(items, [self.rows(r, g) for r in reps], mode)

    def prefetch(self, analysis_ids: list) -> None:
        """Several changes' rows at once (a list of pull requests); the reports need nothing in advance."""
        return None

    def sources_used(self) -> list:
        return sorted({v["source"] for v in self.used.values()})

    def drift(self, rep: dict) -> Optional[int]:
        """Commits the change's base is behind the landscape (plan 5.3 "base drift"), when the graph store recorded it."""
        rs = self.rows(rep)
        return (rs.get("change") or {}).get("base_behind") if rs.get("source") == "overlay" else None


class OverlayChanges(ReportChanges):
    """Change rows from the pull request's current overlay in the graph store (Q17); a report without an overlay for its analysis (a
    commit, or an overlay not written yet) is read as a report."""
    store = "neo4j"

    def __init__(self, drv, tenant: str, database: Optional[str] = None):
        super().__init__()
        self.drv, self.tenant, self.database = drv, tenant, database

    def prefetch(self, analysis_ids: list) -> None:
        from ..graphdb import overlay
        want = [a for a in analysis_ids if a and a not in self.used]
        for aid, rs in overlay.rowsets_by_analysis(self.drv, self.tenant, want, self.database).items():
            self.used[aid] = {"source": "overlay", **rs}

    def rows(self, rep: dict, g=None) -> dict:
        key = rep.get("analysis_id") or id(rep)
        if key in self.used:
            return self.used[key]
        from ..graphdb import overlay
        c = overlay.by_analysis(self.drv, self.tenant, rep["analysis_id"], self.database) if rep.get("analysis_id") else None
        rs = overlay.rowset(self.drv, self.tenant, c["key"], self.database) if c else None
        if rs is None:
            return super().rows(rep, g)
        self.used[key] = {"source": "overlay", **rs}
        return self.used[key]


__all__ = ["MemoryOps", "NeoOps", "OverlayChanges", "ReportChanges"]
