"""Pull-request poller (docs/plans/RETRIEVER-PLAN.md 5.2, WP3.5, decision D8): live analyses for repositories no webhook reaches.

Every TIA_PR_POLL_SECONDS (120 by default) a `pr_poll` job lists each remote repository's open pull requests through its Git host's API
(GitHub, GitLab, Bitbucket Cloud and Data Center, Azure DevOps). A new pull request or a new head queues a `polled_pull_request` job with
the SAME job key and group key a webhook event for that head would get (analysis_service.pr_event_job_key / pr_event_group_key), so a
webhook and the poller never analyse one head twice, and a newer push supersedes an older one. A pull request TIA tracks as open that is
no longer open is read once more to record merged or closed and its merge commit.

Repositories that received a webhook within TIA_PR_POLL_WEBHOOK_QUIET_S (one hour by default) are skipped: their events arrive anyway.
A polled analysis publishes nothing to the pull request unless TIA_PR_POLL_PUBLISH is on (a repository polled without a webhook is often
one TIA must not write to). Pure functions here take an injected `get(url, headers) -> JSON` so they are tested without a network.
"""
from __future__ import annotations

import os
import urllib.parse
from typing import Callable, Optional

GetJson = Callable[[str, dict], object]


def interval_s(env=None) -> int:
    env = os.environ if env is None else env
    try:
        return max(30, int(env.get("TIA_PR_POLL_SECONDS") or 120))
    except ValueError:
        return 120


def enabled(env=None) -> bool:
    env = os.environ if env is None else env
    return (env.get("TIA_PR_POLL") or "on").strip().lower() not in ("0", "off", "false", "no")


def publish_polled(env=None) -> bool:
    env = os.environ if env is None else env
    return (env.get("TIA_PR_POLL_PUBLISH") or "").strip().lower() in ("1", "on", "true", "yes")


def webhook_quiet_s(env=None) -> int:
    env = os.environ if env is None else env
    try:
        return max(0, int(env.get("TIA_PR_POLL_WEBHOOK_QUIET_S") or 3600))
    except ValueError:
        return 3600


# ---- where a repository lives -------------------------------------------------------------------------------------------------
def locate(url: str, provider: str, env=None) -> Optional[dict]:
    """{"provider", "api", "full_name", ...} for a remote repository's clone URL, or None when its host is not one TIA polls."""
    env = os.environ if env is None else env
    u = urllib.parse.urlsplit(url or "")
    host = (u.hostname or "").lower()
    parts = [p for p in u.path.strip("/").removesuffix(".git").split("/") if p]
    if not host or len(parts) < 2:
        return None
    if provider == "github" or host == "github.com":
        api = (env.get("TIA_GITHUB_API_URL") or ("https://api.github.com" if host == "github.com" else f"https://{host}/api/v3")).rstrip("/")
        return {"provider": "github", "api": api, "full_name": "/".join(parts[:2]), "clone_url": url}
    if provider == "gitlab":
        base = (env.get("TIA_GITLAB_URL") or f"https://{host}").rstrip("/")
        return {"provider": "gitlab", "api": base + "/api/v4", "full_name": "/".join(parts), "clone_url": url}
    if provider == "bitbucket":
        if host == "bitbucket.org":
            return {"provider": "bitbucket", "api": "https://api.bitbucket.org/2.0", "full_name": "/".join(parts[:2]), "cloud": True, "clone_url": url}
        if parts[:1] == ["scm"]:
            parts = parts[1:]
        base = (env.get("TIA_BITBUCKET_URL") or f"https://{host}").rstrip("/")
        return {"provider": "bitbucket", "api": base + "/rest/api/1.0", "full_name": "/".join(parts[:2]), "cloud": False, "clone_url": url}
    if provider == "ado" or host in ("dev.azure.com",) or host.endswith(".visualstudio.com"):
        # https://dev.azure.com/{org}/{project}/_git/{repo}  or  https://{org}.visualstudio.com/{project}/_git/{repo}
        if "_git" not in parts:
            return None
        i = parts.index("_git")
        if host == "dev.azure.com":
            org_base, project = f"https://dev.azure.com/{parts[0]}", parts[1] if i >= 2 else None
        else:
            org_base, project = f"https://{host}", parts[0] if i >= 1 else None
        if not project or i + 1 >= len(parts):
            return None
        return {"provider": "ado", "api": org_base, "project": project, "repository": parts[i + 1], "full_name": f"{project}/{parts[i + 1]}",
                "clone_url": url}
    return None


