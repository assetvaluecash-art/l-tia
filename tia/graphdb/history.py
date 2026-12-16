"""Landscape history (docs/plans/RETRIEVER-PLAN.md phase 7, decision D2b): questions about kept landscape versions.

Keeping more versions is a retention setting of the interval model (TIA_GRAPH_KEEP_VERSIONS), not a new model: an older version is read
by running the same named queries at its sequence number. This module lists the kept versions, says what changed between two of them,
and finds the version that was current at a moment ("a month ago").
"""
from __future__ import annotations

import json
from datetime import datetime
from typing import Optional

from .reads import Ctx


def versions(ctx: Ctx) -> list:
    """Kept versions, newest first: seq, graph version, when written, sizes, repositories and their commits."""
    out = []
    for r in ctx.run("versions"):
        r = dict(r)
        try:
            r["commits"] = json.loads(r.get("commits") or "{}")
        except ValueError:
            r["commits"] = {}
        out.append(r)
    return out


def at_time(ctx: Ctx, when: datetime) -> Optional[int]:
    """The kept version that was current at `when` (the newest written at or before it), or None when every kept version is newer."""
    best = None
    for v in versions(ctx):
        try:
            at = datetime.fromisoformat(str(v["written_at"]))
        except (TypeError, ValueError):
            continue
        if at.tzinfo is None and when.tzinfo is not None:
            at = at.replace(tzinfo=when.tzinfo)
        if at <= when and (best is None or v["seq"] > best):
            best = v["seq"]
    return best


def kept(ctx: Ctx, seq: int) -> bool:
    return any(v["seq"] == seq for v in versions(ctx))


def diff(ctx: Ctx, since: int, until: int, limit: int = 200) -> dict:
    """Components and relationships added or removed after version `since` up to version `until` (both kept). An element added and removed
    again in between is not listed."""
    if since >= until:
        return {"since": since, "until": until, "components": [], "relationships": [], "note": "since must be older than until"}
    known = {v["seq"] for v in versions(ctx)}
    missing = [s for s in (since, until) if s not in known]
    if missing:
        return {"since": since, "until": until, "components": [], "relationships": [],
                "note": f"version(s) {missing} are not kept (kept: {sorted(known)}; TIA_GRAPH_KEEP_VERSIONS)"}
    nodes = ctx.run("diff_nodes", limit=limit, a=since, b=until)
    rels = ctx.run("diff_rels", limit=limit, a=since, b=until)
    return {"since": since, "until": until, "components": nodes, "relationships": rels,
            "summary": {"components_added": sum(1 for n in nodes if n["change"] == "added"),
                        "components_removed": sum(1 for n in nodes if n["change"] == "removed"),
                        "relationships_added": sum(1 for r in rels if r["change"] == "added"),
                        "relationships_removed": sum(1 for r in rels if r["change"] == "removed")},
            "truncated": len(nodes) >= limit or len(rels) >= limit}


def at(ctx: Ctx, seq: int) -> Ctx:
    """The same caller's read at an older kept version."""
    return Ctx(ctx.drv, ctx.tenant, int(seq), ctx.readable, ctx.database, ctx.unresolved, None)


__all__ = ["at", "at_time", "diff", "kept", "versions"]
