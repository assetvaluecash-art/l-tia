"""Worker loop: claims jobs from the queue and runs handlers.

    python -m tia.worker      (env: TIA_WORKER_DATABASE_URL, TIA_WORKSPACE, TIA_AUDIT_KEY, TIA_ALLOW_LOCAL_PATHS, ...)

A handler receives the Job and returns a JSON-able result. Raising PermanentError fails the job without retry;
any other exception retries with exponential backoff until max_attempts. An attempt that saved progress before it failed (a scan's batches
of file cards) is retried without using an attempt, and continues from what it saved (jobs.py, "Resumable").

Stall watchdog: a scan that reports no progress for TIA_JOB_STALL_S seconds (default 1800) is given back - its lease is no longer renewed,
so the queue hands it to a worker that is not stuck (reap_expired), and the scan stops at its next batch if it ever gets there.
"""
from __future__ import annotations

import logging
import os
import sys
import threading
import time
import traceback
import uuid
from typing import Callable, Optional

from . import metrics, tracing
from .jobs import Job, JobQueue

log = logging.getLogger("tia.worker")


def stall_s() -> float:
    try:
        return max(60.0, float(os.environ.get("TIA_JOB_STALL_S", "") or 1800))
    except ValueError:
        return 1800.0


class PermanentError(Exception):
    """Do not retry: the job can never succeed (bad input, missing repository, ...)."""


class Worker:
    def __init__(self, queue: JobQueue, handlers: dict[str, Callable[[Job], dict]], worker_id: Optional[str] = None,
                 lease_s: float = 300, per_tenant_cap: int = 4, base_delay_s: float = 5, maintenance: Optional[list] = None):
        """maintenance: [(every_s, callable())] run between jobs when due (for example the Knowledge Fabric poll watchdog)."""
        self.queue, self.handlers = queue, handlers
        self.worker_id = worker_id or f"{os.getpid()}-{uuid.uuid4().hex[:6]}"
        self.lease_s, self.cap, self.base_delay_s = lease_s, per_tenant_cap, base_delay_s
        self._beat_at = 0.0
        self.maintenance = [[every, fn, 0.0] for every, fn in (maintenance or [])]

    def _maintain(self) -> None:
        now = time.monotonic()
        for m in self.maintenance:
            if now - m[2] >= m[0]:
                m[2] = now
                try:
                    m[1]()
                except Exception:                                # noqa: BLE001 - maintenance must never stop the worker
                    log.warning("worker maintenance failed", exc_info=True)

    def _keep_lease(self, job: Job, done: threading.Event, lost: threading.Event) -> None:
        """Renew the job's lease while its handler runs (OPERATIONS.md: a worker heartbeats while it works). Without it, a job longer than
        the lease is handed to a second worker while the first still runs (hardening plan 2.2)."""
        every = max(1.0, min(60.0, self.lease_s / 3))
        stall = stall_s()
        while not done.wait(every):
            now = time.monotonic()
            waiting = any(d > now for d in list(job.quiet.values()))       # a git download with its own time limit is running
            if job.scan_active and job.last_progress and not waiting and now - job.last_progress > stall:
                log.error("scan stalled: giving the job back", extra={"job_id": job.id, "kind": job.kind,
                                                                     "silent_s": round(time.monotonic() - job.last_progress)})
                metrics.JOB_RUNS.labels(kind=job.kind, outcome="stalled").inc()
                lost.set()                                   # the lease is not renewed: another worker takes the job when it expires
                return
            try:
                if not self.queue.heartbeat(job, self.lease_s):
                    lost.set()
                    return
            except Exception:                                    # noqa: BLE001 - try again on the next beat
                log.warning("job lease renewal failed", extra={"job_id": job.id})

    def run_once(self) -> bool:
        """Process at most one job. Returns True if a job was claimed (whatever its outcome)."""
        metrics.WORKER_POLL.set(time.time())
        if time.monotonic() - self._beat_at > 10:
            self._beat_at = time.monotonic()
            try:
                self.queue.beat(self.worker_id)
            except Exception:                                    # noqa: BLE001 - a heartbeat must never stop the worker
                log.warning("worker heartbeat failed")
        self.queue.reap_expired()
        self._maintain()
        job = self.queue.claim(self.worker_id, self.lease_s, self.cap, kinds=list(self.handlers))
        if not job:
            return False
        done, lost = threading.Event(), threading.Event()
        job.lease_lost = lost
        keeper = threading.Thread(target=self._keep_lease, args=(job, done, lost), daemon=True, name=f"lease-{job.id}")
        keeper.start()
        parent = tracing.parse_traceparent((job.payload or {}).get("_traceparent"))       # the request's trace continues in the worker
        t0, outcome = time.perf_counter(), "succeeded"
        with tracing.span("job.run", "consumer", parent=parent, job_kind=job.kind, attempt=job.attempts) as sp:
            from .jobctx import CURRENT_JOB
            cj = CURRENT_JOB.set((self.queue, job))             # a scan inside this job reports its progress on the job
            try:
                result = self.handlers[job.kind](job)
                self.queue.succeed(job, result if isinstance(result, dict) else {"result": result})
            except PermanentError as e:
                outcome = "failed"
                self.queue.fail(job, str(e), permanent=True)
                log.warning("job failed permanently", extra={"job_id": job.id, "kind": job.kind, "error": str(e)})
            except Exception as e:                               # noqa: BLE001 - any handler failure is retried
                state = self.queue.fail(job, f"{type(e).__name__}: {e}", base_delay_s=self.base_delay_s)
                outcome = {"queued": "retried", "cancelled": "cancelled"}.get(state, "failed")
                log.error("job attempt failed", extra={"job_id": job.id, "kind": job.kind, "attempt": job.attempts, "next": state},
                          exc_info=True)
            finally:
                done.set()
                CURRENT_JOB.reset(cj)
            sp.set(outcome=outcome)
        metrics.JOB_RUNS.labels(kind=job.kind, outcome=outcome).inc()
        metrics.JOB_DURATION.labels(kind=job.kind).observe(time.perf_counter() - t0)
        return True

    def run_forever(self, stop: threading.Event, poll_s: float = 1.0):
        while not stop.is_set():
            try:
                busy = self.run_once()
            except Exception:                                    # noqa: BLE001 - DB hiccup: keep the worker alive
                print(traceback.format_exc(), file=sys.stderr)
                busy = False
            if not busy:
                stop.wait(poll_s)


