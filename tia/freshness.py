"""How current and how complete the graph behind an answer is (docs/plans/CONSUMER-VALUE-PLAN.md C.4, C.5).

Every chat answer, the graph view and the web report show one line built from this: which branch and commit of each repository the
graph holds, how old that scan is, whether the remote has moved on since (a push event or a sweep saw a newer commit), which scans
failed, and how many repositories sent events to TIA without being registered. "0 users" is only "nobody" when this says nothing is
missing.

Computed live from the repository records; it is never stored in a report (a report's own scan state at analysis time is part of its
evidence and identity, tia.impact).
"""
from __future__ import annotations

import time
from datetime import datetime, timezone
from typing import Optional

from . import metrics


def _iso(epoch: Optional[float]) -> Optional[str]:
    return datetime.fromtimestamp(epoch, timezone.utc).isoformat(timespec="seconds") if epoch else None


def _age(hours: float) -> str:
    if hours < 1:
        return f"{max(1, round(hours * 60))} min"
    if hours < 48:
        return f"{round(hours)} h"
    return f"{round(hours / 24)} days"


def landscape(repos: list, head: Optional[dict], readable: Optional[set] = None, discovered: int = 0, now: Optional[float] = None) -> dict:
    """repos: Repo records; head: the landscape graph head (graph_id, updated_at); readable: the repositories the caller may read (None =
    all); discovered: repositories seen in webhooks but not registered. -> the freshness block."""
    now = now or time.time()
    rows, hidden = [], 0
    for r in sorted(repos, key=lambda x: x.name):
        if readable is not None and r.name not in readable:
            hidden += 1
            continue
        scanned = r.last_successful_scan
        age = (now - scanned) / 3600 if scanned else None
        behind = bool(r.remote_commit and r.analysed_commit and r.remote_commit != r.analysed_commit)
        rows.append({"repo": r.name, "kind": r.kind, "branch": None if r.default_branch in (None, "", "HEAD") else r.default_branch,
                     "commit": (r.analysed_commit or "")[:12] or None, "scanned_at": _iso(scanned),
                     "age_hours": round(age, 1) if age is not None else None, "scan_status": r.scan_status, "behind": behind,
                     "remote_commit": ((r.remote_commit or "")[:12] or None) if behind else None})
    ages = [x["age_hours"] for x in rows if x["age_hours"] is not None]
    if ages:
        metrics.GRAPH_AGE.set(max(ages) * 3600)
    failed = [x["repo"] for x in rows if x["scan_status"] == "failed"]
    never = [x["repo"] for x in rows if x["scan_status"] == "never"]
    scanning = [x["repo"] for x in rows if x["scan_status"] == "scanning"]       # a first scan running in the background
    behind = [x["repo"] for x in rows if x["behind"]]
    out = {"graph_version": (head or {}).get("graph_id"), "built_at": (head or {}).get("updated_at"), "repositories": rows,
           "not_readable": hidden, "not_scanned": {"discovered": discovered, "failed": failed, "never": never,
                                                   **({"scanning": scanning} if scanning else {})}, "behind": behind,
           "oldest_hours": max(ages) if ages else None}
    out["complete"] = not (failed or never or scanning or behind or discovered)
    out["line"] = line(out)
    return out


def line(f: dict) -> str:
    """One sentence: "Graph of 3 repositories, scanned 2 h ago at the newest; customer-portal is behind its branch; 2 repositories send
    events to TIA but are not registered." """
    rows = f["repositories"]
    if not rows:
        return "No repository has been scanned yet."
    parts = [f"Graph of {len(rows)} repositor{'y' if len(rows) == 1 else 'ies'}"
             + (f", oldest scan {_age(f['oldest_hours'])} ago" if f.get("oldest_hours") is not None else "")]
    if f["behind"]:
        parts.append(f"{', '.join(f['behind'][:3])}{' and others' if len(f['behind']) > 3 else ''} "
                     f"{'is' if len(f['behind']) == 1 else 'are'} behind the newest commit of {'its' if len(f['behind']) == 1 else 'their'} branch")
    ns = f["not_scanned"]
    if ns["failed"]:
        parts.append(f"the last scan of {', '.join(ns['failed'][:3])} failed")
    if ns["never"]:
        parts.append(f"{', '.join(ns['never'][:3])} {'was' if len(ns['never']) == 1 else 'were'} never scanned")
    if ns.get("scanning"):
        parts.append(f"the first scan of {', '.join(ns['scanning'][:3])} is still running")
    if ns["discovered"]:
        parts.append(f"{ns['discovered']} repositor{'y sends' if ns['discovered'] == 1 else 'ies send'} events to TIA but "
                     f"{'is' if ns['discovered'] == 1 else 'are'} not registered")
    return "; ".join(parts) + "."


def incomplete_note(f: dict) -> Optional[str]:
    """For an empty answer (no users, no tests): what TIA did not see, so an empty list is not read as "none" (C.5). None when complete."""
    if f.get("complete"):
        return None
    ns, bits = f["not_scanned"], []
    if ns["discovered"]:
        bits.append(f"{ns['discovered']} repositor{'y that sends' if ns['discovered'] == 1 else 'ies that send'} events to TIA "
                    f"{'is' if ns['discovered'] == 1 else 'are'} not registered")
    pending = ns["failed"] + ns["never"] + ns.get("scanning", [])
    if pending:
        bits.append(f"{', '.join(pending[:3])} {'has' if len(pending) == 1 else 'have'} no current scan")
    if f["behind"]:
        bits.append(f"{', '.join(f['behind'][:3])} {'is' if len(f['behind']) == 1 else 'are'} behind {'its' if len(f['behind']) == 1 else 'their'} branch")
    scanned = len(f["repositories"]) - len(pending)
    return (f"Nothing found in the {scanned} scanned repositor{'y' if scanned == 1 else 'ies'}, but " + "; ".join(bits)
            + ": the answer may be incomplete.")
