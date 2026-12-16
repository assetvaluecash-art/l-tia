"""Repository ingestion: register and sync repositories from GitHub, Azure DevOps, any git URL, or a local path.

No code is stored (docs/plans/CARDS-AND-PR-TESTING-PLAN.md): a remote repository is never cloned to keep. Each scan - registration,
a push, a pull request, an analysis that needs a commit not yet seen - reads the commits it needs in a temporary workspace, keeps only
cards (facts, file lists, fingerprints) and deletes the workspace. A local path (development) is read in place.

Security notes
- Tokens are passed to git through environment variables (http.extraheader), never on the command line,
  never written to disk, never stored in the registry, and are redacted from error messages.
- Embedded credentials in URLs are rejected (use the token field).
- Local paths are only accepted when ``allow_local`` is true (single-user / development mode).
- ``allowed_hosts`` (optional) restricts which remote hosts may be cloned (SSRF control for SaaS).
- Git is only ever used to read; TIA never pushes.
"""
from __future__ import annotations

import base64
import json
import os
import re
import shutil
import stat
import subprocess
import time
import urllib.error
import urllib.request
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Optional
from urllib.parse import quote, urlsplit, urlunsplit

from . import gitutil, metrics, tracing
from .gitutil import LONGPATHS
from .credentials import is_loopback
from . import airgap


class IngestError(Exception):
    pass


_HEX40 = re.compile(r"[0-9a-f]{40}")


@dataclass
class Repo:
    name: str
    url: str                  # remote URL, or the local path for kind == "local"
    provider: str             # github | ado | git | local
    kind: str                 # remote | local | upload (cards of uploaded files) | scanner (cards sent by the customer's Code Scanner)
    path: str                 # directory TIA reads from
    default_branch: str = "HEAD"
    pinned_branch: Optional[str] = None   # chosen at registration: syncs keep following it even when the remote's default differs
    last_synced: Optional[float] = None
    last_commit: Optional[str] = None
    last_error: Optional[str] = None
    branches: list = field(default_factory=list)
    # scan state (FR-005): a scan is a fetch plus an extraction of the default-branch head
    scan_status: str = "never"                  # never | scanning (first scan running as a job) | ok | partial (some files unparseable) | failed
    scan_error: Optional[str] = None
    analysed_commit: Optional[str] = None       # revision of the last extraction that completed
    last_successful_scan: Optional[float] = None
    scan_files_failed: int = 0
    # what the remote has (CONSUMER-VALUE-PLAN C.4): the newest commit of the tracked branch seen in a push event or a scheduled sweep
    remote_commit: Optional[str] = None
    remote_seen: Optional[float] = None

    def public(self) -> dict:
        d = asdict(self)
        return d


# ------------------------------------------------------------------------------------------------
def detect_provider(url: str) -> str:
    u = urlsplit(url if "://" in url else "ssh://" + url.replace(":", "/", 1))
    host = (u.hostname or "").lower()
    if host == "github.com" or host.endswith(".github.com") or "github" in host.split(".")[0]:
        return "github"
    if host in ("dev.azure.com", "ssh.dev.azure.com") or host.endswith(".visualstudio.com") or "/_git/" in u.path:
        return "ado"
    for provider in ("gitlab", "bitbucket"):                      # gitlab.com / bitbucket.org, or the self-hosted server's configured host
        cfg_host = (urlsplit(os.environ.get(f"TIA_{provider.upper()}_URL") or "").hostname or "").lower()
        if host == f"{provider}.{'com' if provider == 'gitlab' else 'org'}" or host.split(".")[0] == provider or (cfg_host and host == cfg_host):
            return provider
    return "git"


def derive_name(url: str) -> str:
    path = urlsplit(url).path if "://" in url else url
    seg = [s for s in re.split(r"[/\\]", path) if s]
    name = seg[-1] if seg else "repo"
    name = re.sub(r"\.git$", "", name)
    return re.sub(r"[^A-Za-z0-9._-]", "-", name) or "repo"


def _auth_user(provider: str) -> str:
    # ADO rejects empty usernames on some promisor/lazy-fetch paths; any non-empty value works with a PAT.
    return {"github": "x-access-token", "ado": "pat", "git": "oauth2", "gitlab": "oauth2", "bitbucket": "x-token-auth"}.get(provider, "oauth2")


def _auth_header(provider: str, token: str) -> str:
    b64 = base64.b64encode(f"{_auth_user(provider)}:{token}".encode()).decode()
    return f"Authorization: Basic {b64}"


def _auth_env(provider: str, token: Optional[str]) -> dict:
    """Pass the token to git via http.extraheader (never on the command line).

    Host-scoped headers are set too: Azure DevOps partial clones (``--filter=blob:none``) re-fetch
    blobs through a promisor remote, and a bare ``http.extraheader`` from GIT_CONFIG_* is sometimes
    dropped on that path / across ``dev.azure.com`` ↔ ``*.visualstudio.com`` redirects.
    """
    if not token:
        return {}
    hdr = _auth_header(provider, token)
    keys = (
        ("http.extraheader", hdr),
        ("http.https://dev.azure.com/.extraheader", hdr),
        ("http.https://*.visualstudio.com/.extraheader", hdr),
    ) if provider == "ado" else (("http.extraheader", hdr),)
    env = {"GIT_CONFIG_COUNT": str(len(keys))}
    for i, (k, v) in enumerate(keys):
        env[f"GIT_CONFIG_KEY_{i}"] = k
        env[f"GIT_CONFIG_VALUE_{i}"] = v
    return env