def main():
    from .analysis_service import make_handlers
    from .db import Database
    from .webhooks import ScmConfig
    from . import health, obs
    from .credentials import SecretError, env_secret, keywrapper_from_env
    from .transport import check_db_tls
    obs.setup_logging()
    tracing.configure_from_env(logging.getLogger("tia.trace"))
    try:
        dsn = env_secret("TIA_WORKER_DATABASE_URL")
        if not dsn:
            sys.exit("TIA_WORKER_DATABASE_URL is required")
        hosts = [h.strip() for h in os.environ.get("TIA_ALLOWED_GIT_HOSTS", "").split(",") if h.strip()]
        db = Database(check_db_tls(dsn))
        audit_key = env_secret("TIA_AUDIT_KEY")
        handlers = make_handlers(db, allow_local=os.environ.get("TIA_ALLOW_LOCAL_PATHS", "").lower() in ("1", "true", "yes"),
                                 allowed_hosts=hosts or None, audit_key=audit_key.encode() if audit_key else None,
                                 workspace=os.environ.get("TIA_WORKSPACE", ".tia-data/repos"), scm=ScmConfig.from_env(),
                                 keywrapper=keywrapper_from_env())
    except SecretError as e:
        sys.exit(f"configuration error: {e}")
    stop = threading.Event()
    health.register_collectors(db)
    if os.environ.get("TIA_WORKER_METRICS_PORT"):
        health.serve_worker_endpoints(int(os.environ["TIA_WORKER_METRICS_PORT"]), db, os.environ.get("TIA_WORKER_METRICS_HOST", "127.0.0.1"))
    logging.getLogger("tia.worker").info("worker started", extra={"kinds": list(handlers)})
    try:
        from .analysis_service import kf_watchdog, scan_watchdog
        q = JobQueue(db)
        akey = audit_key.encode() if audit_key else None
        # the Knowledge Fabric poll chain and the scheduled repository sweep never die
        from .scan.workspace import sweep as sweep_workspaces
        ws_root = os.environ.get("TIA_SCAN_DIR") or os.path.join(os.environ.get("TIA_WORKSPACE", ".tia-data/repos"), ".scan")
        sweep_workspaces(ws_root, older_than_s=3600)       # a worker that died mid-scan left its workspace (another may be scanning now)
        Worker(q, handlers, maintenance=[(600, lambda: kf_watchdog(db, q, akey)), (600, lambda: scan_watchdog(db, q, akey)),
                                         (900, lambda: sweep_workspaces(ws_root, older_than_s=6 * 3600))]).run_forever(stop)
    except KeyboardInterrupt:
        stop.set()


if __name__ == "__main__":
    main()
