"""How the chat reads TIA: the same answers as the REST views, asked in-process for the current request.

The prototype (local/chat-retriever) called TIA over HTTP with the caller's bearer token. Inside TIA the API builds a `Client` whose
methods call its own route functions for the request being served (tia.api, `POST /api/v1/chat`), so the same permission checks run: the
principal's readable repositories and the X-TIA-Readable-Repos narrowing. Nothing here changes TIA: every call is a read.
"""
from __future__ import annotations

from typing import Callable, Optional


class TiaError(Exception):
    """TIA refused or could not answer one of the reads (status: the HTTP status the route would have answered with)."""

    def __init__(self, status: int, detail: str):
        super().__init__(f"TIA answered {status}: {detail}" if status else f"TIA could not answer: {detail}")
        self.status = status
        self.detail = detail


class Client:
    """The reads the chat needs, each a callable bound to the current request.

    fingerprint: who may see what (tenant and readable repositories, never a credential): the index cache is shared only by callers with
    the same fingerprint."""

    def __init__(self, fingerprint: str, *, graph_head: Callable[[], Optional[str]], graph_view: Callable[..., dict],
                 graph_query: Callable[..., dict], flows: Callable[..., dict], coverage: Callable[..., dict],
                 shared_components: Callable[..., dict], resolve: Callable[[list], dict], query_tia: Callable[[dict], dict],
                 report: Optional[Callable[[str], dict]] = None, removed: Optional[Callable[[list], list]] = None,
                 inventory: Optional[Callable[[], dict]] = None):
        self.fingerprint = fingerprint
        self._head, self._view, self._query, self._flows = graph_head, graph_view, graph_query, flows
        self._coverage, self._shared, self._resolve, self._report = coverage, shared_components, resolve, query_tia
        self._analysis = report
        self._removed = removed
        self._inventory = inventory

    # ---- the graph -------------------------------------------------------------------------------------------------------------
    def graph_head(self) -> Optional[str]:
        """The id of the current graph version (None before the first scan)."""
        return self._head()

    def graph_view(self, level: str = "function", repos: Optional[str] = None, limit: int = 5000) -> dict:
        return self._view(level, repos, limit)

    def graph_query(self, question: str, component: str, repository: Optional[str] = None, limit: int = 200) -> dict:
        return self._query(question, component, repository, limit)

    def flows(self, endpoint: Optional[str] = None, repos: Optional[str] = None, depth: int = 8) -> dict:
        return self._flows(endpoint, repos, depth)

    def coverage(self, repos: Optional[str] = None) -> dict:
        return self._coverage(repos)

    def shared_components(self, min_entry_points: int = 2, limit: int = 100) -> dict:
        return self._shared(min_entry_points, limit)

    # ---- finished change reports --------------------------------------------------------------------------------------------------
    def resolve(self, anchors: list) -> dict:
        """Exact lookup of identifiers found in a question (issue key, pull request, commit) to the analyses that name them."""
        return self._resolve(anchors)

    def report(self, analysis_id: str) -> dict:
        """A finished Change Impact Report as the caller may see it (GET /api/v1/impact-analyses/{id}: redacted to readable repositories)."""
        if self._analysis is None:
            raise TiaError(501, "this client cannot read reports")
        return self._analysis(analysis_id)

    def removed(self, names: list) -> list:
        """Components with these names in the PREVIOUS graph version that the current one no longer has (A.6), with their callers then
        and the revision that no longer has them. Empty when the client cannot look back."""
        return self._removed(names) if self._removed is not None else []

    def inventory(self) -> dict:
        """{"repositories": the readable repository records, "freshness": GET /api/v1/freshness} (A.12)."""
        return self._inventory() if self._inventory is not None else {"repositories": [], "freshness": {}}

    def query_tia(self, request: dict) -> dict:
        """A finished Change Impact Report, named by analysis id. TIA does not read the question text."""
        return self._report(request)
