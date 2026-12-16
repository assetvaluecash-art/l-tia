"""Bringing a remote repository's commits into a scan workspace with as little code as possible (CARDS-AND-PR-TESTING-PLAN 2.2-2.4).

* The commits and their file lists come first (a partial fetch: `--filter=blob:none`, shallow). No file contents yet.
* The file contents a scan needs are then fetched in ONE request for exactly those blobs (`prefetch`): a push that changes three files
  downloads three files. A server without partial-clone support sends everything (the filter is ignored); nothing breaks, it is slower.
* A pull request's base is the merge-base of the target branch and the pull request: the history is deepened step by step until git can
  name it (5000 commits at most, then the whole history).
Git is only ever used to read; TIA never pushes. Tokens travel in environment variables (see repos._git).

Very large repositories and unreliable networks (docs/ADMIN-GUIDE.md 18j): every remote operation is retried when it fails for a reason that
passes (a dropped connection, a timeout, a 5xx from the host: TIA_GIT_RETRIES times, default 3, after 5, 20 and 60 seconds); a failure that
does not pass (no access, no such repository) is reported at once. Git operations may run for TIA_GIT_TIMEOUT_S (default 3600 s). File
contents are downloaded in requests of at most PREFETCH_CHUNK files; a request that still fails is split in two, down to single files.
"""
from __future__ import annotations

import logging
import os
import re
import subprocess
import time
from typing import Callable, Optional

from .. import airgap, gitutil
from ..gitutil import LONGPATHS

HEX40 = re.compile(r"[0-9a-f]{40}")
DEEPEN = (50, 400, 2000, 5000)
PREFETCH_CHUNK = 5000
RETRY_DELAYS = (5, 20, 60, 120, 240)
log = logging.getLogger("tia.scan")

# failures that pass: the operation is tried again (lower-case fragments of git's or _friendly's message)
TRANSIENT = ("cannot reach", "timed out", "early eof", "rpc failed", "remote end hung up", "unexpected disconnect", "connection reset",
             "connection refused", "connection was reset", "could not resolve host", "returned error: 5", "http 5", "error: 5",
             "index-pack failed", "ssl_read", "ssl_write", "gnutls", "bad gateway", "service unavailable", "internal server error",
             "gateway time", "too many requests", "error: 429", "could not download", "transfer closed", "broken pipe",
             "unpack-objects failed", "the remote end hung up unexpectedly", "curl 18", "curl 56", "curl 92", "http/2 stream")


def transient(message: str) -> bool:
    """True when a git failure is worth trying again (the network, the host), False when it will not pass (access, a missing repository)."""
    low = (message or "").lower()
    return any(t in low for t in TRANSIENT)


def git_retries() -> int:
    try:
        return max(0, min(len(RETRY_DELAYS), int(os.environ.get("TIA_GIT_RETRIES", "") or 3)))
    except ValueError:
        return 3


def git_timeout_s() -> int:
    try:
        return max(60, int(float(os.environ.get("TIA_GIT_TIMEOUT_S", "") or 3600)))
    except ValueError:
        return 3600


def retrying(what: str, fn: Callable, retries: Optional[int] = None, sleep: Callable = time.sleep):
    """fn(), tried again after RETRY_DELAYS when it fails for a reason that passes (transient)."""
    from ..repos import IngestError
    n = git_retries() if retries is None else retries
    for attempt in range(n + 1):
        try:
            return fn()
        except (IngestError, gitutil.GitError) as e:
            if attempt >= n or not transient(str(e)):
                raise
            log.warning("git %s failed (%s); trying again in %ss (%d of %d)", what, str(e)[:200], RETRY_DELAYS[attempt], attempt + 1, n)
            sleep(RETRY_DELAYS[attempt])