def _require_tls_for_token(url: Optional[str], token: Optional[str]) -> None:
    """A token must never travel over plain http (it would be readable on the network); loopback is exempt for development."""
    if token and url and urlsplit(url).scheme == "http" and not is_loopback(urlsplit(url).hostname):
        raise IngestError("refusing to send a token over plain http; use an https URL")


def _redact(text: str, token: Optional[str]) -> str:
    if not token:
        return text
    users = ("x-access-token", "pat", "oauth2", "x-token-auth", "")
    secrets = [token]
    for user in users:
        secrets.append(base64.b64encode(f"{user}:{token}".encode()).decode())
    for secret in secrets:
        text = text.replace(secret, "***")
    return text


def _git(args: list, cwd: Optional[str] = None, provider: str = "git", token: Optional[str] = None,
         timeout: Optional[int] = None) -> str:
    if timeout is None:
        from .scan.fetch import git_timeout_s
        timeout = git_timeout_s()
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0", "GCM_INTERACTIVE": "never", **_auth_env(provider, token)}
    op = args[0] if args[0] in ("clone", "fetch", "ls-remote") else "other"
    t0, outcome = time.perf_counter(), "success"
    with tracing.span(f"git.{op}", "client", provider=provider) as sp:
        try:
            r = subprocess.run(["git", *LONGPATHS, *args], cwd=cwd, env=env, capture_output=True, timeout=timeout)
            outcome = "success" if r.returncode == 0 else "error"
        except subprocess.TimeoutExpired:
            outcome = "timeout"
            raise IngestError(f"git {args[0]} timed out after {timeout}s")
        except FileNotFoundError:
            outcome = "error"
            raise IngestError("git is not installed on the server")
        finally:
            sp.set(outcome=outcome)
            metrics.CONNECTOR.labels(provider=provider, operation=op, outcome=outcome).inc()
            metrics.CONNECTOR_DURATION.labels(provider=provider, operation=op).observe(time.perf_counter() - t0)
    if r.returncode != 0:
        raise IngestError(_friendly(_redact(r.stderr.decode("utf-8", "replace").strip(), token), bool(token), args[0]))
    return r.stdout.decode("utf-8", "replace")


def _friendly(stderr: str, had_token: bool, op: str) -> str:
    low = stderr.lower()
    lines = [l for l in stderr.splitlines() if l and not l.startswith("Cloning into")]
    if "could not read username" in low or "authentication failed" in low or "http 401" in low or "error: 401" in low:
        return ("Authentication failed: the token was rejected or lacks access to this repository." if had_token else
                "Authentication required, or the repository does not exist: provide an access token (PAT) for private repositories.")
    if "repository not found" in low or "not found" in low and "fatal" in low or "returned error: 404" in low:
        return "Repository not found, or the token has no access to it."
    if "could not resolve host" in low or "unable to access" in low and "connect" in low:
        return "Cannot reach the git host from the server (network, DNS, or proxy)."
    if "ssl" in low and ("certificate" in low or "verify" in low):
        return "TLS certificate verification failed for the git host (corporate CA not trusted by the server?)."
    return "\n".join(lines) or f"git {op} failed"


