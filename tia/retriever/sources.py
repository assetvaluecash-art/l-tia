"""What the retriever reads, bound to the current request (docs/plans/RETRIEVER-PLAN.md 7.5): the API builds a `Sources` whose callables
are its own route functions, so the caller's permissions and repository narrowing apply to every read, as for Ask TIA (tia.chat.client).
Nothing here writes.
"""
from __future__ import annotations

from typing import Callable, Optional

from ..chat.client import Client, TiaError


class Sources:
    """chat: the Ask TIA client (the graph views, coverage, flows, finished reports).
    landscape(): (extracts, Graph) of the repositories the caller may read, or ({}, None).
    pull_requests(repository, state): rows of GET /api/v1/pull-requests (state, head, latest analysis).
    find_analyses(repository, number, revision): the caller's analyses, newest first ([{"analysis_id", "repo", ...}]).
    report(analysis_id): a finished report as the caller may see it.
    endpoint_card(endpoint, repository): GET /api/v1/graph/endpoint.
    agent_plan(analysis_id, cursor): the concise tia.agent-plan/1 of an analysis.
    spec_check(repository): GET /api/v1/spec-check.
    freshness(): GET /api/v1/freshness. repositories(): readable repository records. owners(): {service: owner}.
    jobs(repository, number): queued or running analyses of a pull request ([{"status", "created_at", "head"}])."""

    def __init__(self, chat: Client, *, landscape: Callable[[], tuple], pull_requests: Callable[..., list],
                 find_analyses: Callable[..., list], report: Callable[[str], dict], endpoint_card: Callable[..., dict],
                 agent_plan: Callable[..., dict], spec_check: Callable[[str], dict], freshness: Callable[[], dict],
                 repositories: Callable[[], list], owners: Callable[[], dict], jobs: Optional[Callable[..., list]] = None,
                 ops=None, changeops=None, graph_store: Optional[dict] = None, changes_store=None, history=None,
                 analyse_now: Optional[Callable[..., dict]] = None, pr_capable: Optional[Callable[[str], bool]] = None,
                 memory_landscape: Optional[Callable[[], tuple]] = None):
        """ops / changeops: where graph and change rows come from (tia.retriever.ops; default the in-memory graph and the reports).
        graph_store: {"store": "neo4j" | "memory", "seq", "graph_version", "fallback": reason} for the answers' freshness.
        changes_store: tia.graphdb change reads (open changes, changes affecting, live state) when the graph store holds overlays.
        memory_landscape: the in-memory landscape the answer switches to when the graph store fails during the answer (decision D4)."""
        from .ops import MemoryOps, ReportChanges
        self.ops = ops or MemoryOps()
        self.changeops = changeops or ReportChanges()
        self.changeops.graph = self.graph
        self.graph_store = graph_store or {"store": "memory"}
        self.changes_store = changes_store
        self.history = history                  # kept landscape versions (tia.graphdb.history) when the graph store answers; else None
        self.analyse_now = analyse_now          # (repo, number) -> queued job, for callers with the analyze permission (decision D6)
        self.pr_capable = pr_capable or (lambda repo: True)   # whether a repository can have pull requests (a local path cannot)
        self.chat = chat
        self._landscape, self._prs, self._find, self._report = landscape, pull_requests, find_analyses, report
        self._card, self._plan, self._spec, self._fresh = endpoint_card, agent_plan, spec_check, freshness
        self._repos, self._owners, self._jobs = repositories, owners, jobs
        self._memo: dict = {}
        self._memory_landscape = memory_landscape

    def to_memory(self, reason: str) -> bool:
        """The graph store failed during this answer: read the rest of it (and retry the failed part) from the in-memory graph and the
        reports, and say so in its freshness, as when Neo4j is unavailable at the start (decision D4). False when there is nothing to
        switch to (already in memory, or no in-memory landscape was given)."""
        if self.graph_store.get("store") != "neo4j" or self._memory_landscape is None:
            return False
        from .ops import MemoryOps, ReportChanges
        self.ops, self.changeops = MemoryOps(), ReportChanges()
        self.changeops.graph = self.graph
        self.changes_store = self.history = None
        self._landscape = self._memory_landscape
        self._memo.pop("landscape", None)
        self.graph_store = {"store": "memory", "backend": self.graph_store.get("backend"),
                            "fallback": f"graph store failed during the answer: {reason}"[:300]}
        return True

    def _once(self, key, fn):
        if key not in self._memo:
            self._memo[key] = fn()
        return self._memo[key]

    def landscape(self) -> tuple:
        return self._once("landscape", self._landscape)

    def graph(self):
        return self.landscape()[1]

    def pull_requests(self, repository: Optional[str] = None, state: Optional[str] = None) -> list:
        return self._once(("prs", repository, state), lambda: self._prs(repository, state))

    def find_analyses(self, repository: Optional[str], number: Optional[int], revision: Optional[str]) -> list:
        return self._once(("find", repository, number, revision), lambda: self._find(repository, number, revision))

    def report(self, analysis_id: str) -> dict:
        return self._once(("report", analysis_id), lambda: self._report(analysis_id))

    def endpoint_card(self, endpoint: str, repository: Optional[str] = None) -> dict:
        return self._card(endpoint, repository)

    def agent_plan(self, analysis_id: str, cursor: Optional[str] = None) -> dict:
        return self._plan(analysis_id, cursor)

    def spec_check(self, repository: str) -> dict:
        return self._spec(repository)

    def freshness(self) -> dict:
        return self._once("freshness", self._fresh)

    def repositories(self) -> list:
        return self._once("repos", self._repos)

    def owners(self) -> dict:
        return self._once("owners", self._owners)

    def jobs(self, repository: str, number: int) -> list:
        return self._jobs(repository, number) if self._jobs is not None else []


__all__ = ["Sources", "TiaError"]
