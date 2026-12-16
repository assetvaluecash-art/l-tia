"""Where an analysis reads a repository from (docs/plans/CARDS-AND-PR-TESTING-PLAN.md 1.5).

An analysis needs five things about the changed repository: which commit a revision names, the repository's facts at a commit, the files
changed between two commits, the configuration side of the change, and the commits in between (for issue keys). Two sources give them:

* GitSource  - a git repository TIA may read: a developer's own checkout (command line, tests) or a scan workspace that exists only while a
               scan runs. Nothing is kept from it except the cards the scan stores.
* CardSource - the cards alone: per-file facts (file_extracts), repository extracts (extractions), commit cards and change records. No code
               is read; a card that is missing raises CardsMissing ("scan needed"), never a read of the code.

CardsMissing is a GitError, so every caller that already handles an unreadable revision handles a missing card the same way.
"""
from __future__ import annotations

from typing import Optional

from . import EXTRACTOR_VERSION, configkeys, gitutil


class CardsMissing(gitutil.GitError):
    def __init__(self, repo: str, commit: str, what: str = "cards"):
        self.repo, self.commit, self.what = repo, commit, what
        super().__init__(f"the {what} of '{repo}' at {str(commit)[:12]} are not available: a scan is needed")


class GitSource:
    kind = "git"

    def __init__(self, path: str):
        self.path = path

    def resolve(self, rev: str) -> str:
        return gitutil.resolve_rev(self.path, rev)

    def extract(self, repo: str, rev: str, store, strip: tuple, exclude: tuple = ()):
        from .impact import _extract
        return _extract(repo, self.path, rev, store, strip, exclude)

    def changed_files(self, base: str, head: str) -> list:
        return gitutil.changed_files(self.path, base, head)

    def config_change(self, base: str, head: str, changed: list, base_functions, head_functions, exclude: tuple = ()) -> dict:
        return configkeys.analyse(self.path, base, head, changed, base_functions, head_functions, exclude)

    def commit_messages(self, base: str, head: str) -> list:
        return gitutil.commit_messages(self.path, base, head)


class CardSource:
    """A repository read from its cards only. `repo` is the registered name."""
    kind = "cards"

    def __init__(self, store, repo: str, latest: Optional[str] = None):
        self.store, self.repo, self.latest = store, repo, latest
        self._cards: dict = {}

    def card(self, commit: str) -> dict:
        if commit not in self._cards:
            c = self.store.get_commit_card(self.repo, commit) if self.store else None
            if c is None:
                raise CardsMissing(self.repo, commit, "commit card")
            self._cards[commit] = c
        return self._cards[commit]

    def resolve(self, rev: str) -> str:
        if rev in (None, "", "HEAD"):
            if not self.latest:
                raise CardsMissing(self.repo, "HEAD", "scanned head")
            return self.latest
        rev = str(rev).lower()
        if len(rev) == 40 and self.store and self.store.has_commit_card(self.repo, rev):
            return rev
        raise CardsMissing(self.repo, rev, "commit card")

    def extract(self, repo: str, rev: str, store, strip: tuple, exclude: tuple = ()):
        commit = self.resolve(rev)
        ex = (store or self.store).get_extract(repo, commit, EXTRACTOR_VERSION, strip, exclude) if (store or self.store) else None
        if ex is None:
            raise CardsMissing(repo, commit, "facts")
        return ex

    def changed_files(self, base: str, head: str) -> list:
        """git diff --name-status --no-renames, from the two file lists."""
        b, h = self.card(base)["tree"], self.card(head)["tree"]
        out = [("D" if p not in h else "M", p) for p in b if p not in h or h[p] != b[p]]
        out += [("A", p) for p in h if p not in b]
        return sorted(out, key=lambda x: x[1])

    def config_change(self, base: str, head: str, changed: list, base_functions, head_functions, exclude: tuple = ()) -> dict:
        b, h = self.card(base).get("config"), self.card(head).get("config")
        if not b or not h:
            raise CardsMissing(self.repo, head if not h else base, "configuration fingerprints")
        return configkeys.analyse_snapshots(b, h, changed, exclude)

    def commit_messages(self, base: str, head: str) -> list:
        """[(sha, message)] in base..head, newest first, as the scan recorded them: the first line and the issue keys it found (the rest of a
        message is never kept). Without a change record, the commit cards from head back to base are used."""
        rec = self.store.get_change_record(self.repo, base, head) if self.store else None
        if rec is None:
            rec, seen, cur = [], set(), head
            while cur and cur != base and cur not in seen and len(rec) < 500:
                seen.add(cur)
                try:
                    c = self.card(cur)
                except CardsMissing:
                    break
                rec.append({"commit": cur, "subject": c.get("subject") or "", "issue_keys": c.get("issue_keys") or []})
                cur = (c.get("parents") or [None])[0]
        return [(r["commit"], ((r.get("subject") or "") + ("\n\n" + " ".join(r["issue_keys"]) if r.get("issue_keys") else "")).strip())
                for r in rec]


def as_source(x):
    """A source as given, or a GitSource for a path (the form every caller used before sources existed)."""
    return x if hasattr(x, "config_change") else GitSource(x)