# ------------------------------------------------------------------------------------------------
class RepoService:
    def __init__(self, store, workspace: str, allow_local: bool = False, allowed_hosts: Optional[list] = None, token_provider=None):
        """workspace: where scan workspaces are made (TIA_SCAN_DIR overrides; each exists only while one scan runs). token_provider(repo):
        the token a scan started without one fetches with (a worker's configured or stored token)."""
        self.store = store
        self.workspace = Path(workspace)
        self.workspace.mkdir(parents=True, exist_ok=True)
        self.scan_dir = Path(os.environ.get("TIA_SCAN_DIR") or (self.workspace / ".scan"))
        self.allow_local = allow_local
        self.allowed_hosts = [h.lower() for h in (allowed_hosts or [])]
        self.token_provider = token_provider
        self._tokens: dict = {}
        self._mb: dict = {}
        self.last_run = None
        self.analysis_follows = False            # a pull request or analysis job: the progress bar goes on to "Analysing"

    # ---- registration ---------------------------------------------------------------------------
    def register(self, url: Optional[str] = None, path: Optional[str] = None, name: Optional[str] = None,
                 token: Optional[str] = None, branch: Optional[str] = None, scanner: bool = False, scan: bool = True) -> Repo:
        """Register a repository. A remote one is not cloned: git ls-remote finds its branches, and the baseline scan reads the default
        branch's head in a temporary workspace, keeps the cards and deletes the code (CARDS-AND-PR-TESTING-PLAN 2.5). scanner=True: TIA
        never connects to it; the customer's Code Scanner sends its cards (phase 7). scan=False (a remote repository): registered at once
        with scan_status "scanning"; the caller queues the baseline scan as a job (POST /api/v1/repositories?async=true: a very large
        repository is scanned in the background, resumably, instead of inside one request)."""
        if scanner:
            if url or path or not name:
                raise IngestError("a Code Scanner repository takes a name only (TIA never connects to it)")
            rname = _clean(name)
            if self.store.get_repo(rname):
                raise IngestError(f"a repository named '{rname}' is already registered")
            repo = Repo(name=rname, url=f"scanner://{rname}", provider="scanner", kind="scanner", path="",
                        default_branch=branch or "main")
            self.store.put_repo(repo)
            self.store.audit("repository_registered", name=repo.name, provider=repo.provider, kind=repo.kind, url=repo.url, commit=None)
            return repo
        if bool(url) == bool(path):
            raise IngestError("provide exactly one of 'url' or 'path'")
        repo = self._register_local(path, name) if path else self._register_remote(url, name, token, branch, scan=scan)
        self.store.put_repo(repo)
        self.store.audit("repository_registered", name=repo.name, provider=repo.provider, kind=repo.kind,
                         url=repo.url, commit=repo.last_commit)
        return repo

    def commit_upload(self, name: str, stage: Path, label: str, files: int, size: int, skipped: int) -> tuple:
        """Record a staged upload as the next revision of the repository `name` (created on first upload): the files are committed in a
        temporary workspace, turned into cards and deleted. An upload identical to the previous one (the same file list, file for file)
        adds nothing. Returns (Repo, commit, created)."""
        from .upload import commit_tree          # local import: upload builds on this module
        from .scan.workspace import Workspace
        from .scan.run import ScanRun
        rname = _clean(name)
        existing = self.store.get_repo(rname)
        if existing and existing.kind != "upload":
            raise IngestError(f"a repository named '{rname}' is already registered from {existing.provider}; "
                              "choose another name for the upload")
        prev = existing.last_commit if existing else None
        run = ScanRun(self.store, rname, "upload", "temporary")
        ws = Workspace(self.scan_dir)
        created = True
        try:
            with ws:
                run.stage("fetching", note="the uploaded files")
                bare = ws.path / "upload"
                sha, _ = commit_tree(bare, stage, label)
                tree = gitutil.list_tree(str(bare), sha)
                pc = self.store.get_commit_card(rname, prev) if prev else None
                if pc is not None and pc.get("tree") == tree:
                    sha, created = prev, False
                    run.commit = prev
                else:
                    run.commit = sha
                    self._card(run, rname, str(bare), [sha], parents=[prev] if prev else [], source="upload", subject=label)
            run.code_removed(bool(ws.deleted))
            run.finish()
        except Exception as e:
            ws.remove()
            run.code_removed(bool(ws.deleted), failed=True)
            run.finish(error=str(e))
            raise
        repo = existing or Repo(name=rname, url=f"upload://{rname}", provider="upload", kind="upload", path="")
        repo.default_branch, repo.branches, repo.last_synced = "main", ["main"], time.time()
        repo.last_commit = sha
        repo.last_error = None
        self.store.put_repo(repo)
        self.store.audit("repository_uploaded", name=rname, commit=sha, files=files, bytes=size, skipped=skipped,
                         unchanged=not created, first=existing is None)
        return repo, sha, created

    def revisions(self, name: str, limit: int = 50) -> list:
        """The revisions between which a change can be analysed, newest first: an upload's history (from its commit cards) or a local
        repository's default branch."""
        repo = self.get(name)
        if repo.kind == "local":
            out = gitutil._git(repo.path, "log", f"--max-count={int(limit)}", "--format=%H%x09%ct%x09%s", repo.default_branch)
            rows = []
            for line in out.splitlines():
                sha, ts, subject = line.split("\t", 2)
                rows.append({"commit": sha, "time": int(ts), "label": subject})
            return rows
        return [{"commit": c["commit"], "time": int(c["committed_at"] or 0), "label": c["subject"] or ""}
                for c in self.store.commit_cards(repo.name, limit)]

    def _register_local(self, path: str, name: Optional[str]) -> Repo:
        if not self.allow_local:
            raise IngestError("local paths are disabled on this server (set TIA_ALLOW_LOCAL_PATHS=true)")
        p = Path(path).expanduser()
        if not p.is_dir():
            raise IngestError(f"local path not found: {path}")
        try:
            gitutil._git(str(p), "rev-parse", "--git-dir")
        except gitutil.GitError:
            raise IngestError(f"not a git repository: {path}")
        repo = Repo(name=_clean(name or derive_name(str(p.resolve()))), url=str(p.resolve()), provider="local",
                    kind="local", path=str(p.resolve()))
        return self._refresh_meta(repo)

    def _register_remote(self, url: str, name: Optional[str], token: Optional[str], branch: Optional[str], scan: bool = True) -> Repo:
        u = urlsplit(url)
        if u.scheme not in ("https", "http", "ssh", "file"):
            raise IngestError("only https, http, ssh, file URLs or local paths are supported")
        if u.scheme == "file" and not self.allow_local:
            raise IngestError("file:// URLs are disabled on this server")
        if u.username or u.password:
            if u.scheme != "ssh":
                raise IngestError("do not embed credentials in the URL; use the token field")
        _require_tls_for_token(url, token)
        host = (u.hostname or "").lower()
        if self.allowed_hosts and u.scheme != "file" and host not in self.allowed_hosts:
            raise IngestError(f"host '{host}' is not in the server's allowed git hosts")
        if u.scheme != "file":
            self._public_host(host, u.port)
        provider = detect_provider(url)
        rname = _clean(name or derive_name(url))
        if self.store.get_repo(rname):
            raise IngestError(f"a repository named '{rname}' is already registered (use sync, or pick another name)")
        airgap.guard(url, "git ls-remote")
        repo = Repo(name=rname, url=url, provider=provider, kind="remote", path="")
        token = token or self._token(repo)
        if token:
            self._tokens[rname] = token
        repo.pinned_branch = branch or None
        self._remote_meta(repo, token, branch)
        if scan:
            self.scan_commits(rname, [repo.last_commit], "baseline", token=token, repo=repo)
        else:
            repo.scan_status = "scanning"
        repo.remote_commit, repo.remote_seen = repo.last_commit, time.time()
        return repo

    def _remote_meta(self, repo: Repo, token: Optional[str], branch: Optional[str] = None) -> Repo:
        """The remote's branches and its default branch's head, from git ls-remote (nothing is downloaded)."""
        from .scan.fetch import Remote
        _require_tls_for_token(repo.url, token)
        refs = Remote("", repo.url, repo.provider, token).ls_remote("HEAD", "refs/heads/*")
        heads = {r[len("refs/heads/"):]: s for r, s in refs.items() if r.startswith("refs/heads/")}
        db = branch or repo.pinned_branch or refs.get("HEAD->") or (repo.default_branch if repo.default_branch not in (None, "", "HEAD") else None)
        if db is None and "HEAD" in refs:
            db = next((b for b, s in sorted(heads.items()) if s == refs["HEAD"]), None)
        if not db or db not in heads:
            raise IngestError(f"repository has no readable commits on '{db or 'HEAD'}'")
        repo.default_branch, repo.last_commit, repo.branches = db, heads[db], sorted(heads)
        repo.last_synced = time.time()
        return repo

    # ---- scans: the only time code is read, in a workspace deleted when the scan ends ------------------------------------------------
    def _card_params(self, strip=None, excludes=None) -> tuple:
        from . import configkeys
        cfg = self.store.effective_config()
        strip = tuple(cfg.strip_prefixes) if strip is None else tuple(strip)
        if excludes is None:
            excludes = ((),) + ((tuple(cfg.exclude_patterns),) if cfg.exclude_patterns else ())
        return strip, tuple(tuple(e) for e in excludes), configkeys.card_key(self.store.tenant_id)

    def carded(self, name: str, commit: str, strip=None, excludes=None) -> bool:
        """Whether the cards an analysis needs about this commit exist (its commit card and its repository extract)."""
        from . import EXTRACTOR_VERSION
        strip, excludes, _ = self._card_params(strip, excludes)
        if not commit or not self.store.has_commit_card(name, commit):
            return False
        return all(self.store.has_extract(name, commit, EXTRACTOR_VERSION, strip, e) for e in excludes)

    def _card(self, run, name: str, git_path: str, commits: list, prefetch=None, strip=None, excludes=None, force: bool = False, **kw) -> dict:
        from .scan.cards import card_commit
        strip, excludes, key = self._card_params(strip, excludes)
        out = {}
        for c in commits:
            out[c] = card_commit(self.store, name, git_path, c, strip, excludes, key, run=run, prefetch=prefetch, force=force, **kw)
        return out

    def scan_commits(self, name: str, commits: list, trigger: str, token: Optional[str] = None, pull_request: Optional[int] = None,
                     pairs: tuple = (), refs: Optional[list] = None, repo: Optional[Repo] = None, strip=None, excludes=None,
                     force: bool = False, analysis: bool = False) -> dict:
        """Make sure these commits of a remote repository have cards: the missing ones are fetched into a temporary workspace (their file
        lists first, then exactly the files whose cards are missing), turned into cards, and the workspace is deleted. pairs: (base, head)
        whose merge-base is wanted (the history is deepened until git can name it; the merge-base gets cards and base..head a change
        record). -> {"scanned": [commit], "merge_bases": {(a, b): m}, "scan_id", "extracts": {commit: RepoExtract}}."""
        from .scan.fetch import Remote
        from .scan.run import ScanRun
        from .scan.workspace import Workspace
        repo = repo or self.get(name)
        if repo.kind == "local":
            return {"scanned": [], "merge_bases": {}, "scan_id": None, "extracts": {}}
        commits = [c for c in dict.fromkeys(commits) if c]
        todo = [c for c in commits if force or not self.carded(repo.name, c, strip, excludes)]
        out = {"scanned": [], "merge_bases": {}, "scan_id": None, "extracts": {}}
        if not todo and not pairs:
            return out
        legacy = self._legacy_path(repo)
        if repo.kind == "scanner":
            raise IngestError(f"the cards of '{repo.name}' at {(todo or commits or ['?'])[0][:12]} are not available: run the Code Scanner "
                              "for that commit (TIA never reads this repository itself)")
        if repo.kind == "upload" and legacy is None:
            raise IngestError(f"the cards of '{repo.name}' at {todo[0][:12]} are not available and uploaded code is not kept: upload again")
        token = self._token(repo, token)
        run = ScanRun(self.store, repo.name, trigger, "temporary", (todo or commits or [p[1] for p in pairs] or [None])[-1], pull_request,
                      analysis=analysis or self.analysis_follows)
        out["scan_id"] = run.id
        ws = Workspace(self.scan_dir)
        try:
            with ws:
                run.stage("fetching")
                if legacy is not None:                    # a clone kept before cards existed: read in place until it is removed
                    git_path, prefetch, remote = legacy, None, None
                else:
                    remote = Remote(str(ws.path), repo.url, repo.provider, token).init()
                    wants = list(dict.fromkeys(todo + [x for p in pairs for x in p]))
                    remote.fetch(wants, depth=1, refs=refs)
                    git_path, prefetch = str(ws.path), remote.prefetch
                for a, b in pairs:
                    if remote is not None:
                        m = remote.merge_base(a, b, refs[0] if refs else None)
                    else:
                        try:
                            m = gitutil._git(git_path, "merge-base", a, b).strip() or None
                        except gitutil.GitError:
                            m = None
                    out["merge_bases"][(a, b)] = m
                    if m:
                        from .scan.cards import record_changes
                        record_changes(self.store, repo.name, git_path, m, b)
                        if m not in todo and (force or not self.carded(repo.name, m, strip, excludes)):
                            todo.append(m)
                for c in todo:
                    res = self._card(run, repo.name, git_path, [c], prefetch, strip, excludes, force)[c]
                    out["extracts"][c] = res.pop("extract")
                    out["scanned"].append(c)
                run.files["downloaded"] = remote.downloaded if remote is not None else 0
            run.code_removed(bool(ws.deleted))
            run.finish(keep_analysing=analysis or self.analysis_follows)
        except Exception as e:
            ws.remove()
            run.code_removed(bool(ws.deleted), failed=True)
            run.finish(error=str(e)[:500])
            if isinstance(e, (IngestError, gitutil.GitError)):
                raise IngestError(str(e)) if isinstance(e, gitutil.GitError) else e
            raise
        self.last_run = run
        return out

    def _legacy_path(self, repo: Repo) -> Optional[str]:
        """A clone or upload repository TIA kept before cards existed (until "Remove stored code" deletes it)."""
        if repo.kind in ("remote", "upload") and repo.path and Path(repo.path).is_dir():
            return repo.path
        return None

    def _token(self, repo: Repo, token: Optional[str] = None) -> Optional[str]:
        if token:
            self._tokens[repo.name] = token
            return token
        if repo.name in self._tokens:
            return self._tokens[repo.name]
        if self.token_provider is not None:
            try:
                t = self.token_provider(repo)
            except Exception:                    # noqa: BLE001 - no token: a public repository still works
                t = None
            if t:
                self._tokens[repo.name] = t
            return t
        return None

    def source(self, name: str, repo: Optional[Repo] = None):
        """Where an analysis reads this repository from: a local checkout in place, otherwise its cards (sources.py)."""
        from .sources import CardSource, GitSource
        repo = repo or self.get(name)
        if repo.kind == "local":
            return GitSource(repo.path)
        return CardSource(self.store, repo.name, repo.last_commit)

    def ensure_cards(self, needed: dict, strip=None, excludes=None, repos: Optional[dict] = None, trigger: str = "analysis"):
        """needed: {repo: [commits]}. Scans whatever is missing (remote repositories; an upload without cards cannot be rescanned)."""
        for name, commits in sorted(needed.items()):
            repo = (repos or {}).get(name) or self.get(name)
            if repo.kind == "local":
                continue
            missing = [c for c in dict.fromkeys(commits) if c and not self.carded(name, c, strip, excludes)]
            if missing:
                self.scan_commits(name, missing, trigger, repo=repo, strip=strip, excludes=excludes)

    # ---- sync / refs ----------------------------------------------------------------------------------
    def sync(self, name: str, token: Optional[str] = None, trigger: str = "push") -> Repo:
        """Bring the repository up to date: ask the remote where its default branch is (git ls-remote) and scan the head if it moved."""
        repo = self.get(name)
        try:
            if repo.kind == "remote":
                token = self._token(repo, token)
                self._remote_meta(repo, token)
                follows, self.analysis_follows = self.analysis_follows, False      # a sync's own scan ends at "Complete"
                try:
                    self.scan_commits(repo.name, [repo.last_commit], trigger, token=token, repo=repo)
                finally:
                    self.analysis_follows = follows
                repo.remote_commit, repo.remote_seen = repo.last_commit, time.time()
            elif repo.kind == "local":
                repo = self._refresh_meta(repo, None)
            else:
                repo.last_synced = time.time()
            repo.last_error = None
        except IngestError as e:
            repo.last_error = str(e)
            repo.scan_status, repo.scan_error = "failed", str(e)
            self.store.put_repo(repo)
            self.store.audit("repository_sync_failed", name=repo.name, error=str(e)[:300])
            raise
        self.store.put_repo(repo)
        self.store.audit("repository_synced", name=repo.name, commit=repo.last_commit)
        return repo

    def tracked_branch(self, name: str) -> Optional[str]:
        """The branch TIA scans (the remote's default branch unless one was chosen at registration); None for a local or uploaded one."""
        repo = self.get(name)
        if repo.kind != "remote":
            return None
        return None if repo.default_branch in (None, "", "HEAD") else repo.default_branch

    def note_remote(self, name: str, commit: str) -> None:
        """The remote's tracked branch is at `commit` (a push event or a sweep said so): kept to tell whether the scan is behind."""
        repo = self.get(name)
        if repo.remote_commit != commit:
            repo.remote_commit, repo.remote_seen = commit, time.time()
            self.store.put_repo(repo)

    def remote_head(self, name: str, token: Optional[str] = None) -> Optional[str]:
        """The commit the remote's tracked branch points at now (git ls-remote; nothing is fetched). None for local and uploaded
        repositories."""
        from .scan.fetch import Remote
        repo = self.get(name)
        if repo.kind != "remote":
            return None
        token = self._token(repo, token)
        _require_tls_for_token(repo.url, token)
        ref = f"refs/heads/{repo.default_branch}" if repo.default_branch not in (None, "", "HEAD") else "HEAD"
        return Remote("", repo.url, repo.provider, token).ls_remote(ref).get(ref)

    def record_scan(self, name: str, commit: Optional[str] = None, files_failed: int = 0, error: Optional[str] = None):
        """Record the outcome of an extraction (called after the fetch): ok, partial or failed.
        A failed fetch is not cleared by extracting the old revision again; only a successful sync clears it."""
        repo = self.get(name)
        if error is None and repo.last_error:
            error = repo.last_error
        before = (repo.scan_status, repo.scan_error, repo.analysed_commit, repo.scan_files_failed)
        if error is not None:
            repo.scan_status, repo.scan_error = "failed", error
        else:
            repo.scan_status = "partial" if files_failed else "ok"
            repo.scan_error, repo.analysed_commit, repo.scan_files_failed = None, commit, files_failed
        if (repo.scan_status, repo.scan_error, repo.analysed_commit, repo.scan_files_failed) == before:
            return
        if error is None:
            repo.last_successful_scan = time.time()
        self.store.put_repo(repo)

    def _refresh_meta(self, repo: Repo, branch: Optional[str] = None) -> Repo:
        """A local repository's default branch, head and branches, read in place."""
        try:
            db = branch or gitutil._git(repo.path, "symbolic-ref", "--short", "-q", "HEAD").strip() or "HEAD"
        except gitutil.GitError:
            db = branch or "HEAD"
        repo.default_branch = db
        try:
            repo.last_commit = gitutil.resolve_rev(repo.path, db)
            out = gitutil._git(repo.path, "for-each-ref", "--format=%(refname:short)", "refs/heads")
            repo.branches = sorted(b for b in out.splitlines() if b)
        except gitutil.GitError as e:
            raise IngestError(f"repository has no readable commits on '{db}': {e}")
        repo.last_synced = time.time()
        return repo

    def pull_request_refs(self, provider: str, number: int) -> list:
        return {"gitlab": [f"refs/merge-requests/{number}/head"], "bitbucket": [f"refs/pull-requests/{number}/from"]}.get(
            provider, [f"refs/pull/{number}/head", f"refs/pull/{number}/merge"])

    def pull_request_exists(self, name: str, number: int, token: Optional[str] = None) -> bool:
        """True when the host has refs for this pull request (git ls-remote; nothing is fetched). An issue's number has none."""
        from .scan.fetch import Remote
        repo = self.get(name)
        if repo.kind != "remote":
            return False
        _require_tls_for_token(repo.url, token)
        token = self._token(repo, token)
        refs = self.pull_request_refs(repo.provider, number)
        got = Remote("", repo.url, repo.provider, token).ls_remote(*refs)
        return any(got.get(r) for r in refs)

    def fetch_pull_request(self, name: str, number: int, token: Optional[str] = None) -> str:
        """Scan a pull request's head (git ls-remote names it; the commit is read in a temporary workspace); returns the commit sha."""
        from .scan.fetch import Remote
        repo = self.get(name)
        _require_tls_for_token(repo.url, token)
        if repo.kind != "remote":
            raise IngestError("pull-request refs are only available for remote repositories")
        token = self._token(repo, token)
        last = None
        for src in self.pull_request_refs(repo.provider, number):
            try:
                sha = Remote("", repo.url, repo.provider, token).ls_remote(src).get(src)
                if not sha:
                    last = IngestError(f"{src} not found")
                    continue
                self.scan_commits(name, [sha], "pull_request", token=token, pull_request=number, refs=[src], repo=repo)
                self.store.audit("pull_request_fetched", name=name, pr=number, commit=sha)
                return sha
            except IngestError as e:
                last = e
        raise IngestError(f"could not fetch pull request {number}: {last}")

    def pin_commits(self, name: str, shas, repo: Optional[Repo] = None) -> int:
        """Analysed commits stay available as cards (card clean-up keeps the commits analyses refer to); a local repository is read in
        place and never modified. Nothing to do."""
        return 0

    def resolve(self, name: str, ref: Optional[str], repo: Optional[Repo] = None) -> str:
        """The commit a ref names. A local repository is asked directly; for a remote one a commit or branch is looked up with git
        ls-remote and scanned when its cards are missing; an upload's revisions are its commit cards."""
        repo = repo or self.get(name)
        if repo.kind == "local":
            for cand in ([ref] if ref else [repo.default_branch]) + ([f"refs/heads/{ref}", f"origin/{ref}"] if ref else []):
                try:
                    return gitutil.resolve_rev(repo.path, cand)
                except gitutil.GitError:
                    continue
            raise IngestError(f"ref '{ref}' not found in repository '{name}'")
        if not ref or ref in ("HEAD", repo.default_branch, f"refs/heads/{repo.default_branch}"):
            if not repo.last_commit:
                raise IngestError(f"repository '{name}' has not been scanned yet")
            if repo.kind == "remote" and not self.store.has_commit_card(repo.name, repo.last_commit):
                self.scan_commits(repo.name, [repo.last_commit], "analysis", repo=repo)
            return repo.last_commit
        r = str(ref).strip()
        m = re.fullmatch(r"(.+?)(~\d*|\^+)$", r)
        if m:                                            # main~1, HEAD^^: first parents, from the commit cards
            base = self.resolve(name, m.group(1), repo)
            n = (int(m.group(2)[1:] or 1) if m.group(2).startswith("~") else len(m.group(2)))
            cur = base
            for _ in range(n):
                card = self.store.get_commit_card(repo.name, cur)
                parents = (card or {}).get("parents") or []
                if not parents:
                    raise IngestError(f"ref '{ref}' not found in repository '{name}'")
                cur = parents[0]
            if not self.store.has_commit_card(repo.name, cur):
                return self.resolve(name, cur, repo)
            return cur
        if _HEX40.fullmatch(r.lower()):
            r = r.lower()
            if self.store.has_commit_card(repo.name, r):
                return r
            if repo.kind == "remote":
                try:
                    self.scan_commits(repo.name, [r], "analysis", repo=repo)
                    return r
                except IngestError:
                    pass
            elif self._legacy_path(repo):
                try:
                    self.scan_commits(repo.name, [r], "analysis", repo=repo)
                    return r
                except IngestError:
                    pass
            raise IngestError(f"ref '{ref}' not found in repository '{name}'")
        if repo.kind == "remote":
            from .scan.fetch import Remote
            token = self._token(repo)
            want = [r, f"refs/heads/{r}", f"refs/tags/{r}"] if not r.startswith("refs/") else [r]
            try:
                refs = Remote("", repo.url, repo.provider, token).ls_remote(*want)
            except IngestError:
                refs = {}
            for cand in want[1:] + want[:1]:
                sha = refs.get(cand) or refs.get(cand + "^{}")
                if sha:
                    self.scan_commits(repo.name, [sha], "analysis", repo=repo, refs=[cand])
                    return sha
        raise IngestError(f"ref '{ref}' not found in repository '{name}'")

    def merge_base(self, name: str, a: str, b: str) -> str:
        """The commit a change is compared with: the merge-base of the target branch and the change. Found in the commit cards when every
        commit in between has one; otherwise in a scan workspace whose history is deepened until git can name it."""
        repo = self.get(name)
        if repo.kind == "local":
            try:
                return gitutil._git(repo.path, "merge-base", a, b).strip()
            except gitutil.GitError:
                return a            # unrelated histories: fall back to the given base
        if a == b:
            return a
        if (a, b) in self._mb:
            return self._mb[(a, b)]
        if repo.kind == "remote" and self.store.get_commit_card(repo.name, b) is None:
            # the change's own commit is scanned next anyway (its cards): scanned first, its card names its parents, and the common case
            # (a change made on top of the base) needs no history fetch at all
            try:
                self.scan_commits(repo.name, [b], "analysis", repo=repo)
            except IngestError:
                pass
        seen, cur = 0, [b]
        while cur and seen < 300:                    # a is an ancestor of b along first parents, every commit carded
            c = self.store.get_commit_card(repo.name, cur[0])
            if c is None:
                break
            seen += 1
            nxt = (c.get("parents") or [None])[0]
            if nxt == a:
                self._mb[(a, b)] = a
                return a
            cur = [nxt] if nxt else []
        if repo.kind in ("upload", "scanner"):
            return a
        try:
            m = self.scan_commits(repo.name, [], "merge_base", pairs=((a, b),), repo=repo)["merge_bases"].get((a, b))
        except IngestError:
            m = None
        self._mb[(a, b)] = m or a
        return m or a

    # ---- registry ------------------------------------------------------------------------------------
    def get(self, name: str) -> Repo:
        r = self.store.get_repo(name)
        if not r:
            raise IngestError(f"repository '{name}' is not registered")
        return r

    def list(self) -> list:
        return self.store.list_repos()

    def remove(self, name: str):
        r = self.get(name)
        if r.kind in ("remote", "upload") and r.path:
            _rmtree(Path(r.path))       # a clone kept before cards existed; never a user's local repo
        if r.kind != "local":
            self.store.delete_cards(name)
        history = self.store.delete_repo(name)   # registry + analyses/scans/PRs (trends/admin must not keep ghosts)
        self.store.audit("repository_removed", name=name, kind=r.kind, **history)

    def stored_code(self) -> list:
        """Repository code TIA still keeps from before cards existed: clones and upload repositories in the workspace (D7)."""
        out = []
        for r in self.list():
            if self._legacy_path(r):
                out.append({"repo": r.name, "path_kind": r.kind})
        known = {Path(r.path).name for r in self.list() if r.path}
        for p in sorted(self.workspace.iterdir()) if self.workspace.is_dir() else []:
            if p.is_dir() and not p.name.startswith(".") and (p / "HEAD").is_file() and p.name not in known:
                out.append({"repo": p.name, "path_kind": "orphan"})
        return out

    def remove_stored_code(self) -> dict:
        """Administration > "Remove stored code" (D7): make cards of every kept clone's current head, then delete the clones and upload
        repositories; afterwards no code of any repository is kept. -> {"removed": [...], "scanned": [...], "failed": [...]}."""
        removed, scanned, failed = [], [], []
        for r in self.list():
            path = self._legacy_path(r)
            if not path:
                continue
            try:
                if r.last_commit and not self.carded(r.name, r.last_commit):
                    self.scan_commits(r.name, [r.last_commit], "rescan", repo=r)
                    scanned.append(r.name)
            except Exception as e:               # noqa: BLE001 - the code is removed anyway: the repository is scanned again on its next sync
                failed.append({"repo": r.name, "error": str(e)[:200]})
            _rmtree(Path(path))
            r.path = ""
            self.store.put_repo(r)
            removed.append(r.name)
        for o in self.stored_code():
            if o["path_kind"] == "orphan":
                _rmtree(self.workspace / o["repo"])
                removed.append(o["repo"])
        self.store.audit("stored_code_removed", repos=removed, failed=[f["repo"] for f in failed])
        return {"removed": removed, "scanned": scanned, "failed": failed}

    # ---- discovery (ingest a whole ADO project / GitHub org or user) -------------------------------------
    def _public_host(self, host: str, port=None):
        """A server that clones or lists on a tenant's behalf must not be aimed at this platform's own network: unless local access is enabled
        (development), the host must resolve only to public addresses."""
        if self.allow_local:
            return
        from . import netsafe
        try:
            netsafe.resolve(host, port or 443, False)
        except netsafe.FetchError as e:
            raise IngestError(str(e).replace("identity-provider endpoints", "repository hosts"))

    def discover(self, provider: str, org: str, project: Optional[str], token: str,
                 api_base: Optional[str] = None) -> list[dict]:
        if api_base:
            ub = urlsplit(api_base)
            if ub.scheme not in ("https", "http") or not ub.hostname:
                raise IngestError("api_base must be an http(s) URL")
            self._public_host(ub.hostname, ub.port)
        _require_tls_for_token(api_base, token)                # the token goes to this API: never over plain http
        if provider == "ado":
            base = (api_base or "https://dev.azure.com").rstrip("/")
            if not project:
                raise IngestError("Azure DevOps discovery needs 'project'")
            url = f"{base}/{quote(org)}/{quote(project)}/_apis/git/repositories?api-version=7.1"
            auth = "Basic " + base64.b64encode(f":{token}".encode()).decode()
            data = _http_json(url, auth)
            return [{"name": r["name"], "url": r["remoteUrl"], "default_branch": (r.get("defaultBranch") or "").replace("refs/heads/", "")}
                    for r in data.get("value", []) if not r.get("isDisabled")]
        if provider == "github":
            base = (api_base or "https://api.github.com").rstrip("/")
            auth = "Bearer " + token
            out, page = [], 1
            while True:
                chunk = None
                for kind in ("orgs", "users"):
                    try:
                        chunk = _http_json(f"{base}/{kind}/{quote(org)}/repos?per_page=100&page={page}", auth)
                        break
                    except IngestError as e:
                        if "404" not in str(e):
                            raise
                if chunk is None:
                    raise IngestError(f"GitHub organisation/user '{org}' not found or not accessible")
                out += [{"name": r["name"], "url": r["clone_url"], "default_branch": r.get("default_branch", "")}
                        for r in chunk if not r.get("archived") and not r.get("disabled")]
                if len(chunk) < 100:
                    return out
                page += 1
        raise IngestError("provider must be 'github' or 'ado'")


def _http_json(url: str, auth: str):
    req = urllib.request.Request(url, headers={"Authorization": auth, "Accept": "application/json", "User-Agent": "tia"})
    try:
        with urllib.request.urlopen(airgap.checked(req, "repository download"), timeout=30) as r:
            return json.loads(r.read())
    except urllib.error.HTTPError as e:
        raise IngestError(f"{url.split('?')[0]} returned HTTP {e.code}")
    except (urllib.error.URLError, TimeoutError) as e:
        raise IngestError(f"cannot reach {urlsplit(url).netloc}: {e}")


def _clean(name: str) -> str:
    n = re.sub(r"[^A-Za-z0-9._-]", "-", name).strip("-.")
    if not n:
        raise IngestError("invalid repository name")
    return n


def _rmtree(path: Path):
    """rmtree that also removes git's read-only pack files (needed on Windows)."""
    def _retry(func, p, _exc):
        os.chmod(p, stat.S_IWRITE)
        func(p)
    if path.exists():
        shutil.rmtree(path, onerror=_retry)
