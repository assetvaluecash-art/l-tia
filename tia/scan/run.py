"""One scan's progress and record (CARDS-AND-PR-TESTING-PLAN phase 3).

The stages every scan goes through, in the words the progress bar shows:
  Received -> Fetching -> Reading -> Understanding -> Creating cards -> Removing code -> Analysing -> Complete
"Analysing" is used only when an analysis follows the scan (a pull request or a push). A failed scan names the stage it failed in.

Progress goes to two places: the job row (jobs.progress: what the web UI polls while it runs, written at most once a second) and the scan
record (scan_records: kept as evidence of what was read and when the code was deleted). Metadata only: never a line of code.
"""
from __future__ import annotations

import time
from datetime import datetime, timezone
from typing import Optional

from ..jobctx import CURRENT_JOB, ScanStopped, quiet_for  # noqa: F401 - re-exported: the job context lives below the queue (jobctx)

STAGES = [("received", "Received"), ("fetching", "Fetching"), ("reading", "Reading"), ("understanding", "Understanding"),
          ("creating_cards", "Creating cards"), ("removing_code", "Removing code"), ("analysing", "Analysing"), ("complete", "Complete")]
LABELS = dict(STAGES)



def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")




class ScanCancelled(Exception):
    pass




class ScanRun:
    def __init__(self, store, repo: str, trigger: str, mode: str = "temporary", commit: Optional[str] = None,
                 pull_request: Optional[int] = None, analysis: bool = False, throttle_s: float = 1.0):
        self.store, self.repo, self.trigger, self.mode = store, repo, trigger, mode
        self.commit, self.pull_request = commit, pull_request
        self.stages = [{"name": n, "label": l, "state": "pending"} for n, l in STAGES if analysis or n != "analysing"]
        self.files = {"listed": 0, "read": 0, "reused": 0, "downloaded": 0, "not_understood": []}
        self.saved_cards = 0                     # file cards this attempt saved (the checkpoint a retry resumes after)
        self.cards = {"new": 0, "changed": 0, "removed": 0, "commits": 0, "nodes": 0, "edges": 0}
        self.throttle_s, self._last = throttle_s, 0.0
        job = CURRENT_JOB.get()
        self.queue, self.job = job if job else (None, None)
        if self.job is not None:
            self.job.scan_active, self.job.last_progress = True, time.monotonic()      # the worker's stall watchdog follows a scan
        self.id = None
        if store is not None:
            try:
                self.id = store.start_scan_record(repo, trigger, mode, commit, pull_request, self.job.id if self.job else None)
            except Exception:                    # noqa: BLE001 - a store without the scan tables (an old database) still scans
                self.id = None
            if self.id and self.job is not None and getattr(store, "close_interrupted_scans", None):
                try:                             # an earlier attempt of this job whose worker died left its record "running"
                    store.close_interrupted_scans(job_id=self.job.id, keep=self.id)
                except Exception:                # noqa: BLE001 - housekeeping never stops a scan
                    pass
        self.current = None
        self.stage("received")

    # ---- stages ------------------------------------------------------------------------------------------------------------
    def _get(self, name: str) -> Optional[dict]:
        return next((s for s in self.stages if s["name"] == name), None)

    def stage(self, name: str, done: Optional[int] = None, total: Optional[int] = None, note: Optional[str] = None):
        """Enter a stage (the ones before it are done) or update the counts of the current one."""
        s = self._get(name)
        if s is None:
            return
        if self.current != name:
            for x in self.stages:
                if x is s:
                    break
                if x["state"] in ("pending", "running"):
                    x["state"] = "done" if x["state"] == "running" else "skipped"
                    x.setdefault("finished_at", _now())
            s["state"], s["started_at"] = "running", _now()
            self.current = name
            self._write(force=True)
        if done is not None:
            s["done"] = done
        if total is not None:
            s["total"] = total
        if note is not None:
            s["note"] = note
        self._write()

    def on_file(self, i: int, total: int, path: str):
        self.stage("understanding", done=i + 1, total=total)

    def saved(self, n: int):
        """A batch of n file cards was saved: recorded on the job at once (jobs.checkpoint), so a retry after a crash knows this attempt
        made progress and does not count it against the job's attempts."""
        self.saved_cards += n
        self._write(force=True)

    def progress(self) -> dict:
        return {"scan_id": self.id, "repo": self.repo, "commit": self.commit, "trigger": self.trigger, "stage": self.current,
                "label": LABELS.get(self.current or "", ""), "stages": self.stages, "files": {k: v for k, v in self.files.items() if k != "not_understood"},
                "cards": self.cards}

    def _write(self, force: bool = False):
        now = time.monotonic()
        if not force and now - self._last < self.throttle_s:
            return
        self._last = now
        if self.queue is not None and self.job is not None:
            self.job.last_progress = max(self.job.last_progress, now)
            try:
                if not self.queue.progress(self.job, self.progress(), checkpoint=self.saved_cards) and self.current not in ("removing_code", "complete"):
                    pass                          # cancellation is checked between batches (extraction.stop_if_asked)
            except Exception:                    # noqa: BLE001 - progress is best effort
                pass
        if self.store is not None and self.id and force:
            try:
                self.store.update_scan_record(self.id, stages=self.stages, commit=self.commit)
            except Exception:                    # noqa: BLE001
                pass

    # ---- the end ---------------------------------------------------------------------------------------------------------------
    def code_removed(self, verified: bool, failed: bool = False):
        """The workspace is gone (verified: checked). failed: the scan failed; the stage it failed in stays the current one."""
        if not failed:
            self.stage("removing_code", note="deleted and checked" if verified else "deletion could not be confirmed")
        if self.store is not None and self.id:
            try:
                self.store.update_scan_record(self.id, code_deleted_at="now", deletion_verified=bool(verified))
            except Exception:                    # noqa: BLE001
                pass

    def finish(self, outcome: Optional[str] = None, error: Optional[str] = None, keep_analysing: bool = False):
        """outcome: complete | complete_with_gaps | failed | superseded (default: complete, or complete_with_gaps when files were not
        understood). keep_analysing: the scan is done but an analysis follows; "Analysing" is entered instead of "Complete"."""
        failed_stage = None
        if error is not None or outcome == "failed":
            from ..scrub import scrub_text
            error = scrub_text(error or "", generic=True)[0]          # no secret, no file text in a record (2.9)
            outcome = "failed"
            s = self._get(self.current or "received")
            if s:
                s["state"] = "failed"
                s["note"] = (error or "")[:300]
            failed_stage = self.current
        else:
            outcome = outcome or ("complete_with_gaps" if self.files["not_understood"] else "complete")
            if keep_analysing and self._get("analysing"):
                self.stage("analysing")
            else:
                self.stage("complete")
                self._get("complete")["state"] = "done"
        self._write(force=True)
        if self.job is not None:
            self.job.scan_active = False
        if self.store is not None and self.id:
            try:
                self.store.update_scan_record(self.id, outcome=outcome, failed_stage=failed_stage, error=(error or None) and error[:500],
                                              files={**self.files, "not_understood": self.files["not_understood"][:200]},
                                              cards=self.cards, stages=self.stages, commit=self.commit,
                                              finished_at="now")
            except Exception:                    # noqa: BLE001
                pass
        self.outcome = outcome
        try:
            from .. import metrics
            metrics.SCANS.labels(trigger=self.trigger, outcome=outcome).inc()
            for st in self.stages:
                if st.get("started_at") and st.get("finished_at"):
                    d = (datetime.fromisoformat(st["finished_at"]) - datetime.fromisoformat(st["started_at"])).total_seconds()
                    metrics.SCAN_SECONDS.labels(stage=st["name"]).observe(max(d, 0.0))
        except Exception:                        # noqa: BLE001 - metrics are best effort
            pass
        if self.store is not None:
            try:
                self.store.audit("scan_completed", repo=self.repo, scan=self.id, commit=self.commit, trigger=self.trigger, mode=self.mode,
                                 outcome=outcome, failed_stage=failed_stage, files_read=self.files["read"], files_reused=self.files["reused"],
                                 not_understood=len(self.files["not_understood"]))
            except Exception:                    # noqa: BLE001
                pass
        return outcome

    def analysed(self):
        """The analysis after the scan finished."""
        if self._get("analysing"):
            self.stage("complete")
            self._get("complete")["state"] = "done"
            self._write(force=True)
            if self.store is not None and self.id:
                try:
                    self.store.update_scan_record(self.id, stages=self.stages)
                except Exception:                # noqa: BLE001
                    pass
