"""Read-only git access. Never executes repository code."""
from __future__ import annotations

import re
import subprocess
from pathlib import Path
from typing import Optional

_HEX40 = re.compile(r"[0-9a-f]{40}")
# Windows: paths longer than 260 characters (deep Java packages in a monorepo) fail with "Filename too long" unless git is told to use
# long paths; elsewhere the setting does nothing. Every git TIA runs passes it.
LONGPATHS = ("-c", "core.longpaths=true")


class GitError(Exception):
    pass


def _git(repo_path: str, *args: str, text: bool = True):
    try:
        r = subprocess.run(["git", *LONGPATHS, "-C", repo_path, *args], capture_output=True, check=False)
    except FileNotFoundError as e:  # git not installed
        raise GitError(str(e))
    if r.returncode != 0:
        raise GitError(r.stderr.decode("utf-8", "replace").strip() or f"git {args} failed")
    return r.stdout.decode("utf-8", "replace") if text else r.stdout


def _git_dir(repo_path: str) -> Optional[Path]:
    p = Path(repo_path)
    if (p / ".git").is_dir():
        return p / ".git"
    if (p / "HEAD").is_file() and (p / "objects").is_dir():          # a bare repository
        return p
    return None                                                      # a worktree/gitfile or something unusual: ask git


def _read_ref(gd: Path, ref: str, depth: int = 0) -> Optional[str]:
    """The commit a branch or HEAD points at, read straight from the repository's files (no process); None when it cannot be told this way."""
    if depth > 5 or ".." in ref:
        return None
    f = gd / ref
    try:
        if f.is_file():
            v = f.read_text(encoding="ascii").strip()
            if v.startswith("ref: "):
                return _read_ref(gd, v[5:].strip(), depth + 1)
            return v if _HEX40.fullmatch(v) else None
        packed = gd / "packed-refs"
        if ref.startswith("refs/") and packed.is_file():
            for line in packed.read_text(encoding="ascii", errors="replace").splitlines():
                if line and line[0] not in "#^" and line.endswith(" " + ref):
                    sha = line.split(" ", 1)[0]
                    return sha if _HEX40.fullmatch(sha) else None
    except (OSError, UnicodeDecodeError):
        return None
    return None


def resolve_rev(repo_path: str, rev: str) -> str:
    """The commit a revision names. HEAD and plain branch names are read from the repository's own files (a git process costs tens of
    milliseconds, which adds up across hundreds of repositories per analysis); everything else - tags, shas, expressions - goes through git."""
    if rev == "HEAD" or (rev and re.fullmatch(r"[A-Za-z0-9._/-]+", rev) and not _HEX40.fullmatch(rev)):
        gd = _git_dir(repo_path)
        if gd is not None:
            sha = _read_ref(gd, "HEAD") if rev == "HEAD" else (_read_ref(gd, "refs/heads/" + rev) if not rev.startswith("refs/") else _read_ref(gd, rev))
            if sha:
                return sha
    return _git(repo_path, "rev-parse", "--verify", f"{rev}^{{commit}}").strip()


def list_files(repo_path: str, rev: str) -> list[str]:
    out = _git(repo_path, "ls-tree", "-r", "--name-only", rev)
    return [l for l in out.splitlines() if l]


def list_tree(repo_path: str, rev: str) -> dict[str, str]:
    """Regular files at a revision: path -> git blob id (content identity; submodules and symlinks are skipped)."""
    out = _git(repo_path, "ls-tree", "-r", "-z", rev, text=False)
    tree = {}
    for entry in out.split(b"\0"):
        if not entry:
            continue
        meta, path = entry.split(b"\t", 1)
        mode, typ, sha = meta.decode().split()
        if typ == "blob" and mode in ("100644", "100755"):
            tree[path.decode("utf-8", "surrogateescape")] = sha
    return tree


def read_blobs(repo_path: str, shas: list) -> dict[str, bytes]:
    """Contents of the given blobs in one git process (git cat-file --batch)."""
    if not shas:
        return {}
    request = "".join(f"{s}\n" for s in shas).encode()
    try:
        r = subprocess.run(["git", *LONGPATHS, "-C", repo_path, "cat-file", "--batch"], input=request,
                           capture_output=True, check=False)
    except FileNotFoundError as e:
        raise GitError(str(e))
    if r.returncode != 0:
        raise GitError(r.stderr.decode("utf-8", "replace").strip() or "git cat-file failed")
    out, buf, pos = {}, r.stdout, 0
    while pos < len(buf):
        nl = buf.index(b"\n", pos)
        head = buf[pos:nl].decode().split()
        if len(head) != 3:
            raise GitError(f"blob not found: {head[0] if head else '?'}")
        size = int(head[2])
        out[head[0]] = buf[nl + 1:nl + 1 + size]
        pos = nl + 1 + size + 1
    return out


def read_file(repo_path: str, rev: str, path: str) -> str:
    return _git(repo_path, "show", f"{rev}:{path}")


def read_tree(repo_path: str, rev: str) -> dict[str, str]:
    """All text files at a revision (binary / undecodable files are skipped)."""
    files = {}
    for p in list_files(repo_path, rev):
        raw = _git(repo_path, "show", f"{rev}:{p}", text=False)
        try:
            files[p] = raw.decode("utf-8")
        except UnicodeDecodeError:
            continue
    return files


def commit_messages(repo_path: str, base: str, head: str, limit: int = 500) -> list[tuple[str, str]]:
    """The commits in base..head (newest first) with their full messages: [(sha, message)]. Read-only; the merge commits are included."""
    out = _git(repo_path, "log", f"--max-count={int(limit)}", "--format=%H%x00%B%x1e", f"{base}..{head}")
    res = []
    for rec in out.split("\x1e"):
        rec = rec.strip("\r\n")
        if "\x00" in rec:
            sha, msg = rec.split("\x00", 1)
            res.append((sha.strip(), msg.strip()))
    return res


def changed_files(repo_path: str, base: str, head: str) -> list[tuple[str, str]]:
    out = _git(repo_path, "diff", "--name-status", "--no-renames", base, head)
    res = []
    for line in out.splitlines():
        if not line.strip():
            continue
        status, path = line.split("\t", 1)
        res.append((status[0], path))
    return res
