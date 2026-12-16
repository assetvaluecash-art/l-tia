"""The TIA Code Scanner (docs/plans/CARDS-AND-PR-TESTING-PLAN.md phase 7): TIA's code reader on its own - no server, no database.

The customer runs it in their own build pipeline or network, on a checkout they already have. It reads the code there, makes the cards
with the same extractor (and extractor version) as the server, and sends only the cards to TIA. Connections go out from the customer to
TIA; TIA never connects to the customer's repositories and never sees code.

    python -m tia.scan baseline --repo orders                                   # the default branch's head (first time)
    python -m tia.scan push     --repo orders                                   # a push to the tracked branch
    python -m tia.scan pr       --repo orders --base origin/main --pr 12 [--wait] [--github-repo acme/orders]
    python -m tia.scan pr ... --print-cards cards.json                          # dry run: write what would be sent, send nothing

Environment: TIA_URL (the server), TIA_SCANNER_TOKEN (a service token with the `scanner` role; add `viewer` for --wait), TIA_CARD_KEY
(the key of the configuration fingerprints: held by the customer, never sent), GITHUB_TOKEN (only to post the PR comment with --wait).
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.request
from typing import Optional

from .. import EXTRACTOR_VERSION, configkeys, gitutil
from ..models import RepoExtract
from .cards import card_commit, record_changes

BATCH_CARDS = 500
BATCH_BYTES = 4_500_000
RETRY_DELAYS = (2, 5, 15, 30, 60)          # a call that fails for a reason that passes (the network, 429, 5xx) is tried again


class ScannerError(Exception):
    pass


class _Passing(Exception):
    """A failure worth trying again."""


class CollectStore:
    """What a scan stores, kept in memory instead: the cards to send."""
    tenant_id = "code-scanner"

    def __init__(self):
        self.facts: dict = {}           # file key -> RepoExtract
        self.raw: dict = {}             # file key -> reads / fingerprints
        self.extracts: dict = {}        # (commit, exclude) -> RepoExtract
        self.commits: dict = {}         # commit -> commit card
        self.changes: list = []

    def get_file_extracts(self, keys):
        return {k: self.facts[k] for k in keys if k in self.facts}

    def put_file_extracts(self, items, overwrite=False):
        self.facts.update(items)

    def get_file_cards(self, keys):
        return {k: self.raw[k] for k in keys if k in self.raw}

    def put_file_cards(self, items):
        self.raw.update(items)

    def get_extract(self, repo, commit, version, strip=(), exclude=()):
        return self.extracts.get((commit, tuple(exclude)))

    def has_extract(self, repo, commit, version, strip=(), exclude=()):
        return (commit, tuple(exclude)) in self.extracts

    def put_extract(self, ex: RepoExtract):
        self.extracts[(ex.commit, tuple(ex.exclude_patterns or ()))] = ex

    def put_commit_card(self, card):
        self.commits[card["commit"]] = card

    def has_commit_card(self, repo, commit):
        return commit in self.commits

    def get_commit_card(self, repo, commit):
        return self.commits.get(commit)

    def put_change_record(self, repo, base, head, rows):
        self.changes.append({"base": base, "head": head, "commits": rows})


class Client:
    def __init__(self, url: str, token: Optional[str]):
        self.url, self.token = url.rstrip("/"), token

    def call(self, method: str, path: str, body=None, raw: bool = False, timeout: int = 120, sleep=time.sleep):
        """One API call, tried again after RETRY_DELAYS when it fails for a reason that passes (no connection, a timeout, HTTP 429 or 5xx):
        a long upload from a pipeline survives a network blip. Every call the scanner makes is safe to repeat (cards are keyed)."""
        for attempt in range(len(RETRY_DELAYS) + 1):
            try:
                return self._call(method, path, body, raw, timeout)
            except _Passing as e:
                if attempt == len(RETRY_DELAYS):
                    raise ScannerError(str(e))
                print(f"TIA Code Scanner: {e}; trying again in {RETRY_DELAYS[attempt]}s", file=sys.stderr)
                sleep(RETRY_DELAYS[attempt])

    def _call(self, method: str, path: str, body=None, raw: bool = False, timeout: int = 120):
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(self.url + path, data=data, method=method,
                                     headers={"Content-Type": "application/json", "Accept": "application/json", "User-Agent": "tia-code-scanner",
                                              **({"Authorization": f"Bearer {self.token}"} if self.token else {})})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                b = r.read()
        except urllib.error.HTTPError as e:
            detail = e.read().decode("utf-8", "replace")[:500]
            if e.code == 429 or e.code >= 500:
                raise _Passing(f"{method} {path}: HTTP {e.code} {detail}")
            raise ScannerError(f"{method} {path}: HTTP {e.code} {detail}")
        except (urllib.error.URLError, TimeoutError, ConnectionError) as e:
            raise _Passing(f"cannot reach TIA at {self.url}: {e}")
        return b.decode("utf-8", "replace") if raw else (json.loads(b) if b else None)


def make_cards(path: str, repo: str, commits: list, strip: tuple, exclude_sets: list, key: bytes, change: Optional[tuple] = None,
               progress=None) -> CollectStore:
    """Cards of these commits of the checkout at `path` (any git repository: a CI checkout, a mirror)."""
    st = CollectStore()
    excludes = tuple(tuple(e) for e in exclude_sets) or ((),)
    for c in commits:
        if progress:
            progress("reading", note=f"commit {c[:12]}")
        card_commit(st, repo, path, c, tuple(strip), excludes, key)
    if change:
        record_changes(st, repo, path, change[0], change[1])
    return st


class _Empty:
    """A CollectStore's commit cards, extracts and change records without its file cards (payload_of on it builds no file cards)."""

    def __init__(self, st: CollectStore):
        self.facts, self.raw, self.commits, self.extracts, self.changes = {}, {}, st.commits, st.extracts, st.changes


