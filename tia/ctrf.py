"""CTRF test reports (ctrf.io, Common Test Report Format) as pyramid results (docs/plans/AGENT-TEST-PLAN.md WP6).

A CTRF report: {"results": {"tool": {...}, "summary": {...}, "tests": [{"name", "status", "duration", ...}]}}. A test names the TIA item it
was written or run for in extra.tia_item_id (or extra.result_key), or with @tia-<id> / tia:<id> in its tags, its name or its suite. CTRF
statuses passed, failed, skipped, pending and other become TIA's passed, failed, skipped, skipped, skipped; flaky and retries are kept.
Tests that name no item are counted, not stored.
"""
from __future__ import annotations

import re

MAX_TESTS = 2000
STATUS = {"passed": "passed", "failed": "failed", "skipped": "skipped", "pending": "skipped", "other": "skipped"}
_ID = re.compile(r"(?:@tia-|tia:)(tp-[0-9a-f]{16})\b")
_PLAIN = re.compile(r"^tp-[0-9a-f]{16}$")


class CtrfError(ValueError):
    pass


def item_of(t: dict):
    extra = t.get("extra") if isinstance(t.get("extra"), dict) else {}
    for k in ("tia_item_id", "result_key"):
        v = extra.get(k)
        if isinstance(v, str) and _PLAIN.match(v):
            return v
    for text in [*(t.get("tags") or [] if isinstance(t.get("tags"), list) else []), t.get("name"), t.get("suite")]:
        m = _ID.search(str(text or ""))
        if m:
            return m.group(1)
    return None


def to_results(report: dict) -> tuple[list, int]:
    """-> (TIA results [{item_id, status, test_name, file, flaky?, retries?}], number of tests that name no item)."""
    res = report.get("results") if isinstance(report, dict) else None
    tests = res.get("tests") if isinstance(res, dict) else None
    if not isinstance(tests, list):
        raise CtrfError("not a CTRF report: expected {\"results\": {\"tests\": [...]}}")
    if len(tests) > MAX_TESTS:
        raise CtrfError(f"at most {MAX_TESTS} tests per report")
    out, unmatched = [], 0
    for t in tests:
        if not isinstance(t, dict) or not isinstance(t.get("name"), str) or t.get("status") not in STATUS:
            raise CtrfError("every CTRF test needs a name and a status (passed, failed, skipped, pending or other)")
        iid = item_of(t)
        if iid is None:
            unmatched += 1
            continue
        r = {"item_id": iid, "status": STATUS[t["status"]], "test_name": t["name"][:300]}
        f = t.get("filePath") or t.get("file")
        if isinstance(f, str) and f:
            r["file"] = f[:500]
        if t.get("flaky") is True:
            r["flaky"] = True
        if isinstance(t.get("retries"), int) and t["retries"] > 0:
            r["retries"] = t["retries"]
        out.append(r)
    return out, unmatched