def _headers(where: dict, token: Optional[str]) -> dict:
    h = {"Accept": "application/json", "User-Agent": "tia-pr-poller"}
    if token:
        if where["provider"] == "ado":
            import base64
            h["Authorization"] = "Basic " + base64.b64encode(f":{token}".encode()).decode()
        else:
            h["Authorization"] = f"Bearer {token}"
    return h


# ---- listing open pull requests (one page of up to 100 each; the newest first) ------------------------------------------------------
def list_open(where: dict, token: Optional[str], get: GetJson) -> list:
    """[{"pr", "head_sha", "base_ref", "title", "head_ref", "draft", ...host extras}] of the repository's open pull requests."""
    p, api, h = where["provider"], where["api"], _headers(where, token)
    q = urllib.parse.quote
    out = []
    if p == "github":
        for x in get(f"{api}/repos/{where['full_name']}/pulls?state=open&per_page=100&sort=updated&direction=desc", h) or []:
            out.append({"pr": int(x["number"]), "head_sha": x["head"]["sha"], "base_ref": x["base"]["ref"], "title": x.get("title"),
                        "head_ref": x["head"].get("ref"), "draft": bool(x.get("draft"))})
    elif p == "gitlab":
        for x in get(f"{api}/projects/{q(where['full_name'], safe='')}/merge_requests?state=opened&per_page=100&order_by=updated_at", h) or []:
            out.append({"pr": int(x["iid"]), "head_sha": x.get("sha"), "base_ref": x.get("target_branch"), "title": x.get("title"),
                        "head_ref": x.get("source_branch"), "draft": bool(x.get("draft") or x.get("work_in_progress")),
                        "project_id": str(x.get("project_id") or ""), "source_ref": x.get("source_branch")})
    elif p == "bitbucket" and where.get("cloud"):
        body = get(f"{api}/repositories/{where['full_name']}/pullrequests?state=OPEN&pagelen=50", h) or {}
        for x in body.get("values") or []:
            out.append({"pr": int(x["id"]), "head_sha": ((x.get("source") or {}).get("commit") or {}).get("hash"),
                        "base_ref": ((x.get("destination") or {}).get("branch") or {}).get("name"), "title": x.get("title"),
                        "head_ref": ((x.get("source") or {}).get("branch") or {}).get("name"), "draft": bool(x.get("draft")),
                        "source_ref": ((x.get("source") or {}).get("branch") or {}).get("name")})
    elif p == "bitbucket":
        proj, slug = where["full_name"].split("/", 1)
        body = get(f"{api}/projects/{q(proj)}/repos/{q(slug)}/pull-requests?state=OPEN&limit=100", h) or {}
        for x in body.get("values") or []:
            out.append({"pr": int(x["id"]), "head_sha": (x.get("fromRef") or {}).get("latestCommit"),
                        "base_ref": (x.get("toRef") or {}).get("displayId"), "title": x.get("title"),
                        "head_ref": (x.get("fromRef") or {}).get("displayId"), "draft": bool(x.get("draft")),
                        "source_ref": (x.get("fromRef") or {}).get("displayId")})
    elif p == "ado":
        body = get(f"{api}/{q(where['project'])}/_apis/git/repositories/{q(where['repository'])}/pullrequests"
                   f"?searchCriteria.status=active&$top=100&api-version=7.0", h) or {}
        for x in body.get("value") or []:
            out.append({"pr": int(x["pullRequestId"]), "head_sha": (x.get("lastMergeSourceCommit") or {}).get("commitId"),
                        "base_ref": str(x.get("targetRefName") or "").removeprefix("refs/heads/"), "title": x.get("title"),
                        "head_ref": str(x.get("sourceRefName") or "").removeprefix("refs/heads/"), "draft": bool(x.get("isDraft")),
                        "repository_id": (x.get("repository") or {}).get("id")})
    return [x for x in out if x.get("head_sha") and x.get("base_ref")]