def payload_of(st: CollectStore, repo: str) -> dict:
    """Exactly what the scanner sends: file cards, commit cards, repository extracts, change records. --print-cards writes this."""
    return {"repository": repo, "extractor_version": EXTRACTOR_VERSION,
            "file_cards": {**{k: v.to_dict() for k, v in sorted(st.facts.items())}, **dict(sorted(st.raw.items()))},
            "commit_cards": [st.commits[c] for c in sorted(st.commits)],
            "extracts": [{"commit": c, "exclude": list(e), "extract": ex.to_dict()} for (c, e), ex in sorted(st.extracts.items())],
            "change_records": st.changes}


def _card(st: CollectStore, k: str):
    return st.facts[k].to_dict() if k in st.facts else st.raw[k]


def send(client: Client, st: CollectStore, repo: str, scan_id: str, progress=None) -> dict:
    """Send the cards TIA does not hold yet, in batches; each card is turned into JSON only when its batch is sent (a repository of 50,000
    files is never held twice in memory)."""
    payload = {k: v for k, v in payload_of(_Empty(st), repo).items() if k != "file_cards"}
    keys = sorted(st.facts) + sorted(st.raw)
    have = set(client.call("POST", f"/api/v1/scans/{scan_id}/have", {"keys": keys})["have"])
    todo = [k for k in keys if k not in have]
    sent, batch, size = 0, {}, 0
    for k in todo:
        v = _card(st, k)
        n = len(json.dumps(v))
        if batch and (len(batch) >= BATCH_CARDS or size + n > BATCH_BYTES):
            client.call("PUT", f"/api/v1/scans/{scan_id}/cards", {"cards": batch})
            sent += len(batch)
            if progress:
                progress("creating_cards", done=sent, total=len(todo))
            batch, size = {}, 0
        batch[k], size = v, size + n
    if batch:
        client.call("PUT", f"/api/v1/scans/{scan_id}/cards", {"cards": batch})
        sent += len(batch)
    for card in payload["commit_cards"]:
        exs = [x["extract"] for x in payload["extracts"] if x["commit"] == card["commit"]]
        client.call("PUT", f"/api/v1/scans/{scan_id}/commit", {"card": {k: v for k, v in card.items() if k not in ("repo", "source")},
                                                               "extracts": exs})
    return {"file_cards_sent": sent, "file_cards_already_held": len(have), "commit_cards": len(payload["commit_cards"])}


