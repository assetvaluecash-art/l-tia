"""PostgreSQL job queue (UC1-03).

Producer side (API, tenant-bound):   enqueue / get / cancel / is_latest
Consumer side (worker role only):    claim / heartbeat / succeed / fail / reap_expired

Properties
- Idempotent: the same (tenant, key) is one job; re-submitting returns it (deduplicated=True).
- Newest wins: jobs sharing a group_key (e.g. one pull request) - older queued jobs become `superseded`,
  an older running job gets cancel_requested; is_latest() lets publishers refuse stale results.
- Fair: workers pick the job whose tenant currently has the fewest running jobs, then the tenant's earliest
  queued job first (round-robin across tenants); a per-tenant concurrency cap is enforced exactly (advisory lock).
- Reliable: at-least-once with leases; failed attempts retry with exponential backoff up to max_attempts;
  expired leases are re-queued by reap_expired().
- Resumable: a long job (a scan) records its saved progress (progress(checkpoint=n)); an attempt that failed or whose worker died after
  making progress is re-queued without using up an attempt (at most MAX_RESUMES times), and its next attempt continues from what was saved.
Only sessions of the tia_worker role can see other tenants' jobs (RLS policy), so an API process cannot claim work.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Optional

from psycopg.types.json import Jsonb

from .saas import this_region
from .db import Database
from .scrub import scrub_text

COLS = "tenant_id, id, kind, key, group_key, group_seq, payload, attempts, max_attempts, cancel_requested, resumes"
MAX_RESUMES = 50                 # retries that do not use an attempt because the attempt made progress (a scan saved cards)


@dataclass
class Job:
    tenant_id: str
    id: str
    kind: str
    key: str
    group_key: Optional[str]
    group_seq: int
    payload: dict
    attempts: int
    max_attempts: int
    cancel_requested: bool = False
    worker_id: Optional[str] = None
    lease_lost: Optional[object] = None          # a threading.Event the worker sets when the lease could not be renewed
    resumes: int = 0                             # earlier attempts that made progress before failing (they did not use an attempt)
    scan_active: bool = False                    # a scan inside this job is running (the worker's stall watchdog follows it)
    last_progress: float = 0.0                   # time.monotonic() of the scan's last progress
    quiet: dict = field(default_factory=dict)    # steps with their own time limit running now (a git download): token -> deadline

    def stopped(self) -> bool:
        """True when the worker lost this job's lease (another worker may run it) or cancellation was requested: a long handler checks
        this between its phases and stops (hardening plan 2.2)."""
        return bool(self.lease_lost is not None and self.lease_lost.is_set())

    @staticmethod
    def from_row(r, worker_id=None) -> "Job":
        return Job(str(r[0]), str(r[1]), r[2], r[3], r[4], r[5], r[6], r[7], r[8], r[9], worker_id,
                   resumes=r[10] if len(r) > 10 else 0)


# docs/plans/RETRIEVER-PLAN.md 5.7: pull-request analyses and overlay jobs first, then landscape work, then baseline scans and rebuilds;
# within a priority the oldest first (and the per-tenant fairness of claim())
PRIORITY = {"github_pull_request": 1, "scm_pull_request": 1, "ado_pull_request": 1, "change_overlay": 1, "pr_poll": 2,
            "impact_analysis": 2, "repo_sync": 3, "repo_sweep": 3, "kf_bridge": 4, "kf_poll": 4, "graph_rescan": 5, "graph_rebuild": 5}


class JobQueue:
    def __init__(self, db: Database):
        self.db = db

    # ---- producer ------------------------------------------------------------------------------------
    def enqueue(self, tenant_id: str, kind: str, payload: dict, key: str, group_key: Optional[str] = None,
                max_attempts: int = 3, delay_s: float = 0, force: bool = False, priority: Optional[int] = None) -> dict:
        """priority: lower runs first (docs/plans/RETRIEVER-PLAN.md 5.7); by default from the kind (PRIORITY)."""
        prio = int(priority if priority is not None else PRIORITY.get(kind, 5))
        with self.db.tx(tenant_id) as c:
            row = c.execute(
                "insert into jobs (tenant_id, kind, key, group_key, payload, max_attempts, run_after, priority) "
                "values (%s,%s,%s,%s,%s,%s, now() + make_interval(secs => %s), %s) "
                "on conflict (tenant_id, key) do nothing returning id", (tenant_id, kind, key, group_key, Jsonb(payload),
                                                                         max_attempts, delay_s, prio)).fetchone()
            if row is None:
                jid, status = c.execute("select id, status from jobs where key = %s", (key,)).fetchone()
                if not (force and status in ("failed", "cancelled", "superseded")):
                    return {"job_id": str(jid), "deduplicated": True, "status": status}
                c.execute("update jobs set status='queued', attempts=0, error=null, result=null, cancel_requested=false, "
                          "locked_by=null, locked_until=null, run_after=now(), group_seq=nextval('job_group_seq'), "
                          "payload=%s, group_key=%s, updated_at=now() where id=%s", (Jsonb(payload), group_key, jid))
            else:
                jid = row[0]
            if group_key:
                c.execute("update jobs set status='superseded', updated_at=now() "
                          "where group_key=%s and status='queued' and id<>%s", (group_key, jid))
                c.execute("update jobs set cancel_requested=true, updated_at=now() "
                          "where group_key=%s and status='running' and id<>%s", (group_key, jid))
            return {"job_id": str(jid), "deduplicated": False, "status": "queued"}

    def get(self, tenant_id: str, job_id: str, with_payload: bool = False) -> Optional[dict]:
        with self.db.tx(tenant_id) as c:
            r = c.execute("select id, kind, status, attempts, max_attempts, error, result, group_key, cancel_requested, "
                          "created_at, updated_at, run_after, payload, progress from jobs where id = %s", (job_id,)).fetchone()
        if not r:
            return None
        out = {"id": str(r[0]), "kind": r[1], "status": r[2], "attempts": r[3], "max_attempts": r[4], "error": r[5],
               "result": r[6], "group_key": r[7], "cancel_requested": r[8], "created_at": r[9].isoformat(),
               "updated_at": r[10].isoformat(), "run_after": r[11].isoformat(), "progress": r[13]}
        if with_payload:
            out["payload"] = r[12]
        return out

    def latest(self, tenant_id: str, kinds: tuple) -> dict:
        """The newest job of these kinds (any status) and the earliest queued one's start time: what the Knowledge Fabric status strip shows
        (the bridge job being followed, and when the next poll runs). -> {"job": {...} | None, "next_run_at": iso | None}."""
        with self.db.tx(tenant_id) as c:
            r = c.execute("select id, kind, status, error, created_at, updated_at, run_after, attempts from jobs where kind = any(%s) "
                          "order by created_at desc, group_seq desc limit 1", (list(kinds),)).fetchone()
            n = c.execute("select min(run_after) from jobs where kind = any(%s) and status = 'queued'", (list(kinds),)).fetchone()
        job = None if not r else {"id": str(r[0]), "kind": r[1], "status": r[2], "error": r[3], "created_at": r[4].isoformat(),
                                  "updated_at": r[5].isoformat(), "run_after": r[6].isoformat(), "attempts": r[7]}
        return {"job": job, "next_run_at": n[0].isoformat() if n and n[0] else None}

    def for_group(self, tenant_id: str, group_key: str, limit: int = 5) -> list:
        """The newest jobs of one group (one pull request: analysis_service.pr_event_group_key), newest first: what the retriever says
        about a change being analysed or failed (docs/plans/RETRIEVER-PLAN.md 7.3)."""
        with self.db.tx(tenant_id) as c:
            rows = c.execute("select id, kind, status, error, created_at, updated_at, payload->>'head' from jobs where group_key = %s "
                             "order by group_seq desc limit %s", (group_key, limit)).fetchall()
        return [{"id": str(r[0]), "kind": r[1], "status": r[2], "error": r[3], "created_at": r[4].isoformat(), "updated_at": r[5].isoformat(),
                 "head": r[6]} for r in rows]

    def cancel(self, tenant_id: str, job_id: str) -> Optional[str]:
        """Queued -> cancelled immediately; running -> cancel_requested. Returns the resulting state."""
        with self.db.tx(tenant_id) as c:
            r = c.execute("update jobs set status='cancelled', updated_at=now() where id=%s and status='queued' "
                          "returning status", (job_id,)).fetchone()
            if r:
                return "cancelled"
            r = c.execute("update jobs set cancel_requested=true, updated_at=now() where id=%s and status='running' "
                          "returning status", (job_id,)).fetchone()
            return "cancel_requested" if r else None

    def is_latest(self, tenant_id: str, job_id: str) -> bool:
        """True when no newer job exists in the same group (publishers must check this before writing to a PR)."""
        with self.db.tx(tenant_id) as c:
            r = c.execute("select group_key, group_seq from jobs where id = %s", (job_id,)).fetchone()
            if not r:
                return False
            if r[0] is None:
                return True
            newer = c.execute("select 1 from jobs where group_key=%s and group_seq > %s and status <> 'cancelled' limit 1",
                              (r[0], r[1])).fetchone()
        return newer is None

    def beat(self, worker_id: str, info: Optional[dict] = None) -> None:
        """A worker says it is alive (readiness reports whether anything is consuming the queue)."""
        with self.db.pool.connection() as conn, conn.transaction():
            conn.execute("insert into worker_heartbeats (worker_id, info) values (%s, %s) on conflict (worker_id) do update "
                         "set last_seen = now(), info = excluded.info", (worker_id, Jsonb(info or {})))

    # ---- consumer (tia_worker role) --------------------------------------------------------------------
    def claim(self, worker_id: str, lease_s: float = 300, per_tenant_cap: int = 4,
              kinds: Optional[list] = None) -> Optional[Job]:
        with self.db.pool.connection() as conn, conn.transaction():
            cands = conn.execute(
                "select tenant_id, id from ("
                "  select j.tenant_id, j.id, j.created_at, j.priority, coalesce(r.n, 0) as running, "
                "         row_number() over (partition by j.tenant_id order by j.priority, j.created_at) as rn "
                "  from jobs j left join (select tenant_id, count(*) n from jobs where status='running' group by 1) r "
                "       using (tenant_id) "
                "  where j.status='queued' and j.run_after <= now() and (%s::text[] is null or j.kind = any(%s)) "
                "        and tia_tenant_active(j.tenant_id)"
                "        and (%s::text is null or tia_tenant_in_region(j.tenant_id, %s))"          # PL-015: another region's tenants are not ours
                ") x order by priority, running, rn, created_at limit 30", (kinds, kinds, this_region(), this_region())).fetchall()
            for tid, jid in cands:
                # serialise claims per tenant so the concurrency cap is exact
                if not conn.execute("select pg_try_advisory_xact_lock(hashtextextended(%s, 1))", (str(tid),)).fetchone()[0]:
                    continue
                tenant_cap = conn.execute("select tia_tenant_job_cap(%s)", (tid,)).fetchone()[0]   # the tenant's own limit (configuration)
                cap = min(per_tenant_cap, tenant_cap) if tenant_cap else per_tenant_cap            # may lower the deployment's cap, never raise it
                if conn.execute("select count(*) from jobs where tenant_id=%s and status='running'", (tid,)).fetchone()[0] >= cap:
                    continue
                row = conn.execute(
                    "with c as (select tenant_id, id from jobs where tenant_id=%s and id=%s and status='queued' "
                    "           for update skip locked) "
                    f"update jobs j set status='running', attempts=j.attempts+1, locked_by=%s, claim_checkpoint=j.checkpoint, "
                    "  locked_until=now()+make_interval(secs => %s), updated_at=now() "
                    "from c where j.tenant_id=c.tenant_id and j.id=c.id "
                    f"returning j.{COLS.replace(', ', ', j.')}", (tid, jid, worker_id, lease_s)).fetchone()
                if row:
                    return Job.from_row(row, worker_id)
        return None

    def heartbeat(self, job: Job, lease_s: float = 300) -> bool:
        """Extend the lease; returns False if the job is no longer ours or cancellation was requested."""
        with self.db.pool.connection() as conn, conn.transaction():
            r = conn.execute("update jobs set locked_until = now()+make_interval(secs => %s), updated_at=now() "
                             "where tenant_id=%s and id=%s and status='running' and locked_by=%s returning cancel_requested",
                             (lease_s, job.tenant_id, job.id, job.worker_id)).fetchone()
        return bool(r) and not r[0]

    def progress(self, job: Job, data: dict, checkpoint: Optional[int] = None) -> bool:
        """The stage a running job is in, for the progress bar (CARDS-AND-PR-TESTING-PLAN 3.2). checkpoint: what this attempt has saved so
        far (a scan's file cards): the job then counts as having made progress if the attempt fails. Returns False when the job is no longer
        ours or cancellation was requested (like heartbeat, which it also is: the lease is extended)."""
        with self.db.pool.connection() as conn, conn.transaction():
            r = conn.execute("update jobs set progress=%s, locked_until = greatest(locked_until, now()+interval '300 seconds'), updated_at=now(), "
                             "checkpoint = greatest(checkpoint, claim_checkpoint + %s) "
                             "where tenant_id=%s and id=%s and status='running' and locked_by=%s returning cancel_requested",
                             (Jsonb(data), int(checkpoint or 0), job.tenant_id, job.id, job.worker_id)).fetchone()
        return bool(r) and not r[0]

    def succeed(self, job: Job, result: dict):
        with self.db.pool.connection() as conn, conn.transaction():
            conn.execute("update jobs set status='succeeded', result=%s, error=null, locked_by=null, locked_until=null, "
                         "updated_at=now() where tenant_id=%s and id=%s and locked_by=%s",
                         (Jsonb(result), job.tenant_id, job.id, job.worker_id))

    # an attempt that saved progress (its checkpoint moved) is re-queued without using an attempt, at most MAX_RESUMES times
    _PROGRESSED = f"(checkpoint > claim_checkpoint and resumes < {MAX_RESUMES})"

    def fail(self, job: Job, error: str, permanent: bool = False, base_delay_s: float = 5) -> str:
        """The attempt failed. Returns the job's new status: queued (it will be retried) | failed | cancelled | lost (not ours any more)."""
        error = scrub_text(error, generic=True)[0]       # a failure message must not carry a secret into the queue
        p = self._PROGRESSED
        with self.db.pool.connection() as conn, conn.transaction():
            r = conn.execute(
                "update jobs set status = case when cancel_requested then 'cancelled' when %s then 'failed' "
                f"  when {p} then 'queued' when attempts >= max_attempts then 'failed' else 'queued' end, "
                f"  attempts = attempts - case when not %s and {p} then 1 else 0 end, "
                f"  resumes = resumes + case when not %s and {p} then 1 else 0 end, "
                "  error=%s, locked_by=null, locked_until=null, "
                f"  run_after = now() + case when {p} then make_interval(secs => %s) "
                "     else make_interval(secs => %s * power(2, greatest(attempts - 1, 0))) end, updated_at=now() "
                "where tenant_id=%s and id=%s and locked_by=%s returning status",
                (permanent, permanent, permanent, error[:2000], base_delay_s, base_delay_s, job.tenant_id, job.id,
                 job.worker_id)).fetchone()
        return r[0] if r else "lost"

    def reap_expired(self) -> int:
        """Re-queue (or fail, when out of attempts) running jobs whose lease expired - a worker died. An attempt that saved progress before
        its worker died does not use up an attempt (see fail)."""
        p = self._PROGRESSED
        with self.db.pool.connection() as conn, conn.transaction():
            r = conn.execute(
                f"update jobs set status = case when cancel_requested then 'cancelled' when {p} then 'queued' "
                "    when attempts >= max_attempts then 'failed' else 'queued' end, "
                f"  attempts = attempts - case when {p} then 1 else 0 end, resumes = resumes + case when {p} then 1 else 0 end, "
                "  error='lease expired (worker lost)', locked_by=null, locked_until=null, run_after=now(), updated_at=now() "
                "where status='running' and locked_until < now() returning 1").fetchall()
        return len(r)