def state_of(where: dict, token: Optional[str], number: int, get: GetJson) -> dict:
    """{"state": open | merged | closed, "merge_commit"} of one pull request."""
    p, api, h = where["provider"], where["api"], _headers(where, token)
    q = urllib.parse.quote
    if p == "github":
        x = get(f"{api}/repos/{where['full_name']}/pulls/{int(number)}", h) or {}
        st = "open" if x.get("state") == "open" else ("merged" if x.get("merged") or x.get("merged_at") else "closed")
        return {"state": st, "merge_commit": x.get("merge_commit_sha") if st == "merged" else None, "title": x.get("title")}
    if p == "gitlab":
        x = get(f"{api}/projects/{q(where['full_name'], safe='')}/merge_requests/{int(number)}", h) or {}
        st = {"opened": "open", "merged": "merged"}.get(x.get("state"), "closed")
        return {"state": st, "merge_commit": x.get("merge_commit_sha") if st == "merged" else None, "title": x.get("title")}
    if p == "bitbucket" and where.get("cloud"):
        x = get(f"{api}/repositories/{where['full_name']}/pullrequests/{int(number)}", h) or {}
        st = {"OPEN": "open", "MERGED": "merged"}.get(x.get("state"), "closed")
        return {"state": st, "merge_commit": (x.get("merge_commit") or {}).get("hash") if st == "merged" else None, "title": x.get("title")}
    if p == "bitbucket":
        proj, slug = where["full_name"].split("/", 1)
        x = get(f"{api}/projects/{q(proj)}/repos/{q(slug)}/pull-requests/{int(number)}", h) or {}
        st = {"OPEN": "open", "MERGED": "merged"}.get(x.get("state"), "closed")
        mc = ((x.get("properties") or {}).get("mergeCommit") or {}).get("id")
        return {"state": st, "merge_commit": mc if st == "merged" else None, "title": x.get("title")}
    if p == "ado":
        x = get(f"{api}/{q(where['project'])}/_apis/git/repositories/{q(where['repository'])}/pullrequests/{int(number)}?api-version=7.0", h) or {}
        st = {"active": "open", "completed": "merged"}.get(x.get("status"), "closed")
        return {"state": st, "merge_commit": (x.get("lastMergeCommit") or {}).get("commitId") if st == "merged" else None, "title": x.get("title")}
    raise ValueError(f"unknown provider {p!r}")


def job_payload(repo_name: str, where: dict, pr: dict) -> dict:
    """The polled job's payload; its "provider", "repo", "pr", "head_sha" and "base_ref" are what a webhook's job key is computed from."""
    return {"provider": where["provider"], "repo": repo_name, "pr": pr["pr"], "head_sha": pr["head_sha"], "base_ref": pr["base_ref"],
            "title": pr.get("title"), "head_ref": pr.get("head_ref"), "draft": pr.get("draft"), "full_name": where["full_name"],
            "polled": True}


# a host that refused for its rate limit is left alone for a while (all repositories on it): polling on would only burn the next quota
BACKOFF: dict = {}
BACKOFF_S = 900


def http_get(token_host_check: Callable[[str], bool], now=None) -> GetJson:
    """A GetJson over netsafe (outbound checks, air gap, size caps); a token is sent only to the repository's own host. A 403 or 429 (the
    host's rate limit, e.g. GitHub's 60 calls an hour without a token) stops calls to that host for BACKOFF_S."""
    import json as _json
    import time as _time

    from . import netsafe
    clock = now or _time.time

    def get(url: str, headers: dict):
        host = (urllib.parse.urlsplit(url).hostname or "").lower()
        if BACKOFF.get(host, 0) > clock():
            raise netsafe.FetchError(f"{host} limited the poller's calls: not asked again before {int(BACKOFF[host] - clock())} s")
        if "Authorization" in headers and not token_host_check(url):
            headers = {k: v for k, v in headers.items() if k != "Authorization"}
        status, body = netsafe.request("GET", url, headers=headers, deadline=30)
        if status in (403, 429):
            BACKOFF[host] = clock() + BACKOFF_S
            raise netsafe.FetchError(f"{host} answered HTTP {status} (rate limit or access): polling it again in {BACKOFF_S} s")
        if status != 200:
            raise netsafe.FetchError(f"{host} answered HTTP {status}")
        return _json.loads(body or b"null")
    return get


def same_host(where: dict) -> Callable[[str], bool]:
    api_host = (urllib.parse.urlsplit(where["api"]).hostname or "").lower()
    return lambda url: (urllib.parse.urlsplit(url).hostname or "").lower() == api_host


__all__ = ["enabled", "http_get", "interval_s", "job_payload", "list_open", "locate", "publish_polled", "same_host", "state_of", "webhook_quiet_s"]
