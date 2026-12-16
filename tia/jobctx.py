"""The job a piece of work runs in, for the layers below the job queue (extraction reads it; it never imports the queue).

* CURRENT_JOB: (JobQueue, Job) of the job this thread runs, set by the worker; None outside a job.
* ScanStopped: raised between a scan's batches when its job was cancelled, superseded or handed to another worker.
* quiet_for(seconds): a step with its own time limit (a git download) during which the worker's stall watchdog waits.
"""
from __future__ import annotations

import contextlib
import contextvars
import time

CURRENT_JOB: contextvars.ContextVar = contextvars.ContextVar("tia_current_job", default=None)


class ScanStopped(Exception):
    """A scan stopped between batches because its job was cancelled, superseded or handed to another worker. Its saved batches are kept."""


def current_job():
    cur = CURRENT_JOB.get()
    return cur[1] if cur else None


@contextlib.contextmanager
def quiet_for(seconds: float):
    """A step that reports no progress but has its own time limit (a git download): the worker's stall watchdog waits for it."""
    job = current_job()
    if job is None or not getattr(job, "scan_active", False) or not isinstance(getattr(job, "quiet", None), dict):
        yield
        return
    token = object()
    job.quiet[token] = time.monotonic() + seconds
    try:
        yield
    finally:
        job.quiet.pop(token, None)
        job.last_progress = max(getattr(job, "last_progress", 0.0), time.monotonic())