def _rev(path: str, ref: str) -> str:
    try:
        return gitutil.resolve_rev(path, ref)
    except gitutil.GitError as e:
        raise ScannerError(f"'{ref}' is not a commit in {path}: {e}")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="python -m tia.scan", description="TIA Code Scanner: read code here, send only cards to TIA.")
    ap.add_argument("mode", choices=("baseline", "push", "pr"))
    ap.add_argument("--repo", required=True, help="the repository's name in TIA (registered with scanner: true)")
    ap.add_argument("--path", default=".", help="the checkout to read (default: the current directory)")
    ap.add_argument("--head", default="HEAD", help="the commit to scan (default HEAD)")
    ap.add_argument("--base", help="pr: the target branch as fetched in this checkout, e.g. origin/main")
    ap.add_argument("--pr", type=int, help="pr: the pull request number")
    ap.add_argument("--title", help="pr: its title (issue keys in it are linked)")
    ap.add_argument("--branch", help="pr: its source branch")
    ap.add_argument("--server", default=os.environ.get("TIA_URL"), help="TIA's address (default $TIA_URL)")
    ap.add_argument("--wait", action="store_true", help="pr: wait for the analysis, print the summary, post the PR comment")
    ap.add_argument("--github-repo", help="with --wait: owner/name to post the PR comment to, with $GITHUB_TOKEN")
    ap.add_argument("--print-cards", metavar="FILE", help="dry run: write exactly what would be sent to FILE and send nothing")
    ap.add_argument("--strip", action="append", default=None, help="dry run only: gateway prefixes (the server says them otherwise)")
    ap.add_argument("--exclude", action="append", default=None, help="dry run only: exclude patterns")
    a = ap.parse_args(argv)
    path = os.path.abspath(a.path)
    head = _rev(path, a.head)
    key = configkeys.card_key(f"code-scanner|{a.repo}")
    commits, change, analyse = [head], None, None
    if a.mode == "pr":
        if not a.base or a.pr is None:
            ap.error("pr needs --base and --pr")
        try:
            base = gitutil._git(path, "merge-base", _rev(path, a.base), head).strip()
        except gitutil.GitError:
            raise ScannerError(f"no common history between {a.base} and {a.head}: fetch more history (fetch-depth: 0)")
        commits, change = [base, head], (base, head)
        analyse = {"base": base, "head": head, **({"pr_title": a.title} if a.title else {}), **({"pr_branch": a.branch} if a.branch else {}),
                   "target_branch": a.base.split("/", 1)[-1]}
    trigger = {"pr": "pull_request"}.get(a.mode, a.mode)

    if a.print_cards:
        st = make_cards(path, a.repo, commits, tuple(a.strip or ()), [[]] + ([a.exclude] if a.exclude else []), key, change)
        with open(a.print_cards, "w", encoding="utf-8") as f:
            json.dump(payload_of(st, a.repo), f, indent=1, sort_keys=True, default=str)
        print(f"wrote {a.print_cards}: {len(st.facts) + len(st.raw)} file cards, {len(st.commits)} commit cards; nothing was sent")
        return 0
    if not a.server:
        ap.error("--server or $TIA_URL is required (or --print-cards for a dry run)")
    client = Client(a.server, os.environ.get("TIA_SCANNER_TOKEN"))
    start = client.call("POST", "/api/v1/scans", {"repository": a.repo, "commit": head, "trigger": trigger, "pull_request": a.pr,
                                                  "extractor_version": EXTRACTOR_VERSION})
    sid = start["scan_id"]

    def progress(stage, done=None, total=None, note=None):
        try:
            client.call("POST", f"/api/v1/scans/{sid}/stage", {"stage": stage, "done": done, "total": total, "note": note})
        except ScannerError:
            pass
    progress("fetching", note="the checkout this pipeline already has")
    t0 = time.time()
    st = make_cards(path, a.repo, commits, tuple(start["strip_prefixes"]), start["exclude_sets"], key, change, progress)
    progress("creating_cards", note=f"{len(st.facts) + len(st.raw)} file cards")
    sent = send(client, st, a.repo, sid, progress)
    progress("removing_code", note="the Code Scanner kept nothing; the checkout belongs to your pipeline")
    first = st.extracts.get((head, ()))
    files = {"listed": len((st.commits.get(head) or {}).get("tree") or {}), "read": len(st.facts), "reused": 0,
             "not_understood": [{"path": f.get("file"), "reason": f.get("error")} for f in (first.files_failed if first else [])]}
    done = client.call("POST", f"/api/v1/scans/{sid}/complete", {"files": files, "analyse": analyse,
                                                                 "change_record": st.changes[0] if st.changes else None})
    print(f"TIA Code Scanner: {a.mode} {head[:12]} of {a.repo}: {sent['file_cards_sent']} file cards sent, "
          f"{sent['file_cards_already_held']} already held, {sent['commit_cards']} commit card(s); {time.time() - t0:.1f}s; scan {sid}")
    if a.mode == "pr" and a.wait and done.get("job_id"):
        return _wait(client, done["job_id"], a)
    return 0


def _wait(client: Client, job_id: str, a) -> int:
    t_end = time.time() + 1800
    while time.time() < t_end:
        j = client.call("GET", f"/api/v1/jobs/{job_id}")
        if j["status"] in ("succeeded", "failed", "cancelled"):
            break
        time.sleep(3)
    else:
        print("the analysis did not finish within 30 minutes; see TIA")
        return 1
    if j["status"] != "succeeded":
        print(f"the analysis {j['status']}: {j.get('error')}")
        return 1
    aid = (j.get("result") or {}).get("analysis_id")
    comment = client.call("GET", f"/api/v1/impact-analyses/{aid}/comment", raw=True)
    print(comment)
    token = os.environ.get("GITHUB_TOKEN")
    if a.github_repo and token:
        from ..github import upsert_comment
        upsert_comment(a.github_repo, a.pr, comment, token)
        print(f"posted the PR comment on {a.github_repo}#{a.pr}")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except ScannerError as e:
        print(f"TIA Code Scanner: {e}", file=sys.stderr)
        sys.exit(2)
