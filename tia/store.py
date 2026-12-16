"""Tenant-scoped persistence on PostgreSQL: evidence cache, analyses, repository registry, audit chain.

Every method runs in a transaction bound to this store's tenant; row-level security (not this code)
is what prevents cross-tenant access.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import zlib
import os
import pickle
import re
import threading
from collections import OrderedDict
from datetime import datetime, timezone
from typing import Optional

from psycopg.types.json import Jsonb, set_json_dumps

from . import tenantconfig
from .db import Database
from .identity import current_principal
from .models import RepoExtract
from .scrub import scrub_json


# a NUL character as json.dumps writes it (\u0000): its backslash is preceded by an even number of backslashes. An odd number means the
# source text itself held the six characters \u0000 (Java's '\u0000', a C string), which is ordinary text and must be kept.
_JSON_NUL = re.compile(r"(?<!\\)((?:\\\\)*)\\u0000")


def _jsonb_text(obj) -> str:
    """JSON for a jsonb column: Postgres rejects NUL (\\u0000) in text, and source files do contain it in string literals. Only real
    NUL characters are dropped; the text "\\u0000" written in a source file is kept (dropping it would leave an invalid escape)."""
    text = json.dumps(obj)
    return _JSON_NUL.sub(r"\1", text) if "\\u0000" in text else text


set_json_dumps(_jsonb_text)

GENESIS = "GENESIS"


def _chain_hash(prev: str, seq: int, ts: str, event: str, payload: str, key: Optional[bytes] = None) -> str:
    msg = f"{prev}|{seq}|{ts}|{event}|{payload}".encode("utf-8")
    # With a key held outside the database, someone who can edit rows cannot also recompute a valid chain.
    return hmac.new(key, msg, hashlib.sha256).hexdigest() if key else hashlib.sha256(msg).hexdigest()


JSON_CHUNK = 20_000


def _interner():
    """A json.loads object_hook that makes equal short strings one object: a large graph repeats the same file path, repository and commit
    in a million edges, and each repeat was its own string (a 1.6-million-edge graph took 3.3 GB loaded, 1.7 GB with this)."""
    pool: dict = {}

    def hook(d: dict) -> dict:
        for k, v in d.items():
            if type(v) is str and len(v) <= 256:
                d[k] = pool.setdefault(v, v)
        return d
    return hook



def compressed_json(data: dict) -> bytes:
    """zlib(level 1) of the compact JSON of `data`, written in pieces: a long list or dict at the top level (a graph's 1.5 million edges, an
    extract's 200,000 functions) is encoded JSON_CHUNK items at a time straight into the compressor, so the whole document never exists as
    one string. The bytes decompress to exactly json.dumps(data, separators=(",", ":"), default=str)."""
    z = zlib.compressobj(1)
    out = [z.compress(b"{")]

    def enc(v) -> str:
        return json.dumps(v, separators=(",", ":"), default=str)
    for n, (k, v) in enumerate(data.items()):
        out.append(z.compress((b"," if n else b"") + enc(k if isinstance(k, str) else str(k)).encode() + b":"))
        if isinstance(v, list) and len(v) > JSON_CHUNK:
            out.append(z.compress(b"["))
            for i in range(0, len(v), JSON_CHUNK):
                out.append(z.compress((b"," if i else b"") + enc(v[i:i + JSON_CHUNK])[1:-1].encode()))
            out.append(z.compress(b"]"))
        elif isinstance(v, dict) and len(v) > JSON_CHUNK:
            items = list(v.items())
            out.append(z.compress(b"{"))
            for i in range(0, len(items), JSON_CHUNK):
                out.append(z.compress((b"," if i else b"") + enc(dict(items[i:i + JSON_CHUNK]))[1:-1].encode()))
            out.append(z.compress(b"}"))
        else:
            out.append(z.compress(enc(v).encode()))
    out.append(z.compress(b"}"))
    out.append(z.flush())
    return b"".join(out)


class _RowCache:
    """Decoded copies of large rows that are read far more often than written: repository extracts and graph versions (a worker running
    a burst of analyses reads the same 500 extracts for every job). Each use is validated against the row's current version (PostgreSQL
    xmin) in the caller's tenant-bound transaction, so a rewritten row (a full rescan, a rebuilt graph) is never served stale, and an entry
    is only ever filled from a row-level-security-checked read of the same tenant, whose id is part of the key. Entries are kept serialized,
    so every reader gets new objects it may change freely. Bounded by TIA_CACHE_MB (default 256; 0 turns it off); least recently used goes."""

    def __init__(self, max_bytes: int):
        self.max, self.used, self._d, self._lock = max_bytes, 0, OrderedDict(), threading.Lock()

    def get(self, key, version):
        if self.max <= 0:
            return None
        with self._lock:
            e = self._d.get(key)
            if e is None or e[0] != version:
                return None
            self._d.move_to_end(key)
            blob = e[1]
        return pickle.loads(blob)

    def put(self, key, version, obj, size_hint: Optional[int] = None):
        """size_hint: the row's size as stored (its JSON): a row too large to keep is not even serialized (a very large repository's graph
        is gigabytes as Python objects; pickling it to find that out once ran a server out of memory)."""
        if self.max <= 0 or (size_hint is not None and size_hint > self.max // 4):
            return
        blob = pickle.dumps(obj, protocol=pickle.HIGHEST_PROTOCOL)
        if len(blob) > self.max // 4:
            return
        with self._lock:
            old = self._d.pop(key, None)
            if old:
                self.used -= len(old[1])
            self._d[key] = (version, blob)
            self.used += len(blob)
            while self.used > self.max and self._d:
                _, (_, b) = self._d.popitem(last=False)
                self.used -= len(b)

    def clear(self):
        with self._lock:
            self._d.clear()
            self.used = 0


def _cache_bytes(var: str = "TIA_CACHE_MB") -> int:
    try:
        return max(0, int(os.environ.get(var, "256"))) * 1024 * 1024
    except ValueError:
        return 256 * 1024 * 1024


ROW_CACHE = _RowCache(_cache_bytes())
# per-file facts, validated per row the same way (TIA_FILE_CACHE_MB, default 256; 0 turns it off)
FILE_CACHE = _RowCache(_cache_bytes("TIA_FILE_CACHE_MB"))
KEYS_PER_QUERY = 5000                     # a repository of 100,000 files asks for its file cards in queries of this many keys


class Store:
    def __init__(self, db: Database, tenant_id: str, audit_key: Optional[bytes] = None):
        self.db = db
        self.tenant_id = str(tenant_id)
        self.audit_key = audit_key

    # ---- evidence cache (incremental analysis: unchanged revisions are not re-parsed) -----------------
    @staticmethod
    def _key(repo: str, commit: str, version: str, strip: tuple = (), exclude: tuple = ()) -> str:
        """An extract depends on the gateway prefixes and exclude globs it was made with: a different configuration is a different cache entry."""
        return (f"{repo}@{commit}#{version}" + (f"|strip={','.join(strip)}" if strip else "")
                + (f"|excl={','.join(exclude)}" if exclude else ""))

    def _cached_row(self, table: str, key: str, kind: str):
        """The `data` of one row by key, through ROW_CACHE: a version check costs one small query; the large JSON is transferred and decoded
        only when this process has not seen this version of the row."""
        ck = (self.tenant_id, kind, key)
        with self.db.tx(self.tenant_id) as c:
            v = c.execute(f"select xmin::text from {table} where {'key' if table == 'extractions' else 'id'} = %s", (key,)).fetchone()
            if not v:
                return None
            hit = ROW_CACHE.get(ck, v[0])
            if hit is not None:
                return hit
            r = c.execute(f"select data, xmin::text from {table} where {'key' if table == 'extractions' else 'id'} = %s", (key,)).fetchone()
        if not r:
            return None
        ROW_CACHE.put(ck, r[1], r[0])
        return r[0]

    def get_extract(self, repo: str, commit: str, version: str, strip: tuple = (), exclude: tuple = ()) -> Optional[RepoExtract]:
        d = self._cached_big("extractions", "key", self._key(repo, commit, version, tuple(strip), tuple(exclude)), "extract")
        return RepoExtract.from_dict(d) if d else None

    def has_extract(self, repo: str, commit: str, version: str, strip: tuple = (), exclude: tuple = ()) -> bool:
        """Whether the repository extract exists (without reading it: a very large repository's extract is gigabytes as objects)."""
        with self.db.tx(self.tenant_id) as c:
            return c.execute("select 1 from extractions where key = %s",
                             (self._key(repo, commit, version, tuple(strip), tuple(exclude)),)).fetchone() is not None

    EXTRACT_COMPRESS_FUNCTIONS = 5_000

    def put_extract(self, ex: RepoExtract):
        """A repository extract of more than EXTRACT_COMPRESS_FUNCTIONS functions is stored compressed (see put_graph)."""
        jdata, blob = self._packed(ex.to_dict(), len(ex.functions) > self.EXTRACT_COMPRESS_FUNCTIONS)
        with self.db.tx(self.tenant_id) as c:
            c.execute("insert into extractions (tenant_id, key, data, blob) values (%s, %s, %s, %s) "
                      "on conflict (tenant_id, key) do update set data = excluded.data, blob = excluded.blob",
                      (self.tenant_id, self._key(ex.repo, ex.commit, ex.extractor_version, tuple(ex.strip_prefixes),
                                                 tuple(ex.exclude_patterns or ())), jdata, blob))

    # ---- commit cards and change records (CARDS-AND-PR-TESTING-PLAN 1.1, 1.4): what an analysis needs about a commit, without its code ----
    def put_commit_card(self, card: dict):
        """card: {repo, commit, parents, committed_at (epoch seconds or None), subject, issue_keys, tree, config, source}. A second scan of the
        same commit replaces the card (the tree and the fingerprints are the same; the configuration reads follow the newest extract)."""
        ts = datetime.fromtimestamp(card["committed_at"], timezone.utc) if card.get("committed_at") else None
        with self.db.tx(self.tenant_id) as c:
            c.execute("insert into commit_cards (tenant_id, repo, commit, parents, committed_at, subject, issue_keys, tree, config, source) "
                      "values (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s) on conflict (tenant_id, repo, commit) do update set "
                      "parents = excluded.parents, committed_at = excluded.committed_at, subject = excluded.subject, "
                      "issue_keys = excluded.issue_keys, tree = excluded.tree, config = coalesce(excluded.config, commit_cards.config), "
                      "source = excluded.source",
                      (self.tenant_id, card["repo"], card["commit"], Jsonb(list(card.get("parents") or [])), ts,
                       (card.get("subject") or "")[:200] or None, Jsonb(sorted(set(card.get("issue_keys") or []))), Jsonb(card["tree"]),
                       Jsonb(card["config"]) if card.get("config") is not None else None, card.get("source") or "temporary"))

    def get_commit_card(self, repo: str, commit: str) -> Optional[dict]:
        with self.db.tx(self.tenant_id) as c:
            r = c.execute("select commit, parents, extract(epoch from committed_at), subject, issue_keys, tree, config, source, created_at "
                          "from commit_cards where repo = %s and commit = %s", (repo, commit)).fetchone()
        if not r:
            return None
        return {"repo": repo, "commit": r[0], "parents": r[1], "committed_at": float(r[2]) if r[2] is not None else None,
                "subject": r[3], "issue_keys": r[4], "tree": r[5], "config": r[6], "source": r[7], "created_at": r[8].isoformat()}

    def has_commit_card(self, repo: str, commit: str) -> bool:
        with self.db.tx(self.tenant_id) as c:
            return c.execute("select 1 from commit_cards where repo = %s and commit = %s", (repo, commit)).fetchone() is not None

    def commit_cards(self, repo: str, limit: int = 50) -> list:
        """The repository's commit cards, newest scan first, without their file lists (the upload history, the revisions to compare)."""
        with self.db.tx(self.tenant_id) as c:
            rows = c.execute("select commit, parents, extract(epoch from committed_at), subject, source, created_at, "
                             "(select count(*) from jsonb_object_keys(tree)) from commit_cards where repo = %s order by created_at desc, commit limit %s",
                             (repo, int(limit))).fetchall()
        return [{"commit": r[0], "parents": r[1], "committed_at": float(r[2]) if r[2] is not None else None, "subject": r[3],
                 "source": r[4], "scanned_at": r[5].isoformat(), "files": r[6]} for r in rows]

    def put_change_record(self, repo: str, base: str, head: str, commits: list):
        with self.db.tx(self.tenant_id) as c:
            c.execute("insert into change_records (tenant_id, repo, base, head, commits) values (%s, %s, %s, %s, %s) "
                      "on conflict (tenant_id, repo, base, head) do update set commits = excluded.commits",
                      (self.tenant_id, repo, base, head, Jsonb(commits)))

    def get_change_record(self, repo: str, base: str, head: str) -> Optional[list]:
        with self.db.tx(self.tenant_id) as c:
            r = c.execute("select commits from change_records where repo = %s and base = %s and head = %s", (repo, base, head)).fetchone()
        return r[0] if r else None

    def get_file_cards(self, keys: list) -> dict:
        """Raw per-file cards that are not facts (a file's configuration reads, a configuration file's fingerprints), by key."""
        if not keys:
            return {}
        out: dict = {}
        keys = list(keys)
        with self.db.tx(self.tenant_id) as c:
            for i in range(0, len(keys), KEYS_PER_QUERY):
                out.update(c.execute("select key, data from file_extracts where key = any(%s)", (keys[i:i + KEYS_PER_QUERY],)).fetchall())
        return out

    def held_file_cards(self, keys: list) -> set:
        """Which of these file-card keys are held (names only: a Code Scanner asking about 50,000 files gets no card data back)."""
        out: set = set()
        keys = list(keys)
        with self.db.tx(self.tenant_id) as c:
            for i in range(0, len(keys), KEYS_PER_QUERY):
                out.update(k for (k,) in c.execute("select key from file_extracts where key = any(%s)", (keys[i:i + KEYS_PER_QUERY],)))
        return out

    def put_file_cards(self, items: dict):
        if not items:
            return
        with self.db.tx(self.tenant_id) as c:
            c.cursor().executemany("insert into file_extracts (tenant_id, key, data) values (%s, %s, %s) on conflict (tenant_id, key) "
                                   "do update set data = excluded.data", [(self.tenant_id, k, Jsonb(d)) for k, d in items.items()])

    def card_counts(self, repo: Optional[str] = None) -> dict:
        """How many cards are kept (Administration > Scans, the repository card)."""
        with self.db.tx(self.tenant_id) as c:
            if repo:
                cc = c.execute("select count(*) from commit_cards where repo = %s", (repo,)).fetchone()[0]
                fc = c.execute("select count(*) from file_extracts where key like %s", (repo.replace("%", r"\%").replace("_", r"\_") + "|%",)).fetchone()[0]
            else:
                cc = c.execute("select count(*) from commit_cards").fetchone()[0]
                fc = c.execute("select count(*) from file_extracts").fetchone()[0]
        return {"commit_cards": cc, "file_cards": fc}

    def delete_cards(self, repo: str):
        """Every card of a repository (it is removed): commit cards, change records, file cards and repository extracts."""
        like = repo.replace("%", r"\%").replace("_", r"\_")
        with self.db.tx(self.tenant_id) as c:
            for t in ("commit_cards", "change_records"):
                c.execute(f"delete from {t} where repo = %s", (repo,))
            c.execute("delete from file_extracts where key like %s", (like + "|%",))
            c.execute("delete from extractions where key like %s", (like + "@%",))

    # ---- scan records (3.4): one row per scan; metadata only ------------------------------------------------------
    def start_scan_record(self, repo: str, trigger: str, mode: str, commit: Optional[str] = None, pull_request: Optional[int] = None,
                          job_id: Optional[str] = None) -> str:
        with self.db.tx(self.tenant_id) as c:
            return str(c.execute("insert into scan_records (tenant_id, repo, commit, trigger, mode, pull_request, job_id) "
                                 "values (%s, %s, %s, %s, %s, %s, %s) returning id",
                                 (self.tenant_id, repo, commit, trigger, mode, pull_request, job_id)).fetchone()[0])

    INTERRUPTED = ("interrupted: the worker stopped during this scan (a crash, a restart or a deploy); a later attempt of the same job "
                   "continued from the batches it had saved")

    def close_interrupted_scans(self, job_id: Optional[str] = None, keep: Optional[str] = None, stale_hours: float = 12) -> int:
        """Scan records left "running" by a worker that died. job_id: those of this job (its new attempt is starting; keep is the new
        attempt's record). Without job_id: every running record whose job is not running any more, and every running record without a job
        (a scan inside a request) older than stale_hours. They become failed, naming the stage they were in. -> how many were closed."""
        with self.db.tx(self.tenant_id) as c:
            if job_id:
                rows = c.execute("select id, stages from scan_records where outcome = 'running' and job_id = %s and id <> %s",
                                 (job_id, keep or "00000000-0000-0000-0000-000000000000")).fetchall()
            else:
                rows = c.execute("select s.id, s.stages from scan_records s where s.outcome = 'running' and ("
                                 " (s.job_id is not null and not exists (select 1 from jobs j where j.id = s.job_id and j.status = 'running'))"
                                 " or (s.job_id is null and s.started_at < now() - make_interval(hours => %s)))", (stale_hours,)).fetchall()
            for sid, stages in rows:
                stage = next((x.get("name") for x in (stages or []) if x.get("state") == "running"), None)
                st = [dict(x, state="failed", note="interrupted") if x.get("state") == "running" else x for x in (stages or [])]
                c.execute("update scan_records set outcome = 'failed', finished_at = now(), failed_stage = %s, error = %s, stages = %s "
                          "where id = %s and outcome = 'running'", (stage, self.INTERRUPTED, Jsonb(st), sid))
        return len(rows)

    def update_scan_record(self, scan_id: str, **f):
        cols = {k: v for k, v in f.items() if k in ("commit", "stages", "files", "cards", "code_deleted_at", "deletion_verified", "outcome",
                                                    "failed_stage", "error", "finished_at")}
        if not cols:
            return
        sets, vals = [], []
        for k, v in cols.items():
            if k in ("code_deleted_at", "finished_at") and v == "now":
                sets.append(f"{k} = now()")
                continue
            sets.append(f"{k} = %s")
            vals.append(Jsonb(v) if k in ("stages", "files", "cards") else v)
        with self.db.tx(self.tenant_id) as c:
            c.execute(f"update scan_records set {', '.join(sets)} where id = %s", (*vals, scan_id))

    def _scan_row(self, r) -> dict:
        return {"id": str(r[0]), "repo": r[1], "commit": r[2], "trigger": r[3], "mode": r[4], "pull_request": r[5],
                "job_id": str(r[6]) if r[6] else None, "started_at": r[7].isoformat(), "finished_at": r[8].isoformat() if r[8] else None,
                "stages": r[9], "files": r[10], "cards": r[11], "code_deleted_at": r[12].isoformat() if r[12] else None,
                "deletion_verified": r[13], "outcome": r[14], "failed_stage": r[15], "error": r[16]}

    _SCAN_COLS = ("id, repo, commit, trigger, mode, pull_request, job_id, started_at, finished_at, stages, files, cards, code_deleted_at, "
                  "deletion_verified, outcome, failed_stage, error")

    def get_scan_record(self, scan_id: str) -> Optional[dict]:
        with self.db.tx(self.tenant_id) as c:
            try:
                r = c.execute(f"select {self._SCAN_COLS} from scan_records where id = %s::uuid", (scan_id,)).fetchone()
            except Exception:                    # noqa: BLE001 - not a uuid
                return None
        return self._scan_row(r) if r else None

    def list_scan_records(self, repo: Optional[str] = None, limit: int = 50, outcome: Optional[str] = None) -> list:
        q, args = f"select {self._SCAN_COLS} from scan_records where true", []
        if repo:
            q += " and repo = %s"
            args.append(repo)
        if outcome:
            q += " and outcome = %s"
            args.append(outcome)
        q += " order by started_at desc limit %s"
        args.append(int(limit))
        with self.db.tx(self.tenant_id) as c:
            return [self._scan_row(r) for r in c.execute(q, args).fetchall()]

    # ---- pull requests (4.2) ---------------------------------------------------------------------------------------
    def upsert_pull_request(self, repo: str, number: int, **f) -> dict:
        """Record a pull-request event. A new head moves latest_analysis to previous_analysis only when an analysis id is given."""
        cur = self.get_pull_request(repo, number)
        row = dict(cur or {"repo": repo, "number": int(number), "state": "open"})
        for k in ("title", "state", "head_commit", "target_branch", "branch", "merge_commit", "draft"):
            if f.get(k) is not None:
                row[k] = f[k]
        if f.get("latest_analysis") and f["latest_analysis"] != row.get("latest_analysis"):
            row["previous_analysis"] = row.get("latest_analysis")
            row["latest_analysis"] = f["latest_analysis"]
        with self.db.tx(self.tenant_id) as c:
            c.execute("insert into pull_requests (tenant_id, repo, number, title, state, head_commit, target_branch, branch, latest_analysis, "
                      "previous_analysis, merge_commit, draft) values (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) "
                      "on conflict (tenant_id, repo, number) do update set "
                      "title = excluded.title, state = excluded.state, head_commit = excluded.head_commit, target_branch = excluded.target_branch, "
                      "branch = excluded.branch, latest_analysis = excluded.latest_analysis, previous_analysis = excluded.previous_analysis, "
                      "merge_commit = excluded.merge_commit, draft = excluded.draft, last_event_at = now()",
                      (self.tenant_id, repo, int(number), (row.get("title") or "")[:300] or None, row["state"], row.get("head_commit"),
                       row.get("target_branch"), row.get("branch"), row.get("latest_analysis"), row.get("previous_analysis"),
                       row.get("merge_commit"), bool(row.get("draft"))))
        return self.get_pull_request(repo, number)

    def get_pull_request(self, repo: str, number: int) -> Optional[dict]:
        with self.db.tx(self.tenant_id) as c:
            r = c.execute(f"select {self.PR_COLS} from pull_requests where repo = %s and number = %s", (repo, int(number))).fetchone()
        return self._pr_row(r) if r else None

    PR_COLS = ("repo, number, title, state, head_commit, target_branch, branch, last_event_at, latest_analysis, previous_analysis, created_at, "
               "merge_commit, draft, analysis_status, analysis_failure, overlay_seq, overlay_written_at, overlay_error")

    @staticmethod
    def _pr_row(r) -> dict:
        return {"repo": r[0], "number": r[1], "title": r[2], "state": r[3], "head_commit": r[4], "target_branch": r[5], "branch": r[6],
                "last_event_at": r[7].isoformat(), "latest_analysis": r[8], "previous_analysis": r[9], "created_at": r[10].isoformat(),
                "merge_commit": r[11], "draft": bool(r[12]), "analysis_status": r[13], "analysis_failure": r[14],
                "overlay": {"seq": r[15], "written_at": r[16].isoformat() if r[16] else None, "error": r[17]}}

    def delete_pull_request(self, repo: str, number: int) -> bool:
        """Remove a pull request record that turned out not to be one (an issue's number asked about, a pull request the host no longer
        has and TIA never analysed)."""
        with self.db.tx(self.tenant_id) as c:
            return c.execute("delete from pull_requests where repo = %s and number = %s", (repo, int(number))).rowcount > 0

    def set_pull_request_graph(self, repo: str, number: int, analysis_status: Optional[str] = None, failure: Optional[str] = None,
                               overlay_seq: Optional[int] = None, overlay_written: bool = False, overlay_error: Optional[str] = None) -> None:
        """The newest analysis attempt's state and the overlay's state in the graph store (docs/plans/RETRIEVER-PLAN.md 5.6)."""
        sets, args = [], []
        if analysis_status:
            sets += ["analysis_status = %s", "analysis_failure = %s"]
            args += [analysis_status, (failure or None) if analysis_status == "failed" else None]
        if overlay_seq is not None:
            sets.append("overlay_seq = %s")
            args.append(int(overlay_seq))
        if overlay_written:
            sets += ["overlay_written_at = now()", "overlay_error = null"]
        if overlay_error:
            sets.append("overlay_error = %s")
            args.append(overlay_error[:300])
        if not sets:
            return
        with self.db.tx(self.tenant_id) as c:
            c.execute(f"update pull_requests set {', '.join(sets)} where repo = %s and number = %s", (*args, repo, int(number)))

    def list_pull_requests(self, state: Optional[str] = None, repo: Optional[str] = None, limit: int = 200) -> list:
        q, args = (f"select {self.PR_COLS} from pull_requests where true"), []
        if state:
            q += " and state = %s"
            args.append(state)
        if repo:
            q += " and repo = %s"
            args.append(repo)
        q += " order by last_event_at desc limit %s"
        args.append(int(limit))
        with self.db.tx(self.tenant_id) as c:
            return [self._pr_row(r) for r in c.execute(q, args).fetchall()]

    def prune_cards(self, keep_heads: int = 20, keep_commits: Optional[dict] = None) -> dict:
        """Card clean-up (2.10): per repository keep the newest `keep_heads` commit cards and every commit in keep_commits[repo] (open pull
        requests, analyses within retention); then drop the file cards no remaining commit card refers to. Returns what was removed."""
        keep_commits = keep_commits or {}
        with self.db.tx(self.tenant_id) as c:
            rows = c.execute("select repo, commit, row_number() over (partition by repo order by created_at desc) from commit_cards").fetchall()
            drop = [(r[0], r[1]) for r in rows if r[2] > keep_heads and r[1] not in set(keep_commits.get(r[0], ()))]
            for repo, commit in drop:
                c.execute("delete from commit_cards where repo = %s and commit = %s", (repo, commit))
            carded = {}
            for repo, t in c.execute("select repo, tree from commit_cards").fetchall():
                carded.setdefault(repo, set()).update((t or {}).values())
            import re as _re
            gone = []
            for (k,) in c.execute("select key from file_extracts").fetchall():
                m = _re.search(r"\|([0-9a-f]{40})\|", k)
                repo = k.split("|", 1)[0]
                if m and repo in carded and m.group(1) not in carded[repo]:      # only repositories that have commit cards are pruned
                    gone.append(k)
            for k in gone:
                c.execute("delete from file_extracts where key = %s", (k,))
        return {"commit_cards": len(drop), "file_cards": len(gone)}

    # ---- tenant configuration (versioned, insert-only) -------------------------------------------------------------
    def effective_config(self):
        with self.db.tx(self.tenant_id) as c:
            return tenantconfig.latest(c, self.tenant_id)

    def put_config(self, raw: dict, comment=None, actor=None, expected_version: Optional[int] = None, conn=None) -> dict:
        """A new configuration version. expected_version: refuse (tenantconfig.ConfigConflict) when someone saved since; conn: write in
        the caller's open transaction."""
        if conn is not None:
            return tenantconfig.put_version(conn, self.tenant_id, raw, comment, actor, expected_version)
        with self.db.tx(self.tenant_id) as c:
            return tenantconfig.put_version(c, self.tenant_id, raw, comment, actor, expected_version)

    def get_config_version(self, version: int):
        with self.db.tx(self.tenant_id) as c:
            return tenantconfig.get_version(c, self.tenant_id, version)

    def list_config_versions(self, limit: int = 50) -> list:
        with self.db.tx(self.tenant_id) as c:
            return tenantconfig.list_versions(c, self.tenant_id, limit)

    def get_file_extracts(self, keys: list) -> dict:
        """Per-file facts already extracted for these (blob-identified) keys. Every commit of a repository reads all of its file cards (Apache
        Fineract: 8,600 per commit, eight seconds from the database), so they go through FILE_CACHE: one small query gives each row's
        version, and only rows this process has not seen in that version are transferred and decoded."""
        if not keys:
            return {}
        out, missing = {}, []
        keys = list(keys)
        with self.db.tx(self.tenant_id) as c:
            if FILE_CACHE.max > 0:
                for i in range(0, len(keys), KEYS_PER_QUERY):
                    for k, v in c.execute("select key, xmin::text from file_extracts where key = any(%s)",
                                          (keys[i:i + KEYS_PER_QUERY],)).fetchall():
                        hit = FILE_CACHE.get((self.tenant_id, k), v)
                        if hit is None:
                            missing.append(k)
                        else:
                            out[k] = RepoExtract.from_dict(hit)
            else:
                missing = keys
            for i in range(0, len(missing), KEYS_PER_QUERY):
                for k, d, v in c.execute("select key, data, xmin::text from file_extracts where key = any(%s)",
                                         (missing[i:i + KEYS_PER_QUERY],)).fetchall():
                    FILE_CACHE.put((self.tenant_id, k), v, d)
                    out[k] = RepoExtract.from_dict(d)
        return out

    def put_file_extracts(self, items: dict, overwrite: bool = False):
        """Save file facts (one batch of a scan: one transaction, one round trip)."""
        if not items:
            return
        action = "do update set data = excluded.data" if overwrite else "do nothing"
        with self.db.tx(self.tenant_id) as c:
            c.cursor().executemany("insert into file_extracts (tenant_id, key, data) values (%s, %s, %s) "
                                   f"on conflict (tenant_id, key) {action}",
                                   [(self.tenant_id, k, Jsonb(ex.to_dict())) for k, ex in items.items()])

    # ---- persisted graph versions (immutable) and the current head --------------------------------------------
    def _cached_big(self, table: str, keycol: str, key: str, kind: str):
        """Like _cached_row, for a table whose large rows are stored compressed in `blob` (graph_versions, extractions)."""
        ck = (self.tenant_id, kind, key)
        with self.db.tx(self.tenant_id) as c:
            v = c.execute(f"select xmin::text from {table} where {keycol} = %s", (key,)).fetchone()
            if not v:
                return None
            hit = ROW_CACHE.get(ck, v[0])
            if hit is not None:
                return hit
            r = c.execute(f"select data, blob, xmin::text from {table} where {keycol} = %s", (key,)).fetchone()
        if not r:
            return None
        if r[1] is None:
            data, size = r[0], None
        else:
            raw = zlib.decompress(bytes(r[1]))
            size = len(raw)
            r = (None, None, r[2])                                      # the compressed bytes can go
            data = json.loads(raw, object_hook=_interner())
            del raw
        ROW_CACHE.put(ck, r[2], data, size_hint=size)
        return data

    @staticmethod
    def _packed(data: dict, big: bool):
        """(the jsonb value, the compressed bytes or None): a big document is stored compressed, with a marker in the jsonb column."""
        if not big:
            return Jsonb(data), None
        return Jsonb({"compressed": True}), compressed_json(data)

    def get_graph(self, graph_id: str) -> Optional[dict]:
        """The persisted graph, through ROW_CACHE; a large one is stored compressed (see put_graph)."""
        return self._cached_big("graph_versions", "id", graph_id, "graph")

    GRAPH_COMPRESS_EDGES = 20_000

    def put_graph(self, graph_id: str, inputs: dict, stats: dict, data: dict, overwrite: bool = False):
        """A graph of more than GRAPH_COMPRESS_EDGES edges is stored as compressed JSON bytes (a 250,000-edge graph as JSONB took over a
        minute to write); a smaller one as JSONB."""
        jdata, blob = self._packed(data, len(data.get("edges") or ()) > self.GRAPH_COMPRESS_EDGES)
        action = "do update set stats = excluded.stats, data = excluded.data, blob = excluded.blob" if overwrite else "do nothing"
        with self.db.tx(self.tenant_id) as c:
            c.execute("insert into graph_versions (tenant_id, id, inputs, stats, data, blob) values (%s, %s, %s, %s, %s, %s) "
                      f"on conflict (tenant_id, id) {action}",
                      (self.tenant_id, graph_id, Jsonb(inputs), Jsonb(stats), jdata, blob))

    def list_graphs(self, limit: int = 50) -> list:
        with self.db.tx(self.tenant_id) as c:
            rows = c.execute("select id, created_at, inputs, stats from graph_versions order by created_at desc, id limit %s",
                             (limit,)).fetchall()
        return [{"id": i, "created_at": t.isoformat(), "inputs": inp, "stats": st} for i, t, inp, st in rows]

    def get_head(self, scope: str) -> Optional[dict]:
        with self.db.tx(self.tenant_id) as c:
            r = c.execute("select graph_id, previous_id, updated_at from graph_heads where scope = %s", (scope,)).fetchone()
        return {"graph_id": r[0], "previous_id": r[1], "updated_at": r[2].isoformat()} if r else None

    def set_head(self, scope: str, graph_id: str) -> bool:
        """Point the scope at a graph version; returns True if the head moved."""
        with self.db.tx(self.tenant_id) as c:
            cur = c.execute("select graph_id from graph_heads where scope = %s for update", (scope,)).fetchone()
            if cur and cur[0] == graph_id:
                return False
            c.execute("insert into graph_heads (tenant_id, scope, graph_id, previous_id) values (%s, %s, %s, %s) "
                      "on conflict (tenant_id, scope) do update set graph_id = excluded.graph_id, "
                      "previous_id = graph_heads.graph_id, updated_at = now()",
                      (self.tenant_id, scope, graph_id, cur[0] if cur else None))
        return True

    # ---- relationship history ---------------------------------------------------------------------------------
    def list_relationships(self, state: Optional[str] = None) -> list:
        with self.db.tx(self.tenant_id) as c:
            if state:
                rows = c.execute("select data from relationships where state = %s order by key", (state,)).fetchall()
            else:
                rows = c.execute("select data from relationships order by key").fetchall()
        return [r[0] for r in rows]

    def put_relationships(self, items: list):
        if not items:
            return
        with self.db.tx(self.tenant_id) as c:
            for d in items:
                c.execute("insert into relationships (tenant_id, key, state, data) values (%s, %s, %s, %s) "
                          "on conflict (tenant_id, key) do update set state = excluded.state, data = excluded.data, "
                          "updated_at = now()", (self.tenant_id, d["key"], d["state"], Jsonb(d)))

    def delete_relationships(self, keys: list):
        if keys:
            with self.db.tx(self.tenant_id) as c:
                c.execute("delete from relationships where key = any(%s)", (list(keys),))

    # ---- evidence snapshots (immutable) -------------------------------------------------------------------------
    def put_snapshot(self, snapshot_id: str, data: dict):
        with self.db.tx(self.tenant_id) as c:
            c.execute("insert into evidence_snapshots (tenant_id, id, data) values (%s, %s, %s) "
                      "on conflict (tenant_id, id) do nothing", (self.tenant_id, snapshot_id, Jsonb(data)))

    def get_snapshot(self, snapshot_id: str) -> Optional[dict]:
        with self.db.tx(self.tenant_id) as c:
            r = c.execute("select data, created_at from evidence_snapshots where id = %s", (snapshot_id,)).fetchone()
        return {**r[0], "created_at": r[1].isoformat()} if r else None

    # ---- immutable analysis results ------------------------------------------------------------------------
    def put_analysis(self, report: dict):
        with self.db.tx(self.tenant_id) as c:
            c.execute("insert into analyses (tenant_id, id, data) values (%s, %s, %s) "
                      "on conflict (tenant_id, id) do update set data = excluded.data, created_at = now()",
                      (self.tenant_id, report["analysis_id"], Jsonb(report)))

    def find_analyses(self, repository: str, pull_request: Optional[int] = None, revision: Optional[str] = None, limit: int = 1) -> list[dict]:
        """The newest reports of a repository, optionally of one pull request or one proposed revision (a full sha or a prefix of 7+)."""
        with self.db.tx(self.tenant_id) as c:
            rows = c.execute(
                "select data from analyses where tenant_id = %s and data->'change'->>'repository' = %s "
                "and (%s::int is null or (data->'change'->>'pull_request')::int = %s::int) "
                "and (%s::text is null or data->'change'->>'proposed_revision' like %s) order by created_at desc limit %s",
                (self.tenant_id, repository, pull_request, pull_request, revision, (revision or "") + "%", limit)).fetchall()
        return [r[0] for r in rows]

    def find_by_issue_key(self, key: str, limit: int = 20) -> list[dict]:
        """The newest reports whose change names this issue key (commit messages, pull request title or branch; change.issue_keys)."""
        with self.db.tx(self.tenant_id) as c:
            rows = c.execute("select data from analyses where data->'change'->'issue_keys' ? %s order by created_at desc limit %s",
                             (key, limit)).fetchall()
        return [r[0] for r in rows]

    def recent_issue_keys(self, days: int = 30, limit: int = 2000) -> dict:
        """Issue keys the changes of the last `days` named: {key: [{"analysis_id", "repo", "service"}]}, newest first."""
        with self.db.tx(self.tenant_id) as c:
            rows = c.execute("select id, data->'change'->>'repository', data->'change'->>'service', data->'change'->'issue_keys' from analyses "
                             "where created_at >= now() - make_interval(days => %s) and jsonb_typeof(data->'change'->'issue_keys') = 'array' "
                             "order by created_at desc limit %s", (days, limit)).fetchall()
        out: dict = {}
        for aid, repo, service, keys in rows:
            for k in keys or []:
                lst = out.setdefault(str(k), [])
                if len(lst) < 10:
                    lst.append({"analysis_id": aid, "repo": repo, "service": service})
        return out

    def recent_services(self, days: int = 7, limit: int = 2000) -> set:
        """Services a change touched in the last `days` (review items about them come first)."""
        with self.db.tx(self.tenant_id) as c:
            rows = c.execute("select distinct data->'change'->>'service' from analyses where created_at >= now() - make_interval(days => %s) "
                             "limit %s", (days, limit)).fetchall()
        return {r[0] for r in rows if r[0]}

    def list_analyses(self, since: Optional[str] = None, until: Optional[str] = None, limit: int = 20000) -> list[dict]:
        """Stored reports in a period, oldest first (trends, calibration)."""
        where, args = [], []
        if since:
            where.append("created_at >= %s")
            args.append(since)
        if until:
            where.append("created_at < %s")
            args.append(until)
        with self.db.tx(self.tenant_id) as c:
            rows = c.execute("select data from analyses" + (" where " + " and ".join(where) if where else "") + " order by created_at limit %s",
                             (*args, limit)).fetchall()
        return [r[0] for r in rows]

    def get_analysis(self, analysis_id: str) -> Optional[dict]:
        with self.db.tx(self.tenant_id) as c:
            r = c.execute("select data from analyses where id = %s", (analysis_id,)).fetchone()
        return r[0] if r else None

    # ---- repository registry -----------------------------------------------------------------------------
    def put_repo(self, repo):
        with self.db.tx(self.tenant_id) as c:
            c.execute("insert into repositories (tenant_id, name, data) values (%s, %s, %s) "
                      "on conflict (tenant_id, name) do update set data = excluded.data",
                      (self.tenant_id, repo.name, Jsonb(repo.public())))

    def get_repo(self, name: str):
        from .repos import Repo
        with self.db.tx(self.tenant_id) as c:
            r = c.execute("select data from repositories where name = %s", (name,)).fetchone()
        return Repo(**r[0]) if r else None

    def list_repos(self) -> list:
        from .repos import Repo
        with self.db.tx(self.tenant_id) as c:
            rows = c.execute("select data from repositories order by name").fetchall()
        return [Repo(**r[0]) for r in rows]

    # ---- Ask TIA conversations (CONSUMER-VALUE-PLAN A.2): every query filters on the principal who started it -------------------------
    def chat_prune(self, days: int) -> int:
        with self.db.tx(self.tenant_id) as c:
            return c.execute("delete from chat_conversations where updated_at < now() - make_interval(days => %s)", (int(days),)).rowcount

    def chat_new(self, cid: str, principal: str, title: str) -> None:
        with self.db.tx(self.tenant_id) as c:
            c.execute("insert into chat_conversations (tenant_id, id, principal, title) values (%s, %s, %s, %s)",
                      (self.tenant_id, cid, principal, title[:120]))

    def chat_get(self, cid: str, principal: str) -> Optional[dict]:
        with self.db.tx(self.tenant_id) as c:
            r = c.execute("select id, title, created_at, updated_at from chat_conversations where id = %s and principal = %s",
                          (cid, principal)).fetchone()
            if not r:
                return None
            n = c.execute("select count(*) from chat_turns where conversation_id = %s", (cid,)).fetchone()[0]
        return {"id": str(r[0]), "title": r[1], "created_at": r[2].isoformat(), "updated_at": r[3].isoformat(), "turns": n}

    def chat_list(self, principal: str, limit: int = 50) -> list:
        with self.db.tx(self.tenant_id) as c:
            rows = c.execute("select c.id, c.title, c.created_at, c.updated_at, (select count(*) from chat_turns t where t.tenant_id = c.tenant_id "
                             "and t.conversation_id = c.id) from chat_conversations c where c.principal = %s order by c.updated_at desc limit %s",
                             (principal, limit)).fetchall()
        return [{"id": str(r[0]), "title": r[1], "created_at": r[2].isoformat(), "updated_at": r[3].isoformat(), "turns": r[4]} for r in rows]

    def chat_delete(self, cid: str, principal: str) -> bool:
        with self.db.tx(self.tenant_id) as c:
            return bool(c.execute("delete from chat_conversations where id = %s and principal = %s returning 1", (cid, principal)).fetchone())

    def chat_turn(self, cid: str, seq: Optional[int] = None) -> Optional[dict]:
        """One turn (the newest when seq is None) of a conversation the caller already proved to own (chat_get)."""
        with self.db.tx(self.tenant_id) as c:
            r = c.execute("select seq, question, status, intent, context, graph_version, rows, rows_total, answer, created_at from chat_turns "
                          "where conversation_id = %s and (%s::int is null or seq = %s) order by seq desc limit 1", (cid, seq, seq)).fetchone()
        return None if not r else {"seq": r[0], "question": r[1], "status": r[2], "intent": r[3], "context": r[4], "graph_version": r[5],
                                   "rows": r[6] or [], "rows_total": r[7], "answer": r[8], "created_at": r[9].isoformat()}

    def chat_turns(self, cid: str) -> list:
        with self.db.tx(self.tenant_id) as c:
            rows = c.execute("select seq, question, answer, created_at from chat_turns where conversation_id = %s order by seq", (cid,)).fetchall()
        return [{"seq": r[0], "question": r[1], "answer": r[2], "created_at": r[3].isoformat()} for r in rows]

    def chat_add_turn(self, cid: str, question: str, answer: dict, rows: list, context: Optional[dict]) -> int:
        with self.db.tx(self.tenant_id) as c:
            seq = c.execute("select coalesce(max(seq), 0) + 1 from chat_turns where conversation_id = %s", (cid,)).fetchone()[0]
            c.execute("insert into chat_turns (tenant_id, conversation_id, seq, question, status, intent, context, graph_version, rows, rows_total, "
                      "answer) values (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
                      (self.tenant_id, cid, seq, question, answer.get("status") or "ok", Jsonb(answer.get("intent")), Jsonb(context),
                       answer.get("graph_version"), Jsonb(rows), answer.get("answers_total") or len(rows), Jsonb(answer)))
            c.execute("update chat_conversations set updated_at = now() where id = %s", (cid,))
        return seq

    def chat_unread(self, words: list) -> None:
        """Count words that matched nothing in the code (never the question itself)."""
        with self.db.tx(self.tenant_id) as c:
            for w in sorted({str(x).lower()[:40] for x in words if x})[:10]:
                c.execute("insert into chat_unread_words (tenant_id, word) values (%s, %s) on conflict (tenant_id, word) do update "
                          "set asked = chat_unread_words.asked + 1, last_seen = now()", (self.tenant_id, w))

    def chat_unread_list(self, limit: int = 100) -> list:
        with self.db.tx(self.tenant_id) as c:
            rows = c.execute("select word, asked, last_seen from chat_unread_words order by asked desc, last_seen desc limit %s", (limit,)).fetchall()
        return [{"word": r[0], "asked": r[1], "last_seen": r[2].isoformat()} for r in rows]

    def chat_unread_forget(self, word: str) -> None:
        with self.db.tx(self.tenant_id) as c:
            c.execute("delete from chat_unread_words where word = %s", (word.lower(),))

    # ---- repositories seen in webhooks but not registered (CONSUMER-VALUE-PLAN C.3) ----------------------------------------------
    def discovered_seen(self, provider: str, full_name: str, clone_url: str, event: str) -> None:
        with self.db.tx(self.tenant_id) as c:
            c.execute("insert into discovered_repositories (tenant_id, provider, full_name, clone_url, last_event) values (%s, %s, %s, %s, %s) "
                      "on conflict (tenant_id, provider, full_name) do update set last_seen = now(), events = discovered_repositories.events + 1, "
                      "last_event = excluded.last_event, clone_url = excluded.clone_url",
                      (self.tenant_id, provider, full_name[:300], clone_url[:500], event[:60]))

    def discovered(self, status: Optional[str] = "new") -> list:
        with self.db.tx(self.tenant_id) as c:
            rows = c.execute("select provider, full_name, clone_url, first_seen, last_seen, events, last_event, status, decided_by, decided_at "
                             "from discovered_repositories where (%s::text is null or status = %s) order by last_seen desc limit 500",
                             (status, status)).fetchall()
        return [{"id": f"{r[0]}:{r[1]}", "provider": r[0], "full_name": r[1], "clone_url": r[2], "first_seen": r[3].isoformat(),
                 "last_seen": r[4].isoformat(), "events": r[5], "last_event": r[6], "status": r[7], "decided_by": r[8],
                 "decided_at": r[9].isoformat() if r[9] else None} for r in rows]

    def discovered_count(self) -> int:
        try:
            with self.db.tx(self.tenant_id) as c:
                return c.execute("select count(*) from discovered_repositories where status = 'new'").fetchone()[0]
        except Exception as e:
            # migration 0028 not applied yet on this database
            if "discovered_repositories" in str(e) and ("does not exist" in str(e) or "UndefinedTable" in type(e).__name__):
                return 0
            raise

    def discovered_decide(self, provider: str, full_name: str, status: str, actor: Optional[str]) -> bool:
        with self.db.tx(self.tenant_id) as c:
            r = c.execute("update discovered_repositories set status = %s, decided_by = %s, decided_at = now() "
                          "where provider = %s and full_name = %s returning 1", (status, actor, provider, full_name)).fetchone()
        return bool(r)

    def delete_repo_history(self, name: str) -> dict:
        """Analyses, scan records and pull requests of a repository (trends/admin leftovers when the registry row is gone)."""
        with self.db.tx(self.tenant_id) as c:
            n_a = c.execute("delete from analyses where tenant_id = %s and data->'change'->>'repository' = %s",
                            (self.tenant_id, name)).rowcount
            n_s = c.execute("delete from scan_records where tenant_id = %s and repo = %s", (self.tenant_id, name)).rowcount
            n_p = c.execute("delete from pull_requests where tenant_id = %s and repo = %s", (self.tenant_id, name)).rowcount
            n_k = c.execute("delete from kf_repository_scope where repo = %s", (name,)).rowcount
        return {"analyses": n_a, "scan_records": n_s, "pull_requests": n_p, "kf_scope": n_k}

    def purge_unregistered_history(self) -> dict:
        """Drop analyses/scans/PRs whose repository is no longer registered (section 5b/7 ghosts after DELETE /repositories)."""
        with self.db.tx(self.tenant_id) as c:
            known = {r[0] for r in c.execute("select name from repositories where tenant_id = %s", (self.tenant_id,)).fetchall()}
            gone_a = [r[0] for r in c.execute(
                "select distinct data->'change'->>'repository' from analyses where tenant_id = %s", (self.tenant_id,)).fetchall()
                if r[0] and r[0] not in known]
            gone_s = [r[0] for r in c.execute(
                "select distinct repo from scan_records where tenant_id = %s", (self.tenant_id,)).fetchall()
                if r[0] and r[0] not in known]
            gone_p = [r[0] for r in c.execute(
                "select distinct repo from pull_requests where tenant_id = %s", (self.tenant_id,)).fetchall()
                if r[0] and r[0] not in known]
        removed = {}
        for name in sorted(set(gone_a) | set(gone_s) | set(gone_p)):
            removed[name] = self.delete_repo_history(name)
        return {"kept_repositories": sorted(known), "purged": removed}

    def delete_repo(self, name: str):
        history = self.delete_repo_history(name)
        with self.db.tx(self.tenant_id) as c:
            c.execute("delete from repositories where name = %s", (name,))
            for t in ("repo_access", "repo_grants", "scm_permissions", "scm_sync_status"):
                c.execute(f"delete from {t} where tenant_id = %s and repo = %s", (self.tenant_id, name))
        return history

    # ---- audit: append-only, hash-chained per tenant ----------------------------------------------------------
    def audit(self, event: str, **fields):
        who = current_principal.get()
        if who is not None and who.kind != "system" and "actor" not in fields:
            fields["actor"] = who.actor                                    # who did it: the authenticated principal of the request
        fields, _ = scrub_json(fields, generic_everywhere=True)         # an audit record never carries a secret
        payload = json.dumps(fields, sort_keys=True, separators=(",", ":"), default=str)
        ts = datetime.now(timezone.utc).isoformat(timespec="microseconds")
        with self.db.tx(self.tenant_id) as c:
            c.execute("select pg_advisory_xact_lock(hashtextextended(%s, 0))", (self.tenant_id,))
            last = c.execute("select seq, hash from audit_log where tenant_id = %s order by seq desc limit 1", (self.tenant_id,)).fetchone()
            if last is None:                                               # every entry purged by retention: continue from the anchor
                last = c.execute("select seq, hash from audit_anchors where tenant_id = %s", (self.tenant_id,)).fetchone()
            seq, prev = (last[0] + 1, last[1]) if last else (1, GENESIS)
            c.execute("insert into audit_log (tenant_id, seq, ts, event, payload, prev_hash, hash) values (%s,%s,%s,%s,%s,%s,%s)",
                      (self.tenant_id, seq, ts, event, payload, prev, _chain_hash(prev, seq, ts, event, payload, self.audit_key)))

    def audit_events(self, limit: int = 100) -> list[dict]:
        with self.db.tx(self.tenant_id) as c:
            rows = c.execute("select seq, ts, event, payload from audit_log where tenant_id = %s order by seq desc limit %s", (self.tenant_id, limit)).fetchall()
        return [{"seq": s, "ts": t, "event": e, **json.loads(p)} for s, t, e, p in rows]

    def kf_repo_scopes(self) -> dict:
        """Every repository's Knowledge Fabric ingestion scope: {repo: {"scope", "nature", "verified", "set_by", "set_at"}}."""
        with self.db.tx(self.tenant_id) as c:
            rows = c.execute("select repo, scope, nature, verified, set_by, set_at from kf_repository_scope").fetchall()
        return {r[0]: {"scope": r[1] or [], "nature": r[2], "verified": r[3], "set_by": r[4], "set_at": r[5].isoformat() if r[5] else None}
                for r in rows}

    def kf_set_repo_scope(self, repo: str, scope: list, nature: str, verified: bool, actor: Optional[str]) -> dict:
        """Set (or, with an empty scope, clear) a repository's ingestion scope; audited as repository_kf_scope_changed."""
        from psycopg.types.json import Jsonb
        with self.db.tx(self.tenant_id) as c:
            before = c.execute("select scope, nature from kf_repository_scope where repo = %s", (repo,)).fetchone()
            if scope:
                c.execute("insert into kf_repository_scope (tenant_id, repo, scope, nature, verified, set_by, set_at) values "
                          "(%s, %s, %s, %s, %s, %s, now()) on conflict (tenant_id, repo) do update set scope = excluded.scope, "
                          "nature = excluded.nature, verified = excluded.verified, set_by = excluded.set_by, set_at = now()",
                          (self.tenant_id, repo, Jsonb(scope), nature, verified, (actor or "")[:64] or None))
            else:
                c.execute("delete from kf_repository_scope where repo = %s", (repo,))
        self.audit("repository_kf_scope_changed", repo=repo, scope=scope, nature=nature, verified=verified, actor=actor,
                   before=(before[0] if before else None))
        return {"repo": repo, "scope": scope, "nature": nature, "verified": verified}

    def kf_binding(self) -> dict:
        """The Knowledge Fabric customer the operator bound this tenant to (tia.tenants kf-bind): {"customer_id", "kf_tenant_id", "state"}
        with state confirmed | unconfirmed | none. Only a confirmed binding is used."""
        with self.db.tx(self.tenant_id) as c:
            r = c.execute("select customer_id, kf_tenant_id, state from tia_tenant_kf_binding()").fetchone()
        if not r or not r[0]:
            return {"customer_id": None, "kf_tenant_id": None, "state": "none"}
        return {"customer_id": r[0], "kf_tenant_id": r[1], "state": r[2] or "unconfirmed"}

    def last_audit(self, events: tuple) -> Optional[dict]:
        """The newest audit entry among these events, or None (the Knowledge Fabric status shows the last bridge failure this way)."""
        with self.db.tx(self.tenant_id) as c:
            r = c.execute("select seq, ts, event, payload from audit_log where tenant_id = %s and event = any(%s) order by seq desc limit 1",
                          (self.tenant_id, list(events))).fetchone()
        return {"seq": r[0], "at": r[1] if isinstance(r[1], str) else r[1].isoformat(), "event": r[2], **json.loads(r[3])} if r else None

    def verify_audit(self) -> dict:
        """Recompute the whole chain. ok=False names the first sequence number that does not verify."""
        with self.db.tx(self.tenant_id) as c:
            rows = c.execute("select seq, ts, event, payload, prev_hash, hash from audit_log where tenant_id = %s order by seq", (self.tenant_id,)).fetchall()
            anchor = c.execute("select seq, hash, purged_before from audit_anchors where tenant_id = %s", (self.tenant_id,)).fetchone()
        # entries removed by retention (tia.retention) leave an anchor: the chain continues from the last removed entry's hash
        prev, expect = (anchor[1], anchor[0] + 1) if anchor else (GENESIS, 1)
        for seq, ts, event, payload, ph, h in rows:
            if seq != expect or ph != prev or h != _chain_hash(prev, seq, ts, event, payload, self.audit_key):
                return {"ok": False, "entries": len(rows), "first_bad_seq": seq, "anchor": _anchor(anchor)}
            prev, expect = h, expect + 1
        return {"ok": True, "entries": len(rows), "first_bad_seq": None, "anchor": _anchor(anchor)}


def _anchor(a) -> Optional[dict]:
    return {"seq": a[0], "purged_before": a[2]} if a else None