class Remote:
    """A remote repository seen from one workspace."""

    def __init__(self, ws_path: str, url: str, provider: str = "git", token: Optional[str] = None):
        self.path, self.url, self.provider, self.token = str(ws_path), url, provider, token
        self.downloaded = 0                          # blobs requested from the remote by prefetch

    def _git(self, args: list, cwd: Optional[str] = "ws", stdin: Optional[bytes] = None, timeout: Optional[int] = None) -> str:
        from ..repos import IngestError, _git as rgit
        from ..jobctx import quiet_for
        timeout = timeout or git_timeout_s()
        if stdin is None:
            with quiet_for(timeout + 60):                 # the stall watchdog waits for a git operation that has its own time limit
                return rgit(args, cwd=(cwd if cwd != "ws" else self.path) or None, provider=self.provider, token=self.token, timeout=timeout)
        from ..repos import _auth_env, _friendly, _redact
        env = {**os.environ, "GIT_TERMINAL_PROMPT": "0", "GCM_INTERACTIVE": "never", **_auth_env(self.provider, self.token)}
        try:
            with quiet_for(timeout + 60):
                r = subprocess.run(["git", *LONGPATHS, *args], cwd=self.path, env=env, input=stdin, capture_output=True, timeout=timeout)
        except subprocess.TimeoutExpired:
            raise IngestError(f"git {args[0]} timed out after {timeout}s")
        if r.returncode != 0:
            raise IngestError(_friendly(_redact(r.stderr.decode("utf-8", "replace").strip(), self.token), bool(self.token), args[0]))
        return r.stdout.decode("utf-8", "replace")

    def init(self) -> "Remote":
        airgap.guard(self.url, "git fetch")
        gitutil._git(self.path, "init", "--bare", "-q")
        # hardening (2.8): no hooks, no submodules, nothing from the repository is ever executed
        gitutil._git(self.path, "config", "core.hooksPath", os.path.join(self.path, "no-hooks"))
        gitutil._git(self.path, "config", "submodule.recurse", "false")
        gitutil._git(self.path, "config", "fetch.recurseSubmodules", "false")
        gitutil._git(self.path, "remote", "add", "origin", self.url)
        # Persist auth in the short-lived scan workspace so promisor/lazy blob fetches (which do not
        # always inherit GIT_CONFIG_* from the parent) still send the PAT. Workspace is deleted after the scan.
        if self.token:
            from ..repos import _auth_header
            hdr = _auth_header(self.provider, self.token)
            gitutil._git(self.path, "config", "http.extraheader", hdr)
            if self.provider == "ado":
                gitutil._git(self.path, "config", "http.https://dev.azure.com/.extraheader", hdr)
                gitutil._git(self.path, "config", "http.https://*.visualstudio.com/.extraheader", hdr)
        return self

    # ---- what the remote has (nothing is downloaded) -----------------------------------------------------------------------
    def ls_remote(self, *patterns: str) -> dict:
        """ref -> sha, plus "HEAD->" -> the default branch name when HEAD was asked for."""
        airgap.guard(self.url, "git ls-remote")
        out = retrying("ls-remote", lambda: self._git(["ls-remote", "--symref", self.url, *patterns], cwd=None))
        refs = {}
        for line in out.splitlines():
            if line.startswith("ref: ") and "\t" in line:
                target, name = line[5:].split("\t", 1)
                if name.strip() == "HEAD" and target.startswith("refs/heads/"):
                    refs["HEAD->"] = target[len("refs/heads/"):]
                continue
            sha, _, name = line.partition("\t")
            if HEX40.fullmatch(sha.strip()):
                refs[name.strip()] = sha.strip()
        return refs

    # ---- commits without their files -----------------------------------------------------------------------------------------
    def fetch(self, wants: list, depth: Optional[int] = 1, refs: Optional[list] = None) -> None:
        """Fetch commits (shas) or refs, their trees only. A server that will not hand out a commit by its sha (old servers without
        protocol v2) is asked for the refs instead."""
        base = ["fetch", "-q", "--no-tags", "--no-write-fetch-head", "--recurse-submodules=no", "--filter=blob:none"]
        base += [f"--depth={int(depth)}"] if depth else (["--unshallow"] if self.is_shallow() else [])
        try:
            retrying("fetch", lambda: self._git(base + ["origin", *wants]))
        except Exception:
            if not refs:
                raise
            retrying("fetch", lambda: self._git(base + ["origin", *[f"+{r}:refs/tia/{i}" for i, r in enumerate(refs)]]))

    def is_shallow(self) -> bool:
        return os.path.exists(os.path.join(self.path, "shallow"))

    def has_commit(self, sha: str) -> bool:
        try:
            gitutil._git(self.path, "cat-file", "-e", f"{sha}^{{commit}}")
            return True
        except gitutil.GitError:
            return False

    def merge_base(self, a: str, b: str, branch_ref: Optional[str] = None, other_ref: Optional[str] = None) -> Optional[str]:
        """The merge-base of two commits, deepening the history until git can tell (None: unrelated histories)."""
        def mb():
            try:
                return gitutil._git(self.path, "merge-base", a, b).strip() or None
            except gitutil.GitError:
                return None
        m = mb()
        for d in DEEPEN:
            if m:
                return m
            self.fetch([a, b], depth=d, refs=[r for r in (branch_ref, other_ref) if r])
            m = mb()
        if not m and self.is_shallow():
            self.fetch([a, b], depth=None, refs=[r for r in (branch_ref, other_ref) if r])
            m = mb()
        return m

    # ---- file contents: exactly the blobs a scan reads, in one request -------------------------------------------------------
    def prefetch(self, blobs: list) -> None:
        """Download these blobs (those not here yet), PREFETCH_CHUNK per request. A request that fails after its retries is split in two,
        down to single files; files that still cannot be downloaded raise (the scan job is retried and continues from its last saved
        batch) unless they are few enough for git to read them one by one."""
        missing = self.missing(blobs)
        if not missing:
            return
        self.downloaded += len(missing)
        for i in range(0, len(missing), PREFETCH_CHUNK):
            self._prefetch_chunk(missing[i:i + PREFETCH_CHUNK])
        left = self.missing(missing)
        if len(left) > 20:
            from ..repos import IngestError
            raise IngestError(f"could not download {len(left)} of {len(missing)} files from the git host (network or host problem); "
                              "the scan is retried and continues from its last saved batch")

    def _prefetch_chunk(self, chunk: list) -> None:
        try:
            retrying("fetch of file contents", lambda: self._git(
                ["-c", "fetch.negotiationAlgorithm=noop", "fetch", "-q", "origin", "--no-tags", "--no-write-fetch-head",
                 "--recurse-submodules=no", "--filter=blob:none", "--stdin"], stdin="".join(f"{b}\n" for b in chunk).encode()))
        except Exception:                       # noqa: BLE001 - smaller requests, then git's own one-by-one reading
            if len(chunk) > 1:
                half = len(chunk) // 2
                self._prefetch_chunk(self.missing(chunk[:half]))
                self._prefetch_chunk(self.missing(chunk[half:]))

    def missing(self, blobs: list) -> list:
        if not blobs:
            return []
        env = {**os.environ, "GIT_NO_LAZY_FETCH": "1"}
        r = subprocess.run(["git", *LONGPATHS, "-C", self.path, "cat-file", "--batch-check"], input="".join(f"{b}\n" for b in blobs).encode(),
                           capture_output=True, env=env, check=False)
        return [ln.split()[0] for ln in r.stdout.decode("utf-8", "replace").splitlines() if ln.endswith(" missing")]
