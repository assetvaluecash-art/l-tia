"""TIA HTTP API and web UI (TFD section 8). Requires the `api` extra.

Repositories are ingested from GitHub, Azure DevOps, any git URL, or (in development mode) a local path;
analyses run against the registered repositories. Analyses run synchronously here; the contract - POST
returns an analysis id, GET retrieves the immutable report - matches the asynchronous design.

Authentication and authorisation (PL-001, PL-002) live in authapi.py: with TIA_AUTH_REQUIRED every request is resolved to a principal
(service token, OIDC bearer token or browser session) that carries its TENANT and roles; without it (development) everyone is an
administrator on the deployment's one tenant. X-TIA-Readable-Repos can only narrow a principal's repository access, never widen it.
"""
from __future__ import annotations

import csv
import dataclasses
import hashlib
import io
import json
import uuid
from datetime import datetime, timezone
import os
import re
import threading
import logging
import time
from pathlib import Path
from typing import Any, Literal, Optional
from urllib.parse import quote as _url_quote

from fastapi import Body, FastAPI, Header, HTTPException, Query, Request, Response
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, PlainTextResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from . import airgap, authapi, kfadapter, kfinbox, kflinks, kfontology, kfreview, neo4jgraph, rbac, speccheck
from .graphdb import service as graphsvc
from . import chat as chatmod
from . import retriever as retrievermod
from .analysis_service import pr_event_group_key
from .chat.text import norm_route
from .chat import llm as chatllm
from .airgap import AirGapError
from .identity import current_principal
from .graphview import LEVELS, build_view, impact_overlay, landscape_stats, restrict
from .analysis_service import (KF_JOB_KINDS, KfBridgeBusy, KfBridgeError, ReviewConflict, safe_reason, VersionConflict, kf_bridge_run, kf_decide, kf_decision_list, neo4j_auto_sync,
                               kf_enqueue, kf_inbox_receive, kf_last_run, kf_next_poll, kf_node, kf_overlay, kf_review_decide, kf_review_get,
                               kf_item_for, kf_review_history, kf_review_measures, kf_reviews, kf_run_links, kf_settings, kf_settings_patch, kf_status, kf_unlink,
                               coordination_status, execute, notify_owners, group_key, job_key, landscape_extracts, pr_event_group_key, pr_event_job_key,
                               refresh_landscape, registration_secret, reproduce, rescan_landscape, resolve, sweep_next, sync_enqueue)
from .graphstore import LANDSCAPE, get_or_build
from .testscope import labels_of, rule_gaps, shared_components
from .automation import api_inventory, summarise_api, ui_inventory
from .coverage import assess_test_case, coverage_report, summary_of as summary_of_coverage
from .graph import build_graph
from .flows import design as design_of, flows as flows_of, render as render_flow
from .scripts import generate as generate_script
from .evidence import (KINDS as EVIDENCE_KINDS, RESULTS, EvidenceError, EvidenceStore, parse_builds, parse_coverage, parse_deployments,
                       parse_edges, parse_junit, parse_otlp, parse_test_json)
from .enrich import deployment_view
from .temporal import compare as temporal_compare, consumers_of, deployed_at
from .incidents import investigate, parse_incident
from .retention import CHAT_DEFAULT_DAYS, audit_report
from . import calibration, findingfilter, ratelimit
from .kms import TenantKeyWrapper
from .saas import PlanError, TenantPlan, usage as saas_usage
from .policy import evaluate as evaluate_policy, required_owners
from .registry import RegistryError, merged_config, parse_registry
from . import itsm, mcp
from .report import redact_policy
from .tenantconfig import TenantConfig

EVIDENCE_MAX = 25 * 1024 * 1024
from .scrub import scrub_json
from .publish import PublishError, audit_publication, comment_scope, publish_to_github
from .reportpage import not_found_page, render_page
from .tenantconfig import DEFAULT as DEFAULT_CONFIG, ConfigConflict, ConfigError, diff as config_diff, parse as parse_config
from .scan.run import STAGES as SCAN_STAGES
from .webhooks import (ScmConfig, github_full_name, match_repo, parse_pull_request, parse_pull_request_state, parse_push, repo_key, verify_signature, with_stored_token,
                       with_tenant_config)
from . import CONFIG_VERSION, EXTRACTOR_VERSION, freshness, metrics, obs, tracing
from . import health as probes      # not 'health': create_app defines an endpoint function of that name
from .gate import GateError, TenantGate
from .jobs import JobQueue
from .repos import IngestError, RepoService, _clean
from .upload import CHUNK, Session, UploadConfig, UploadTooLarge
from .report import evidence_view, permalink, redact, redact_snapshot, render_comment
from .db import Database
from .access import AccessStore, MODES as ACCESS_MODES
from .githubapp import AppError, TokenSource, installation_tenant, my_installations, provider_mapped, scm_namespace
from .ado import AdoConfig, AdoError
from . import scmhosts
from . import ado as ado_mod
from .secretstore import SecretStore
from .store import Store

WEB = Path(__file__).parent / "web"


class KfScopeIn(BaseModel):
    """One domain and product line a repository serves, as Knowledge Fabric's Ingestion Studio offers them (GET /api/v1/kf/scope-options)."""
    model_config = ConfigDict(extra="forbid")
    domain: str = Field(..., min_length=1, max_length=200)
    product_line_id: str = Field(..., min_length=1, max_length=400, description="Knowledge Fabric's id: DOMAIN:<domain>|PRODUCT_LINE:<name>")
    product_line: Optional[str] = Field(None, max_length=200)
    function: Optional[str] = Field(None, max_length=200)


class RepoScopeIn(BaseModel):
    """PUT /api/v1/repositories/{name}/kf-scope: the Knowledge Fabric ingestion scope the repository is scanned under (empty: none)."""
    model_config = ConfigDict(extra="forbid")
    kf_scope: list[KfScopeIn] = Field(default_factory=list, max_length=5)
    kf_nature: Literal["technology_artifacts", "qe_assets"] = "technology_artifacts"


class RepoIn(BaseModel):
    url: Optional[str] = None
    path: Optional[str] = None
    name: Optional[str] = None
    token: Optional[str] = None
    branch: Optional[str] = None
    kf_scope: Optional[list[KfScopeIn]] = Field(None, max_length=5, description="the Knowledge Fabric domain and product line(s) this "
                                                                                 "repository serves (GET /api/v1/kf/scope-options)")
    kf_nature: Literal["technology_artifacts", "qe_assets"] = "technology_artifacts"
    scanner: bool = Field(False, description="cards come from the customer's Code Scanner; TIA never connects to the repository")


# ---- test pyramid results and the Code Scanner (CARDS-AND-PR-TESTING-PLAN phases 5 and 7) ----
class PyramidResult(BaseModel):
    item_id: str = Field(pattern=r"^tp-[0-9a-f]{16}$")
    status: str = Field(pattern=r"^(written|passed|failed|skipped)$")
    test_name: Optional[str] = Field(None, max_length=300)
    file: Optional[str] = Field(None, max_length=500)
    run_url: Optional[str] = Field(None, max_length=1000)

class PyramidResults(BaseModel):
    results: list[PyramidResult] = Field(max_length=2000)


class ScanStartIn(BaseModel):
    repository: str = Field(max_length=200)
    commit: str = Field(pattern=r"^[0-9a-f]{40}$")
    trigger: Literal["baseline", "push", "pull_request"] = "push"
    pull_request: Optional[int] = None
    extractor_version: str = Field(max_length=200)

class ScanKeysIn(BaseModel):
    keys: list[str] = Field(max_length=500_000)

class ScanCommitIn(BaseModel):
    card: dict
    extracts: list[dict] = Field(max_length=8)

class ScanStageIn(BaseModel):
    stage: str = Field(pattern=r"^(fetching|reading|understanding|creating_cards|removing_code)$")
    done: Optional[int] = None
    total: Optional[int] = None
    note: Optional[str] = Field(None, max_length=300)

class ScanCompleteIn(BaseModel):
    files: dict = Field(default_factory=dict)
    change_record: Optional[dict] = None
    analyse: Optional[dict] = None


class DiscoverIn(BaseModel):
    provider: str                       # github | ado | github-app (every repository of this organisation's GitHub App installations)
    org: Optional[str] = None
    project: Optional[str] = None       # required for ado
    token: Optional[str] = None
    api_base: Optional[str] = None      # on-prem Azure DevOps Server / GitHub Enterprise
    ingest: bool = True
    names: Optional[list[str]] = None   # ingest only these (default: all discovered)


class UploadIn(BaseModel):
    name: str                           # repository name; uploading the same name again adds a revision


class PublishIn(BaseModel):
    repository: str                     # registered repository the pull request belongs to
    pr: int
    head_sha: Optional[str] = None      # default: the analysed revision
    comment: bool = True
    check_run: bool = True


class InstallationIn(BaseModel):
    installation_id: int
    code: str                           # GitHub's user-authorisation code from the installation redirect: proof the caller can see the installation


class AccessIn(BaseModel):
    mode: Optional[str] = None
    grants: Optional[list[str]] = None      # user ids; replaces the grants of a 'restricted' repository


class ConfigIn(BaseModel):
    config: dict
    comment: Optional[str] = None
    expected_version: Optional[int] = Field(None, description="the version you edited; a newer one answers 409 (nothing is saved)")


class SyncIn(BaseModel):
    token: Optional[str] = None


class DiscoveredDecisionIn(BaseModel):
    """A repository listed under "seen but not registered" (GET /api/v1/repositories/discovered)."""
    model_config = ConfigDict(extra="forbid")
    provider: str = Field(..., max_length=20)
    full_name: str = Field(..., min_length=1, max_length=300)
    action: Literal["register", "ignore"]
    name: Optional[str] = Field(None, max_length=200, description="the name to register it under (default: from its URL)")


class ChangeRecordIn(BaseModel):
    change_record: Optional[str] = Field(None, max_length=40)


class VerdictIn(BaseModel):
    finding_id: str = Field(..., pattern=r"^F\d{1,6}$")
    verdict: str = Field(..., pattern="^(confirmed|false_positive|irrelevant)$")
    comment: Optional[str] = Field(None, max_length=1000)


class AckIn(BaseModel):
    team: str = Field(..., min_length=1, max_length=120)
    comment: Optional[str] = Field(None, max_length=1000)


class ApprovalIn(BaseModel):
    owner: str = Field(..., min_length=1, max_length=120)
    decision: str = Field(..., pattern="^(approve|reject)$")
    comment: Optional[str] = Field(None, max_length=1000)


class TestCaseIn(BaseModel):
    title: str = Field("", max_length=500)
    steps: str = Field("", max_length=20000)
    expected: str = Field("", max_length=5000)
    entry_point: str = Field("", max_length=500)          # e.g. "POST /accounts/{id}/payments" or a page route
    id: Optional[str] = Field(None, max_length=200)


class ScriptIn(BaseModel):
    """POST /api/v1/automation/script: a user flow from one screen to another."""
    repo: str = Field(description="the repository whose front end the flow runs in")
    start: str = Field(alias="from", description="route of the first screen, e.g. /login")
    end: str = Field(alias="to", description="route of the last screen, e.g. /done")
    base_url: str = "http://localhost:3000"

    model_config = {"populate_by_name": True}


class RegistryIn(BaseModel):
    """An API registry to match to the endpoints in the code (tia.kflinks): its rows as the spreadsheet has them."""
    rows: list[dict[str, Any]] = Field(default_factory=list, max_length=100_000,
                                       description="registry rows, each a header -> value object (the spreadsheet's rows)")
    columns: dict[str, str] = Field(default_factory=dict, description="field -> header for key, service, method, path when not recognised")
    aliases: dict[str, str] = Field(default_factory=dict, description="registry service name -> TIA service")
    strip_prefixes: list[str] = Field(default_factory=list, description="gateway prefixes to remove from registry paths")


class Neo4jRegistryIn(BaseModel):
    """Read the registry from Knowledge Fabric's own nodes instead of rows: the property names of its (:label) nodes."""
    path: str
    method: Optional[str] = None
    service: Optional[str] = None




class KfDecisionIn(BaseModel):
    """POST /api/v1/kf/rule-proposals/{id}: a person's decision on a proposed (code rule, Knowledge Fabric Rule) pair; reset undoes one."""
    decision: Literal["confirm", "reject", "reset"]
    comment: Optional[str] = Field(None, max_length=1000)


class KfAliasIn(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)
    setting: Literal["system_aliases", "screen_aliases", "data_aliases"]
    from_: str = Field(..., alias="from", min_length=1, max_length=500, description="the TIA side: a service, a screen route or component, an entity or table")
    to: list[str] = Field(..., min_length=1, max_length=20, description="Knowledge Fabric names, or id:<64-hex entity id> to name one node exactly")


class KfSettingsPatchIn(BaseModel):
    """PATCH /api/v1/kf/settings: a partial change to the knowledge_fabric setting, saved as a new configuration version."""
    model_config = ConfigDict(extra="forbid")
    set: dict[str, Any] = Field(default_factory=dict, description="settings to replace (enabled, customer_id, domains, poll_minutes, ...)")
    add_aliases: list[KfAliasIn] = Field(default_factory=list, max_length=500)
    remove_aliases: list[KfAliasIn] = Field(default_factory=list, max_length=500)
    expected_version: Optional[int] = Field(None, description="the configuration version you edited; a newer one answers 409")
    comment: Optional[str] = Field(None, max_length=500)


class PlaceIn(BaseModel):
    """A place in Knowledge Fabric's business tree: domain > product line > function > sub-function (docs/KF-BRIDGE.md section 11)."""
    model_config = ConfigDict(extra="forbid")
    domain: str = Field(..., min_length=1, max_length=200)
    product_line: str = Field(..., min_length=1, max_length=200)
    function: Optional[str] = Field(None, min_length=1, max_length=200)
    sub_function: Optional[str] = Field(None, min_length=1, max_length=200)


class KfProductsIn(BaseModel):
    """PUT /api/v1/kf/products/{repository}: where the repository (and, optionally, each of its services) sits. An empty list removes it."""
    model_config = ConfigDict(extra="forbid")
    places: list[PlaceIn] = Field(default_factory=list, max_length=5)
    services: dict[str, list[PlaceIn]] = Field(default_factory=dict, description="per-service places for services of this repository")
    expected_version: Optional[int] = Field(None, description="the configuration version you edited; a newer one answers 409")
    comment: Optional[str] = Field(None, max_length=500)


class KfReviewDecisionIn(BaseModel):
    """POST /api/v1/kf/reviews/{item_id}/decision (docs/KF-BRIDGE.md section 12)."""
    model_config = ConfigDict(extra="forbid")
    action: Literal["confirm", "choose", "confirm_with_alias", "reject", "defer", "reset"]
    kf_entity_id: Optional[str] = Field(None, max_length=200, description="the chosen candidate (choose, confirm_with_alias)")
    place: Optional[PlaceIn] = Field(None, description="another place (product_suggestion choose, product_conflict choose)")
    comment: Optional[str] = Field(None, max_length=1000)


class KfReviewBulkItem(KfReviewDecisionIn):
    item_id: str = Field(..., min_length=1, max_length=40)


class KfReviewBulkIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    decisions: list[KfReviewBulkItem] = Field(..., min_length=1, max_length=200)


class ResolveAnchor(BaseModel):
    model_config = ConfigDict(extra="forbid")
    type: Literal["issue_key", "pull_request", "commit", "repository", "service", "endpoint", "test_case"]
    value: str = Field(..., min_length=1, max_length=300)
    repository: Optional[str] = Field(None, max_length=200, description="narrows a pull request or commit to one repository")


class ResolveIn(BaseModel):
    """POST /query/tia/resolve: structured anchors only. Free text is refused: TIA never guesses a change from a question."""
    model_config = ConfigDict(extra="forbid")
    anchors: list[ResolveAnchor] = Field(..., min_length=1, max_length=20)
    customer_id: Optional[str] = Field(None, max_length=300)


class ChatComponentRef(BaseModel):
    model_config = ConfigDict(extra="ignore")
    node: str = Field(..., min_length=1, max_length=500)
    score: Optional[float] = Field(None, ge=0, le=1)


class ChatContextIn(BaseModel):
    """The `context` of the previous answer, sent back with a follow-up ("and its tests?"). Only components the caller can read are used."""
    model_config = ConfigDict(extra="ignore")
    components: list[ChatComponentRef] = Field(default_factory=list, max_length=5)
    intent: Optional[str] = Field(None, max_length=40)


class AskIn(BaseModel):
    """POST /api/v1/ask: a question in plain words, answered in tia.answer/1 (docs/plans/RETRIEVER-PLAN.md sections 10 and 11)."""
    model_config = ConfigDict(extra="forbid")
    question: str = Field(..., min_length=1, max_length=1000)
    conversation_id: Optional[str] = Field(None, pattern=r"^[0-9a-f-]{36}$", description="continue this conversation; absent: a new one")
    repository: Optional[str] = Field(None, max_length=200, description="answer from this repository only")
    intent: Optional[str] = Field(None, max_length=40, description="overrides the phrase rules for a one-question message (GET /api/v1/ask/intents)")
    detail: Literal["concise", "full"] = Field("concise", description="concise: 50 rows per part; full: 200")
    cursor: Optional[str] = Field(None, max_length=300, description="a part's next_cursor, sent with the same question: the next page of that part")
    choice: Optional[str] = Field(None, max_length=500, description="the value of an ask_back option (a node id, or repository#number)")


class ChatIn(BaseModel):
    """POST /api/v1/chat: a question in plain words about the code the caller may read (docs/plans/CHAT-PLAN.md)."""
    model_config = ConfigDict(extra="forbid")
    question: str = Field(..., min_length=1, max_length=1000)
    repository: Optional[str] = Field(None, max_length=200, description="answer from this repository only")
    component: Optional[str] = Field(None, max_length=500, description="a node id chosen from the previous answer's alternatives")
    intent: Optional[str] = Field(None, max_length=40, description="overrides the phrase rules: consumers, dependencies, tests, covers, "
                                                                    "flow, coverage or hotspots")
    top_n: Optional[int] = Field(None, ge=1, le=20, description="the page size (an older name for page_size)")
    page_size: Optional[int] = Field(None, ge=1, le=100, description="rows in the first page (default 10); the rest are paged or exported")
    conversation_id: Optional[str] = Field(None, pattern=r"^[0-9a-f-]{36}$", description="continue this conversation (from a previous "
                                                                                          "answer); absent: a new conversation starts")
    context: Optional[ChatContextIn] = None


class ChatVocabularyIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    word: str = Field(..., min_length=1, max_length=60, description="the word people use in questions")
    means: Optional[str] = Field(..., max_length=60, description="the word the code uses (null removes the entry)")


class ChatPageIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    offset: int = Field(0, ge=0, le=100000)
    limit: int = Field(10, ge=1, le=500)


class KfLinksIn(BaseModel):
    """POST /api/v1/graph/kf-links: link the mirrored graph to Knowledge Fabric's registry and test-case nodes (docs/NEO4J.md)."""
    registry: Optional[RegistryIn] = None
    registry_from_neo4j: Optional[Neo4jRegistryIn] = None
    registry_label: Optional[str] = Field(None, description="label of Knowledge Fabric's API registry nodes")
    registry_key: Optional[str] = Field(None, description="property holding the registry key (the rows' key column)")
    rel: str = "IMPLEMENTS"
    confirmed_only: bool = False
    testcase_label: Optional[str] = Field(None, description="label of Knowledge Fabric's test-case nodes")
    testcase_key: Optional[str] = Field(None, description="property holding the test case id")
    kf_customer_id: Optional[str] = Field(None, description="optional: must equal the Knowledge Fabric customer this organisation is bound "
                                                             "to (links are always made within the bound customer)")


class AnalysisIn(BaseModel):
    target: str
    head: Optional[str] = None          # branch, tag, or sha in the target repository
    pr: Optional[int] = None            # pull request number (alternative to head)
    base: Optional[str] = None          # default: the repository's default branch (merge-base is used)
    token: Optional[str] = None         # only needed to fetch a PR ref from a private remote
    repos: Optional[list[str]] = None   # scope; default: every registered repository
    revisions: dict[str, str] = {}      # other repositories: name -> ref (default: default branch)
    change_record: Optional[str] = None
    max_depth: Optional[int] = None     # lowers the tenant's configured limit (default: no limit), never raises it
    max_results: Optional[int] = None


log = logging.getLogger("tia.api")


def create_app(db: Database, tenant_id: str, workspace: str = ".tia-data/repos", allow_local: bool = False,
               allowed_hosts: Optional[list] = None, audit_key: Optional[bytes] = None,
               scm: Optional[ScmConfig] = None, uploads: Optional[UploadConfig] = None, gate_ttl: float = 5.0,
               default_quota: Optional[int] = None, secrets=None, hsts: bool = False,
               auth: Optional[authapi.AuthSettings] = None, auth_http: Optional[dict] = None, ado_cfg: Optional[AdoConfig] = None) -> FastAPI:
    auth = auth or authapi.AuthSettings()
    # With authentication on, interactive docs would be an unauthenticated map of the API.
    app = FastAPI(title="TIA - Technical Impact Analysis", **({"docs_url": None, "redoc_url": None, "openapi_url": None} if auth.required else {}))
    scm = scm or ScmConfig()
    ucfg = uploads or UploadConfig()
    upload_root = Path(workspace) / ".uploads"
    jobs = JobQueue(db)
    tokens = TokenSource(scm, db)
    ado_cfg = ado_cfg or AdoConfig()

    # One deployment serves many tenants: the authenticated principal names the tenant, and the services below are that tenant's own
    # (its store, its repository workspace, its quota gate, its secret store). Without authentication the one configured tenant is used.
    class Ctx:
        def __init__(self, tid: str):
            ws = str(Path(workspace) / tid) if auth.required else workspace      # tenants never share a clone directory
            self.tenant_id = tid
            self.store = Store(db, tid, audit_key)
            self.svc = RepoService(self.store, ws, allow_local=allow_local, allowed_hosts=allowed_hosts,
                                   token_provider=lambda r, _c=self: (ado_cfg.token or (_c.secrets.get_text("ado/token") if _c.secrets else None))
                                   if r.provider == "ado" else None)
            self.gate = TenantGate(db, tid, ws, default_quota, gate_ttl)
            self.access = AccessStore(db, tid)
            self.plan = TenantPlan(db, tid)
            # the platform's key-encryption key, or the tenant's own customer-managed key (BYOK) when the operator set one
            self.secrets = (SecretStore(db, tid, TenantKeyWrapper(lambda: self.plan.settings()["key_ref"], secrets.wrapper))
                            if secrets is not None else None)

    contexts: dict = {}
    ctx_lock = threading.Lock()

    def ctx_for(t: str) -> Ctx:
        c = contexts.get(t)
        if c is None:
            with ctx_lock:
                c = contexts.get(t)
                if c is None:
                    if len(contexts) >= 512:
                        contexts.clear()                                    # cheap objects; rebuilt on demand
                    c = contexts[t] = Ctx(t)
        return c

    def tid() -> str:
        return authapi.current_tenant.get() or str(tenant_id)

    class _Current:
        """Attribute access goes to the current request's tenant services."""

        def __init__(self, name):
            object.__setattr__(self, "_name", name)

        def __getattr__(self, attr):
            return getattr(getattr(ctx_for(tid()), self._name), attr)

    store, svc, gate = _Current("store"), _Current("svc"), _Current("gate")
    default = ctx_for(str(tenant_id))
    authn = authapi.Auth(db, str(tenant_id), auth, ctx_for, lambda t: ctx_for(t).secrets, **(auth_http or {}))

    limiter = ratelimit.RateLimiter(ratelimit.Limits(default_on=auth.required))
    app.state.rate_limiter = limiter

    @app.middleware("http")
    async def rate_limit(request: Request, call_next):
        """T17: token buckets per principal, per tenant and per unauthenticated client address (see tia.ratelimit)."""
        p = current_principal.get()
        principal = (p.token_id or p.user_id or p.actor) if p is not None and p.kind != "system" else None
        wait = limiter.check(request.url.path, request.method, tid() if principal else None, principal, ratelimit.client_address(request))
        if wait:
            metrics.RATE_LIMITED.labels(caller="principal" if principal else "anonymous").inc()
            return JSONResponse({"detail": "too many requests: slow down and retry", "code": "rate_limited"}, status_code=429,
                                headers={"Retry-After": str(max(1, int(wait + 0.999))), "X-TIA-Code": "rate_limited"})
        return await call_next(request)

    @app.middleware("http")
    async def tenant_lifecycle(request: Request, call_next):
        """A suspended tenant gets 403 and an offboarded one 410 on every API call, the report page and the webhook."""
        path = request.url.path
        if path.startswith(("/api/", "/analyses/")) and path != "/api/v1/health":
            try:
                await run_in_threadpool(gate.check_active)
                await run_in_threadpool(lambda: ctx_for(tid()).plan.check_region())       # PL-015: never serve a tenant of another region
            except (GateError, PlanError) as e:
                metrics.GATE_DENIALS.labels(code=e.code).inc()
                return JSONResponse({"detail": e.detail, "code": e.code}, status_code=e.status_code, headers={"X-TIA-Code": e.code})
        return await call_next(request)

    app.state.auth = authn
    authapi.install(app, authn, lambda t: authapi.current_tenant.set(t))

    @app.middleware("http")
    async def failed_auth_limit(request: Request, call_next):
        """Outside authentication: an address whose requests keep failing authentication is slowed down (T17)."""
        client = ratelimit.client_address(request)
        wait = limiter.failed_auth_blocked(client)
        if wait and request.url.path not in ratelimit.EXEMPT:
            metrics.RATE_LIMITED.labels(caller="failed_auth").inc()
            return JSONResponse({"detail": "too many failed authentications: retry later", "code": "rate_limited"}, status_code=429,
                                headers={"Retry-After": str(max(1, int(wait + 0.999))), "X-TIA-Code": "rate_limited"})
        resp = await call_next(request)
        if resp.status_code == 401:
            limiter.charge_failed_auth(client)
        return resp

    @app.middleware("http")
    async def transport_security(request: Request, call_next):
        """HSTS on https requests (directly, or behind a TLS-terminating proxy that says so)."""
        resp = await call_next(request)
        if hsts and (request.url.scheme == "https" or request.headers.get("x-forwarded-proto") == "https"):
            resp.headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"
        return resp

    quiet_routes = {"/healthz", "/readyz", "/metrics", "/api/v1/health"}

    @app.middleware("http")
    async def observe(request: Request, call_next):
        """Outermost: request id, trace span, metrics and one structured log line for every request, including refused ones."""
        rid = obs.new_request_id(request.headers.get("x-request-id"))
        token = obs.request_id_var.set(rid)
        method = request.method if request.method in ("GET", "POST", "PUT", "DELETE", "PATCH", "HEAD", "OPTIONS") else "OTHER"
        metrics.HTTP_IN_FLIGHT.inc()
        t0, status, route = time.perf_counter(), 500, "unmatched"
        try:
            with tracing.span("http.request", "server", parent=tracing.parse_traceparent(request.headers.get("traceparent")),
                              method=method) as sp:
                try:
                    resp = await call_next(request)
                    status = resp.status_code
                    matched = request.scope.get("route")
                    route = getattr(matched, "path", None) or "unmatched"
                    sp.set(route=route, status=status)
                    if status >= 500:
                        sp.status = "error"
                    resp.headers["X-Request-ID"] = rid
                    resp.headers["X-Trace-Id"] = sp.trace_id
                    return resp
                finally:
                    dur = time.perf_counter() - t0               # still inside the span: the log line carries its trace and span ids
                    metrics.HTTP_REQUESTS.labels(method=method, route=route, status=status).inc()
                    metrics.HTTP_DURATION.labels(method=method, route=route).observe(dur)
                    (obs.http_log.debug if route in quiet_routes else obs.http_log.info)(
                        "request", extra={"method": method, "route": route, "status": status, "duration_ms": round(dur * 1000, 2)})
        finally:
            metrics.HTTP_IN_FLIGHT.dec()
            obs.request_id_var.reset(token)

    metrics.BUILD_INFO.labels(extractors=EXTRACTOR_VERSION, config=CONFIG_VERSION).set(1)
    probes.register_collectors(db, tenant_id, default.store, ttl=float(os.environ.get("TIA_METRICS_CACHE_TTL", "5")))

    def github_token(repo_url: Optional[str] = None, full: Optional[str] = None, hint=None, explicit: Optional[str] = None) -> Optional[str]:
        """The GitHub credential for a repository of this tenant: what the caller supplied, else an installation token (GitHub App), else the
        interim token. A GitHub App problem is reported as what it means."""
        if explicit:
            return explicit
        try:
            return tokens.token_for(tid(), repo_url, full, hint, fallback=scm_now().github_token)
        except AppError as e:
            raise HTTPException(503 if e.code in ("not_configured", "bad_key") else 502 if e.code == "unreachable" else 424, str(e))

    def scm_now():
        """The connector configuration with the token the tenant has stored (encrypted) if none is set in the environment."""
        return with_stored_token(scm, ctx_for(tid()).secrets)

    def within_plan(what: str, adding: int = 1):
        """PL-014: refuse an action that would exceed the tenant's plan (nothing already stored is touched)."""
        try:
            ctx_for(tid()).plan.check(what, adding)
        except PlanError as e:
            metrics.GATE_DENIALS.labels(code=e.code).inc()
            store.audit("plan_limit_reached", what=what, detail=e.detail)
            raise HTTPException(e.status_code, e.detail, headers={"X-TIA-Code": e.code})

    def room(adding: int = 0):
        """Refuse work that grows storage once the tenant's quota is used up."""
        try:
            gate.check_room(adding)
        except GateError as e:
            metrics.GATE_DENIALS.labels(code=e.code).inc()
            raise HTTPException(e.status_code, e.detail, headers={"X-TIA-Code": e.code})

    def declared(request: Request) -> int:
        v = request.headers.get("content-length")
        return int(v) if v and v.isdigit() else 0

    def audience(h):
        """Repositories the caller may see: what the principal may read, narrowed (never widened) by the X-TIA-Readable-Repos header."""
        asked = [x.strip() for x in h.split(",") if x.strip()] if h else None
        allowed = readable(current_principal.get())
        if allowed is None:
            return asked
        return sorted(set(allowed) & set(asked)) if asked is not None else sorted(allowed)

    def readable(p):
        """None = every repository of the tenant; otherwise the names this principal may read (service-token scope, SCM mirror, grants)."""
        if p is None or p.kind == "system":
            return None
        return ctx_for(p.tenant_id).access.readable(p, ctx_for(p.tenant_id).svc.list())

    def visible(name: str) -> bool:
        allowed = readable(current_principal.get())
        return allowed is None or name in allowed

    def public_if_visible(r: dict) -> dict:
        """Details (branches, commit, location) of a repository only to someone who may read it; the registrar of a hosted repository may not be one."""
        return r if visible(r["name"]) else {"name": r["name"], "provider": r.get("provider"), "note": "registered; you do not have access to read it"}

    def require_repo(name: str):
        """A repository the caller cannot read does not exist for them."""
        if not visible(name):
            raise HTTPException(404, f"repository '{name}' is not registered")

    def wrap(fn, *a, **k):
        try:
            return fn(*a, **k)
        except IngestError as e:
            raise HTTPException(400, str(e))

    app.mount("/vendor", StaticFiles(directory=WEB / "vendor"), name="vendor")

    def landscape(names: Optional[list] = None) -> dict:
        return landscape_extracts(svc, store, names)

    def current_graph(ex: dict):
        """The persisted graph version for these extracts; the head advances when this is the whole landscape."""
        cfg = store.effective_config()
        g, gid, _ = get_or_build(store, ex, tuple(cfg.strip_prefixes), cfg.test_naming)
        if len(ex) == len(svc.list()):
            if store.set_head(LANDSCAPE, gid):
                store.audit("graph_version_advanced", graph=gid, repos={r: e.commit for r, e in sorted(ex.items())})
                if neo4j_auto_sync():
                    mirror_to_neo4j(g, gid, ex)                  # the Neo4j mirror follows the landscape; a failure is audited, never raised
                kf_trigger("TIA graph changed")
        return g, gid

    def mirror_to_neo4j(g, gid: str, ex: dict, raise_errors: bool = False) -> dict:
        """Write this landscape version into the graph store (tia.graphdb; docs/plans/RETRIEVER-PLAN.md 4.3): a versioned delta write,
        verified, then flipped. PostgreSQL keeps the facts it is rebuilt from."""
        try:
            if neo4jgraph.config_from_env() is None:
                raise neo4jgraph.Neo4jUnavailable("Neo4j is not configured (set NEO4J_URI, NEO4J_USER and NEO4J_PASSWORD)")
        except (neo4jgraph.Neo4jUnavailable, AirGapError) as e:
            store.audit("neo4j_sync_failed", graph=gid, reason=safe_reason(e))
            if raise_errors:
                raise HTTPException(503, safe_reason(e))
            return {"error": safe_reason(e)}
        out = graphsvc.write_landscape(store, g, gid, ex, [{"name": r.name, "scan_status": r.scan_status,
                                                           "last_scanned_at": getattr(r, "last_scanned_at", None)} for r in svc.list()], svc) or {}
        if out.get("skipped") and raise_errors:
            raise HTTPException(409, "a Knowledge Fabric bridge run of this organisation is writing the graph: try again shortly")
        if out.get("error") and raise_errors:
            raise HTTPException(503, f"Neo4j sync failed: {out['error']}")
        return out

    # ---- UI / meta ----------------------------------------------------------------------------------
    @app.get("/", include_in_schema=False)
    def index():
        return FileResponse(WEB / "index.html")

    @app.get("/spec-check", include_in_schema=False)
    def spec_check_page():
        return FileResponse(WEB / "spec-check.html")

    @app.get("/healthz", include_in_schema=False)
    def healthz():
        """Liveness: the process is serving. No dependencies."""
        return probes.liveness()

    @app.get("/readyz", include_in_schema=False)
    def readyz(response: Response):
        """Readiness of the platform (database, schema, workspace, queue consumers); never about analysis completeness or tenant status."""
        code, body = probes.readiness(db, tenant_id, workspace)
        response.status_code = code
        return body

    @app.get("/metrics", include_in_schema=False)
    def metrics_endpoint(request: Request):
        ok, why = probes.metrics_allowed(request.client.host if request.client else None, request.headers.get("authorization"))
        if not ok:
            return PlainTextResponse(why + "\n", status_code=403)
        return PlainTextResponse(metrics.REGISTRY.render(), media_type="text/plain; version=0.0.4; charset=utf-8")

    # ---- tenant configuration (versioned; every change is a new immutable version) ---------------------------------------------
    CFG = "/api/v1/tenant/config"

    def actor_of(h: Optional[str]) -> str:
        p = current_principal.get()
        if p is not None and p.kind != "system":
            return p.actor                                  # the authenticated principal; a header can no longer name someone else
        return h if h and re.fullmatch(r"[A-Za-z0-9@._ -]{1,64}", h) else "api"          # development mode only

    KF_REPO_MAPS = ("repository_products",)                    # keyed by repository
    KF_SERVICE_MAPS = ("service_products", "system_aliases")    # keyed by service
    KF_OTHER_MAPS = ("screen_aliases", "data_aliases")          # keyed by routes, components, entities: no repository to check

    def kf_config_view(cfg: dict) -> dict:
        """The knowledge_fabric part of a configuration as the caller may see it: for a principal who cannot read every repository, the
        alias and product maps keep only the entries of readable repositories (hardening plan 1.4)."""
        kf = (cfg or {}).get("knowledge_fabric")
        if not isinstance(kf, dict) or all_readable():
            return cfg
        ok = readable_set() or set()
        repo_of = (kf_last_run(store) or {}).get("service_repos") or {}
        kf, withheld = dict(kf), 0
        for k in KF_REPO_MAPS + KF_SERVICE_MAPS + KF_OTHER_MAPS:
            m = kf.get(k)
            if not isinstance(m, dict):
                continue
            keep = {n: v for n, v in m.items() if (n in ok if k in KF_REPO_MAPS else repo_of.get(n) in ok if k in KF_SERVICE_MAPS else False)}
            withheld += len(m) - len(keep)
            kf[k] = keep
        if withheld:
            kf["entries_withheld"] = withheld
        return {**cfg, "knowledge_fabric": kf}

    def kf_diff_view(changes: list) -> list:
        if all_readable():
            return changes
        maps = tuple(f"knowledge_fabric.{k}" for k in KF_REPO_MAPS + KF_SERVICE_MAPS + KF_OTHER_MAPS)
        return [c for c in changes if not str(c.get("path", "")).startswith(maps)]

    @app.get(CFG)
    def get_tenant_config():
        """The configuration in force (defaults filled in), the built-in defaults, and who set it."""
        cfg = store.effective_config()
        meta = store.get_config_version(cfg.version) if cfg.version else None
        return {"id": cfg.id, "version": cfg.version, "is_default": cfg.is_default, "config": kf_config_view(cfg.to_dict()), "defaults": DEFAULT_CONFIG.to_dict(),
                **({k: meta[k] for k in ("comment", "actor", "created_at")} if meta else {})}

    @app.post(CFG + "/validate")
    def validate_tenant_config(body: ConfigIn):
        """Dry run: every problem with a configuration, or what it would change. Saves nothing."""
        try:
            new = parse_config(body.config)
        except ConfigError as e:
            return {"valid": False, "problems": e.problems}
        return {"valid": True, "config": new.to_dict(), "changes": config_diff(store.effective_config().to_dict(), new.to_dict())}

    def kf_operator_keys_check(raw) -> None:
        """The Knowledge Fabric customer is bound by the operator: a configuration may repeat the binding but not name another customer."""
        kf = (raw or {}).get("knowledge_fabric") if isinstance(raw, dict) else None
        if not isinstance(kf, dict):
            return
        b = store.kf_binding()
        for key, bound in (("customer_id", b["customer_id"]), ("kf_tenant_id", b["kf_tenant_id"])):
            if kf.get(key) not in (None, "", bound):
                raise HTTPException(422, {"message": "invalid configuration", "problems": [
                    f"knowledge_fabric.{key} is bound by the operator (python -m tia.tenants kf-bind) and cannot be changed here"]})

    @app.put(CFG)
    def put_tenant_config(body: ConfigIn, x_tia_actor: Optional[str] = Header(None)):
        """Save a new version (a no-op when identical to the current one). Invalid configurations are refused with every problem listed."""
        kf_operator_keys_check(body.config)
        from .kfsettings import canonical as kf_canon
        new_kf = (body.config or {}).get("knowledge_fabric") if isinstance(body.config, dict) else None
        if not all_readable() and kf_canon(new_kf if isinstance(new_kf, dict) else {}) != kf_canon(store.effective_config().knowledge_fabric):
            raise HTTPException(403, "the knowledge_fabric setting covers every repository of the tenant: only a principal who may read all of "
                                     "them can change it")
        try:
            r = store.put_config(body.config, body.comment, actor_of(x_tia_actor), expected_version=body.expected_version)
        except ConfigConflict as e:
            raise HTTPException(409, {"message": str(e), "version": e.version})
        except ConfigError as e:
            raise HTTPException(422, {"message": "invalid configuration", "problems": e.problems})
        if r["created"]:
            store.audit("tenant_config_changed", version=r["version"], id=r["id"], actor=actor_of(x_tia_actor), comment=body.comment,
                        changes=[c["path"] for c in r["changes"]])
            if any(c["path"].startswith("knowledge_fabric") for c in r["changes"]):
                kf_trigger("Knowledge Fabric setting changed")
        return r

    @app.get(CFG + "/versions")
    def tenant_config_versions(limit: int = 50):
        return store.list_config_versions(min(max(limit, 1), 500))

    @app.get(CFG + "/versions/{n}")
    def tenant_config_version(n: int):
        v = store.get_config_version(n)
        if not v:
            raise HTTPException(404, "unknown configuration version")
        return {**v, "config": kf_config_view(v["config"])}

    @app.get(CFG + "/diff")
    def tenant_config_diff(from_version: int, to_version: int):
        """Setting-by-setting differences between two versions (0 = the built-in defaults)."""
        def settings(n):
            if n == 0:
                return DEFAULT_CONFIG.to_dict()
            v = store.get_config_version(n)
            if not v:
                raise HTTPException(404, f"unknown configuration version {n}")
            return v["config"]
        return {"from": from_version, "to": to_version, "changes": kf_diff_view(config_diff(settings(from_version), settings(to_version)))}

    @app.post(CFG + "/versions/{n}/restore")
    def tenant_config_restore(n: int, x_tia_actor: Optional[str] = Header(None)):
        """Roll back by saving an old version's settings as a NEW version: history is never rewritten."""
        v = store.get_config_version(n)
        if not v:
            raise HTTPException(404, "unknown configuration version")
        r = store.put_config(v["config"], f"restored from version {n}", actor_of(x_tia_actor))
        if r["created"]:
            store.audit("tenant_config_changed", version=r["version"], id=r["id"], actor=actor_of(x_tia_actor),
                        comment=f"restored from version {n}", changes=[c["path"] for c in r["changes"]])
        return r

    @app.get("/api/v1/tenant")
    def tenant_state():
        """This tenant's own lifecycle status and storage use against its quota (approximate: row sizes plus workspace bytes)."""
        return gate.summary()

    @app.get("/api/v1/health")
    def health():
        return {"status": "ok", "repositories": len(svc.list())}

    @app.get("/api/v1/config")
    def config():
        return {"allow_local_paths": allow_local, "allowed_git_hosts": allowed_hosts or [],
                "auth": "required" if auth.required else "none (development mode)"}

    # ---- repositories -------------------------------------------------------------------------------------
    def kf_scope_checked(scope_in: list, nature: str) -> tuple[list, bool]:
        """A repository's ingestion scope, validated (shape, Knowledge Fabric ids) and checked against the bound customer's configured
        domains and product lines when Knowledge Fabric can be reached. -> (scope, verified). Raises HTTPException 422."""
        from .kfsettings import scope_entries
        problems: list = []
        scope = scope_entries([x.model_dump(exclude_none=True) for x in scope_in], problems)
        if problems:
            raise HTTPException(422, {"message": "invalid Knowledge Fabric scope", "problems": problems})
        if not scope:
            return [], False
        opts = kf_scope_options_now(quiet=True)
        if opts is None:
            return scope, False                                  # checked by every bridge run (gap scope_not_found)
        from . import kfcontext
        bad = kfcontext.check(scope, opts)
        if bad:
            raise HTTPException(422, {"message": "invalid Knowledge Fabric scope", "problems": bad})
        names = {p["id"]: p["name"] for d in opts["domains"] for p in d["product_lines"]}
        return [{**e, "product_line": names.get(e["product_line_id"], e["product_line"])} for e in scope], True

    def kf_scope_options_now(quiet: bool = False) -> Optional[dict]:
        """The bound customer's configured domains and product lines: Knowledge Fabric's ingestion context, else its Neo4j business tree."""
        from . import kfcontext
        b = store.kf_binding()
        if b["state"] != "confirmed":
            if quiet:
                return None
            raise HTTPException(409, "this organisation is not bound to a Knowledge Fabric customer: ask the operator to bind it")
        cfg = kfcontext.config_from_env()
        if cfg:
            try:
                return kfcontext.fetch(cfg, b["customer_id"])
            except kfcontext.KfContextError as e:
                if not quiet and neo4jgraph.config_from_env() is None:
                    raise HTTPException(503, safe_reason(e))
        if neo4jgraph.config_from_env() is None:
            if quiet:
                return None
            raise HTTPException(503, "neither Knowledge Fabric's ingestion service (TIA_KF_INGESTION_URL) nor its Neo4j (NEO4J_URI) is configured")
        try:
            drv, database = kf_driver()
        except HTTPException:
            if quiet:
                return None
            raise
        try:
            return kfcontext.from_catalog(neo4jgraph.kf_catalog(drv, b["customer_id"], b["kf_tenant_id"], database), b["customer_id"])
        finally:
            drv.close()

    def background_token_ok(tok: Optional[str], explicit: bool) -> bool:
        """Whether the worker can fetch with the registration's token: none is needed, the GitHub App gives its own, or the token can be
        kept for it (encrypted, in the organisation's secret store)."""
        return tok is None or (not explicit and tokens.uses_app) or ctx_for(tid()).secrets is not None

    @app.post("/api/v1/repositories")
    def add_repo(body: RepoIn, response: Response, x_tia_actor: Optional[str] = Header(None),
                 run_async: bool = Query(False, alias="async")):
        """Register a repository. async=true (what the web UI uses; recommended for large repositories): the repository is registered at
        once (its branches are read with git ls-remote) and its first scan runs as a background job that is retried, and continues from
        what it had saved, if it fails or its worker stops (202; follow the job with GET /api/v1/jobs/{id}). Without it the first scan runs
        inside this request. A token given here is kept, encrypted, for the background job; without a secret store on the server a
        repository registered with a token is scanned inside the request."""
        room()
        within_plan("repositories")
        s = kf_settings(store)
        if s["enabled"] and s["customer_id"] and s["scope_required_at_registration"] and not body.kf_scope:
            raise HTTPException(422, "select the Knowledge Fabric domain and product line this repository serves (kf_scope, from "
                                     "GET /api/v1/kf/scope-options): this organisation requires it at registration")
        scope, verified = kf_scope_checked(body.kf_scope or [], body.kf_nature) if body.kf_scope else ([], False)
        tok = body.token
        if tok is None and body.url and tokens.uses_app and github_full_name(body.url):
            tok = github_token(body.url)                      # a GitHub repository: clone with an installation token
        background = bool(run_async and body.url and not body.scanner and background_token_ok(tok, body.token is not None))
        r = wrap(svc.register, body.url, body.path, body.name, tok, body.branch, **({"scanner": True} if body.scanner else {}),
                 **({"scan": False} if background else {})).public()
        job = None
        if background:
            if body.token:
                ctx_for(tid()).secrets.put(registration_secret(r["name"]), body.token)
            job = sync_enqueue(jobs, tid(), r["name"], "baseline", delay_s=0)
            store.audit("scan_requested", repo=r["name"], job=job.get("job_id"), trigger="baseline")
            response.status_code = 202
        if scope:
            store.kf_set_repo_scope(r["name"], scope, body.kf_nature, verified, actor_of(x_tia_actor))
        refresh_landscape(svc, store)
        gate.invalidate()
        after_registration(r)
        out = public_if_visible(r)
        return {**out, **({"kf_scope": scope, "kf_nature": body.kf_nature, "kf_scope_verified": verified} if scope else {}),
                **({"job_id": job["job_id"], "scan": "queued"} if job else {}),
                **({"scan": "done", "note": "scanned inside the request: this server cannot keep the token for a background scan"}
                   if run_async and body.url and not background and not body.scanner else {})}

    def after_registration(r: dict) -> None:
        """A new repository closes its entry in "seen but not registered" (C.3); this may not fail the registration. (The scheduled sweep
        is started by the worker's watchdog, C.2, so registering queues no job.)"""
        try:
            if r.get("url"):
                key = repo_key(r["url"])
                for d in store.discovered("new"):
                    if d["clone_url"] and repo_key(d["clone_url"]) == key:
                        store.discovered_decide(d["provider"], d["full_name"], "registered", actor_of(None))
        except Exception:                                             # noqa: BLE001
            log.warning("after-registration steps failed", exc_info=True)

    # ---- freshness and repositories seen but not registered (CONSUMER-VALUE-PLAN C.3, C.4) ---------------------------------------
    def freshness_now(header: Optional[str] = None) -> dict:
        return freshness.landscape(svc.list(), store.get_head(LANDSCAPE), audience(header), store.discovered_count())

    @app.get("/api/v1/freshness")
    def freshness_view(x_tia_readable_repos: Optional[str] = Header(None)):
        """How current and complete the graph is: per readable repository its tracked branch, scanned commit, scan age, whether the remote
        has moved on (behind), failed or missing scans, and how many repositories send events to TIA without being registered; `line` is
        the one sentence the web UI shows under answers."""
        return freshness_now(x_tia_readable_repos)

    @app.get("/api/v1/repositories/discovered")
    def discovered_view(status: Literal["new", "ignored", "registered", "all"] = "new"):
        """Repositories whose webhooks reached TIA although they are not registered (newest first). Registering one makes its pushes and
        pull requests analysed."""
        rows = store.discovered(None if status == "all" else status)
        metrics.DISCOVERED_REPOS.set(store.discovered_count())
        return {"repositories": rows, "new": sum(1 for r in rows if r["status"] == "new") if status in ("new", "all") else store.discovered_count()}

    @app.post("/api/v1/repositories/discovered/decision")
    def discovered_decide(body: DiscoveredDecisionIn, response: Response, x_tia_actor: Optional[str] = Header(None),
                          run_async: bool = Query(False, alias="async")):
        """register: registers the repository from its clone URL (as POST /api/v1/repositories, async=true: its first scan runs in the
        background) and closes the entry; ignore: hides it (a new event does not bring it back; `status=ignored` lists it)."""
        rows = {(d["provider"], d["full_name"]): d for d in store.discovered(None)}
        d = rows.get((body.provider, body.full_name))
        if d is None:
            raise HTTPException(404, "no such repository was seen")
        if body.action == "ignore":
            store.discovered_decide(body.provider, body.full_name, "ignored", actor_of(x_tia_actor))
            store.audit("discovered_repository_ignored", provider=body.provider, repo=body.full_name)
            return {**d, "status": "ignored"}
        if not d["clone_url"]:
            raise HTTPException(400, "the event carried no clone URL: register the repository by its URL")
        out = add_repo(RepoIn(url=d["clone_url"], name=body.name), response, x_tia_actor=x_tia_actor, run_async=run_async)
        store.discovered_decide(body.provider, body.full_name, "registered", actor_of(x_tia_actor))
        return {**d, "status": "registered", "repository": out}

    @app.get("/api/v1/kf/scope-options")
    def kf_scope_options_view():
        """The Knowledge Fabric domains and product lines a repository can be scanned under: exactly what Knowledge Fabric's Ingestion
        Studio offers for this organisation's customer (its ingestion-context endpoint), or the customer's business tree in Neo4j."""
        return kf_scope_options_now()

    @app.get("/api/v1/kf/repository-scopes")
    def kf_repository_scopes_view():
        """Every readable repository's Knowledge Fabric ingestion scope (or none: such a repository is not linked)."""
        scopes = store.kf_repo_scopes()
        ok = readable_set()
        return {"repositories": [{"repo": r.name, **(scopes.get(r.name) or {"scope": [], "nature": None, "verified": False})}
                                 for r in sorted(svc.list(), key=lambda x: x.name) if ok is None or r.name in ok]}

    @app.put("/api/v1/repositories/{name}/kf-scope")
    def put_repo_scope(name: str, body: RepoScopeIn, x_tia_actor: Optional[str] = Header(None)):
        """Select the Knowledge Fabric domain(s) and product line(s) the repository serves, as Knowledge Fabric ingestion does: its code is
        linked only inside them on the next bridge run (an empty list: none, and it is not linked). Audited."""
        if name not in {r.name for r in svc.list()} or not visible(name):
            raise HTTPException(404, f"repository '{name}' is not registered")
        scope, verified = kf_scope_checked(body.kf_scope, body.kf_nature)
        out = store.kf_set_repo_scope(name, scope, body.kf_nature, verified, actor_of(x_tia_actor))
        kf_trigger("repository scope changed")
        return out

    @app.get("/api/v1/repositories")
    def list_repos():
        allowed = readable(current_principal.get())
        return [r.public() for r in svc.list() if allowed is None or r.name in allowed]

    def register_queued(url: str, name: str, tok: Optional[str], explicit: bool, run_async: bool) -> dict:
        """Register one discovered repository: with run_async its first scan is a background job (as POST /repositories?async=true)."""
        background = run_async and background_token_ok(tok, explicit)
        out = svc.register(url=url, name=name, token=tok, **({"scan": False} if background else {})).public()
        if background:
            if explicit and tok:
                ctx_for(tid()).secrets.put(registration_secret(out["name"]), tok)
            job = sync_enqueue(jobs, tid(), out["name"], "baseline", delay_s=0)
            out = {**out, "job_id": job["job_id"], "scan": "queued"}
        return out

    @app.post("/api/v1/repositories/discover")
    def discover(body: DiscoverIn, run_async: bool = Query(False, alias="async")):
        """List an organisation's repositories and (ingest) register them. async=true (what the web UI uses): each is registered at once
        and scanned in the background, so an organisation of hundreds of repositories is not one request."""
        if body.ingest:
            room()
        if body.provider == "github-app":
            return discover_app(body, run_async)
        if not body.org or not body.token:
            raise HTTPException(422, "org and token are required for this provider")
        found = wrap(svc.discover, body.provider, body.org, body.project, body.token, body.api_base)
        if not body.ingest:
            return {"discovered": found, "ingested": [], "failed": []}
        ok, failed = [], []
        for r in found:
            if body.names and r["name"] not in body.names:
                continue
            try:
                ok.append(register_queued(r["url"], r["name"], body.token, True, run_async))
            except IngestError as e:
                failed.append({"name": r["name"], "error": str(e)})
        if run_async and ok:
            refresh_landscape(svc, store)
        return {"discovered": found, "ingested": ok, "failed": failed}

    def discover_app(body: DiscoverIn, run_async: bool = False):
        if not tokens.uses_app:
            raise HTTPException(503, "the GitHub App is not configured on this server (TIA_GITHUB_APP_ID, TIA_GITHUB_APP_PRIVATE_KEY)")
        mine = my_installations(db, tid())
        if not mine:
            raise HTTPException(424, "no GitHub App installation is linked to this organisation yet")
        found, ok, failed = [], [], []
        try:
            for inst in mine:
                for r in tokens.app.repositories(inst["installation_id"]):
                    found.append({"name": r["name"], "url": r["clone_url"], "private": r["private"], "installation": inst["installation_id"]})
        except AppError as e:
            raise HTTPException(424, str(e))
        if not body.ingest:
            return {"discovered": found, "ingested": [], "failed": []}
        for r in found:
            if body.names and r["name"] not in body.names:
                continue
            try:
                tok = github_token(r["url"], hint=r["installation"])
                ok.append(public_if_visible(register_queued(r["url"], r["name"], tok, False, run_async)))
            except IngestError as e:
                failed.append({"name": r["name"], "error": str(e)})
        refresh_landscape(svc, store)
        gate.invalidate()
        return {"discovered": found, "ingested": ok, "failed": failed}

    @app.post("/api/v1/repositories/{name}/sync")
    def sync(name: str, body: SyncIn = SyncIn(), run_async: bool = Query(False, alias="async")):
        """Fetch the tracked branch and rescan. async=true queues it as a job (the answer is the job; follow GET /api/v1/jobs/{id})."""
        require_repo(name)
        room()
        if run_async:
            if name not in {r.name for r in svc.list()}:
                raise HTTPException(404, f"repository '{name}' is not registered")
            job = sync_enqueue(jobs, tid(), name, "manual", delay_s=0)
            store.audit("repository_sync_queued", name=name, job=job["job_id"])
            return {**job, "repository": name}
        try:
            repo = svc.get(name)
            tok = body.token or (github_token(repo.url) if tokens.uses_app and repo.provider == "github" else None)
            r = svc.sync(name, tok).public()
        except IngestError as e:
            refresh_landscape(svc, store)          # records the failed scan: relationships touching it become stale
            raise HTTPException(400, str(e))
        refresh_landscape(svc, store)
        gate.invalidate()
        return svc.get(name).public()

    @app.delete("/api/v1/repositories/{name}")
    def delete(name: str):
        require_repo(name)
        wrap(svc.remove, name)
        sec = ctx_for(tid()).secrets
        if sec is not None:
            try:
                sec.delete(registration_secret(name))         # a token kept for its background scans goes with it
            except Exception:                                 # noqa: BLE001
                log.warning("could not delete a repository's stored token", exc_info=True)
        refresh_landscape(svc, store)
        return {"deleted": name}

    # ---- code upload: a zip or a whole folder from the user's drive ----------------------------------------------
    def session(uid: str) -> Session:
        if not ucfg.enabled:
            raise HTTPException(403, "uploads are disabled on this server")
        try:
            return Session.open(upload_root, uid, ucfg, tid())
        except IngestError as e:
            raise HTTPException(404, str(e))

    def reject(s: Session, e: IngestError):
        """Any rejection discards the whole staged upload (fail closed) and is audited."""
        s.discard()
        store.audit("upload_rejected", name=s.m["name"], reason=str(e)[:300])
        raise HTTPException(413 if isinstance(e, UploadTooLarge) else 400, str(e))

    def write_batch(s: Session, files: list, paths: list):
        s.use_source("folder")
        for i, f in enumerate(files):
            s.add(paths[i] if i < len(paths) else f.filename, iter(lambda: f.file.read(CHUNK), b""))

    def guarded(s: Session, fn, *a):
        try:
            return fn(*a)
        except IngestError as e:
            reject(s, e)
        finally:
            s.flush()

    async def receive_archive(s: Session, request: Request, strip_root: str):
        s.use_source("archive")
        limit_mb = ucfg.max_bytes // (1024 * 1024)
        declared = request.headers.get("content-length")
        if declared and declared.isdigit() and int(declared) > ucfg.max_bytes:
            raise UploadTooLarge(f"upload exceeds the size limit ({limit_mb} MB)")
        zp, total = s.dir / "archive.zip", 0
        with open(zp, "wb") as f:
            async for chunk in request.stream():
                total += len(chunk)
                if total > ucfg.max_bytes:
                    raise UploadTooLarge(f"upload exceeds the size limit ({limit_mb} MB)")
                f.write(chunk)
        try:
            await run_in_threadpool(s.add_zip, zp, strip_root)
        finally:
            zp.unlink(missing_ok=True)

    async def archive_into(s: Session, request: Request, strip_root: str):
        try:
            await receive_archive(s, request, strip_root)
        except IngestError as e:
            reject(s, e)
        finally:
            s.flush()

    def finish_upload(s: Session) -> dict:
        label = f"Upload ({s.m['source']}): {s.m['files']} files, {s.m['bytes']} bytes"
        repo, sha, created = wrap(svc.commit_upload, s.m["name"], s.stage, label, s.m["files"], s.m["bytes"], s.m["skipped"])
        out = {"revision": sha, "files": s.m["files"], "bytes": s.m["bytes"], "skipped_files": s.m["skipped"],
               "unchanged": not created}
        s.discard()
        refresh_landscape(svc, store)
        return {**svc.get(repo.name).public(), **out}

    def upload_target(name: str) -> str:
        if not ucfg.enabled:
            raise HTTPException(403, "uploads are disabled on this server")
        n = wrap(_clean, name)
        if store.get_repo(n) is not None:
            require_repo(n)                               # adding a revision to a repository needs access to it
        existing = store.get_repo(n)
        if existing and existing.kind != "upload":
            raise HTTPException(400, f"a repository named '{n}' is already registered from {existing.provider}; "
                                     "choose another name")
        return n

    @app.post("/api/v1/uploads")
    def upload_start(body: UploadIn):
        room()
        n = upload_target(body.name)
        s = Session.create(upload_root, ucfg, tid(), n)
        return {"upload_id": s.sid, "name": n, "max_bytes": ucfg.max_bytes, "max_files": ucfg.max_files}

    @app.post("/api/v1/uploads/{uid}/files")
    async def upload_files(uid: str, request: Request):
        """A batch of folder files: parts named 'files' (and, in the same order, 'paths' with each relative path)."""
        s = session(uid)
        await run_in_threadpool(room, declared(request))
        form = await request.form(max_files=2000, max_fields=4000)
        files, paths = form.getlist("files"), [str(x) for x in form.getlist("paths")]
        await run_in_threadpool(guarded, s, write_batch, s, files, paths)
        return {"files": s.m["files"], "bytes": s.m["bytes"], "skipped_files": s.m["skipped"]}

    @app.put("/api/v1/uploads/{uid}/archive")
    async def upload_archive(uid: str, request: Request, strip_root: str = "auto"):
        """The whole zip as the raw request body (streamed to disk, never held in memory)."""
        s = session(uid)
        await run_in_threadpool(room, declared(request))
        await archive_into(s, request, strip_root)
        return {"files": s.m["files"], "bytes": s.m["bytes"], "skipped_files": s.m["skipped"]}

    @app.post("/api/v1/uploads/{uid}/commit")
    def upload_commit(uid: str):
        s = session(uid)
        if s.m.get("name") not in {r.name for r in svc.list()}:
            within_plan("repositories")
        if not s.m["files"]:
            raise HTTPException(400, "nothing has been uploaded yet")
        room(s.m["bytes"])                                  # the committed copy lives in the workspace as well
        return finish_upload(s)

    @app.delete("/api/v1/uploads/{uid}")
    def upload_cancel(uid: str):
        session(uid).discard()
        return {"cancelled": uid}

    @app.put("/api/v1/repositories/{name}/upload")
    async def upload_zip_once(name: str, request: Request, strip_root: str = "auto"):
        """One call for scripts: PUT the zip as the body; creates (or adds a revision to) the repository `name`."""
        await run_in_threadpool(room, declared(request))
        s = Session.create(upload_root, ucfg, tid(), upload_target(name))
        await archive_into(s, request, strip_root)
        await run_in_threadpool(room, s.m["bytes"])
        out = await run_in_threadpool(finish_upload, s)
        gate.invalidate()
        return out

    @app.get("/api/v1/repositories/{name}/revisions")
    def repo_revisions(name: str, limit: int = 50):
        require_repo(name)
        return wrap(svc.revisions, name, min(max(limit, 1), 500))

    @app.get("/api/v1/repositories/{name}/cards")
    def repo_cards(name: str, commit: Optional[str] = None):
        """What TIA keeps about a repository at a commit (default: its scanned head): the commit card - parents, time, subject line, issue
        keys, the file list (path -> git blob id) and a summary of the configuration snapshot (how many configuration files and reads; the
        fingerprints themselves are not shown) - and how many cards are kept. Never code (docs/CARD-FORMAT.md)."""
        require_repo(name)
        r = store.get_repo(name)
        if r is None:
            raise HTTPException(404, f"repository '{name}' is not registered")
        sha = commit or r.last_commit
        if r.kind == "local":
            return {"repo": name, "kind": "local", "commit": sha, "card": None, "counts": store.card_counts(name),
                    "note": "a local repository is read in place; it has no commit cards"}
        card = store.get_commit_card(name, sha) if sha else None
        if card is None:
            raise HTTPException(404, f"no commit card for '{name}' at {str(sha)[:12]}")
        cfg = card.pop("config") or {}
        card["config_summary"] = {"configuration_files": len(cfg.get("files") or {}), "reads": len(cfg.get("reads") or []),
                                  "keys": sum(len((e or {}).get("keys") or {}) for e in (cfg.get("files") or {}).values())}
        return {"repo": name, "kind": r.kind, "commit": sha, "card": card, "counts": store.card_counts(name)}

    # ---- who can read which repository (PL-002) ---------------------------------------------------------------
    @app.get("/api/v1/admin/repo-access")
    def repo_access_list():
        """How every repository is governed, who is granted, and how fresh the mirror of the source-code host's permissions is."""
        acc = ctx_for(tid()).access
        modes, grants, status = acc.modes(), acc.grants(), {s["repo"]: s for s in acc.status()}
        from .access import default_mode
        return {"freshness_limit_seconds": acc.age,
                "repositories": [{"name": r.name, "provider": r.provider, "mode": modes.get(r.name) or default_mode(r.provider),
                                  "explicit": r.name in modes, "grants": sorted(grants.get(r.name, ())), "mirror": status.get(r.name)}
                                 for r in svc.list()]}

    @app.put("/api/v1/admin/repo-access/{name}")
    def repo_access_set(name: str, body: AccessIn):
        acc = ctx_for(tid()).access
        if store.get_repo(name) is None:
            raise HTTPException(404, f"repository '{name}' is not registered")
        if body.mode is None and body.grants is None:
            raise HTTPException(422, "give a mode, grants, or both")
        known = {u["id"] for u in authn.ids(tid()).list_users()}
        if body.grants is not None and not set(body.grants) <= known:
            raise HTTPException(422, "grants must be ids of known users")
        try:
            if body.mode is not None:
                acc.set_mode(name, body.mode, actor_of(None))
            if body.grants is not None:
                acc.set_grants(name, body.grants, actor_of(None))
        except ValueError as e:
            raise HTTPException(422, str(e))
        store.audit("repo_access_changed", repo=name, mode=body.mode, grants=body.grants if body.grants is None else len(body.grants))
        return {"repository": name, "mode": acc.modes().get(name), "grants": sorted(acc.grants(name).get(name, ()))}

    @app.post("/api/v1/admin/repo-access/sync")
    def repo_access_sync():
        """Refresh the mirror of who the source-code host says can read each hosted repository. Needs a token with push access to them."""
        acc = ctx_for(tid()).access
        token = scm_now().github_token
        if tokens.uses_app:
            def token(r):                                          # one installation token per repository's installation
                return tokens.token_for(tid(), r.url)
        elif not token and not any(r.provider in ("gitlab", "bitbucket", "ado") for r in svc.list()):
            raise HTTPException(503, "no GitHub token is configured (TIA_GITHUB_TOKEN, or the tenant's stored github/token)")
        gh = token

        def per_repo(r):                                           # GitLab / Bitbucket / Azure DevOps repositories use their host's token
            if r.provider in ("gitlab", "bitbucket"):
                return host_token(r.provider)
            if r.provider == "ado":
                return ado_cfg.token or (ctx_for(tid()).secrets.get_text("ado/token") if ctx_for(tid()).secrets else None)
            return gh(r) if callable(gh) else gh
        res = acc.sync(svc.list(), per_repo, scm_now().github_api_url, ado_cfg=ado_cfg)
        store.audit("repo_access_synced", repositories=len(res), failed=[r["repo"] for r in res if not r["ok"]])
        return {"results": res}

    # ---- GitHub App installations of this organisation ---------------------------------------------------------------
    GHI = "/api/v1/admin/github/installations"

    @app.get(GHI)
    def installations_list():
        return {"app_configured": tokens.uses_app, "linking_available": bool(tokens.uses_app and scm.github_app_client_id and scm.github_app_client_secret),
                "installations": my_installations(db, tid())}

    @app.post(GHI)
    def installations_link(body: InstallationIn):
        """Link a GitHub App installation to this organisation. The caller must prove, through GitHub's own user authorisation, that they
        can see the installation: knowing its id is not enough."""
        if not tokens.uses_app:
            raise HTTPException(503, "the GitHub App is not configured on this server")
        try:
            info = tokens.app.installation(body.installation_id)
            if not tokens.app.user_sees_installation(body.code, body.installation_id, info["account"], info.get("account_type", "Organization")):
                store.audit("installation_link_refused", installation_id=str(body.installation_id), reason="the authorising GitHub user does not own the account")
                raise HTTPException(403, "the GitHub account you authorised does not own that installation")
        except AppError as e:
            raise HTTPException(503 if e.code in ("not_configured", "bad_key") else 502 if e.code == "unreachable" else 424, str(e))
        with db.tx(tid()) as c:
            outcome = c.execute("select tia_map_installation('github', %s, %s)", (str(body.installation_id), info["account"])).fetchone()[0]
        if outcome != "mapped":
            raise HTTPException(409, "that installation is already linked to an organisation")
        store.audit("installation_linked", installation_id=str(body.installation_id), account=info["account"])
        return {"installation_id": str(body.installation_id), "account": info["account"]}

    @app.delete(GHI + "/{iid}")
    def installations_unlink(iid: str):
        with db.tx(tid()) as c:
            ok = c.execute("select tia_unmap_installation('github', %s)", (iid,)).fetchone()[0]
        if not ok:
            raise HTTPException(404, "that installation is not linked to this organisation")
        tokens.app.forget(iid) if tokens.uses_app else None
        store.audit("installation_unlinked", installation_id=iid)
        return {"unlinked": iid}

    # ---- audit ----------------------------------------------------------------------------------------------
    @app.get("/api/v1/audit")
    def audit(limit: int = 100):
        return store.audit_events(min(max(limit, 1), 1000))

    @app.get("/api/v1/audit/verify")
    def audit_verify():
        return store.verify_audit()

    # ---- code graph ---------------------------------------------------------------------------------------------
    @app.get("/api/v1/graph")
    def graph(level: str = "service", repos: Optional[str] = None, q: Optional[str] = None,
              focus: Optional[str] = None, depth: int = 1, limit: int = 600,
              x_tia_readable_repos: Optional[str] = Header(None)):
        if level not in LEVELS:
            raise HTTPException(400, f"level must be one of {list(LEVELS)}")
        ex = landscape()
        if not ex:
            return {"level": level, "nodes": [], "edges": [], "stats": {"nodes": 0, "edges": 0, "total_nodes": 0,
                                                                         "total_edges": 0, "truncated": False, "limit": limit,
                                                                         "unresolved_call_sites": 0}}
        try:
            g, _ = current_graph(ex)
            view = build_view(ex, level, repos.split(",") if repos else None, q, focus, depth, min(max(limit, 10), 100_000), graph=g,
                              stale={r["key"]: r for r in store.list_relationships("stale")})
        except KeyError as e:
            raise HTTPException(404, str(e).strip("'\""))
        return restrict(view, audience(x_tia_readable_repos))

    @app.get("/api/v1/spec-check")
    def spec_check(repo: str, spec: Optional[str] = None, include_code_only: bool = True):
        """OpenAPI check: an OpenAPI (Swagger) document of a repository, YAML or JSON, against the code at its scanned head, endpoint by endpoint (tia.speccheck).
        Without spec: the repository's documents and the one declaring the most operations is checked."""
        require_repo(repo)
        ex = landscape()
        if repo not in ex:
            raise HTTPException(409, f"repository '{repo}' has not been scanned yet")
        g, gid = current_graph(ex)
        try:
            out = speccheck.check(ex[repo], g, spec, include_code_only)
        except KeyError as e:
            raise HTTPException(404, str(e).strip("'\""))
        r = next((x for x in svc.list() if x.name == repo), None)
        return {**out, "graph": gid, "branch": getattr(r, "default_branch", None), "last_synced": getattr(r, "last_synced", None)}

    def only_readable_inputs(v: dict) -> dict:
        """A graph version records which repository was at which commit: only those the caller may read."""
        allowed = readable(current_principal.get())
        inputs = v.get("inputs")
        if allowed is None or not isinstance(inputs, dict) or not isinstance(inputs.get("repos"), dict):
            return v
        return {**v, "inputs": {**inputs, "repos": {k: x for k, x in inputs["repos"].items() if k in allowed}}}

    @app.get("/api/v1/graph/versions")
    def graph_versions(limit: int = 50):
        head = store.get_head(LANDSCAPE)
        return {"head": head, "versions": [{**only_readable_inputs(v), "current": bool(head and head["graph_id"] == v["id"])}
                                           for v in store.list_graphs(min(max(limit, 1), 500))]}

    @app.get("/api/v1/graph/versions/{gid}")
    def graph_version(gid: str):
        v = next((x for x in store.list_graphs(500) if x["id"] == gid), None)
        if not v:
            raise HTTPException(404, "unknown graph version")
        return only_readable_inputs(v)

    @app.get("/api/v1/graph/relationships")
    def graph_relationships(state: Optional[str] = None, x_tia_readable_repos: Optional[str] = Header(None)):
        """Cross-repository relationships with their state: current, or stale with the reason (AC-011)."""
        if state not in (None, "current", "stale"):
            raise HTTPException(400, "state must be 'current' or 'stale'")
        ok = audience(x_tia_readable_repos)
        rows = [r for r in store.list_relationships(state) if ok is None or (r["consumer_repo"] in ok and r["provider_repo"] in ok)]
        return {"relationships": rows, "current": sum(1 for r in rows if r["state"] == "current"),
                "stale": sum(1 for r in rows if r["state"] == "stale")}

    @app.post("/api/v1/graph/rescan")
    def graph_rescan(run_async: bool = Query(False, alias="async")):
        """Full rescan of every repository (ignores caches), with drift detection against the incremental result. async=true queues it as a
        job (follow GET /api/v1/jobs/{id}); a large landscape should always use it."""
        if run_async:
            stamp = hashlib.sha256(f"graph_rescan:{tid()}:{time.time()}".encode()).hexdigest()
            job = jobs.enqueue(tid(), "graph_rescan", {"reason": "manual"}, stamp, group_key=f"graph_rescan:{tid()}")
            store.audit("graph_rescan_queued", job=job["job_id"])
            return job
        out = rescan_landscape(svc, store)
        allowed = readable(current_principal.get())
        if allowed is not None:                                  # which repositories exist, at which commit, with which errors: only for those readable
            out = {**out, "repositories": [x for x in out["repositories"] if x["repo"] in allowed]}
        return out

    def kf_trigger(reason: str) -> None:
        """Queue a bridge run when the setting asks for it (enabled and auto_relink). A queue problem is audited, never raised: the request
        that moved the graph or saved the setting must not fail because of the bridge."""
        try:
            s = kf_settings(store)
            if s["enabled"] and s["auto_relink"]:
                kf_enqueue(jobs, store.tenant_id, "kf_bridge", reason)
        except Exception as e:                                   # noqa: BLE001
            store.audit("kf_bridge_failed", reason=f"could not queue: {type(e).__name__}: {str(e)[:200]}")

    def kf_driver():
        cfg4j = neo4jgraph.config_from_env()
        if cfg4j is None:
            raise HTTPException(503, "Neo4j is not configured (set NEO4J_URI, NEO4J_USER and NEO4J_PASSWORD; it must be Knowledge Fabric's database)")
        try:
            return neo4jgraph.connect(cfg4j), cfg4j["database"]
        except (neo4jgraph.Neo4jUnavailable, AirGapError) as e:
            raise HTTPException(503, safe_reason(e))

    def require_all_repos(what: str):
        allowed = readable(current_principal.get())
        if allowed is not None and not {r.name for r in svc.list()} <= set(allowed):
            raise HTTPException(403, f"{what} uses every repository of the tenant: only a principal who may read all of them can do it")

    @app.get("/api/v1/graph/ontology")
    def graph_ontology(format: str = "json", download: bool = False):
        """TIA's software ontology and the TIA <-> Knowledge Fabric bridge ontology, in Knowledge Fabric's canonical shape
        (node_types with a layer, relationship_types with allowed_triples). format=yaml returns YAML text; download=true asks the browser
        to save it as a file."""
        docs = kfontology.ontologies()
        if format not in ("json", "yaml"):
            raise HTTPException(400, "format must be json or yaml")
        hdr = {"Content-Disposition": f'attachment; filename="tia-ontologies.{format}"'} if download else None
        if format == "yaml":
            return PlainTextResponse(kfontology.to_yaml(docs["software"]) + "---\n" + kfontology.to_yaml(docs["bridge"]),
                                     media_type="application/yaml", headers=hdr)
        return JSONResponse(docs, headers=hdr) if download else docs

    @app.get("/api/v1/kf/customers")
    def kf_customers():
        """The Knowledge Fabric customer the operator bound this tenant to (python -m tia.tenants kf-bind), with its tenant id, industry and
        domains as Knowledge Fabric holds them. Other customers in the shared database are never listed."""
        b = store.kf_binding()
        if b["state"] != "confirmed":
            return {"customers": [], "binding": b["state"],
                    "message": "this organisation is not bound to a Knowledge Fabric customer yet: ask the operator to bind it"
                               + (" (a binding was copied from the configuration and waits for confirmation)" if b["state"] == "unconfirmed" else "")}
        drv, database = kf_driver()
        try:
            rows = [c for c in neo4jgraph.kf_customers(drv, database) if c["customer_id"] == b["customer_id"]
                    and (not b["kf_tenant_id"] or c.get("tenant_id") == b["kf_tenant_id"])]
        finally:
            drv.close()
        return {"customers": rows, "binding": "confirmed", "bound_customer_id": b["customer_id"], "bound_kf_tenant_id": b["kf_tenant_id"],
                **({} if rows else {"message": "the bound customer does not exist in Knowledge Fabric (no CustomerRoot node): check the binding"})}

    @app.post("/api/v1/kf/relink")
    def kf_relink(async_: bool = Query(False, alias="async")):
        """Link the software graph to the Knowledge Fabric customer now (or queue it with ?async=true): mirror check, links, gaps and the
        business context reports use. The result is also kept as the latest bridge run."""
        require_all_repos("The Knowledge Fabric bridge")
        s = kf_settings(store)
        if not s["enabled"]:
            raise HTTPException(409, "the Knowledge Fabric bridge is disabled: set knowledge_fabric.enabled and knowledge_fabric.customer_id")
        if async_:
            return {"queued": kf_enqueue(jobs, store.tenant_id, "kf_bridge", "manual")}
        drv, database = kf_driver()
        try:
            out = kf_bridge_run(store, svc, drv, database, reason="manual")
        except KfBridgeBusy as e:
            raise HTTPException(409, f"{e}: follow it on GET /api/v1/kf/status, or use ?async=true to queue a run after it")
        except KfBridgeError as e:
            store.audit("kf_bridge_failed", reason=safe_reason(e))
            raise HTTPException(409, str(e))
        except Exception as e:
            store.audit("kf_bridge_failed", reason=safe_reason(e))
            raise HTTPException(502, f"the bridge run failed: {safe_reason(e)}")
        finally:
            drv.close()
        kf_next_poll(jobs, store)
        return {k: v for k, v in out.items() if k != "links"} | {"links": out["links"][:500]}

    @app.get("/api/v1/kf/links")
    def kf_links_now(limit: int = 500, offset: int = 0):
        """The links of the latest bridge run (service -> System, test case -> TestCase, screen -> Form, entity -> Data entity, rule -> Rule,
        service -> product), with their evidence: every link, a page at a time (limit up to 5,000; offset)."""
        require_all_repos("The Knowledge Fabric bridge")
        last = kf_last_run(store)
        if not last:
            raise HTTPException(404, "the Knowledge Fabric bridge has not run for this tenant")
        links, total = kf_run_links(store, last, None, limit=min(max(limit, 1), 5000), offset=max(offset, 0))
        return {"at": last["at"], "customer_id": last["customer_id"], "domains": last["domains"], "summary": last["summary"],
                "links_total": max(total, last.get("links_total") or 0), "offset": max(offset, 0),
                "links": [{k: v for k, v in ln.items() if k != "repo"} for ln in links]}

    @app.get("/api/v1/kf/gaps")
    def kf_gaps(suggest: bool = False):
        """What the latest bridge run could not link: services without a System, Systems without code, declared names not found, ambiguous
        names, test cases on one side only, domains the customer does not have. suggest=true adds, to each unlinked TIA item, up to three
        close Knowledge Fabric names (shared words), and to each unclaimed Knowledge Fabric node the TIA items it was suggested for: a
        person links one by saving an alias; nothing is linked by a suggestion."""
        require_all_repos("The Knowledge Fabric bridge")
        last = kf_last_run(store)
        if not last:
            raise HTTPException(404, "the Knowledge Fabric bridge has not run for this tenant")
        gaps = last["gaps"]
        if suggest:
            sug = {s["tia_id"]: s["candidates"] for s in last.get("link_suggestions") or []}
            back: dict = {}
            for s in last.get("link_suggestions") or []:
                for c in s["candidates"]:
                    back.setdefault(c["entity_id"], []).append({"tia_id": s["tia_id"], "kind": s["kind"], "name": s.get("name"),
                                                                "service": s.get("service"), "score": c.get("score")})
            gaps = {k: [dict(g) for g in v] for k, v in gaps.items()}
            for k in ("unmapped_service", "unlinked_screens", "unlinked_data"):
                for g in gaps.get(k) or []:
                    g["suggestions"] = sug.get(g.get("tia_id") or g.get("item"), [])
            for k in ("systems_without_code", "forms_without_screen", "data_entities_without_code"):
                for g in gaps.get(k) or []:
                    g["suggestions"] = sorted(back.get(g.get("entity_id"), []), key=lambda x: -(x["score"] or 0))[:3]
        return {"at": last["at"], "customer_id": last["customer_id"], "domains": last["domains"], "gaps": gaps,
                "warnings": last.get("warnings", [])}

    # ---- the Knowledge Fabric section of the web UI (docs/plans/KF-UI-PLAN.md section 7) -------------------------------------------
    def all_readable() -> bool:
        allowed = readable(current_principal.get())
        return allowed is None or {r.name for r in svc.list()} <= set(allowed)

    def readable_set() -> Optional[set]:
        """None = no restriction (development mode, a system principal, a token scoped '*'); otherwise the readable repository names."""
        allowed = readable(current_principal.get())
        return None if allowed is None else set(allowed)

    @app.get("/api/v1/kf/status")
    def kf_status_view():
        """The state of the bridge for the status strip: off, never_run, running, failed or connected; the last run (when, why, how long,
        what was added, kept and removed), the counts of links, gaps and items to review, the bridge job being followed and the next poll.
        Names, warnings and the failure text only for a principal who may read every repository; others get the counts."""
        return kf_status(store, jobs, all_readable(), neo4jgraph.config_from_env() is not None)

    @app.patch("/api/v1/kf/settings")
    def kf_settings_update(body: KfSettingsPatchIn, x_tia_actor: Optional[str] = Header(None)):
        """Change part of the knowledge_fabric setting (turn on, customer, domains, options) and add or remove single aliases, as a new
        configuration version with your comment. expected_version protects against two people editing at once (409 with the current
        version). The bridge relinks when auto_relink is on."""
        require_all_repos("The knowledge_fabric setting")       # aliases and places of every repository (hardening plan 1.4)
        actor = actor_of(x_tia_actor)
        try:
            out = kf_settings_patch(store, body.set, [a.model_dump(by_alias=True) for a in body.add_aliases],
                                    [a.model_dump(by_alias=True) for a in body.remove_aliases], actor, body.comment, body.expected_version)
        except VersionConflict as e:
            raise HTTPException(409, {"message": str(e), "version": e.version})
        except ConfigError as e:
            raise HTTPException(422, {"message": "invalid Knowledge Fabric settings", "problems": e.problems})
        if out["created"]:
            kf_trigger("settings")
        return out

    @app.get("/api/v1/kf/overlay")
    def kf_overlay_view():
        """The latest run's links for the code graph view (tia_id = the graph's node id): only those whose code is in a repository you may read."""
        last = kf_last_run(store)
        if not last:
            raise HTTPException(404, "the Knowledge Fabric bridge has not run for this tenant")
        return kf_overlay(store, last, readable_set())

    @app.get("/api/v1/kf/node")
    def kf_node_view(id: str = Query(..., min_length=1, max_length=1000)):
        """One graph node's Knowledge Fabric links with the business context the latest run captured: requirements, processes, defects,
        incidents and the test cases covering them (with the TIA test case ids they are the same as)."""
        last = kf_last_run(store)
        out = kf_node(store, last, id, readable_set()) if last else None
        if out is None:
            raise HTTPException(404, "this node has no Knowledge Fabric link in the latest bridge run")
        return out

    @app.get("/api/v1/kf/decisions")
    def kf_decisions_view(kind: Optional[str] = None, limit: int = 200):
        """Every decision people made on the bridge (links, business-rule pairs, product places, issue keys), newest first, with who, when
        and why; only those about code in repositories you may read."""
        if kind and kind not in ("link", "rule", "product", "story"):
            raise HTTPException(400, "kind must be link, rule, product or story")
        rows = kf_decision_list(store, readable_set(), kind, min(max(limit, 1), 2000))
        return {"decisions": rows, "total": len(rows)}

    @app.get("/api/v1/kf/review-measures")
    def kf_review_measures_view():
        """How the review is going: open items by kind and age, hours to a decision (median, 90th percentile), the share of links confirmed
        versus guessed, and the rejection rate of links found by name (with advice when most are rejected). Only your repositories count."""
        return kf_review_measures(store, readable_set())

    @app.delete("/api/v1/kf/links")
    def kf_links_remove():
        """Remove every link TIA wrote into Knowledge Fabric's graph for this tenant's customer (used when turning the bridge off). Knowledge
        Fabric's nodes and TIA's mirror stay. Needs Neo4j."""
        require_all_repos("Removing the Knowledge Fabric links")
        drv, database = kf_driver()
        try:
            return kf_unlink(store, drv, database)
        except KfBridgeError as e:
            raise HTTPException(409, str(e))
        finally:
            drv.close()

    @app.get("/api/v1/kf/rule-proposals")
    def kf_rule_proposals(status: Optional[str] = None):
        """Pairs of a rule found in code and a Knowledge Fabric Rule that the latest bridge run proposes (shared field names, word overlap),
        with any decision already made. A person confirms or rejects each one: a confirmed pair becomes an ENFORCES link on the next run.
        status: pending | confirmed (default: all)."""
        require_all_repos("The Knowledge Fabric bridge")
        last = kf_last_run(store)
        if not last:
            raise HTTPException(404, "the Knowledge Fabric bridge has not run for this tenant")
        props = last.get("rule_proposals") or []
        if status:
            if status not in ("pending", "confirmed"):
                raise HTTPException(400, "status must be pending or confirmed")
            props = [p for p in props if p["status"] == status]
        return {"at": last["at"], "customer_id": last["customer_id"], "proposals": props,
                "summary": {"pending": sum(1 for p in last.get("rule_proposals") or [] if p["status"] == "pending"),
                            "confirmed_links": (last.get("summary") or {}).get("rules", 0)}}

    @app.post("/api/v1/kf/rule-proposals/{proposal_id}")
    def kf_rule_decide(proposal_id: str, body: KfDecisionIn, x_tia_actor: Optional[str] = Header(None)):
        """Confirm or reject one proposed pair. Recorded as evidence (kf_link_decision) and audited; the bridge relinks when it is set to
        (auto_relink), so a confirmed pair appears as an ENFORCES link and in the business impact of later analyses."""
        require_all_repos("The Knowledge Fabric bridge")
        last = kf_last_run(store)
        prop = next((p for p in (last or {}).get("rule_proposals") or [] if p["id"] == proposal_id), None)
        if prop is None:
            raise HTTPException(404, "no such proposal in the latest bridge run (run POST /api/v1/kf/relink to refresh the proposals)")
        try:
            out = kf_decide(store, prop, body.decision, actor_of(x_tia_actor), body.comment)
        except ReviewConflict as e:
            raise HTTPException(409, str(e))
        except (kfreview.ReviewError, ValueError) as e:
            raise HTTPException(400, str(e))
        kf_trigger("rule decision")
        return out

    # ---- product mapping (docs/KF-BRIDGE.md section 11) -----------------------------------------------------------------------------
    @app.get("/api/v1/kf/catalog")
    def kf_catalog_view():
        """The Knowledge Fabric customer's business tree (domains > product lines > functions > sub-functions) as the latest bridge run read
        it: the places a repository can be mapped to."""
        last = kf_last_run(store)
        if not last:
            raise HTTPException(404, "the Knowledge Fabric bridge has not run for this tenant")
        return {"at": last["at"], "customer_id": last["customer_id"], "catalog": last.get("catalog") or {"domains": [], "functions_present": False}}

    @app.get("/api/v1/kf/products")
    def kf_products_view():
        """Every repository's place in the business tree: the setting, what the latest bridge run resolved (declared, or inherited through a
        linked System and therefore inferred), suggestions to review and the problems (places not found, conflicts, unmapped repositories)."""
        s = kf_settings(store)
        cfg = store.effective_config()
        last = kf_last_run(store) or {}
        allowed = readable(current_principal.get())
        ok = (lambda r: allowed is None or r in allowed)
        repo_of = last.get("service_repos") or {}
        placed = last.get("products") or {}
        rows = []
        for r in sorted(x.name for x in svc.list() if ok(x.name)):
            svcs = sorted(sv for sv, rr in repo_of.items() if rr == r)
            rows.append({"repo": r, "setting": s["repository_products"].get(r) or [],
                         "services": [{"service": sv, "setting": s["service_products"].get(sv) or [], "places": placed.get(sv) or []} for sv in svcs]})
        gaps = last.get("gaps") or {}
        return {"at": last.get("at"), "version": cfg.version or 0, "repositories": rows,
                "suggestions": [x for x in last.get("product_suggestions") or [] if ok(x.get("repo"))],
                "gaps": {k: [g for g in gaps.get(k) or [] if not g.get("repo") or ok(g["repo"])]
                         for k in ("product_not_found", "unmapped_repositories", "product_conflicts")}}

    @app.put("/api/v1/kf/products/{repository}")
    def kf_products_put(repository: str, body: KfProductsIn, x_tia_actor: Optional[str] = Header(None)):
        """Map a repository (and, optionally, its services) to places in the business tree, as a new configuration version. A place that
        the next bridge run does not find in the tree is reported as a product_not_found gap."""
        if repository not in {r.name for r in svc.list()} or not visible(repository):
            raise HTTPException(404, f"repository '{repository}' is not registered")
        cfg = store.effective_config()
        if body.expected_version is not None and body.expected_version != (cfg.version or 0):
            raise HTTPException(409, {"message": "the configuration changed since you read it: reload and apply your change again",
                                      "version": cfg.version or 0})
        repo_of = (kf_last_run(store) or {}).get("service_repos") or {}
        wrong = sorted(sv for sv in body.services if sv in repo_of and repo_of[sv] != repository)
        if wrong:
            raise HTTPException(400, f"not services of {repository}: {', '.join(wrong)}")
        raw = cfg.to_dict()
        kf = raw.setdefault("knowledge_fabric", {})
        rp, sp = dict(kf.get("repository_products") or {}), dict(kf.get("service_products") or {})
        places = [x.model_dump(exclude_none=True) for x in body.places]
        if places:
            rp[repository] = places
        else:
            rp.pop(repository, None)
        for sv, ps in body.services.items():
            if ps:
                sp[sv] = [x.model_dump(exclude_none=True) for x in ps]
            else:
                sp.pop(sv, None)
        kf["repository_products"], kf["service_products"] = rp, sp
        actor = actor_of(x_tia_actor)
        try:
            r = store.put_config(raw, body.comment or f"product mapping of {repository}", actor,
                                 expected_version=body.expected_version if body.expected_version is not None else (cfg.version or 0))
        except ConfigConflict as e:
            raise HTTPException(409, {"message": str(e), "version": e.version})
        except ConfigError as e:
            raise HTTPException(422, {"message": "invalid product mapping", "problems": e.problems})
        if r["created"]:
            store.audit("tenant_config_changed", version=r["version"], id=r["id"], actor=actor, comment=body.comment,
                        changes=[c["path"] for c in r["changes"]])
            store.audit("kf_product_mapped", repo=repository, places=places, services=sorted(body.services), actor=actor, version=r["version"])
            kf_trigger("product mapping changed")
        return {"repository": repository, "places": places, "services": {k: [x.model_dump(exclude_none=True) for x in v] for k, v in body.services.items()},
                "version": r["version"], "created": r["created"]}

    # ---- review of uncertain links (docs/KF-BRIDGE.md section 12) ----------------------------------------------------------------------
    def review_visible(row: dict) -> bool:
        """An item of a repository the caller can read; an item that names no repository (an issue key, a decision whose node is gone)
        only for a caller who can read every repository (hardening plan 1.4)."""
        allowed = readable(current_principal.get())
        if allowed is None:
            return True
        return (row["repo"] in allowed) if row.get("repo") else all_readable()

    @app.get("/api/v1/kf/reviews")
    def kf_reviews_view(status: str = "open", kind: Optional[str] = None, domain: Optional[str] = None, product_line: Optional[str] = None,
                        repo: Optional[str] = None, limit: int = 100, offset: int = 0):
        """The review queue: what the bridge is not sure of, for a person to decide. status: open (default), awaiting_second, deferred,
        decided, superseded or all; filters by kind, domain, product line (name or id) and repository."""
        if status not in kfreview.STATUSES + ("all",):
            raise HTTPException(400, f"status must be one of: {', '.join(kfreview.STATUSES + ('all',))}")
        if kind and kind not in kfreview.KINDS:
            raise HTTPException(400, f"kind must be one of: {', '.join(kfreview.KINDS)}")
        allowed = readable(current_principal.get())
        return kf_reviews(store, status, kind, domain, product_line, repo, set(allowed) if allowed is not None else None,
                          min(max(limit, 1), 500), max(offset, 0), unscoped_ok=allowed is None or all_readable())

    @app.get("/api/v1/kf/reviews/{item_id}")
    def kf_review_view(item_id: str):
        """One item: the question, both sides of the evidence, every candidate and why, the allowed actions and any decision."""
        row = kf_review_get(store, item_id)
        if row is None or not review_visible(row):
            raise HTTPException(404, "no such review item")
        return kf_item_for(row, readable_set())

    @app.get("/api/v1/kf/reviews/{item_id}/history")
    def kf_review_history_view(item_id: str):
        row = kf_review_get(store, item_id)
        if row is None or not review_visible(row):
            raise HTTPException(404, "no such review item")
        return {"item_id": item_id, "decisions": kf_review_history(store, item_id)}

    def decide_one(item_id: str, body: KfReviewDecisionIn, actor: str) -> dict:
        row = kf_review_get(store, item_id)
        if row is None or not review_visible(row):
            raise HTTPException(404, "no such review item")
        p = current_principal.get()
        can_cfg = p is None or p.kind == "system" or rbac.allows(p.roles, "config_write")
        try:
            return kf_review_decide(store, item_id, body.action, actor, body.comment, body.kf_entity_id,
                                    body.place.model_dump(exclude_none=True) if body.place else None, can_change_config=can_cfg)
        except LookupError:
            raise HTTPException(404, "no such review item")
        except ReviewConflict as e:
            raise HTTPException(409, str(e))
        except kfreview.ReviewError as e:
            raise HTTPException(400, str(e))
        except PermissionError as e:
            raise HTTPException(403, str(e))
        except ConfigError as e:
            raise HTTPException(422, {"message": "the decision's configuration change is invalid", "problems": e.problems})

    @app.post("/api/v1/kf/reviews/{item_id}/decision")
    def kf_review_decision(item_id: str, body: KfReviewDecisionIn, x_tia_actor: Optional[str] = Header(None)):
        """Decide one item: confirm, choose (a candidate or a place), confirm_with_alias (also needs config_write), reject, defer, or reset a
        decided one. Recorded as evidence (kf_link_decision) and audited; the bridge relinks when auto_relink is on. With review_policy
        two_person a positive decision waits for a second, different person (status awaiting_second)."""
        out = decide_one(item_id, body, actor_of(x_tia_actor))
        if out["status"] in ("decided", "open"):
            kf_trigger("review decision")
        return out

    @app.post("/api/v1/kf/reviews/decisions")
    def kf_review_decisions(body: KfReviewBulkIn, x_tia_actor: Optional[str] = Header(None)):
        """Up to 200 decisions at once (for example, confirm every guessed link a person checked in the list). Each is recorded and audited
        on its own; one that fails does not stop the others."""
        actor, results = actor_of(x_tia_actor), []
        for d in body.decisions:
            try:
                results.append({"ok": True, **decide_one(d.item_id, d, actor)})
            except HTTPException as e:
                results.append({"ok": False, "item_id": d.item_id, "status_code": e.status_code, "error": e.detail})
        if any(r["ok"] and r["status"] in ("decided", "open") for r in results):
            kf_trigger("review decisions")
        return {"decided": sum(1 for r in results if r["ok"]), "failed": sum(1 for r in results if not r["ok"]), "results": results}

    @app.post("/api/v1/graph/neo4j-sync")
    def graph_neo4j_sync():
        """Mirror the current landscape graph (and the written test cases with the endpoints they test) into Neo4j for Knowledge Fabric
        and Cypher. The mirror holds every repository of the tenant, so only a caller who may read all of them can start it."""
        allowed = readable(current_principal.get())
        if allowed is not None and not {r.name for r in svc.list()} <= set(allowed):
            raise HTTPException(403, "the Neo4j mirror holds every repository of the tenant: only a principal who may read all of them can sync it")
        ex = landscape()
        if not ex:
            raise HTTPException(409, "no repositories are registered: nothing to mirror")
        g, gid = current_graph(ex)
        return mirror_to_neo4j(g, gid, ex, raise_errors=True)

    # ---- the graph store (tia.graphdb; docs/plans/RETRIEVER-PLAN.md 4, 5, 13.3) ------------------------------------------------------
    def require_whole_landscape(what: str):
        allowed = readable(current_principal.get())
        if allowed is not None and not {r.name for r in svc.list()} <= set(allowed):
            raise HTTPException(403, f"{what} covers every repository of the organisation: only a principal who may read all of them can do it")

    @app.get("/api/v1/graph/store")
    def graph_store_status(x_tia_readable_repos: Optional[str] = Header(None)):
        """The graph store: backend (neo4j, shadow or postgres), whether Neo4j is reachable (and since when it is not), the landscape version
        it holds against PostgreSQL's head, kept versions, and pull requests in the graph by state. `answers_from` says which store answers
        graph questions for this caller right now."""
        out = graphsvc.status(store)
        h = store.get_head(LANDSCAPE)
        out["postgres_head"] = (h or {}).get("graph_id")
        if graphsvc.backend() == "postgres" or not graphsvc.enabled():
            info = {"store": "memory", "backend": graphsvc.backend()}
        else:                                                      # the state, never a refusal (TIA_GRAPH_FALLBACK=closed included)
            ok_ = audience(x_tia_readable_repos)
            info = graphsvc.read_ctx(store, sorted(ok_) if ok_ is not None else None, out["postgres_head"])[1]
        out["answers_from"] = info
        if graphsvc.enabled():
            try:
                from .graphdb import queries as gq
                out["query_latency"] = gq.LOG.summary()
            except Exception:                                    # noqa: BLE001
                pass
        return out

    @app.post("/api/v1/graph/store/rebuild")
    def graph_store_rebuild(changes: bool = True, run_async: bool = Query(True, alias="async")):
        """Rebuild the organisation's graph in Neo4j from PostgreSQL alone (plan 4.4): the landscape from per-file facts and, with
        changes=true, the overlays of open and retained pull requests from their reports. Queued as a job unless async=false."""
        require_whole_landscape("rebuilding the graph store")
        if not graphsvc.enabled():
            raise HTTPException(409, "Neo4j is not configured (NEO4J_URI)")
        if run_async:
            job = jobs.enqueue(tid(), "graph_rebuild", {"changes": changes}, f"graph_rebuild:{uuid.uuid4()}", "graph_rebuild")
            store.audit("graph_store_rebuild_queued", job=job["job_id"], changes=changes)
            return job
        try:
            return graphsvc.rebuild(store, svc, changes)
        except neo4jgraph.Neo4jUnavailable as e:
            raise HTTPException(503, safe_reason(e))

    @app.post("/api/v1/graph/store/backfill")
    def graph_store_backfill():
        """Plan 5.9: an overlay job for every open pull request that has an analysis; those without one are listed."""
        require_whole_landscape("the pull-request backfill")
        if not graphsvc.enabled():
            raise HTTPException(409, "Neo4j is not configured (NEO4J_URI)")
        return graphsvc.backfill(store, jobs)

    @app.get("/api/v1/graph/store/parity")
    def graph_store_parity(max_components: int = 200):
        """Parity (plan 13.3): every landscape query answered by Neo4j against the in-memory engine on the same graph version, row for
        row. `equal` is the gate (100%); the first differing rows of each difference are listed."""
        require_whole_landscape("the parity check")
        from .graphdb import parity, reads as greads
        ex = landscape()
        if not ex:
            raise HTTPException(409, "no repositories are registered")
        g, gid = current_graph(ex)
        try:
            drv, database = graphdb_driver()
        except neo4jgraph.Neo4jUnavailable as e:
            raise HTTPException(503, safe_reason(e))
        ctx = greads.context(drv, tid(), None, database)
        if ctx is None or ctx.graph_version != gid:
            raise HTTPException(409, f"the graph store holds {getattr(ctx, 'graph_version', None)}, the landscape is {gid}: write it first "
                                     "(POST /api/v1/graph/neo4j-sync)")
        out = parity.check(g, ctx, ex, max(10, min(int(max_components), 5000)))
        store.audit("graph_store_parity", graph=gid, checked=out["checked"], differences=out["differences"])
        return {"graph_version": gid, "seq": ctx.seq, **out}

    @app.get("/api/v1/graph/store/versions")
    def graph_store_versions(since: Optional[int] = None, until: Optional[int] = None, limit: int = 200,
                             x_tia_readable_repos: Optional[str] = Header(None)):
        """Landscape versions kept in Neo4j (TIA_GRAPH_KEEP_VERSIONS, decision D2b) and, with since (and until, default the head), what
        changed between two of them: components and relationships added or removed (plan phase 7)."""
        from .graphdb import history
        ctx, info = graph_store_ctx(x_tia_readable_repos)
        if ctx is None:
            raise HTTPException(409, info.get("fallback") or "the graph store is not in use (TIA_GRAPH_BACKEND)")
        out = {"versions": history.versions(ctx), "head": ctx.seq}
        if since is not None:
            out["diff"] = history.diff(ctx, int(since), int(until or ctx.seq), max(1, min(int(limit), 1000)))
        return out

    def registry_match(reg: RegistryIn, ex: dict, rows: Optional[list] = None) -> dict:
        try:
            entries = kflinks.parse_registry(reg.rows if rows is None else rows, reg.columns,
                                             tuple(reg.strip_prefixes) + tuple(store.effective_config().strip_prefixes))
            return kflinks.match_registry(entries, ex, reg.aliases or None)
        except kflinks.RegistryError as e:
            raise HTTPException(422, str(e))

    @app.post("/api/v1/graph/registry-match")
    def graph_registry_match(body: RegistryIn, x_tia_readable_repos: Optional[str] = Header(None)):
        """Match an API registry (its rows, as the spreadsheet has them) to the endpoints in the code, without writing anything. Each row is
        confirmed (its service has exactly one endpoint with that method and path), inferred (one endpoint matches on weaker ground, said
        in the reason), ambiguous, no_match or invalid; `unregistered` lists the endpoints no row names. Only repositories the caller may
        read are matched."""
        ex, _ = tester_scope(None, x_tia_readable_repos)
        return registry_match(body, ex)

    @app.post("/api/v1/graph/kf-links")
    def graph_kf_links(body: KfLinksIn):
        """Mirror the landscape into Neo4j, then link it to Knowledge Fabric's document-derived nodes: API registry rows to the endpoints
        they describe (confirmed and inferred links, each with its status and the registry row), and Knowledge Fabric test cases to TIA's
        written test cases with the same id. Labels and key properties are the caller's: TIA does not guess Knowledge Fabric's schema."""
        allowed = readable(current_principal.get())
        if allowed is not None and not {r.name for r in svc.list()} <= set(allowed):
            raise HTTPException(403, "the Neo4j mirror holds every repository of the tenant: only a principal who may read all of them can link it")
        want_reg = body.registry is not None or body.registry_from_neo4j is not None
        if not want_reg and not body.testcase_label:
            raise HTTPException(422, "give a registry (rows or registry_from_neo4j) and/or testcase_label")
        if want_reg and not (body.registry_label and body.registry_key):
            raise HTTPException(422, "registry links need registry_label and registry_key: TIA does not guess the Knowledge Fabric schema")
        if bool(body.testcase_label) != bool(body.testcase_key):
            raise HTTPException(422, "testcase_label and testcase_key go together")
        b = store.kf_binding()
        if b["state"] != "confirmed":
            raise HTTPException(409, "this organisation is not bound to a Knowledge Fabric customer: ask the operator to bind it "
                                     "(python -m tia.tenants kf-bind)")
        if body.kf_customer_id and body.kf_customer_id != b["customer_id"]:
            raise HTTPException(403, "links can only be made to the Knowledge Fabric customer this organisation is bound to")
        for lab in (body.registry_label, body.testcase_label):
            if lab and lab not in neo4jgraph.KF_LINK_LABELS:
                raise HTTPException(422, f"{lab!r} is not a Knowledge Fabric content label TIA may read or link to")
        cust, kft = b["customer_id"], b["kf_tenant_id"]
        ex = landscape()
        if not ex:
            raise HTTPException(409, "no repositories are registered: nothing to link")
        g, gid = current_graph(ex)
        out = {"mirror": mirror_to_neo4j(g, gid, ex, raise_errors=True)}
        try:
            cfg4j = neo4jgraph.config_from_env()
            drv = neo4jgraph.connect(cfg4j)
            try:
                if want_reg:
                    reg = body.registry or RegistryIn()
                    rows = None
                    if body.registry_from_neo4j is not None:
                        q = body.registry_from_neo4j
                        rows = neo4jgraph.registry_from_neo4j(drv, body.registry_label, body.registry_key, q.path, q.method, q.service,
                                                              cfg4j["database"], customer_id=cust, kf_tenant_id=kft)
                    matched = registry_match(reg, ex, rows)
                    out["registry"] = {"summary": matched["summary"], "rows": matched["rows"], "unregistered": matched["unregistered"],
                                       "links": neo4jgraph.link_registry(drv, store.tenant_id, matched, body.registry_label, body.registry_key,
                                                                         body.rel, not body.confirmed_only, cfg4j["database"], cust)}
                if body.testcase_label:
                    out["test_case_links"] = neo4jgraph.link_test_cases(drv, store.tenant_id, body.testcase_label, body.testcase_key,
                                                                        database=cfg4j["database"], customer_id=cust)
            finally:
                drv.close()
        except ValueError as e:
            raise HTTPException(422, str(e))
        except (neo4jgraph.Neo4jUnavailable, AirGapError) as e:
            raise HTTPException(503, safe_reason(e))
        store.audit("kf_links_written", graph=gid, registry=(out.get("registry") or {}).get("links", {}).get("linked"),
                    test_cases=(out.get("test_case_links") or {}).get("linked"))
        return out

    @app.get("/api/v1/graph/stats")
    def graph_stats(x_tia_readable_repos: Optional[str] = Header(None)):
        ok = audience(x_tia_readable_repos)
        ctx, info = graph_store_ctx(x_tia_readable_repos)
        if ctx is not None and info["store"] == "neo4j":
            from .graphdb import reads as greads
            return [r for r in greads.stats(ctx) if ok is None or r["repo"] in ok]
        ex = landscape()
        rows = landscape_stats(ex, current_graph(ex)[0] if ex else None)
        return [r for r in rows if ok is None or r["repo"] in ok]

    @app.get("/api/v1/graph/shared-components")
    def graph_shared_components(min_entry_points: int = 2, limit: int = 100, x_tia_readable_repos: Optional[str] = Header(None)):
        """The landscape seen by a tester before any change: endpoints and functions that many entry points depend on (a change to them needs
        the widest testing), and rules on a shared endpoint's data that some consumers apply and others do not. Confirmed relationships only."""
        ex = landscape()
        if not ex:
            return {"shared_components": [], "rule_gaps": [], "withheld": 0}
        g, gid = current_graph(ex)
        ctx, info = graph_store_ctx(None)
        if ctx is not None and info["store"] == "neo4j":
            from .graphdb import reads as greads
            rows = greads.shared_components(ctx, max(min_entry_points, 2), min(max(limit, 1), 1000), labels_of(ex))
        else:
            rows = shared_components(g, ex, max(min_entry_points, 2), min(max(limit, 1), 1000))
        gaps = rule_gaps(g, ex, labels=labels_of(ex))
        ok = audience(x_tia_readable_repos)
        withheld = 0
        if ok is not None:
            kept = []
            for r in rows:
                if r["repo"] not in ok:
                    withheld += 1
                    continue
                users = [u for u in r["used_by"] if u["repo"] in ok]
                if len(users) != len(r["used_by"]):
                    r = {**r, "used_by": users, "used_by_withheld": len(r["used_by"]) - len(users)}
                kept.append(r)
            rows = kept
            n = len(gaps)
            gaps = [x for x in gaps if x["repo"] in ok and all(y["repo"] in ok for y in x["applied_by"] + x["missing_in"])]
            withheld += n - len(gaps)
        return {"graph_version": gid, "shared_components": rows, "rule_gaps": gaps, "withheld": withheld,
                "basis": "confirmed relationships only; a rule counts when it tests fields of the shared endpoint's declared response schema"}

    # ---- which graph store answers a read (tia.graphdb.service.read_ctx; decision D4) --------------------------------------------
    def graph_store_ctx(header: Optional[str]):
        """(Ctx or None, info) for this caller: Neo4j at its head when that head is PostgreSQL's landscape head, else the in-memory engine
        with the reason. The caller's readable repositories travel into every named query."""
        if graphsvc.backend() == "postgres" or not graphsvc.enabled():
            return None, {"store": "memory", "backend": graphsvc.backend()}
        ok = audience(header)
        h = store.get_head(LANDSCAPE)
        ctx, info = graphsvc.read_ctx(store, sorted(ok) if ok is not None else None, (h or {}).get("graph_id"))
        if info.get("closed"):                                     # decision D4, TIA_GRAPH_FALLBACK=closed: no answer from memory
            raise HTTPException(503, f"the graph store cannot answer ({info.get('fallback')}) and this installation does not answer graph "
                                     "questions from memory (TIA_GRAPH_FALLBACK=closed)")
        return ctx, info

    # ---- tester views: automation inventory (UC-3) and technical coverage (UC-2) ---------------------------------------------
    def tester_scope(repos: Optional[str], header: Optional[str]):
        """Extracts and graph of the repositories the caller may read (optionally narrowed): nothing in an unreadable repository is
        matched, counted or named."""
        ok = audience(header)
        names = [x.strip() for x in repos.split(",") if x.strip()] if repos else None
        if names:
            for n in names:
                require_repo(n)
        ex = {n: e for n, e in landscape(names).items() if ok is None or n in ok}
        for n in names or []:
            if n not in ex:
                raise HTTPException(404, f"repository '{n}' is not registered")
        if not ex:
            return ex, None
        if names is None and len(ex) == len(svc.list()):
            return ex, current_graph(ex)[0]
        cfg = store.effective_config()
        return ex, build_graph(ex, tuple(cfg.strip_prefixes), cfg.test_naming)

    @app.get("/api/v1/automation/api")
    def automation_api(repos: Optional[str] = None, x_tia_readable_repos: Optional[str] = Header(None)):
        """Every endpoint with its inputs (mandatory, multi-valued, allowed values, limits), generated valid and invalid values, a test
        matrix with expected outcomes, and the error statuses its handler answers with."""
        ex, _ = tester_scope(repos, x_tia_readable_repos)
        items = api_inventory(ex, labels_of(ex))
        return scrub_json({"endpoints": items, "summary": summarise_api(items)})[0]

    @app.post("/api/v1/automation/script")
    def automation_script(body: ScriptIn, x_tia_readable_repos: Optional[str] = Header(None)):
        """A Playwright test for a user flow from one screen to another: the screens on the way (from the links between them), each
        input filled with a valid value from its rules, the recommended locators, and a wait for each API the screens call. What the code
        cannot tell is listed in `unknowns` and marked TODO in the script."""
        ex, g = tester_scope(None, x_tia_readable_repos)
        if body.repo not in ex:
            raise HTTPException(404, f"repository '{body.repo}' is not registered")
        out = generate_script(g, ex, body.repo, body.start, body.end, body.base_url)
        if out.get("error"):
            raise HTTPException(404, out["error"] + ". Screens known: " + ", ".join(out["screens_known"]) + ". " + out["note"])
        return scrub_json(out)[0]

    @app.get("/api/v1/graph/flows")
    def graph_flows(endpoint: Optional[str] = None, repos: Optional[str] = None, depth: int = 8,
                    x_tia_readable_repos: Optional[str] = Header(None)):
        """The execution flow of entry points (handler, the code it runs with each step's design role, the services it calls, the data it
        reads and writes, the rules it applies) and the design of each service (controllers, models, main entities)."""
        ex, g = tester_scope(repos, x_tia_readable_repos)
        if not ex:
            return {"flows": [], "design": []}
        one = repos.split(",")[0].strip() if repos and "," not in repos else None
        rows = flows_of(g, endpoint, one, max(1, min(depth, 20)))
        if endpoint and not rows:
            raise HTTPException(404, f"no analysed entry point '{endpoint}' (write it as METHOD /route)")
        return {"flows": rows, "design": design_of(g, one), "text": [render_flow(f) for f in rows]}

    @app.get("/api/v1/automation/ui")
    def automation_ui(repos: Optional[str] = None, x_tia_readable_repos: Optional[str] = Header(None)):
        """Every page (route) with its elements: a unique locator for each, mandatory flags, input rules, dropdown values, and the APIs
        the page calls."""
        ex, _ = tester_scope(repos, x_tia_readable_repos)
        pages = ui_inventory(ex)
        return scrub_json({"pages": pages, "summary": {"pages": len(pages), "elements": sum(p["summary"]["elements"] for p in pages),
                                                       "without_unique_locator": sum(p["summary"]["without_unique_locator"] for p in pages)}})[0]

    @app.get("/api/v1/coverage")
    def coverage(repos: Optional[str] = None, x_tia_readable_repos: Optional[str] = Header(None)):
        """The technical aspects of every entry point and page, and which automated tests and written test cases address each."""
        ex, g = tester_scope(repos, x_tia_readable_repos)
        if not ex:
            return {"entry_points": [], "unmatched_written_tests": [], "summary": summary_of_coverage([], 0, 0, 0)}
        return scrub_json(coverage_report(ex, g))[0]

    @app.post("/api/v1/coverage/test-case")
    def coverage_test_case(body: TestCaseIn, repos: Optional[str] = None, x_tia_readable_repos: Optional[str] = Header(None)):
        """One test case as a query: the entry points it addresses, which of their technical aspects it covers and which it misses."""
        ex, g = tester_scope(repos, x_tia_readable_repos)
        if not ex:
            raise HTTPException(404, "no repository to assess against")
        return scrub_json(assess_test_case(ex, g, body.model_dump()))[0]

    @app.get("/api/v1/graph/query")
    def graph_query(question: str, component: str, repository: Optional[str] = None, limit: int = 200,
                    x_tia_readable_repos: Optional[str] = Header(None)):
        """A direct question to the code graph, with no change involved. question: consumers (who depends on the component),
        dependencies (what it depends on), tests (which tests exercise it), covers (what one test exercises). component: a node id,
        'METHOD /path', or a function, test, service, table or topic name. The answer's status is ok, ambiguous (candidates are
        listed; nothing is guessed) or not_found. Only repositories the caller may read are searched."""
        from .graphquery import QUESTIONS, query as ask_graph
        if question not in QUESTIONS:
            raise HTTPException(400, f"question must be one of {', '.join(QUESTIONS)}")
        if not component.strip() or len(component) > 500:
            raise HTTPException(400, "component must be 1-500 characters")
        if repository:
            require_repo(repository)
        ctx, info = graph_store_ctx(x_tia_readable_repos)
        if ctx is not None and info["store"] == "neo4j":
            from .graphdb import reads as greads
            out = greads.graph_query(ctx, question, component, repository, limit)
            return scrub_json({**out, "graph_store": info})[0]
        ex, g = tester_scope(None, x_tia_readable_repos)
        if not ex:
            return {"question": question, "asked": component, "status": "not_found", "results": [], "hint": "No repository to search."}
        out = ask_graph(g, question, component, repository, limit)
        if ctx is not None and info.get("shadow"):
            from .graphdb import reads as greads
            try:
                graphsvc.shadow_compare(store, f"graph_query:{question}", {"component": component, "repository": repository},
                                        out, greads.graph_query(ctx, question, component, repository, limit))
            except Exception as e:                                   # noqa: BLE001 - shadow mode never changes the answer
                store.audit("graph_shadow_failed", query=f"graph_query:{question}", reason=safe_reason(e))
        return scrub_json({**out, "graph_store": info})[0]

    @app.get("/api/v1/graph/endpoint")
    def graph_endpoint(endpoint: str, repository: Optional[str] = None, limit: int = 50, x_tia_readable_repos: Optional[str] = Header(None)):
        """Everything TIA knows about one endpoint, for a tester or a testing agent: the handler in the code and the operation in the
        OpenAPI document (joined on the endpoint), inputs with their rules, descriptions, examples and generated values, the response,
        errors (documented, returned by the code, or both), security, servers, a sample request, where the document and the code
        disagree, the data the handler reads and writes, consumers, screens, tests and generated test cases. endpoint: 'METHOD /path'
        or a node id. status is ok, ambiguous (candidates listed) or not_found."""
        from .endpointcard import describe
        if not endpoint.strip() or len(endpoint) > 500:
            raise HTTPException(400, "endpoint must be 1-500 characters")
        if repository:
            require_repo(repository)
        ctx, info = graph_store_ctx(x_tia_readable_repos)
        if ctx is not None and info["store"] == "neo4j":
            ok = audience(x_tia_readable_repos)
            ex = {n: e for n, e in landscape().items() if ok is None or n in ok}
            if not ex:
                return {"asked": endpoint, "status": "not_found", "hint": "No repository to search."}
            return scrub_json({**describe(ex, None, endpoint, repository, max(1, min(int(limit), 500)), store=ctx), "graph_store": info})[0]
        ex, g = tester_scope(None, x_tia_readable_repos)
        if not ex:
            return {"asked": endpoint, "status": "not_found", "hint": "No repository to search."}
        return scrub_json({**describe(ex, g, endpoint, repository, max(1, min(int(limit), 500))), "graph_store": info})[0]

    # ---- Ask TIA: a question in plain words, answered from the views above (tia.chat; docs/plans/CHAT-PLAN.md) ---------------------
    chat_cache = chatmod.IndexCache(size=64)

    def chat_client(header: Optional[str]) -> chatmod.Client:
        """The chat's reads, bound to this request: the route functions themselves, so the same permission checks and narrowing apply.
        The index cache is shared only by callers of the same tenant who may read the same repositories."""
        fp = hashlib.sha256(json.dumps([tid(), audience(header)]).encode()).hexdigest()[:16]

        def call(fn, *a):
            try:
                out = fn(*a)
            except HTTPException as e:
                raise chatmod.TiaError(e.status_code, e.detail if isinstance(e.detail, str) else json.dumps(e.detail))
            return out.model_dump() if isinstance(out, BaseModel) else out

        def resolve_anchors(anchors: list) -> dict:
            try:
                body = ResolveIn(anchors=[ResolveAnchor(**a) for a in anchors[:20]])
            except ValidationError as e:
                raise chatmod.TiaError(400, str(e))
            return call(kf_query_resolve, body)

        def report(req: dict) -> dict:
            try:
                body = kfadapter.QueryRequest(**req)
            except ValidationError as e:
                raise chatmod.TiaError(400, str(e))
            return call(kf_query, body, header)

        return chatmod.Client(
            fp, graph_head=lambda: (store.get_head(LANDSCAPE) or {}).get("graph_id"),
            graph_view=lambda level, repos, limit: call(graph, level, repos, None, None, 1, limit, header),
            graph_query=lambda question, component, repository, limit: call(graph_query, question, component, repository, limit, header),
            flows=lambda endpoint, repos, depth: call(graph_flows, endpoint, repos, depth, header),
            coverage=lambda repos: call(coverage, repos, header),
            shared_components=lambda least, limit: call(graph_shared_components, least, limit, header),
            resolve=resolve_anchors, query_tia=report, report=lambda aid: call(get, aid, header),
            removed=lambda names: chat_removed(names, header), inventory=lambda: chat_inventory(header))

    def chat_inventory(header: Optional[str]) -> dict:
        """The readable repositories and how current their scans are, for landscape and repository questions (A.12)."""
        ok = audience(header)
        return {"repositories": [r for r in list_repos() if ok is None or r["name"] in ok], "freshness": freshness_now(header)}

    def chat_final(out: dict, reader) -> dict:
        """Every response is summarised for the question asked by the language model when the organisation has one switched on; the
        summary is checked against TIA's findings, and TIA's own summary stays next to it (summary_rules). Without a model: TIA's."""
        if reader is not None:
            text = reader.word(out)
            if text:
                out["summary_rules"], out["summary"], out["summary_by"] = out["summary"], text, "llm"
        return out

    def chat_removed(names: list, header: Optional[str]) -> list:
        """Components with these names in the previous landscape graph that the current one no longer has (CONSUMER-VALUE-PLAN A.6): where
        they were, who used them then, and the revision that no longer has them. Only repositories the caller may read."""
        head = store.get_head(LANDSCAPE) or {}
        if not head.get("previous_id") or not head.get("graph_id"):
            return []
        prev, cur = store.get_graph(head["previous_id"]), store.get_graph(head["graph_id"])
        if not prev or not cur:
            return []
        ok = audience(header)
        wanted = {n.lower() for n in names}
        label = lambda nid, n: (f"{n.get('method')} {n.get('route') or n.get('path')}" if n.get("type") == "endpoint" else str(n.get("name") or nid))
        repos = {r.name: r for r in svc.list()}
        out = []
        for nid, n in prev["nodes"].items():
            if nid in cur["nodes"] or n.get("type") in ("callsite", "test") or (ok is not None and n.get("repo") not in ok):
                continue
            lab = label(nid, n)
            if lab.lower() not in wanted and not (n.get("type") == "endpoint" and any(
                    w.split(" ", 1)[0] == str(n.get("method") or "").lower() and norm_route(w.split(" ", 1)[-1]) == norm_route(str(n.get("route") or n.get("path") or ""))
                    for w in wanted if " " in w)):
                continue
            callers, seen = [], set()
            for e in prev["edges"]:
                if e["dst"] != nid or e["src"] in seen or e["rel"] in ("EXPOSES", "HANDLES", "USES_SCHEMA", "INHERITS", "TESTS", "COVERS"):
                    continue
                src = e["src"]
                c = prev["nodes"].get(src) or {}
                if c.get("type") == "callsite":                     # name the function that makes the call
                    src = next((x["src"] for x in prev["edges"] if x["dst"] == src and x["rel"] == "ISSUES"), src)
                    c = prev["nodes"].get(src) or c
                if src in seen or (ok is not None and c.get("repo") not in ok):
                    continue
                seen.add(src)
                callers.append({"name": label(src, c), "type": c.get("type"), "repo": c.get("repo"), "file": c.get("file"), "line": c.get("line"),
                                "evidence_status": e.get("status")})
            r = repos.get(n.get("repo"))
            out.append({"name": lab, "type": n.get("type"), "repo": n.get("repo"), "file": n.get("file"), "line": n.get("line"), "callers": callers,
                        "now_revision": r.analysed_commit if r else None})
        return out[:5]

    def chat_llm_state() -> tuple:
        """Is the language model active for this organisation? Only when the operator configured a gateway AND the organisation switched it
        on (configuration `chat.llm`, off by default). Under the air gap it stays active so the refusal is recorded on the answer
        (`llm.calls`, outcome refused) and nothing is sent. -> (what may be shown, the gateway configuration or None)."""
        cfg = chatllm.config_from_env()
        on = bool(store.effective_config().chat_llm)
        state = {**chatllm.describe(cfg), "enabled": on, "active": bool(cfg) and on}
        if cfg:
            try:
                airgap.guard(cfg["url"], "chat language model")
            except AirGapError as e:
                state["refused"] = str(e)
        return state, cfg

    @app.get("/api/v1/chat/status")
    def chat_status():
        """Ask TIA question types and graph version. `llm` reports gateway availability for operators; the product UI does not surface it."""
        state, _ = chat_llm_state()
        return {"llm": state, "intents": list(chatmod.INTENTS), "max_question": chatmod.MAX_QUESTION,
                "graph_version": (store.get_head(LANDSCAPE) or {}).get("graph_id")}

    # ---- conversations (CONSUMER-VALUE-PLAN A.2-A.4) -----------------------------------------------------------------------------------
    def chat_owner() -> str:
        p = current_principal.get()
        return f"{p.kind}:{p.subject}" if p is not None and p.kind != "system" else "local"

    def chat_rows_for(rows: list, header: Optional[str]) -> list:
        """Rows re-filtered through the reader's CURRENT access: a repository taken away since the answer is no longer shown."""
        ok = audience(header)
        return [r for r in rows if ok is None or not r.get("repo") or r["repo"] in ok]

    def chat_conversation(cid: str) -> dict:
        retention = store.effective_config().retention or {}
        store.chat_prune(retention.get("chat_days") or CHAT_DEFAULT_DAYS)
        conv = store.chat_get(cid, chat_owner())
        if conv is None:
            raise HTTPException(404, "unknown conversation")
        return conv

    def chat_page(last: dict, rows: list, offset: int, limit: Optional[int], act: str, header: Optional[str]) -> dict:
        """An answer made of the previous turn's stored rows: no new read of the graph (A.4)."""
        end = len(rows) if limit is None else min(len(rows), offset + limit)
        page = rows[offset:end]
        if act == "all":
            page = [{**{k: v for k, v in r.items() if k != "text_all"}, **({"text": r["text_all"]} if r.get("text_all") else {})} for r in page]
        else:
            page = [{k: v for k, v in r.items() if k != "text_all"} for r in page]
        prev = last["answer"] or {}
        head = (store.get_head(LANDSCAPE) or {}).get("graph_id")
        notes = []
        if last.get("graph_version") and head and head != last["graph_version"]:
            notes.append("The code changed since this list was made: ask the question again for the current answer.")
        if len(rows) < (last.get("rows_total") or len(rows)):
            notes.append(f"{(last.get('rows_total') or 0) - len(rows)} row(s) of the list are in repositories you can no longer read.")
        if not page:
            summary = f"That was all: the answer to \"{last['question']}\" has {len(rows)} row(s)."
        else:
            summary = (f"Rows {offset + 1}-{end} of {len(rows)} of the answer to \"{last['question']}\"."
                       + (" That is all of them." if end >= len(rows) else " Ask \"show me the rest\" for more."))
        return {"question": None, "status": "ok" if page else "empty", "intent": {**(prev.get("intent") or {}), "how": "follow_up", "matched": act},
                "resolved": prev.get("resolved") or [], "answers": page, "answers_total": len(rows), "alternatives": [], "summary": summary,
                "totals": prev.get("totals") or [], "notes": notes, "limits": prev.get("limits") or [], "graph_version": last.get("graph_version"),
                "context": last.get("context"), "page": {"offset": offset, "size": len(page), "total": len(rows)}, "stale": bool(notes[:1] and head != last.get("graph_version"))}

    @app.post("/api/v1/chat")
    def chat(body: ChatIn, x_tia_readable_repos: Optional[str] = Header(None)):
        """A question in plain words about the code the caller may read: who uses a component, what it depends on, which tests exercise it,
        what one test covers, the flow of an entry point, technical coverage, the most shared components, or a change named exactly (pull
        request, commit, issue key). The answer says how the question was read, which components it could also have meant, what TIA
        could not see, and how current the graph is (`freshness`). Every answer belongs to a conversation (`conversation_id`): send it
        back and "show me the rest", "the second one", "same for X" or, after a change, "which tests should I rerun?" are understood.
        Deterministic unless the organisation switched on the operator's language model (`llm` says what was sent)."""
        if body.intent is not None and body.intent not in chatmod.INTENTS:
            raise HTTPException(400, f"intent must be one of {', '.join(chatmod.INTENTS)}")
        if body.repository:
            require_registered(body.repository)
            ok = audience(x_tia_readable_repos)
            if ok is not None and body.repository not in ok:                 # as the graph views: narrowed away = does not exist
                raise HTTPException(404, f"repository '{body.repository}' is not registered")
        size = body.page_size or body.top_n or 10
        conv = chat_conversation(body.conversation_id) if body.conversation_id else None
        last = store.chat_turn(conv["id"]) if conv else None
        question = " ".join(body.question.split())
        fu = chatmod.followup.read(question) if last and last.get("rows") else None
        if fu and fu["act"] in ("more", "all") and body.component is None:
            rows = chat_rows_for(last["rows"], x_tia_readable_repos)
            prev_page = (last["answer"] or {}).get("page") or {"offset": 0, "size": len((last["answer"] or {}).get("answers") or [])}
            offset = 0 if fu["act"] == "all" else prev_page["offset"] + prev_page["size"]
            out = chat_page(last, rows, offset, None if fu["act"] == "all" else size, fu["act"], x_tia_readable_repos)
            out["question"] = question
            pstate, pcfg = chat_llm_state()
            preader = chatllm.reader(pcfg) if pstate["active"] else None
            chat_final(out, preader)
            seq = store.chat_add_turn(conv["id"], question, out, last["rows"], last.get("context"))
            metrics.CHAT_QUESTIONS.labels(status=out["status"], llm="active" if preader is not None else "off").inc()
            return scrub_json({**out, "conversation_id": conv["id"], "turn": seq,
                               "llm": {"active": preader is not None, "calls": preader.calls if preader is not None else []}})[0]
        state, cfg = chat_llm_state()
        reader = chatllm.reader(cfg) if state["active"] else None
        bot = chatmod.ChatRetriever(chat_client(x_tia_readable_repos), cache=chat_cache, llm=reader,
                                    settings=chatmod.Settings(vocabulary=store.effective_config().chat_vocabulary))
        previous = {"context": last.get("context"), "rows": chat_rows_for(last["rows"], x_tia_readable_repos)} if last else None
        history = ([{"question": t["question"], "summary": (t["answer"] or {}).get("summary")} for t in store.chat_turns(conv["id"])[-6:]]
                   if conv and reader is not None else None)
        try:
            out = bot.ask(question, top_n=size, repository=body.repository, component=body.component, intent=body.intent,
                          context=body.context.model_dump() if body.context and not previous else None, previous=previous, history=history)
        except ValueError as e:
            raise HTTPException(400, str(e))
        except chatmod.TiaError as e:
            raise HTTPException(e.status if 400 <= e.status < 600 else 502, e.detail)
        rows = out.pop("rows", None) or []
        unknown = out.get("_unknown") or []
        if unknown:                                                    # a word the code has nowhere, whatever else was found
            try:
                store.chat_unread(unknown)
            except Exception:                                      # noqa: BLE001 - the learning loop never fails a question
                log.warning("could not count unread words", exc_info=True)
        out = {k: v for k, v in out.items() if not k.startswith("_")}
        fresh = freshness_now(x_tia_readable_repos)
        out["freshness"] = {k: fresh[k] for k in ("line", "complete", "graph_version", "built_at", "behind", "not_scanned")}
        if out["status"] in ("empty", "not_found") and out["intent"] and out["intent"].get("value") != "change":
            note = freshness.incomplete_note(fresh)
            if note:
                out["notes"].append(note)                              # zero means zero only when TIA saw everything (C.5)
        out["page"] = {"offset": 0, "size": sum(len(x.get("answers") or []) for x in out["parts"]) if out.get("parts") else len(out["answers"]),
                       "total": out["answers_total"]}
        chat_final(out, reader)
        calls = reader.calls if reader is not None else []
        out["llm"] = {"active": reader is not None, "calls": calls}
        metrics.CHAT_QUESTIONS.labels(status=out["status"], llm="active" if reader is not None else "off").inc()
        if calls:
            q = out["question"]
            store.audit("chat_llm_used", model=cfg["model"], host=state.get("host"), question_sha256=hashlib.sha256(q.encode()).hexdigest(),
                        question_chars=len(q), calls=[{k: c[k] for k in ("purpose", "outcome", "chars_sent")} for c in calls],
                        chars_sent=sum(c["chars_sent"] for c in calls))
        if conv is None:
            conv = {"id": str(uuid.uuid4())}
            store.chat_new(conv["id"], chat_owner(), question)
        out = scrub_json(out)[0]
        rows = scrub_json(rows)[0]
        seq = store.chat_add_turn(conv["id"], question, {k: v for k, v in out.items() if k != "llm"}, rows, out.get("context"))
        # docs/plans/RETRIEVER-PLAN.md 11.3: the chat keeps its fields for one release and carries the retriever's tia.answer/1 beside them
        answer = None
        try:
            # rules only: the chat's own answer already used the organisation's model where allowed (one model call per question)
            answer = scrub_json(retriever_for(x_tia_readable_repos, assisted=False).ask(question, repository=body.repository,
                                                                                        conversation_id=conv["id"], turn_id=str(seq)))[0]
        except Exception as e:                                       # noqa: BLE001 - the chat answer stands on its own
            store.audit("chat_answer_failed", reason=safe_reason(e))
        return {**out, "conversation_id": conv["id"], "turn": seq, "answer": answer}

    # ---- the retriever: a question in plain words -> tia.answer/1 (tia.retriever; docs/plans/RETRIEVER-PLAN.md sections 7, 10, 11) ------
    def graphdb_driver():
        from .graphdb import driver as gdriver
        return gdriver()

    def retriever_for(header: Optional[str], assisted: bool = True) -> "retrievermod.Retriever":
        """A retriever whose every read is one of TIA's routes for this caller: the same visibility, narrowing and redaction."""
        ok = audience(header)

        def call(fn, *a):
            try:
                out = fn(*a)
            except HTTPException as e:
                raise chatmod.TiaError(e.status_code, e.detail if isinstance(e.detail, str) else json.dumps(e.detail))
            return out.model_dump() if isinstance(out, BaseModel) else out

        def prs(repository, state):
            rows = [r for r in store.list_pull_requests(state=state, repo=repository, limit=2000) if ok is None or r["repo"] in ok]
            return [pr_row(r, header) for r in rows[:500]]

        def analyses(repository, number, revision):
            if not repository or (ok is not None and repository not in ok):
                return []
            return [{"analysis_id": d["analysis_id"], "repo": (d.get("change") or {}).get("repository"),
                     "proposed_revision": (d.get("change") or {}).get("proposed_revision"), "generated_at": d.get("generated_at")}
                    for d in store.find_analyses(repository, number, revision, limit=5)]

        def spec(repository):
            if ok is not None and repository not in ok:
                raise chatmod.TiaError(404, f"repository '{repository}' is not registered")
            return call(spec_check, repository, None, True)

        def owners():
            ex = landscape()
            return {**{e.service: str(e.service_map["owner"]) for e in ex.values() if (e.service_map or {}).get("owner")},
                    **dict(store.effective_config().ownership or {})}

        ctx, info = graph_store_ctx(header)
        neo = ctx is not None and info["store"] == "neo4j"
        history = None
        if neo:
            from .graphdb import history as ghistory
            from .graphdb import reads as greads
            from .retriever.ops import NeoOps, OverlayChanges
            drv, database = graphdb_driver()
            land = lambda: ({n: e for n, e in landscape().items() if ok is None or n in ok}, ctx.graph())   # noqa: E731
            ops, changeops = NeoOps(ctx), OverlayChanges(drv, tid(), database)

            class History:                                                  # phase 7: kept versions, read with the caller's visibility
                versions = staticmethod(lambda: ghistory.versions(ctx))
                at_time = staticmethod(lambda when: ghistory.at_time(ctx, when))
                diff = staticmethod(lambda a, b, limit=200: ghistory.diff(ctx, a, b, limit))
                query = staticmethod(lambda seq, question, component: greads.graph_query(ghistory.at(ctx, seq), question, component))
            history = History()
        else:
            land, ops, changeops = (lambda: tester_scope(None, header)), None, None

        def analyse_now(repo_name: str, number: int) -> dict:
            """Decision D6: an analysis of a pull request TIA does not track, started from a question by a caller who may analyse."""
            if repo_name not in {r.name for r in svc.list()} or (ok is not None and repo_name not in ok):
                raise ValueError(f"repository '{repo_name}' is not registered")
            r = svc.get(repo_name)
            try:
                exists = svc.pull_request_exists(repo_name, int(number))
            except Exception as e:                                       # the host cannot be asked: say so, record nothing
                raise RuntimeError(f"TIA could not ask the Git host whether {repo_name} has a pull request {number}: {str(e)[:200]}")
            if not exists:
                raise LookupError(f"{repo_name} has no pull request {number} on its Git host (an issue, or a number not used yet): nothing was "
                                  "analysed or recorded")
            payload = {"provider": r.provider, "repo": repo_name, "pr": int(number), "head_sha": "", "base_ref": r.pinned_branch or r.default_branch,
                       "full_name": "/".join([x for x in (r.url or "").rstrip("/").removesuffix(".git").split("/") if x][-2:]), "requested": True}
            job = jobs.enqueue(tid(), "polled_pull_request", payload, f"ask-analyse:{repo_name}#{int(number)}:{uuid.uuid4()}",
                               pr_event_group_key(payload))
            store.upsert_pull_request(repo_name, int(number), state="open")
            store.audit("analysis_requested_from_question", repo=repo_name, pr=int(number), job=job["job_id"])
            return job
        pr_ = current_principal.get()
        may_analyse = pr_ is None or pr_.kind == "system" or rbac.allows(pr_.roles, "analyze")
        sources = retrievermod.Sources(
            chat_client(header), landscape=land, pull_requests=prs, find_analyses=analyses,
            report=lambda aid: call(get, aid, header), endpoint_card=lambda ep, repo: call(graph_endpoint, ep, repo, 50, header),
            agent_plan=lambda aid, cursor: call(agent_plan_of, aid, header, "concise", None, "heuristic", None, cursor),
            spec_check=spec, freshness=lambda: freshness_now(header), repositories=lambda: chat_inventory(header)["repositories"],
            owners=owners, jobs=lambda repo, n: jobs.for_group(tid(), pr_event_group_key({"repo": repo, "pr": n})),
            ops=ops, changeops=changeops, graph_store=info, history=history, analyse_now=analyse_now if may_analyse else None,
            pr_capable=lambda name: any(r.name == name and r.kind == "remote" for r in svc.list()),
            memory_landscape=(lambda: tester_scope(None, header)) if neo else None)
        bot = chatmod.ChatRetriever(sources.chat, cache=chat_cache, settings=chatmod.Settings(vocabulary=store.effective_config().chat_vocabulary))
        wait = max(0, min(int(os.environ.get("TIA_ASK_WAIT_MS", "15000") or 0), 60000)) / 1000
        budget = max(1000, min(int(os.environ.get("TIA_ASK_BUDGET_MS", "30000") or 30000), 300000)) / 1000
        assistant = None
        try:
            state, cfg = chat_llm_state()                          # decision D5: the organisation's switch for the operator's model
            if state["active"] and assisted:
                from .retriever.llm import Assistant
                assistant = Assistant(chatllm.reader(cfg))
        except Exception:                                          # noqa: BLE001 - the rules answer without a model
            assistant = None
        return retrievermod.Retriever(sources, bot, wait_s=wait, budget_s=budget, assistant=assistant)

    def ask_answer(header: Optional[str], question: str, **kw) -> dict:
        try:
            r = retriever_for(header)
            out = r.ask(question, **kw)
        except ValueError as e:
            raise HTTPException(400, str(e))
        except chatmod.TiaError as e:
            raise HTTPException(e.status if 400 <= e.status < 600 else 502, e.detail)
        metrics.CHAT_QUESTIONS.labels(status=out["status"], llm="off").inc()
        return scrub_json(out)[0]

    @app.post("/api/v1/ask")
    def ask(body: AskIn, x_tia_readable_repos: Optional[str] = Header(None)):
        """A question in plain words, answered in tia.answer/1 (GET /api/v1/ask/schema): one part per question asked (several questions in
        one message, several question types about one thing), about code, one change, several changes or open pull requests, across
        repositories and services. Each part says how it was read (intent, the words that decided it, its targets), its status and its shape
        (list, count, yes_no, describe, explain, compare, plan, status), what TIA could not check and where each row came from. Always HTTP
        200 for a question TIA could read: act on `status`. Rules only, deterministic. Continue a conversation with conversation_id
        ("more", "the second one", "same for X"); page a part with cursor; answer an ask_back with choice."""
        if body.intent is not None and body.intent not in retrievermod.INTENTS:
            raise HTTPException(400, f"intent must be one of {', '.join(retrievermod.INTENTS)}")
        if body.repository:
            require_registered(body.repository)
            ok = audience(x_tia_readable_repos)
            if ok is not None and body.repository not in ok:
                raise HTTPException(404, f"repository '{body.repository}' is not registered")
        conv = chat_conversation(body.conversation_id) if body.conversation_id else None
        last = store.chat_turn(conv["id"]) if conv else None
        question, cursor, detail = " ".join(body.question.split()), body.cursor, body.detail
        prev_answer = (last or {}).get("answer") or {}
        fu = chatmod.followup.read(question) if prev_answer.get("schema") == retrievermod.SCHEMA else None
        if fu and fu["act"] in ("more", "all") and not cursor:
            nxt = next((p for p in prev_answer.get("parts") or [] if p.get("next_cursor")), None)
            if nxt is None:
                raise HTTPException(409, "the previous answer has no more rows")
            question, cursor = prev_answer["question"], nxt["next_cursor"]
            detail = "full" if fu["act"] == "all" else detail
        previous = {"context": last.get("context"), "rows": chat_rows_for(last["rows"], x_tia_readable_repos)} if last else None
        if conv is None:
            conv = {"id": str(uuid.uuid4())}
            store.chat_new(conv["id"], chat_owner(), question)
        rw = None                                                     # a follow-up across turns (tia.retriever.followup)
        if prev_answer.get("schema") == retrievermod.SCHEMA and not cursor and not body.choice and not body.intent:
            from .retriever.followup import rewrite
            rw = rewrite(question, prev_answer)
        out = ask_answer(x_tia_readable_repos, rw["question"] if rw else question, repository=body.repository, intent=body.intent,
                         detail=detail, cursor=cursor, choice=body.choice, previous=previous, conversation_id=conv["id"],
                         **({"shape": rw["shape"]} if rw and rw.get("shape") else {}))
        if rw:
            if rw["drop_parts"] and len(out["parts"]) > rw["drop_parts"]:
                out["parts"] = out["parts"][rw["drop_parts"]:]
                for i, p in enumerate(out["parts"], 1):
                    p["part"] = i
                out["status"] = retrievermod.answer_status([p["status"] for p in out["parts"]])
                out["summary"] = out["parts"][0]["summary"] if len(out["parts"]) == 1 else " ".join(f"({p['part']}) {p['summary']}" for p in out["parts"])
            for p in out["parts"]:
                p["limits"] = [f"read as a follow-up: \"{rw['question']}\" ({rw['how']})"] + list(p.get("limits") or [])
            out["question"] = question
        rows = [r for p in out["parts"] for r in ((p.get("result") or {}).get("rows") or []) if isinstance(r, dict) and r.get("node")]
        ctx = {"components": [{"node": t["resolved"]["node"], "score": 1.0} for p in out["parts"] for t in p["targets"]
                              if t.get("kind") == "component" and (t.get("resolved") or {}).get("node")][:5],
               "intent": out["parts"][-1]["intent"] if out["parts"] else None}
        seq = store.chat_add_turn(conv["id"], body.question, out, rows[:500], ctx)
        out["turn_id"] = str(seq)
        return out

    @app.get("/api/v1/ask/schema")
    def ask_schema():
        """The JSON Schema (2020-12) of tia.answer/1: also the MCP tool ask_tia's outputSchema."""
        return retrievermod.json_schema()

    @app.get("/api/v1/ask/intents")
    def ask_intents():
        """Every intent the retriever answers: its group, the targets it needs, its default shape and row kind, the other shapes a question
        may ask for, and example questions."""
        return {"schema": retrievermod.SCHEMA, "intents": retrievermod.intents_public(), "max_question": retrievermod.MAX_QUESTION,
                "max_parts": 8, "max_clauses": 4}

    @app.get("/api/v1/chat/unread-words")
    def chat_unread_words():
        """Words of questions that matched nothing in the code, the most asked first (only the words and how often, never a question):
        add the organisation's own word with POST /api/v1/chat/vocabulary so the next question is understood (CONSUMER-VALUE-PLAN A.8)."""
        cfg = store.effective_config()
        return {"words": store.chat_unread_list(), "vocabulary": dict(sorted(cfg.chat_vocabulary.items()))}

    @app.post("/api/v1/chat/vocabulary")
    def chat_vocabulary_add(body: ChatVocabularyIn, x_tia_actor: Optional[str] = Header(None)):
        """Teach Ask TIA one of the organisation's words: `word` (as people ask) means `means` (as the code says it), e.g. terminate -> cancel.
        A new configuration version (chat.vocabulary), audited; `means: null` removes the word."""
        cur = store.effective_config()
        voc = dict(cur.chat_vocabulary)
        w = body.word.strip().lower()
        if body.means is None:
            voc.pop(w, None)
        else:
            voc[w] = body.means.strip().lower()
        raw = cur.to_dict()
        raw["chat"] = {**(raw.get("chat") or {}), "vocabulary": voc}
        try:
            saved = store.put_config(raw, comment=f"chat vocabulary: {w} -> {body.means}", actor=actor_of(x_tia_actor), expected_version=cur.version)
        except ConfigConflict as e:
            raise HTTPException(409, str(e))
        except ConfigError as e:
            raise HTTPException(400, "; ".join(e.problems))
        store.chat_unread_forget(w)
        return {"version": saved.get("version"), "vocabulary": voc}

    @app.get("/api/v1/chat/conversations")
    def chat_conversations():
        """The caller's own conversations, newest first (kept `retention.chat_days`, default 30 days, after the last question)."""
        retention = store.effective_config().retention or {}
        store.chat_prune(retention.get("chat_days") or CHAT_DEFAULT_DAYS)
        return {"conversations": store.chat_list(chat_owner())}

    @app.get("/api/v1/chat/conversations/{cid}")
    def chat_conversation_view(cid: str, x_tia_readable_repos: Optional[str] = Header(None)):
        """One of the caller's conversations: every question and its answer (first page), oldest first."""
        conv = chat_conversation(cid)
        ok = audience(x_tia_readable_repos)
        turns = []
        keep = lambda r: ok is None or not isinstance(r, dict) or not r.get("repo") or r["repo"] in ok
        for t in store.chat_turns(cid):
            a = t["answer"] or {}
            if a.get("schema") == retrievermod.SCHEMA:                  # a retriever answer: the same narrowing, part by part
                parts = []
                for p in a.get("parts") or []:
                    res = p.get("result")
                    if isinstance(res, dict):
                        res = {**res, **{k: [r for r in res[k] if keep(r)] for k in ("rows", "because", "sample") if isinstance(res.get(k), list)}}
                    parts.append({**p, "result": res})
                a = {**a, "parts": parts}
            else:
                a = {**a, "answers": [r for r in a.get("answers") or [] if keep(r)]}
            turns.append({**t, "answer": a})
        return {**conv, "turns": turns}

    @app.delete("/api/v1/chat/conversations/{cid}")
    def chat_conversation_delete(cid: str):
        """Forget one of the caller's conversations now (questions and answers)."""
        if not store.chat_delete(cid, chat_owner()):
            raise HTTPException(404, "unknown conversation")
        return {"deleted": cid}

    @app.post("/api/v1/chat/conversations/{cid}/turns/{seq}/page")
    def chat_turn_page(cid: str, seq: int, body: ChatPageIn, x_tia_readable_repos: Optional[str] = Header(None)):
        """Rows `offset`..`offset+limit` of one answer (the *Show more* button): read from the stored answer, re-filtered through the reader's
        current access; nothing is asked of the graph again."""
        chat_conversation(cid)
        t = store.chat_turn(cid, seq)
        if t is None:
            raise HTTPException(404, "unknown turn")
        rows = chat_rows_for(t["rows"], x_tia_readable_repos)
        return chat_page(t, rows, body.offset, body.limit, "page", x_tia_readable_repos)

    @app.get("/api/v1/chat/conversations/{cid}/turns/{seq}/rows.csv")
    def chat_turn_csv(cid: str, seq: int, x_tia_readable_repos: Optional[str] = Header(None)):
        """Every row of one answer as CSV (rank, name, type, repository, file, line, why, evidence), for a spreadsheet or a test plan."""
        chat_conversation(cid)
        t = store.chat_turn(cid, seq)
        if t is None:
            raise HTTPException(404, "unknown turn")
        buf = io.StringIO()
        w = csv.writer(buf)
        w.writerow(["rank", "name", "type", "repository", "file", "line", "why", "evidence"])
        safe = lambda v: ("'" + v) if isinstance(v, str) and v[:1] in ("=", "+", "-", "@", "\t", "\r") else ("" if v is None else v)
        for r in chat_rows_for(t["rows"], x_tia_readable_repos):
            w.writerow([safe(r.get(k)) for k in ("rank", "name", "type", "repo", "file", "line", "why", "evidence_status")])
        return Response(buf.getvalue(), media_type="text/csv; charset=utf-8",
                        headers={"Content-Disposition": f'attachment; filename="tia-answer-{seq}.csv"'})

    # ---- ingested evidence (FR-022 to FR-029): pushed before an analysis, never queried live during one -----------------------------
    def evstore():
        return EvidenceStore(store.db, store.tenant_id)

    def require_registered(name: str):
        require_repo(name)
        if name not in {r.name for r in svc.list()}:
            raise HTTPException(404, f"repository '{name}' is not registered")

    async def evidence_body(request: Request) -> str:
        try:
            raw = await authapi.read_capped(request, EVIDENCE_MAX)
        except authapi.AuthError:
            raise HTTPException(413, f"evidence larger than {EVIDENCE_MAX // 1048576} MB")
        try:
            return raw.decode("utf-8")
        except UnicodeDecodeError:
            raise HTTPException(400, "evidence must be UTF-8 text")

    def ev_actor():
        p = current_principal.get()
        return getattr(p, "name", None) or getattr(p, "subject", None) or "anonymous"

    def ev_put(kind, source, data, **kw):
        within_plan("evidence")
        r = evstore().put(kind, source, data, actor=ev_actor(), **kw)
        store.audit("evidence_ingested", kind=kind, source=source, id=r["id"], created=r["created"], repo=kw.get("repo"))
        return r

    @app.post("/api/v1/evidence/test-results")
    async def evidence_tests(request: Request, repo: str, revision: Optional[str] = None, build_id: Optional[str] = None,
                             environment: Optional[str] = None, report_ref: Optional[str] = None, format: str = "junit"):
        """CI test results for one run of a repository (JUnit XML, or JSON: pytest-json-report or a list of {name, classname, result})."""
        require_registered(repo)
        text = await evidence_body(request)

        def work():
            try:
                tests = parse_junit(text) if format == "junit" else parse_test_json(text) if format == "json" else None
            except EvidenceError as e:
                raise HTTPException(400, f"test results: {e}")
            if tests is None:
                raise HTTPException(400, "format must be junit or json")
            counts = {k: sum(1 for t in tests if t["result"] == k) for k in RESULTS}
            r = ev_put("test_run", f"ci:{build_id or 'unknown'}", {"build_id": build_id, "report_ref": report_ref, "tests": tests, "counts": counts},
                       repo=repo, revision=(revision or "").lower() or None, environment=environment, observed_to=datetime.now(timezone.utc))
            return {**r, "tests": len(tests), "counts": counts}
        return await run_in_threadpool(work)

    @app.post("/api/v1/evidence/coverage")
    async def evidence_coverage(request: Request, repo: str, revision: Optional[str] = None, format: Optional[str] = None):
        """Coverage of one run (Cobertura XML, JaCoCo XML, or coverage.py JSON with --show-contexts for per-test execution)."""
        require_registered(repo)
        text = await evidence_body(request)

        def work():
            try:
                cov = parse_coverage(text, format)
            except EvidenceError as e:
                raise HTTPException(400, f"coverage: {e}")
            r = ev_put("coverage", f"coverage:{cov['format']}", cov, repo=repo, revision=(revision or "").lower() or None,
                       observed_to=datetime.now(timezone.utc))
            return {**r, "format": cov["format"], "files": len(cov["files"]), "tests_with_contexts": len(cov["per_test"])}
        return await run_in_threadpool(work)

    @app.post("/api/v1/evidence/runtime")
    async def evidence_runtime(request: Request, format: str = "otlp", source: str = "telemetry"):
        """Observed service-to-service calls: OpenTelemetry traces (OTLP/JSON) or pre-aggregated edges. One record per observed edge."""
        text = await evidence_body(request)

        def work():
            try:
                edges = parse_otlp(text) if format == "otlp" else parse_edges(json.loads(text)) if format == "edges" else None
            except (EvidenceError, json.JSONDecodeError) as e:
                raise HTTPException(400, f"runtime evidence: {e}")
            if edges is None:
                raise HTTPException(400, "format must be otlp or edges")
            ids = [ev_put("runtime_edge", source, e, service=e["from_service"], environment=e.get("environment"),
                          observed_from=e.get("from_ts"), observed_to=e.get("to_ts"))["id"] for e in edges]
            return {"edges": len(edges), "ids": ids}
        return await run_in_threadpool(work)

    @app.post("/api/v1/evidence/deployments")
    async def evidence_deployments(request: Request, source: str = "pipeline"):
        """Deployments: [{repo or service, environment, revision, artifact, deployed_at}]."""
        text = await evidence_body(request)

        def work():
            try:
                deps = parse_deployments(json.loads(text))
            except (EvidenceError, json.JSONDecodeError) as e:
                raise HTTPException(400, f"deployments: {e}")
            for d in deps:
                if d["repo"]:
                    require_registered(d["repo"])
            ids = [ev_put("deployment", source, d, repo=d["repo"], service=d["service"], environment=d["environment"], revision=d["revision"],
                          observed_to=d["deployed_at"])["id"] for d in deps]
            return {"deployments": len(deps), "ids": ids}
        return await run_in_threadpool(work)

    @app.post("/api/v1/evidence/builds")
    async def evidence_builds(request: Request, source: str = "ci"):
        """Builds (FR-007): [{repo or service, revision, build_id, pipeline, status, artifacts: [{name, version, digest}], finished_at}].
        A deployment whose artifact matches a build's artifact is linked to that build in later analyses."""
        text = await evidence_body(request)

        def work():
            try:
                items = parse_builds(json.loads(text))
            except (EvidenceError, json.JSONDecodeError) as e:
                raise HTTPException(400, f"builds: {e}")
            for b in items:
                if b["repo"]:
                    require_registered(b["repo"])
            ids = [ev_put("build", source, b, repo=b["repo"], service=b["service"], revision=b["revision"],
                          observed_to=b["finished_at"])["id"] for b in items]
            return {"builds": len(items), "ids": ids}
        return await run_in_threadpool(work)

    @app.get("/api/v1/usage")
    def tenant_usage(month: Optional[str] = None):
        """PL-014: this organisation's metered usage and its plan (administrators)."""
        if month and not re.fullmatch(r"\d{4}-(0[1-9]|1[0-2])", month):
            raise HTTPException(400, "month must be YYYY-MM")
        p = ctx_for(tid()).plan
        with db.tx(tid()) as c:
            u = saas_usage(c, tid(), month)
        s = p.settings()
        return {"usage": u, "plan": s["plan"], "region": s["region"], "customer_managed_key": bool(s["key_ref"])}

    @app.get("/api/v1/evidence")
    def evidence_list(kind: str, repo: Optional[str] = None, limit: int = 50, x_tia_readable_repos: Optional[str] = Header(None)):
        if kind not in EVIDENCE_KINDS:
            raise HTTPException(400, f"kind must be one of {list(EVIDENCE_KINDS)}")
        if repo:
            require_repo(repo)
        ok = audience(x_tia_readable_repos)
        rows = evstore().list(kind, repo=repo, limit=min(max(limit, 1), 500))
        rows = [r for r in rows if ok is None or r["repo"] in ok]
        for r in rows:                                          # a list is a summary: the bulky part of a record stays in the store
            if kind in ("test_run", "coverage"):
                r["data"] = {k: v for k, v in r["data"].items() if k not in ("tests", "files", "per_test")}
        return {"kind": kind, "records": rows}

    @app.delete("/api/v1/evidence/{rid}")
    def evidence_delete(rid: int):
        if not evstore().delete(rid):
            raise HTTPException(404, "no such evidence record")
        store.audit("evidence_deleted", id=rid)
        return {"deleted": rid}

    @app.get("/api/v1/environments")
    def environments(x_tia_readable_repos: Optional[str] = Header(None)):
        """FR-029: per repository and environment, the revision deployed; per environment, the runtime observations held."""
        ok = audience(x_tia_readable_repos)
        ex = {n: e for n, e in landscape().items() if ok is None or n in ok}
        es = evstore()
        view = deployment_view(ex, es.list("deployment", limit=5000), {r: e.commit for r, e in ex.items()}, "", "", "")
        svcs = {e.service for e in ex.values()}
        rt = [r for r in es.list("runtime_edge", limit=5000) if r["data"]["from_service"] in svcs and r["data"]["to_service"] in svcs]
        by_env: dict = {}
        for r in rt:
            k = r["data"].get("environment") or "unspecified"
            by_env[k] = by_env.get(k, 0) + 1
        return {**view, "runtime_edges_by_environment": by_env}

    # ---- Release 3: releases and temporal comparison (FR-011, FR-030, AC-033), incidents (FR-031, FR-032, AC-034), audit report -------
    def release_record(name: str) -> dict:
        found = [r for r in evstore().list("release", limit=5000) if r["data"]["name"] == name]
        if not found:
            raise HTTPException(404, f"no release named '{name}'")
        rel = found[0]
        for repo in rel["data"]["revisions"]:
            require_repo(repo)                                    # a release that includes a repository the caller cannot read is not theirs
        return rel

    def release_graph(revisions: dict):
        from .impact import _extract
        cfg = store.effective_config()
        strip = tuple(cfg.strip_prefixes)
        ex = {}
        for repo, sha in sorted(revisions.items()):
            src = svc.source(repo)
            if src.kind == "cards" and not svc.carded(repo, sha, strip, ((),)):
                svc.ensure_cards({repo: [sha]}, strip, ((),), trigger="analysis")       # a release names a commit not scanned yet
            ex[repo] = src.extract(repo, sha, store, strip)
        g, gid, _ = get_or_build(store, ex, strip, cfg.test_naming)
        return g, gid, ex

    @app.post("/api/v1/releases")
    async def release_create(request: Request):
        """A named release: {name, revisions: {repo: commit, tag or branch}, description}. The graph at exactly those revisions is built and kept."""
        body = await evidence_body(request)

        def work():
            try:
                d = json.loads(body)
            except json.JSONDecodeError:
                raise HTTPException(400, "body must be JSON")
            if not isinstance(d, dict):
                raise HTTPException(400, "body must be a JSON object")
            name, revs = d.get("name"), d.get("revisions")
            if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,79}", name):
                raise HTTPException(400, "name must be 1-80 characters: letters, digits and . _ : / -")
            if not isinstance(revs, dict) or not revs or len(revs) > 500:
                raise HTTPException(400, "revisions must map 1-500 repositories to a commit, tag or branch")
            resolved = {}
            for repo, ref in revs.items():
                require_registered(repo)
                if not isinstance(ref, str) or not ref:
                    raise HTTPException(400, f"revision of {repo} must be a commit, tag or branch name")
                try:
                    resolved[repo] = svc.resolve(repo, ref)
                except IngestError as e:
                    raise HTTPException(400, f"{repo}: {e}")
            if any(r["data"]["name"] == name and r["data"]["revisions"] != resolved for r in evstore().list("release", limit=5000)):
                raise HTTPException(409, f"a release named '{name}' already exists with other revisions")
            g, gid, _ = release_graph(resolved)
            data = {"name": name, "revisions": resolved, "requested": revs, "graph_id": gid,
                    "description": str(d.get("description") or "")[:500]}
            r = ev_put("release", "api", data, observed_to=datetime.now(timezone.utc))
            store.audit("release_recorded", release=name, graph=gid)
            return {**r, **data, "nodes": len(g.nodes), "edges": len(g.edges)}
        return await run_in_threadpool(work)

    @app.get("/api/v1/releases")
    def release_list(x_tia_readable_repos: Optional[str] = Header(None)):
        ok = audience(x_tia_readable_repos)
        rows = [r for r in evstore().list("release", limit=5000) if ok is None or set(r["data"]["revisions"]) <= set(ok)]
        return {"releases": [{"id": r["id"], "name": r["data"]["name"], "revisions": r["data"]["revisions"], "graph_id": r["data"]["graph_id"],
                              "description": r["data"].get("description"), "recorded_at": r["ingested_at"]} for r in rows]}

    @app.get("/api/v1/releases/compare")
    def release_compare(base: str, head: str, cross_service_only: bool = True):
        """AC-033: dependencies introduced, removed and modified between two releases."""
        a, b = release_record(base), release_record(head)
        ga, gida, _ = release_graph(a["data"]["revisions"])
        gb, gidb, _ = release_graph(b["data"]["revisions"])
        out = temporal_compare(ga, gb, cross_service_only=cross_service_only)
        return {"base": {"name": base, "graph_id": gida, "revisions": a["data"]["revisions"]},
                "head": {"name": head, "graph_id": gidb, "revisions": b["data"]["revisions"]}, **out}

    @app.get("/api/v1/releases/{name}/consumers")
    def release_consumers(name: str, component: str):
        """Who was known to depend on an endpoint, schema or topic in that release (component: a node id, or 'METHOD /path' of an endpoint)."""
        rel = release_record(name)
        g, gid, _ = release_graph(rel["data"]["revisions"])
        node = component if component in g.nodes else next(
            (n for n, at in g.nodes.items() if at.get("type") == "endpoint" and n.endswith(":" + component)), None)
        if node is None:
            raise HTTPException(404, f"'{component}' is not a component of release '{name}'")
        return {"release": name, "graph_id": gid, "component": node, "consumers": consumers_of(g, node)}

    @app.get("/api/v1/environments/at")
    def environments_at(at: str, repo: Optional[str] = None, x_tia_readable_repos: Optional[str] = Header(None)):
        """FR-011: which revision of each repository was running in each environment at a point in time (from deployment records)."""
        try:
            when = datetime.fromisoformat(at.replace("Z", "+00:00"))
        except ValueError:
            raise HTTPException(400, "at must be an ISO-8601 timestamp")
        when = (when if when.tzinfo else when.replace(tzinfo=timezone.utc)).astimezone(timezone.utc).isoformat(timespec="seconds")
        if repo:
            require_repo(repo)
        ok = audience(x_tia_readable_repos)
        view = deployed_at(evstore().list("deployment", limit=20000), when, repo)
        return {"at": when, "deployed": {k: v for k, v in sorted(view.items()) if ok is None or k in ok}}

    def incident_record(iid: str) -> dict:
        found = [r for r in evstore().list("incident", limit=5000) if r["data"]["id"] == iid]
        if not found:
            raise HTTPException(404, f"no incident '{iid}'")
        if found[0]["repo"]:
            require_repo(found[0]["repo"])
        return found[0]

    @app.post("/api/v1/incidents")
    async def incident_ingest(request: Request, source: str = "itsm"):
        """FR-031: an incident record {id, title, service or repo, environment, started_at, ended_at, severity, changes: [{repo, revision,
        pull_request, change_record}]}."""
        body = await evidence_body(request)

        def work():
            try:
                inc = parse_incident(json.loads(body))
            except (ValueError, json.JSONDecodeError) as e:
                raise HTTPException(400, f"incident: {e}")
            if inc["repo"]:
                require_registered(inc["repo"])
            r = ev_put("incident", source, inc, repo=inc["repo"], service=inc["service"], environment=inc["environment"],
                       observed_from=inc["started_at"], observed_to=inc["ended_at"] or inc["started_at"])
            return {**r, "incident": inc["id"]}
        return await run_in_threadpool(work)

    @app.post("/api/v1/incidents/{iid}/links")
    async def incident_link(iid: str, request: Request):
        """A person's validated link between an incident and a change: {repo, revision, note}. Recorded with who and when."""
        body = await evidence_body(request)

        def work():
            incident_record(iid)
            try:
                d = json.loads(body)
            except json.JSONDecodeError:
                raise HTTPException(400, "body must be JSON")
            if not isinstance(d, dict) or not isinstance(d.get("repo"), str):
                raise HTTPException(400, "body must be {repo, revision, note}")
            repo, rev = d["repo"], str(d.get("revision") or "").lower()
            require_registered(repo)
            if not re.fullmatch(r"[0-9a-f]{7,40}", rev):
                raise HTTPException(400, "revision must be a commit sha (7-40 hex characters)")
            link = {"incident_id": iid, "repo": repo, "revision": rev, "note": str(d.get("note") or "")[:500], "by": ev_actor(),
                    "at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
            r = ev_put("incident_link", "manual", link, repo=repo, revision=rev, observed_to=datetime.now(timezone.utc))
            store.audit("incident_linked", incident=iid, repo=repo, revision=rev)
            return {**r, **link}
        return await run_in_threadpool(work)

    @app.get("/api/v1/incidents/{iid}/investigation")
    def incident_investigation(iid: str, window_hours: Optional[float] = None, x_tia_readable_repos: Optional[str] = Header(None)):
        """FR-032, AC-034: candidate changes with how each is associated (never a root cause)."""
        inc = incident_record(iid)["data"]
        cfg = store.effective_config()
        w = window_hours if window_hours is not None else cfg.incident_window_hours
        if not 1 <= w <= 2160:
            raise HTTPException(400, "window_hours must be from 1 to 2160")
        es = evstore()
        ex = landscape()
        g = current_graph(ex)[0] if ex else None

        def analyses_for(repo, rev):
            try:
                return [a["analysis_id"] for a in store.find_analyses(repo, revision=rev, limit=5)]
            except Exception:                  # noqa: BLE001 - a lookup aid only
                return []
        out = investigate(inc, es.list("deployment", limit=20000), [r["data"] for r in es.list("incident_link", limit=5000)], g, ex, w, analyses_for)
        ok = audience(x_tia_readable_repos)
        if ok is not None:
            kept = [c for c in out["candidates"] if c["repo"] in ok]
            out["withheld"] = len(out["candidates"]) - len(kept)
            out["candidates"] = kept
        return out

    @app.get("/api/v1/audit/report")
    def audit_report_route(start: str, end: str):
        """Who did what in a period, by event and by actor (auditors)."""
        for v in (start, end):
            try:
                datetime.fromisoformat(v.replace("Z", "+00:00"))
            except ValueError:
                raise HTTPException(400, "start and end must be ISO-8601 timestamps")
        with db.tx(tid()) as c:
            return audit_report(c, tid(), start, end)

    # ---- Release 4: calibration (FR-044, AC-038), trends (FR-043), multi-team coordination (FR-045) ---------------------------------
    @app.post("/api/v1/impact-analyses/{aid}/verdicts")
    def analysis_verdict(aid: str, body: VerdictIn, x_tia_readable_repos: Optional[str] = Header(None)):
        """A reviewer's verdict on one finding: confirmed, false_positive or irrelevant. The report is never changed."""
        rep = readable_report(aid, x_tia_readable_repos)
        f = next((x for x in rep.get("findings", []) if x.get("id") == body.finding_id), None)
        if f is None or not visible(f.get("repository") or rep["change"]["repository"]):
            raise HTTPException(404, f"analysis {aid} has no finding {body.finding_id}")
        data = {"analysis_id": aid, "finding_id": body.finding_id, "verdict": body.verdict, "comment": body.comment, "by": ev_actor(),
                "at": datetime.now(timezone.utc).isoformat(timespec="microseconds"), "rules": calibration.rules_of(rep, f)}
        r = ev_put("verdict", "reviewer", data, repo=rep["change"]["repository"], revision=rep["change"].get("proposed_revision"))
        store.audit("finding_verdict", analysis=aid, finding=body.finding_id, verdict=body.verdict, id=r["id"])
        return {**r, **data}

    def stored_reports(since: Optional[str], until: Optional[str]) -> list:
        for v in (since, until):
            if v:
                try:
                    datetime.fromisoformat(v.replace("Z", "+00:00"))
                except ValueError:
                    raise HTTPException(400, "since and until must be ISO-8601 dates")
        return [r for r in store.list_analyses(since, until) if visible(r["change"]["repository"])]

    @app.get("/api/v1/calibration")
    def calibration_report(since: Optional[str] = None, until: Optional[str] = None):
        """FR-044: per-rule precision from reviewer verdicts and incident outcomes."""
        es = evstore()
        verdicts = [{**r["data"], "evidence_id": r["id"]} for r in es.list("verdict", limit=50000) if visible(r["repo"] or "")
                    and (not since or r["data"]["at"] >= since) and (not until or r["data"]["at"] < until)]
        incidents = [r["data"] for r in es.list("incident", limit=5000)]
        links = [r["data"] for r in es.list("incident_link", limit=5000)]

        def analyses_for(repo, rev):
            if not visible(repo):
                return []
            try:
                return store.find_analyses(repo, revision=rev, limit=5)
            except Exception:                  # noqa: BLE001 - a short or unknown revision simply has no analyses
                return []
        return calibration.precision(verdicts, calibration.incident_confirmations(incidents, links, analyses_for))

    @app.get("/api/v1/trends")
    def change_trends(group: str = "application", period: str = "month", since: Optional[str] = None, until: Optional[str] = None):
        """FR-043: descriptive change-risk figures per application or team and period (never probabilities)."""
        if group not in ("application", "team") or period not in ("week", "month", "quarter"):
            raise HTTPException(400, "group must be application or team; period week, month or quarter")
        registered = {r.name for r in svc.list()}
        reports = [r for r in stored_reports(since, until) if (r.get("change") or {}).get("repository") in registered]
        cfg = store.effective_config()
        owners = {}
        for r in reports:
            owners.update(r.get("owners") or {})
        owners.update(cfg.ownership)
        es = evstore()
        refs = [(c.get("repo"), c.get("revision") or c.get("commit")) for r in es.list("incident", limit=5000) for c in r["data"].get("changes") or []]
        refs += [(r["data"]["repo"], r["data"]["revision"]) for r in es.list("incident_link", limit=5000)]
        refs = [(repo, rev) for repo, rev in refs if not repo or repo in registered]
        return calibration.trends(reports, owners, refs, group, period)

    @app.get("/api/v1/impact-analyses/{aid}/findings")
    def analysis_findings(aid: str, severity: Optional[str] = None, service: Optional[str] = None, reach: Optional[str] = None,
                          kind: Optional[str] = None, evidence: Optional[str] = None, environment: Optional[str] = None,
                          policy: Optional[str] = None, issue: Optional[str] = None, x_tia_readable_repos: Optional[str] = Header(None)):
        """PRD 9.3: the findings that match every filter given (comma-separated values are alternatives). reach: direct|transitive; kind:
        contract|data|test|runtime|operational; issue: unresolved|stale|inferred."""
        rep = redact(readable_report(aid, x_tia_readable_repos), audience(x_tia_readable_repos))
        try:
            return findingfilter.apply(rep, severity, service, reach, kind, evidence, environment, policy, issue)
        except ValueError as e:
            raise HTTPException(400, str(e))

    @app.get("/api/v1/impact-analyses/{aid}/coordination")
    def analysis_coordination(aid: str, x_tia_readable_repos: Optional[str] = Header(None)):
        """FR-045: per affected team, the notification sent and the acknowledgement received."""
        return coordination_status(store, readable_report(aid, x_tia_readable_repos))

    @app.post("/api/v1/impact-analyses/{aid}/notifications")
    def analysis_notify(aid: str, x_tia_readable_repos: Optional[str] = Header(None)):
        """Notify the owning teams of materially affected components (once per team; a failed delivery is retried)."""
        rep = readable_report(aid, x_tia_readable_repos)
        return notify_owners(store, rep, ctx_for(tid()).secrets, permalink(scm_now().public_url, aid), ev_actor())

    @app.post("/api/v1/impact-analyses/{aid}/acknowledgements")
    def analysis_acknowledge(aid: str, body: AckIn, x_tia_readable_repos: Optional[str] = Header(None)):
        """An affected team acknowledges that it has seen the change (recorded with who and when)."""
        rep = readable_report(aid, x_tia_readable_repos)
        st = coordination_status(store, rep)
        teams = [t["team"] for t in st["teams"]]
        if body.team not in teams:
            raise HTTPException(400, f"'{body.team}' is not a team this change affects" + (f" (affected: {', '.join(teams)})" if teams else " (none is)"))
        data = {"analysis_id": aid, "team": body.team, "comment": body.comment, "by": ev_actor(),
                "at": datetime.now(timezone.utc).isoformat(timespec="microseconds")}
        r = ev_put("acknowledgement", "tia-api", data, repo=rep["change"]["repository"], revision=rep["change"].get("proposed_revision"))
        store.audit("team_acknowledged", analysis=aid, team=body.team, id=r["id"])
        return {"acknowledgement": {**r, **data}, "coordination": coordination_status(store, rep), "policy": policy_now(rep)}

    # ---- release policy: owner approvals and re-evaluation (FR-033, FR-034), registry import ------------------------------------------
    def report_config(rep: dict):
        """The configuration an analysis ran under (its snapshot), so a re-evaluation applies the same rules."""
        snap = store.get_snapshot(rep.get("evidence_snapshot_id", "")) if rep.get("evidence_snapshot_id") else None
        tc = (snap or {}).get("tenant_config")
        return TenantConfig.from_stored(tc["settings"], tc["version"], tc["digest"]) if tc and tc.get("version") else DEFAULT_CONFIG

    def policy_now(rep: dict) -> dict:
        cfg = report_config(rep)
        approvals = evstore().approvals(rep["change"]["repository"], rep["change"]["proposed_revision"])
        owners = {**(rep.get("owners") or {}), **cfg.ownership}
        crit = {**cfg.criticality}
        return evaluate_policy(rep, cfg.policies, crit, owners, approvals, coordination_status(store, rep))

    def readable_report(aid: str, header) -> dict:
        rep = store.get_analysis(aid)
        if not rep or not visible(rep["change"]["repository"]):
            raise HTTPException(404, "unknown analysis")
        return rep

    @app.get("/api/v1/impact-analyses/{aid}/policy")
    def analysis_policy(aid: str, x_tia_readable_repos: Optional[str] = Header(None)):
        """The release-policy outcome of an analysis with the approvals recorded so far (the stored report is never changed)."""
        rep = readable_report(aid, x_tia_readable_repos)
        pol = policy_now(rep)
        ok = audience(x_tia_readable_repos)
        return redact_policy(pol, rep, ok) if ok is not None else pol

    @app.post("/api/v1/impact-analyses/{aid}/approvals")
    def analysis_approval(aid: str, body: ApprovalIn, x_tia_readable_repos: Optional[str] = Header(None)):
        """An owning team's approval (or rejection) of a change that materially affects it."""
        rep = readable_report(aid, x_tia_readable_repos)
        need = required_owners(rep, {**(rep.get("owners") or {}), **report_config(rep).ownership})
        if body.owner not in need:
            raise HTTPException(400, f"'{body.owner}' is not an owner whose approval this change needs" + (f" (needed: {', '.join(need)})" if need else " (none is needed)"))
        data = {"analysis_id": aid, "owner": body.owner, "decision": body.decision, "comment": body.comment, "by": ev_actor(),
                "at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
        r = ev_put("approval", "tia-api", data, repo=rep["change"]["repository"], revision=rep["change"]["proposed_revision"])
        store.audit("owner_approval", analysis=aid, owner=body.owner, decision=body.decision, id=r["id"])
        return {"approval": r, "policy": policy_now(rep)}

    @app.post("/api/v1/registry/import")
    async def registry_import(request: Request, format: str = "backstage", x_tia_actor: Optional[str] = Header(None)):
        """Owners and criticalities from the organisation's service catalog, saved as a new configuration version."""
        text = await evidence_body(request)

        def work():
            try:
                rows = parse_registry(text, format)
            except RegistryError as e:
                raise HTTPException(400, f"registry: {e}")
            cur = store.effective_config().to_dict()
            new = merged_config(cur, rows)
            try:
                r = store.put_config(new, f"registry import ({format}, {len(rows)} services)", actor_of(x_tia_actor))
            except ConfigError as e:
                raise HTTPException(422, {"message": "the registry produces an invalid configuration", "problems": e.problems})
            if r["created"]:
                store.audit("tenant_config_changed", version=r["version"], id=r["id"], actor=actor_of(x_tia_actor), comment="registry import",
                            changes=[c["path"] for c in r["changes"]])
            return {**r, "services": len(rows)}
        return await run_in_threadpool(work)

    # ---- change management (FR-038) -------------------------------------------------------------------------------------------------
    def attach_change_record(rep: dict, number: str) -> dict:
        cfg = store.effective_config()
        try:
            client = itsm.client_for(cfg.itsm, ctx_for(tid()).secrets)
            r = client.attach(number, rep, permalink(scm_now().public_url, rep["analysis_id"]))
        except itsm.ItsmError as e:
            store.audit("change_record_attach_failed", analysis=rep["analysis_id"], change_record=number, error=str(e)[:200])
            raise HTTPException(400 if e.permanent else 502, str(e))
        if r["created"]:
            ev_put("itsm_attachment", "servicenow", {"analysis_id": rep["analysis_id"], **r}, repo=rep["change"]["repository"])
        store.audit("change_record_attached", analysis=rep["analysis_id"], change_record=number, created=r["created"])
        return r

    @app.post("/api/v1/impact-analyses/{aid}/change-record")
    def analysis_change_record(aid: str, body: ChangeRecordIn):
        """Attach the report summary and its link to a change record (the PR's change record when none is given). Nothing else is modified."""
        rep = store.get_analysis(aid)
        if not rep or not visible(rep["change"]["repository"]):
            raise HTTPException(404, "unknown analysis id")
        number = body.change_record or rep["change"].get("change_record")
        if not number:
            raise HTTPException(400, "no change record: give change_record, or analyse with one")
        return attach_change_record(rep, number)

    # ---- MCP for coding assistants (FR-037): read-only tools --------------------------------------------------------------------------
    @app.post("/mcp")
    async def mcp_endpoint(request: Request, x_tia_readable_repos: Optional[str] = Header(None)):
        try:
            raw = await authapi.read_capped(request, 1024 * 1024)
            msg = json.loads(raw)
        except (authapi.AuthError, json.JSONDecodeError):
            return JSONResponse(mcp.handle(None, {}), status_code=400)

        def tool_report(a):
            try:
                return get(a["analysis_id"], x_tia_readable_repos)
            except HTTPException:
                raise mcp.ToolError(f"no analysis '{a['analysis_id']}' that you can see")

        def tool_find(a):
            require_repo_soft = visible(a["repository"])
            found = store.find_analyses(a["repository"], a.get("pull_request"), (a.get("revision") or "").lower() or None) if require_repo_soft else []
            if not found:
                raise mcp.ToolError("no report for that repository, pull request or revision that you can see")
            return get(found[0]["analysis_id"], x_tia_readable_repos)

        def tool_scope(a):
            rep = tool_report(a)
            return {"analysis_id": rep["analysis_id"], "status": rep["status"], "test_scope": rep.get("test_scope"),
                    "test_recommendations": rep.get("test_recommendations"), "test_gaps": rep.get("test_gaps"),
                    "unknowns": [u for u in rep.get("unknowns", []) if u.get("affects_confidence")]}

        def tool_policy(a):
            rep = tool_report(a)
            full = store.get_analysis(a["analysis_id"])
            ok = audience(x_tia_readable_repos)
            pol = policy_now(full)
            return {"analysis_id": rep["analysis_id"], **(redact_policy(pol, full, ok) if ok is not None else pol)}

        def via(fn, *a, **k):
            """A tester tool is its REST route called for this caller: same visibility, same redaction, same answer."""
            try:
                return fn(*a, **k, x_tia_readable_repos=x_tia_readable_repos)
            except HTTPException as e:
                raise mcp.ToolError(str(e.detail))

        def ask_tool(a):
            """ask_tia: the retriever for this caller (no conversation is kept: an agent sends the question it means)."""
            try:
                return ask_answer(x_tia_readable_repos, a["question"], repository=a.get("repository"), detail=a.get("detail") or "concise",
                                  cursor=a.get("cursor"), choice=a.get("choice"))
            except HTTPException as e:
                raise mcp.ToolError(str(e.detail))

        def tool_plan(a):
            """get_change_test_plan: by analysis id, else the newest analysis of a repository's pull request or revision."""
            opts = (a.get("response_format") or "concise", a.get("levels"), a.get("min_confidence") or "heuristic",
                    a.get("max_items"), a.get("cursor"))
            if a.get("analysis_id"):
                return via(agent_plan, a["analysis_id"], *opts)
            if not a.get("repository"):
                raise mcp.ToolError("give analysis_id, or repository with pull_request or revision")
            return via(agent_plan_for, a["repository"], a.get("pull_request"), a.get("revision"), *opts)

        tools = {"get_impact_report": tool_report, "find_impact_report": tool_find, "get_test_scope": tool_scope, "get_policy_outcome": tool_policy,
                 "get_tester_pack": lambda a: via(tester_pack, a["analysis_id"]),
                 "get_test_pyramid": lambda a: via(test_pyramid, a["analysis_id"]),
                 "get_coverage": lambda a: via(coverage, a.get("repositories")),
                 "get_api_inventory": lambda a: via(automation_api, a.get("repositories")),
                 "get_ui_inventory": lambda a: via(automation_ui, a.get("repositories")),
                 "check_test_case": lambda a: via(coverage_test_case, TestCaseIn(**{k: v for k, v in a.items() if k != "repositories"}), a.get("repositories")),
                 "get_shared_components": lambda a: via(graph_shared_components, 2, int(a.get("limit") or 100)),
                 "query_graph": lambda a: via(graph_query, a["question"], a["component"], a.get("repository"), int(a.get("limit") or 200)),
                 "describe_endpoint": lambda a: via(graph_endpoint, a["endpoint"], a.get("repository"), int(a.get("limit") or 50)),
                 "get_change_test_plan": tool_plan,
                 "ask_tia": lambda a: ask_tool(a),
                 "get_business_impact": lambda a: (lambda rep: {"analysis_id": rep["analysis_id"], "status": rep["status"],
                                                                 "business_impact": rep.get("business_impact"),
                                                                 "unknowns": [u for u in rep.get("unknowns", []) if u["area"].startswith("kf_")]})(tool_report(a))}
        msgs = msg if isinstance(msg, list) else [msg]
        out = [r for r in (await run_in_threadpool(lambda: [mcp.handle(m, tools) for m in msgs])) if r is not None]
        if not out:
            return Response(status_code=202)
        return JSONResponse(out if isinstance(msg, list) else out[0])

    # ---- analyses ----------------------------------------------------------------------------------------------
    @app.post("/api/v1/impact-analyses")
    def create(body: AnalysisIn, response: Response, async_: bool = Query(False, alias="async"),
               x_tia_readable_repos: Optional[str] = Header(None)):
        """Synchronous by default. With ?async=true the analysis is queued and a job is returned (HTTP 202);
        queued analyses never accept tokens (nothing secret is stored in the queue)."""
        within_plan("analyses")
        require_repo(body.target)
        room()
        params = body.model_dump()
        if async_:
            if body.token:
                raise HTTPException(400, "tokens are not accepted for queued analyses; sync the repository first")
            concrete = wrap(resolve, svc, params, False, store.effective_config())
            tp = tracing.current_traceparent()                       # the worker continues this request's trace
            job = jobs.enqueue(tid(), "impact_analysis", {**concrete, **({"_traceparent": tp} if tp else {})}, job_key(concrete),
                               group_key(concrete))
            store.audit("analysis_queued", job=job["job_id"], target=concrete["target"], head=concrete["head"],
                        deduplicated=job["deduplicated"])
            response.status_code = 202
            return {**job, "target": concrete["target"], "base": concrete["base"], "head": concrete["head"]}
        concrete = wrap(resolve, svc, params, True, store.effective_config())
        rep = wrap(execute, svc, store, concrete, ctx_for(tid()).secrets)
        gate.invalidate()
        return {"analysis_id": rep["analysis_id"], "status": rep["status"],
                "report": redact(rep, audience(x_tia_readable_repos))}

    # ---- tester pack: one finished analysis -> what to retest + coverage gate, locator pack, API matrix (docs/USER-GUIDE.md) ----------
    def tester_pack_of(rep: dict, header: Optional[str]) -> dict:
        """rep: the caller's (already redacted) report. The pack is computed over the repositories the caller may read, the changed
        repository at its proposed revision and the others at the revisions the analysis used. Nothing is analysed anew: the extracts
        and the graph come from the caches the analysis filled."""
        from .testerpack import build_pack
        ex, g, gone = analysed_extracts(rep, header)
        return scrub_json(build_pack(rep, ex, g, {r: e.commit for r, e in sorted(ex.items())}, gone))[0]

    def analysed_extracts(rep: dict, header: Optional[str]):
        """The readable repositories at the revisions an analysis used (the changed one at its proposed revision), from the caches the
        analysis filled, and their graph: (extracts, graph or None, repositories that could not be read)."""
        from .gitutil import GitError
        ok = audience(header)
        cfg = store.effective_config()
        strip, excl = tuple(cfg.strip_prefixes), tuple(cfg.exclude_patterns)
        revs = {x["repo"]: x["commit"] for x in (rep.get("coverage") or {}).get("repositories_analysed", [])}
        target = rep["change"]["repository"]
        if target in revs:
            revs[target] = rep["change"]["proposed_revision"]
        ex, gone = {}, []
        for repo, sha in sorted(revs.items()):
            if ok is not None and repo not in ok:
                continue
            try:
                ex[repo] = svc.source(repo).extract(repo, sha, store, strip, excl)
            except (IngestError, GitError):
                gone.append(repo)                                  # removed since, or its cards were cleaned up
        g = get_or_build(store, ex, strip, cfg.test_naming)[0] if ex else None
        return ex, g, gone

    @app.get("/api/v1/impact-analyses/{aid}/tester-pack")
    def tester_pack(aid: str, x_tia_readable_repos: Optional[str] = Header(None)):
        """For the entry points this change reaches: what to retest with a coverage gate (covered / gaps / not_evaluated), the locator
        pack of the pages that call them, and the API test matrix of the touched endpoints. Reads the finished report; starts nothing."""
        rep = get(aid, x_tia_readable_repos)
        if rep.get("status") == "failed":
            raise HTTPException(409, "the analysis failed: there is no impact to build a tester pack from")
        return tester_pack_of(rep, x_tia_readable_repos)

    # ---- test pyramid (CARDS-AND-PR-TESTING-PLAN phase 5): what to test, level by level, for testers and agents ----------------------
    def agent_results(aid: str) -> list:
        """Results agents reported for this analysis's pyramid items, oldest first."""
        rows = evstore().list("test_run", limit=5000)
        out = []
        # evidence rows carry ingested_at (not created_at): oldest first, the record id breaking ties, so the newest result decides
        for r in sorted(rows, key=lambda r: (str(r.get("ingested_at") or r.get("created_at") or ""), r.get("id") or 0)):
            d = r.get("data") or {}
            if d.get("analysis_id") == aid and d.get("pyramid_results"):
                out += d["pyramid_results"]
        return out

    def pyramid_of(aid: str, header: Optional[str]) -> dict:
        from . import testpyramid
        rep = get(aid, header)
        if rep.get("status") == "failed":
            raise HTTPException(409, "the analysis failed: there is no impact to build a test pyramid from")
        full = store.get_analysis(aid) or {}
        pyr = full.get("test_pyramid")
        if not pyr:                                       # an analysis from before pyramids: built now from the report and its tester pack
            try:
                pack = tester_pack_of(rep, header)
            except HTTPException:
                pack = None
            pyr = testpyramid.build(full or rep, pack)
        pyr = testpyramid.apply_results(pyr, agent_results(aid))
        return scrub_json(testpyramid.visible(pyr, audience(header)))[0]

    @app.get("/api/v1/impact-analyses/{aid}/test-pyramid")
    def test_pyramid(aid: str, format: str = "json", x_tia_readable_repos: Optional[str] = Header(None)):
        """Five levels (unit, API, contract, integration and data, end-to-end and business); each item says what to check, why, which tests
        already address it and its status (run, write, written_case, confirm_first, covered, covered_passing). format: json | csv | gherkin.
        Built by rules from the analysis: deterministic, and the same reader rules as the tester pack."""
        from . import testpyramid
        pyr = pyramid_of(aid, x_tia_readable_repos)
        if format == "csv":
            return Response(testpyramid.to_csv(pyr), media_type="text/csv",
                            headers={"Content-Disposition": f'attachment; filename="test-pyramid-{aid}.csv"'})
        if format == "gherkin":
            return Response(testpyramid.to_gherkin(pyr), media_type="text/plain; charset=utf-8",
                            headers={"Content-Disposition": f'attachment; filename="test-pyramid-{aid}.feature"'})
        if format != "json":
            raise HTTPException(422, "format must be json, csv or gherkin")
        return pyr

    @app.post("/api/v1/impact-analyses/{aid}/test-pyramid/results")
    def test_pyramid_results(aid: str, body: PyramidResults, x_tia_readable_repos: Optional[str] = Header(None)):
        """An agent (or a tester) reports what it did with pyramid items: a test written, passed, failed or skipped. Stored as test_run
        evidence linked to the item ids; a written test makes the item `covered`, a passing run `covered_passing` (5.9)."""
        pyr = pyramid_of(aid, x_tia_readable_repos)
        known = {i["id"] for v in pyr["levels"].values() for i in v}
        unknown = sorted({r.item_id for r in body.results} - known)
        if unknown:
            raise HTTPException(422, f"unknown pyramid item(s) for this analysis: {', '.join(unknown[:5])}")
        rep = store.get_analysis(aid)
        target = rep["change"]["repository"]
        res = [r.model_dump(exclude_none=True) for r in body.results]
        tests = [{"name": r["test_name"], "classname": r.get("file") or "", "result": r["status"]} for r in res
                 if r.get("test_name") and r["status"] in ("passed", "failed", "skipped")]
        counts = {k: sum(1 for t in tests if t["result"] == k) for k in ("passed", "failed", "error", "skipped")}
        r = ev_put("test_run", f"agent:{aid}", {"analysis_id": aid, "pyramid_results": res, "tests": tests, "counts": counts},
                   repo=target, revision=rep["change"]["proposed_revision"], observed_to=datetime.now(timezone.utc))
        store.audit("test_pyramid_results", analysis=aid, items=len(res))
        after = pyramid_of(aid, x_tia_readable_repos)
        return {**r, "results": len(res), "summary": after["summary"]}

    # ---- the agent plan (docs/plans/AGENT-TEST-PLAN.md): one response a test automation agent acts on -----------------------------------
    def agent_plan_of(aid: str, header: Optional[str], response_format: str = "concise", levels: Optional[str] = None,
                      min_confidence: str = "heuristic", max_items: Optional[int] = None, cursor: Optional[str] = None) -> dict:
        from . import agentplan
        pyr = pyramid_of(aid, header)                     # the reader's items, agent results applied (409 for a failed analysis)
        rep = get(aid, header)
        try:
            ex, g, _ = analysed_extracts(rep, header)
        except HTTPException:
            ex, g = {}, None                              # the plan is still built from the report and its pyramid
        lv = [x.strip() for x in levels.split(",") if x.strip()] if isinstance(levels, str) and levels.strip() else \
            (list(levels) if isinstance(levels, (list, tuple)) else None)
        try:
            plan = agentplan.build(rep, pyr, ex, g, response_format, lv, min_confidence, max_items, cursor)
        except agentplan.CursorError as e:
            raise HTTPException(409, str(e))
        except ValueError as e:
            raise HTTPException(422, str(e))
        return scrub_json(plan)[0]

    @app.get("/api/v1/impact-analyses/{aid}/agent-plan")
    def agent_plan(aid: str, response_format: str = "concise", levels: Optional[str] = None, min_confidence: str = "heuristic",
                   max_items: Optional[int] = None, cursor: Optional[str] = None, x_tia_readable_repos: Optional[str] = Header(None)):
        """The agent plan of one analysed change (schema tia.agent-plan/1): summary, risk (likelihood x impact), completeness, blind
        spots, blast radius and the test items in priority order, each with what an agent needs to act on it without another call: the
        endpoint's inputs and sample request, assertions with the source of each expected result, preconditions, credentials by
        reference, side effects, how to run the existing tests and where to write new ones, confidence and acceptance criteria.
        response_format: concise (at most 30,000 characters) | detailed (48,000); levels: comma-separated pyramid levels; min_confidence:
        exact | probable | heuristic; cursor: the previous page's next_cursor."""
        return agent_plan_of(aid, x_tia_readable_repos, response_format, levels, min_confidence, max_items, cursor)

    @app.get("/api/v1/agent-plan")
    def agent_plan_for(repository: str, pull_request: Optional[int] = None, revision: Optional[str] = None, response_format: str = "concise",
                       levels: Optional[str] = None, min_confidence: str = "heuristic", max_items: Optional[int] = None,
                       cursor: Optional[str] = None, x_tia_readable_repos: Optional[str] = Header(None)):
        """The agent plan of the newest analysis of a repository's pull request or revision (commit id or a prefix of 7+ characters)."""
        require_repo(repository)
        if revision is not None and not re.fullmatch(r"[0-9a-fA-F]{7,40}", revision):
            raise HTTPException(422, "revision must be a commit id or a prefix of 7 to 40 hexadecimal characters")
        found = store.find_analyses(repository, pull_request, revision.lower() if revision else None)
        if not found:
            raise HTTPException(404, "no analysis of that repository, pull request or revision")
        return agent_plan_of(found[0]["analysis_id"], x_tia_readable_repos, response_format, levels, min_confidence, max_items, cursor)

    @app.get("/api/v1/agent-plan/schema")
    def agent_plan_schema():
        """The JSON Schema (2020-12) of the agent plan, tia.agent-plan/1: also the MCP tool's outputSchema."""
        from .agentplan import OUTPUT_SCHEMA
        return OUTPUT_SCHEMA

    @app.post("/api/v1/impact-analyses/{aid}/test-pyramid/results/ctrf")
    def test_pyramid_results_ctrf(aid: str, body: dict = Body(...), x_tia_readable_repos: Optional[str] = Header(None),
                                  idempotency_key: Optional[str] = Header(None, alias="Idempotency-Key")):
        """A CTRF test report (ctrf.io) of the tests an agent ran for pyramid or plan items. Each test names its item: extra.tia_item_id or
        extra.result_key, or a tag / title containing @tia-<id> or tia:<id>. CTRF passed, failed, skipped, pending, other become passed,
        failed, skipped, skipped, skipped; flaky and retries are kept. The same report twice (or the same Idempotency-Key) is stored once."""
        from .ctrf import CtrfError, to_results
        if idempotency_key is not None and not re.fullmatch(r"[A-Za-z0-9._:-]{1,200}", idempotency_key):
            raise HTTPException(422, "Idempotency-Key: 1-200 letters, digits, '.', '_', ':' or '-'")
        try:
            res, unmatched = to_results(body)
        except CtrfError as e:
            raise HTTPException(422, str(e))
        pyr = pyramid_of(aid, x_tia_readable_repos)
        known = {i["id"] for v in pyr["levels"].values() for i in v}
        unknown = sorted({r["item_id"] for r in res} - known)
        if unknown:
            raise HTTPException(422, f"unknown pyramid item(s) for this analysis: {', '.join(unknown[:5])}")
        if not res:
            raise HTTPException(422, "no test in the report names a TIA item: put the item's result_key in tests[].extra.tia_item_id")
        rep = store.get_analysis(aid)
        target = rep["change"]["repository"]
        if idempotency_key:
            for row in evstore().list("test_run", limit=5000):
                d = row.get("data") or {}
                if d.get("analysis_id") == aid and d.get("idempotency_key") == idempotency_key:
                    return {"id": row["id"], "created": False, "results": len(d.get("pyramid_results") or []), "unmatched_tests": unmatched,
                            "summary": pyramid_of(aid, x_tia_readable_repos)["summary"], "idempotent_replay": True}
        tests = [{"name": r["test_name"], "classname": r.get("file") or "", "result": r["status"]} for r in res if r.get("test_name")]
        counts = {k: sum(1 for t in tests if t["result"] == k) for k in ("passed", "failed", "error", "skipped")}
        r = ev_put("test_run", f"agent:{aid}", {"analysis_id": aid, "pyramid_results": res, "tests": tests, "counts": counts, "format": "ctrf",
                                                 **({"idempotency_key": idempotency_key} if idempotency_key else {})},
                   repo=target, revision=rep["change"]["proposed_revision"], observed_to=datetime.now(timezone.utc))
        store.audit("test_pyramid_results", analysis=aid, items=len(res), format="ctrf")
        after = pyramid_of(aid, x_tia_readable_repos)
        return {**r, "results": len(res), "unmatched_tests": unmatched, "summary": after["summary"]}

    # ---- pull requests (CARDS-AND-PR-TESTING-PLAN phase 6) --------------------------------------------------------------------------
    def pr_row(pr: dict, header: Optional[str], detail: bool = False) -> dict:
        from . import testpyramid
        rep = store.get_analysis(pr["latest_analysis"]) if pr.get("latest_analysis") else None
        rep = redact(rep, audience(header)) if rep else None          # the reader's view: other repositories' findings and items withheld
        scans = store.list_scan_records(repo=pr["repo"], limit=20)
        scan = next((x for x in scans if x["pull_request"] == pr["number"]), None) or next(
            (x for x in scans if x["commit"] == pr.get("head_commit")), None)
        row = {**pr, "scan": {k: scan[k] for k in ("id", "outcome", "stages", "files", "cards", "code_deleted_at", "deletion_verified",
                                                    "started_at", "finished_at", "failed_stage")} if scan else None}
        if rep:
            pyr = rep.get("test_pyramid")
            results = agent_results(rep["analysis_id"])
            if pyr:
                pyr = testpyramid.visible(testpyramid.apply_results(pyr, results), audience(header))
            sm = rep.get("summary") or {}
            row["analysis"] = {"analysis_id": rep["analysis_id"], "status": rep["status"], "change_type": (rep.get("change") or {}).get("change_type"),
                               "effect": _effect(rep), "findings": sm.get("findings"), "need_attention": sm.get("material_findings"),
                               "by_severity": sm.get("by_severity"), "base_revision": rep["change"].get("base_revision"),
                               "proposed_revision": rep["change"].get("proposed_revision")}
            row["pyramid"] = pyr["summary"] if pyr else None
            row["pyramid_line"] = testpyramid.line(pyr) if pyr else None
            row["agents"] = {"items_reported": len({r.get("item_id") for r in results}), "results": len(results)}
            row["since_last_push"] = rep.get("since_last_push")
            if detail:
                row["test_pyramid"] = pyr
        return row

    def _effect(rep: dict) -> str:
        effects = {c.get("effect") or ("breaking" if c.get("breaking") else None) for c in (rep.get("change") or {}).get("changed_components") or []}
        effects |= {e.get("change_effect") for e in (rep.get("test_scope") or {}).get("entry_points") or []}
        for e in ("breaking", "behaviour_change", "unknown", "compatible_change"):
            if e in effects:
                return e
        return "no_functional_change" if rep.get("status") != "failed" else "failed"

    @app.get("/api/v1/pull-requests")
    def pull_requests(repository: Optional[str] = None, state: Optional[str] = None, effect: Optional[str] = None,
                      has_tests_to_write: Optional[bool] = None, limit: int = 100, offset: int = 0,
                      x_tia_readable_repos: Optional[str] = Header(None)):
        """Every pull request TIA has seen, newest event first: its state, the latest analysis (effect, findings that need attention), its
        scan, the test pyramid's counts (to run, to write) and how far agents got. Filters: repository, state, effect, has_tests_to_write."""
        if state and state not in ("open", "merged", "closed"):
            raise HTTPException(422, "state must be open, merged or closed")
        ok = audience(x_tia_readable_repos)
        rows = [r for r in store.list_pull_requests(state=state, repo=repository, limit=2000) if ok is None or r["repo"] in ok]
        out = [pr_row(r, x_tia_readable_repos) for r in rows]
        if effect:
            out = [r for r in out if (r.get("analysis") or {}).get("effect") == effect]
        if has_tests_to_write is not None:
            out = [r for r in out if bool((r.get("pyramid") or {}).get("to_write")) == has_tests_to_write]
        limit, offset = min(max(limit, 1), 500), max(offset, 0)
        return {"total": len(out), "offset": offset, "pull_requests": out[offset:offset + limit]}

    @app.get("/api/v1/pull-requests/{repository}/{number}")
    def pull_request_detail(repository: str, number: int, x_tia_readable_repos: Optional[str] = Header(None)):
        """One pull request: base -> head, its scan, "since the last push" and the full test pyramid."""
        require_repo(repository)
        ok = audience(x_tia_readable_repos)
        if ok is not None and repository not in ok:
            raise HTTPException(404, "unknown pull request")
        pr = store.get_pull_request(repository, number)
        if pr is None:
            raise HTTPException(404, "unknown pull request")
        return scrub_json(pr_row(pr, x_tia_readable_repos, detail=True))[0]

    # ---- scans (phase 3): what was read, what became cards, when the code was deleted ---------------------------------------------
    @app.get("/api/v1/scans")
    def scans(repository: Optional[str] = None, pull_request: Optional[int] = None, outcome: Optional[str] = None, limit: int = 50,
              format: str = "json", x_tia_readable_repos: Optional[str] = Header(None)):
        """Scan records, newest first (the evidence a security team asks for: what was read and when the code was deleted). Metadata only.
        format=csv for the export."""
        ok = audience(x_tia_readable_repos)
        rows = [r for r in store.list_scan_records(repo=repository, limit=min(max(limit, 1), 1000) * (1 if ok is None else 4), outcome=outcome)
                if (ok is None or r["repo"] in ok) and (pull_request is None or r["pull_request"] == pull_request)][:min(max(limit, 1), 1000)]
        if format == "csv":
            import csv as _csv
            buf = io.StringIO()
            w = _csv.writer(buf)
            w.writerow(["id", "repo", "commit", "trigger", "mode", "pull_request", "started_at", "finished_at", "outcome", "failed_stage",
                        "files_listed", "files_read", "files_reused", "files_downloaded", "not_understood", "commit_cards", "nodes", "edges",
                        "code_deleted_at", "deletion_verified"])
            for r in rows:
                f, c = r["files"] or {}, r["cards"] or {}
                w.writerow([r["id"], r["repo"], r["commit"], r["trigger"], r["mode"], r["pull_request"], r["started_at"], r["finished_at"],
                            r["outcome"], r["failed_stage"], f.get("listed"), f.get("read"), f.get("reused"), f.get("downloaded"),
                            len(f.get("not_understood") or []), c.get("commits"), c.get("nodes"), c.get("edges"), r["code_deleted_at"],
                            r["deletion_verified"]])
            return Response(buf.getvalue(), media_type="text/csv", headers={"Content-Disposition": 'attachment; filename="tia-scans.csv"'})
        return {"scans": rows, "stored_code": svc.stored_code() if ok is None else None,
                "workspace_leftovers": _leftovers() if ok is None else None}

    def _leftovers() -> list:
        from .scan.workspace import leftovers
        return leftovers(svc.scan_dir)

    @app.get("/api/v1/scans/{scan_id}")
    def scan_detail(scan_id: str, x_tia_readable_repos: Optional[str] = Header(None)):
        r = store.get_scan_record(scan_id)
        ok = audience(x_tia_readable_repos)
        if r is None or (ok is not None and r["repo"] not in ok):
            raise HTTPException(404, "unknown scan")
        return r

    @app.post("/api/v1/repositories/{name}/scan")
    def repo_scan(name: str, response: Response):
        """Scan the repository's tracked head again (the Retry button of a failed scan), as a job; follow it with GET /api/v1/jobs/{id}."""
        require_repo(name)
        r = store.get_repo(name)
        if r is None:
            raise HTTPException(404, f"repository '{name}' is not registered")
        if r.kind != "remote":
            raise HTTPException(400, "only a remote repository is scanned by TIA (upload again, or use the Code Scanner)")
        job = sync_enqueue(jobs, tid(), name, "retry", delay_s=0)
        store.audit("scan_requested", repo=name, job=job.get("job_id"))
        response.status_code = 202
        return job

    # ---- the Code Scanner (phase 7): the customer reads its code and sends cards; TIA never connects to the repository -------------------
    def scanner_scan(scan_id: str) -> dict:
        r = store.get_scan_record(scan_id)
        if r is None or r["mode"] != "scanner" or not visible(r["repo"]):
            raise HTTPException(404, "unknown scan")
        if r["outcome"] != "running":
            raise HTTPException(409, "the scan is finished")
        return r

    @app.post("/api/v1/scans")
    def scanner_start(body: ScanStartIn):
        """A Code Scanner starts a scan of a commit it read in the customer's own pipeline. TIA answers with what the scanner must use (gateway
        prefixes, exclude patterns, extractor version); the scanner then asks which file cards TIA already has and sends only the others."""
        from . import EXTRACTOR_VERSION
        require_repo(body.repository)
        repo = store.get_repo(body.repository)
        if repo is None:
            raise HTTPException(404, f"repository '{body.repository}' is not registered")
        if repo.kind != "scanner":
            raise HTTPException(400, f"'{body.repository}' is not a Code Scanner repository (register it with scanner: true)")
        if body.extractor_version != EXTRACTOR_VERSION:
            raise HTTPException(409, f"the Code Scanner's extractor ({body.extractor_version}) is not the server's ({EXTRACTOR_VERSION}): update it")
        cfg = store.effective_config()
        sid = store.start_scan_record(body.repository, body.trigger, "scanner", body.commit, body.pull_request)
        stages = [{"name": n, "label": l, "state": "done" if n == "received" else "pending"} for n, l in SCAN_STAGES
                  if body.trigger == "pull_request" or n != "analysing"]
        store.update_scan_record(sid, stages=stages)
        store.audit("scanner_scan_started", repo=body.repository, scan=sid, commit=body.commit, trigger=body.trigger)
        return {"scan_id": sid, "extractor_version": EXTRACTOR_VERSION, "strip_prefixes": list(cfg.strip_prefixes),
                "exclude_sets": [[]] + ([list(cfg.exclude_patterns)] if cfg.exclude_patterns else []),
                "limits": {"cards_per_request": 500, "bytes_per_request": 5 * 1024 * 1024}}

    @app.post("/api/v1/scans/{scan_id}/have")
    def scanner_have(scan_id: str, body: ScanKeysIn):
        """Which of these file-card keys TIA already holds (they are not sent again)."""
        r = scanner_scan(scan_id)
        keys = [k for k in body.keys if isinstance(k, str) and k.startswith(r["repo"] + "|")]
        return {"have": sorted(store.held_file_cards(keys))}

    @app.put("/api/v1/scans/{scan_id}/cards")
    async def scanner_cards(scan_id: str, request: Request):
        """A batch of file cards: at most 500 cards or 5 MB. Each is checked against the card schema; one bad card refuses the batch."""
        from .scan import cardcheck
        r = await run_in_threadpool(scanner_scan, scan_id)
        try:
            raw = await authapi.read_capped(request, 5 * 1024 * 1024)
        except authapi.AuthError:
            raise HTTPException(413, "a card batch is at most 5 MB")
        try:
            cards = json.loads(raw).get("cards")
        except (ValueError, AttributeError):
            raise HTTPException(400, "body must be JSON: {\"cards\": {key: card}}")
        if not isinstance(cards, dict) or len(cards) > 500:
            raise HTTPException(400, "cards must be an object of at most 500 cards")
        facts, other = {}, {}
        try:
            for k, d in cards.items():
                kind, v = cardcheck.file_card(k, d, r["repo"])
                (facts if kind == "facts" else other)[k] = v
        except cardcheck.CardRejected as e:
            store.audit("scanner_card_rejected", repo=r["repo"], scan=scan_id, reason=str(e)[:200])
            raise HTTPException(422, f"card refused: {e}")

        def save():
            store.put_file_extracts(facts)
            store.put_file_cards(other)
        await run_in_threadpool(save)
        return {"stored": len(facts) + len(other)}

    @app.put("/api/v1/scans/{scan_id}/commit")
    def scanner_commit(scan_id: str, body: ScanCommitIn):
        """A commit card (file list, parents, subject line, issue keys, configuration fingerprints) and the repository extracts assembled from
        the file cards, one per exclude set the start answer named."""
        from .scan import cardcheck
        r = scanner_scan(scan_id)
        try:
            card = cardcheck.commit_card(body.card, r["commit"])
            exs = [cardcheck.extract(x, r["repo"], card["commit"], f"extract {i}") for i, x in enumerate(body.extracts)]
        except cardcheck.CardRejected as e:
            store.audit("scanner_card_rejected", repo=r["repo"], scan=scan_id, reason=str(e)[:200])
            raise HTTPException(422, f"card refused: {e}")
        if not exs:
            raise HTTPException(422, "send the repository extract with the commit card")
        store.put_commit_card({**card, "repo": r["repo"], "source": "scanner"})
        for ex in exs:
            store.put_extract(ex)
        return {"commit": card["commit"], "extracts": len(exs)}

    @app.post("/api/v1/scans/{scan_id}/stage")
    def scanner_stage(scan_id: str, body: ScanStageIn):
        """Progress reported by the Code Scanner, shown in the same bar ("reported by your Code Scanner")."""
        r = scanner_scan(scan_id)
        stages = r["stages"] or []
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        seen = False
        for st in stages:
            if st["name"] == body.stage:
                seen = True
                if st["state"] != "running":
                    st.update(state="running", started_at=now)
                st.update({k: v for k, v in (("done", body.done), ("total", body.total), ("note", body.note)) if v is not None})
                st["reported_by"] = "your Code Scanner"
            elif not seen and st["state"] in ("pending", "running"):
                st["state"] = "done" if st["state"] == "running" else "skipped"
                st.setdefault("finished_at", now)
        store.update_scan_record(scan_id, stages=stages)
        return {"stage": body.stage}

    @app.post("/api/v1/scans/{scan_id}/complete")
    def scanner_complete(scan_id: str, body: ScanCompleteIn, response: Response):
        """The scan is done: its counts and files not understood, the change record (commits between base and head: sha, subject line, issue
        keys) and, for a pull request, what to analyse. TIA moves the repository's head (baseline, push), rebuilds the graph and queues the
        analysis; follow it with GET /api/v1/jobs/{id}."""
        r = scanner_scan(scan_id)
        if not store.has_commit_card(r["repo"], r["commit"]):
            raise HTTPException(409, "send the commit card first (PUT /api/v1/scans/{id}/commit)")
        files = {k: body.files.get(k) for k in ("listed", "read", "reused", "downloaded") if isinstance(body.files.get(k), int)}
        nu = [{"path": str(x.get("path"))[:500], "reason": str(x.get("reason"))[:200]} for x in (body.files.get("not_understood") or [])[:500]
              if isinstance(x, dict)]
        cr = body.change_record
        if cr:
            rows = [{"commit": str(x.get("commit")), "subject": str(x.get("subject") or "")[:200],
                     "issue_keys": [str(k)[:50] for k in (x.get("issue_keys") or [])][:50]} for x in (cr.get("commits") or [])[:500]
                    if isinstance(x, dict) and re.fullmatch(r"[0-9a-f]{40}", str(x.get("commit")))]
            if re.fullmatch(r"[0-9a-f]{40}", str(cr.get("base"))) and re.fullmatch(r"[0-9a-f]{40}", str(cr.get("head"))):
                store.put_change_record(r["repo"], cr["base"], cr["head"], rows)
        stages = r["stages"] or []
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        analyse = body.analyse if r["trigger"] == "pull_request" and body.analyse else None
        for st in stages:
            if st["state"] in ("pending", "running") and st["name"] not in ("analysing", "complete"):
                st["state"] = "done" if st["state"] == "running" else "skipped"
                st.setdefault("finished_at", now)
            if st["name"] == ("analysing" if analyse else "complete"):
                st.update(state="running" if analyse else "done", started_at=now)
        store.update_scan_record(scan_id, outcome="complete_with_gaps" if nu else "complete", files={**files, "not_understood": nu},
                                 stages=stages, finished_at="now")
        store.audit("scan_completed", repo=r["repo"], scan=scan_id, commit=r["commit"], mode="scanner", outcome="complete_with_gaps" if nu else "complete")
        out = {"scan_id": scan_id, "outcome": "complete_with_gaps" if nu else "complete"}
        if r["trigger"] in ("baseline", "push"):
            repo = store.get_repo(r["repo"])
            repo.last_commit, repo.last_synced, repo.last_error = r["commit"], time.time(), None
            store.put_repo(repo)
            refresh_landscape(svc, store)
            gate.invalidate()
        if analyse:
            head, base = str(analyse.get("head") or r["commit"]), str(analyse.get("base") or "")
            if not (re.fullmatch(r"[0-9a-f]{40}", head) and re.fullmatch(r"[0-9a-f]{40}", base)):
                raise HTTPException(422, "analyse needs the base (the merge-base) and head commit ids")
            for c_ in (base, head):
                if not store.has_commit_card(r["repo"], c_):
                    raise HTTPException(409, f"no commit card for {c_[:12]}: send it before asking for the analysis")
            params = {"target": r["repo"], "head": head, "base": base}
            concrete = wrap(resolve, svc, params, False, store.effective_config())
            if r["pull_request"] is not None:
                concrete.update({"pr": r["pull_request"], **{k: str(analyse[k])[:300] for k in ("pr_title", "pr_branch", "target_branch") if analyse.get(k)}})
            job = jobs.enqueue(tid(), "impact_analysis", {**concrete, "scan_id": scan_id}, job_key(concrete), group_key(concrete))
            store.audit("analysis_queued", job=job["job_id"], target=r["repo"], head=head, deduplicated=job["deduplicated"])
            response.status_code = 202
            out.update(job)
        return out

    @app.get("/api/v1/admin/stored-code")
    def stored_code():
        """Repository code TIA still keeps from before cards existed (clones, upload repositories): should be empty (D7)."""
        return {"stored_code": svc.stored_code(), "workspace_leftovers": _leftovers()}

    @app.post("/api/v1/admin/remove-stored-code")
    def remove_stored_code():
        """Make cards of every kept clone's head, then delete the clones and upload repositories (D7): afterwards TIA keeps no code."""
        out = svc.remove_stored_code()
        gate.invalidate()
        return out

    @app.post("/api/v1/admin/cards/prune")
    def prune_cards(keep_heads: int = 20):
        """Card clean-up (2.10): keeps the newest tracked heads, open pull requests' heads and every commit an analysis refers to."""
        keep: dict = {}
        for pr in store.list_pull_requests(state="open", limit=5000):
            if pr.get("head_commit"):
                keep.setdefault(pr["repo"], set()).add(pr["head_commit"])
        for a in store.list_analyses(limit=20000):
            ch = a.get("change") or {}
            for k in ("base_revision", "proposed_revision"):
                if ch.get(k):
                    keep.setdefault(ch.get("repository"), set()).add(ch[k])
            for x in (a.get("coverage") or {}).get("repositories_analysed", []):
                keep.setdefault(x["repo"], set()).add(x["commit"])
        for r in svc.list():
            if r.last_commit:
                keep.setdefault(r.name, set()).add(r.last_commit)
        out = store.prune_cards(max(1, min(keep_heads, 1000)), keep)
        store.audit("cards_pruned", **out)
        return out

    @app.post("/api/v1/admin/purge-unregistered")
    def purge_unregistered():
        """Remove analyses, scan records and pull requests for repositories that are no longer registered (5b/7 leftovers)."""
        out = store.purge_unregistered_history()
        from .scan.workspace import sweep as sweep_workspaces
        swept = sweep_workspaces(svc.scan_dir, older_than_s=0)
        out["workspace_swept"] = swept
        out["workspace_leftovers"] = _leftovers()
        store.audit("unregistered_history_purged", purged=out.get("purged") or {}, workspace_swept=swept)
        return out

    # ---- Knowledge Fabric V2.5 door (TIA_KF_V2_INTEGRATION.docx, option B: a sibling of KF's /query) ----------------------------
    @app.post("/query/tia", response_model=kfadapter.QueryResponse)
    def kf_query(body: kfadapter.QueryRequest, x_tia_readable_repos: Optional[str] = Header(None)):
        """A finished Change Impact Report in Knowledge Fabric's QueryResponse shape. The analysis is named (analysis_id, or repository plus
        pull_request/revision for the newest such report); the question text is never parsed and no analysis is started here."""
        t0 = time.perf_counter()
        if body.intent not in kfadapter.INTENTS:
            return kfadapter.empty(body, [f"intent '{body.intent}' is not served by TIA; use one of: {', '.join(kfadapter.INTENTS)}"], t0)
        s = kf_settings(store)
        if body.customer_id and body.customer_id != s["customer_id"]:
            return kfadapter.empty(body, ["this TIA tenant is not linked to that Knowledge Fabric customer"], t0)
        rep, notes = None, []
        if body.analysis_id:
            rep = store.get_analysis(body.analysis_id)
        elif body.issue_key:
            found = [a for a in store.find_by_issue_key(body.issue_key.strip(), 20) if visible(a["change"]["repository"])]
            rep = found[0] if found else None
            if len(found) > 1:
                notes.append(f"note: {len(found)} analyses name {body.issue_key.strip()}; the newest ({rep['analysis_id']}) is answered; the "
                             f"others: {', '.join(a['analysis_id'] for a in found[1:6])}")
        elif body.repository:
            if not visible(body.repository):
                return kfadapter.empty(body, ["no analysis found for that selection"], t0)
            found = store.find_analyses(body.repository, body.pull_request, body.revision.lower() if body.revision else None)
            rep = found[0] if found else None
        else:
            return kfadapter.empty(body, ["name the analysis: analysis_id, issue_key, or repository with pull_request or revision "
                                          "(TIA does not infer a repository or a change from the question text)"], t0)
        if rep is None or not visible(rep["change"]["repository"]):
            return kfadapter.empty(body, ["no analysis found for that selection"], t0)
        red = redact(rep, audience(x_tia_readable_repos))
        pack = tester_pack_of(red, x_tia_readable_repos) if body.include_tester_pack and red.get("status") != "failed" else None
        out = kfadapter.to_query_response(red, body, t0, pack)
        out.metadata.errors += notes
        return out

    @app.post("/query/tia/resolve")
    def kf_query_resolve(body: ResolveIn):
        """Exact lookup of the anchors a router found in a question (docs/KF-BRIDGE.md section 13): issue keys and pull requests and commits
        to the analyses that name them, repository, service, endpoint (METHOD /route) and written test case names to what TIA knows. Nothing
        fuzzy; an anchor that matches nothing is listed under unresolved. Only what the caller may read is returned."""
        s = kf_settings(store)
        out = {"analyses": [], "repositories": [], "services": [], "endpoints": [], "test_cases": [], "unresolved": []}
        if body.customer_id and body.customer_id != s["customer_id"]:
            return {**out, "unresolved": [a.model_dump(exclude_none=True) for a in body.anchors],
                    "errors": ["this TIA tenant is not linked to that Knowledge Fabric customer"]}
        allowed = readable(current_principal.get())
        names = sorted(r.name for r in svc.list() if allowed is None or r.name in allowed)
        lookup: dict = {}

        def graph_side():
            if "g" not in lookup:                          # a read: the graph is built or read from cache, but the head never moves
                ex = landscape()                           # here, so no mirror sync and no relink start from a question (plan 4.6)
                cfg = store.effective_config()
                lookup["ex"], lookup["g"] = ex, get_or_build(store, ex, tuple(cfg.strip_prefixes), cfg.test_naming)[0] if ex else None
            return lookup["ex"], lookup["g"]

        def add_analysis(a: dict, anchor: dict) -> None:
            cur = next((x for x in out["analyses"] if x["analysis_id"] == a["analysis_id"]), None)
            if cur is None:
                ch = a.get("change") or {}
                cur = {"analysis_id": a["analysis_id"], "repository": ch.get("repository"), "service": ch.get("service"),
                       "pull_request": ch.get("pull_request"), "proposed_revision": ch.get("proposed_revision"), "status": a.get("status"),
                       "generated_at": a.get("generated_at"), "issue_keys": ch.get("issue_keys") or [], "matched": []}
                out["analyses"].append(cur)
            cur["matched"].append(anchor)
        for a in body.anchors:
            anchor, v, hit = a.model_dump(exclude_none=True), a.value.strip(), False
            repos = [a.repository] if a.repository and a.repository in names else ([] if a.repository else names)
            if a.type == "issue_key":
                for rep in store.find_by_issue_key(v, 10):
                    if rep["change"]["repository"] in names:
                        add_analysis(rep, anchor)
                        hit = True
            elif a.type == "pull_request" and re.fullmatch(r"[0-9]{1,9}", v):
                for r in repos[:200]:
                    for rep in store.find_analyses(r, int(v), None, 3):
                        add_analysis(rep, anchor)
                        hit = True
            elif a.type == "commit" and re.fullmatch(r"[0-9a-fA-F]{7,40}", v):
                for r in repos[:200]:
                    for rep in store.find_analyses(r, None, v.lower(), 3):
                        add_analysis(rep, anchor)
                        hit = True
            elif a.type == "repository":
                for r in names:
                    if r.lower() == v.lower():
                        out["repositories"].append({"repository": r, "matched": anchor})
                        hit = True
            elif a.type in ("service", "endpoint", "test_case"):
                ex, g = graph_side()
                if a.type == "test_case":
                    for r, e in sorted((ex or {}).items()):
                        for tc in e.manual_tests if r in names else []:
                            if str(tc.get("id") or "").lower() == v.lower():
                                out["test_cases"].append({"test_case": tc["id"], "repo": r, "entry_point": tc.get("entry_point"), "matched": anchor})
                                hit = True
                elif g is not None:
                    method, _, path = v.partition(" ")
                    for nid, n in sorted(g.nodes.items()):
                        if n.get("repo") not in names:
                            continue
                        if a.type == "service" and n.get("type") == "service" and str(n.get("name") or n.get("service") or "").lower() == v.lower():
                            out["services"].append({"service": n.get("name") or n.get("service"), "repo": n.get("repo"), "node": nid, "matched": anchor})
                            hit = True
                        if a.type == "endpoint" and n.get("type") == "endpoint" and str(n.get("method") or "").upper() == method.upper() \
                                and path.strip() in {n.get("route"), n.get("path")}:
                            out["endpoints"].append({"endpoint": v, "service": n.get("service"), "repo": n.get("repo"), "node": nid, "matched": anchor})
                            hit = True
            if not hit:
                out["unresolved"].append(anchor)
        out["analyses"].sort(key=lambda x: x.get("generated_at") or "", reverse=True)
        return out

    # ---- Knowledge Fabric's review screen calls back (docs/KF-BRIDGE.md section 12, phase 2) ------------------------------------------------
    @app.post("/api/v1/webhooks/kf-review")
    async def kf_review_webhook(request: Request, x_kf_signature: Optional[str] = Header(None),
                                x_kf_timestamp: Optional[str] = Header(None)):
        """A decision made on a TIA item in Knowledge Fabric's review screen (docs/plans/KF-PRODUCTION-HARDENING-PLAN.md 1.3). Signed with
        the TENANT's own secret (python -m tia.kfadmin review-secret) over "<X-KF-Timestamp>." + body; a timestamp more than 5 minutes
        off is refused, and an event_id is applied once. Only an item TIA sent to Knowledge Fabric (same review id), of the customer this
        tenant is bound to, can be decided. The first decision recorded in TIA wins: a later one answers 409."""
        master = kfinbox.webhook_secret()
        if not master:
            raise HTTPException(503, "Knowledge Fabric's review callbacks are not configured (TIA_KF_REVIEW_WEBHOOK_SECRET)")
        try:
            raw = await authapi.read_capped(request, 1024 * 1024)
        except authapi.AuthError:
            raise HTTPException(413, "payload too large")
        try:
            ev = kfinbox.parse_callback(raw)
        except ValueError:
            raise HTTPException(401, "invalid signature")         # nothing about an unauthenticated body is reported back
        target = kfinbox.scope_of(ev["batch"])[0]
        secrets_ok = [kfinbox.tenant_secret(master, target)] + ([master] if kfinbox.shared_secret_allowed() else [])
        if not any(kfinbox.verify(s, raw, x_kf_signature, x_kf_timestamp) for s in secrets_ok):
            raise HTTPException(401, "invalid signature")
        authapi.current_tenant.set(target)
        try:                                                      # the same lifecycle checks as any request of this tenant
            await run_in_threadpool(gate.check_active)
            await run_in_threadpool(lambda: ctx_for(tid()).plan.check_region())
        except (GateError, PlanError) as e:
            return JSONResponse({"detail": e.detail, "code": e.code}, status_code=e.status_code, headers={"X-TIA-Code": e.code})
        try:
            out = await run_in_threadpool(kf_inbox_receive, store, ev)
        except LookupError:
            raise HTTPException(404, "no such review item for this tenant and customer")
        except ReviewConflict as e:
            raise HTTPException(409, str(e))
        except kfreview.ReviewError as e:
            raise HTTPException(400, str(e))
        if out.get("status") == "decided" and not out.get("already_applied"):
            await run_in_threadpool(kf_trigger, "review decision in Knowledge Fabric")
        return out

    # ---- SCM webhooks (authenticated by signature, not by session) ------------------------------------------------
    def not_registered(provider: str, full_name: str, url: str, event: str, **audit) -> dict:
        """An event of a repository TIA does not scan: audited as before, and now listed under "seen but not registered" (C.3)."""
        store.audit("webhook_ignored", provider=provider, repo=full_name, reason="repository not registered", **audit)
        try:
            store.discovered_seen(provider, full_name, url or "", event)
        except Exception:                                             # noqa: BLE001 - the inbox must never fail the receiver
            log.warning("could not record a discovered repository", exc_info=True)
        return {"ignored": f"repository '{full_name}' is not registered in TIA", "discovered": True}

    def on_push(provider: str, ev: dict, extra: Optional[dict] = None, delivery: Optional[str] = None) -> dict:
        """A push (CONSUMER-VALUE-PLAN C.1): a push to a registered repository's tracked branch queues a sync and rescan (60 s later, the
        newest push wins); other branches and tags are ignored; an unregistered repository is listed for registration."""
        url = ev.get("clone_url") or ev.get("remote_url") or ""
        repo = match_repo(svc.list(), url) if url else None
        if repo is None:
            return not_registered(provider, ev["full_name"], url, "push", delivery=delivery)
        branch = svc.tracked_branch(repo.name)
        if branch and ev["branch"] != branch:
            return {"ignored": f"push to '{ev['branch']}': TIA scans '{branch}' of {repo.name}"}
        svc.note_remote(repo.name, ev["commit"])
        job = sync_enqueue(jobs, tid(), repo.name, "push", commit=ev["commit"], extra=extra)
        store.audit("webhook_accepted", provider=provider, delivery=delivery, repo=ev["full_name"], push=ev["branch"], head=ev["commit"],
                    job=job["job_id"], deduplicated=job["deduplicated"])
        return {**job, "repository": repo.name, "branch": ev["branch"], "sync": "queued"}

    @app.post("/api/v1/webhooks/github")
    async def github_webhook(request: Request, response: Response, x_hub_signature_256: Optional[str] = Header(None),
                             x_github_event: Optional[str] = Header(None), x_github_delivery: Optional[str] = Header(None)):
        """GitHub pull_request and push events. Returns quickly: verification and matching happen here, the work is queued. A push to a
        registered repository's tracked branch rescans it (subscribe the App or webhook to `push`)."""
        if not scm.github_webhook_secret:
            raise HTTPException(503, "GitHub webhook receiver is not configured (TIA_GITHUB_WEBHOOK_SECRET)")
        try:
            raw = await authapi.read_capped(request, 26 * 1024 * 1024)          # GitHub's own payload cap is 25 MB; read nothing unbounded before the signature
        except authapi.AuthError:
            raise HTTPException(413, "webhook payload too large")
        if not verify_signature(scm.github_webhook_secret, raw, x_hub_signature_256):
            raise HTTPException(401, "invalid webhook signature")        # not audited: unauthenticated callers must not fill the log
        if x_github_event == "ping":
            return {"ok": True, "event": "ping"}
        if x_github_event == "push":
            try:
                pev = parse_push(json.loads(raw))
            except ValueError as e:
                raise HTTPException(400, str(e))
            response.status_code = 202
            if pev is None:
                return {"ignored": "push of a tag, a deleted branch or no commit"}
            if tokens.uses_app:
                owner = await run_in_threadpool(installation_tenant, db, pev["installation_id"]) if pev.get("installation_id") is not None else None
                if owner is None:
                    return {"ignored": "the installation is not linked to an organisation of this server"}
                authapi.current_tenant.set(owner)
            await run_in_threadpool(room)
            return await run_in_threadpool(on_push, "github", pev, {"installation_id": pev["installation_id"]} if pev.get("installation_id") else None,
                                           x_github_delivery)
        if x_github_event != "pull_request":
            response.status_code = 202
            return {"ignored": f"event '{x_github_event}' is not handled"}
        try:
            pbody = json.loads(raw)
            ev = parse_pull_request(pbody)
            st = parse_pull_request_state(pbody) if ev is None else None
        except ValueError as e:
            raise HTTPException(400, str(e))
        if ev is None and st is None:
            response.status_code = 202
            return {"ignored": "pull_request action needs no analysis"}
        if tokens.uses_app:
            # the platform's App serves many organisations: the installation says whose event this is
            inst = (ev or st).get("installation_id")
            owner = await run_in_threadpool(installation_tenant, db, inst) if inst is not None else None
            if owner is None:
                response.status_code = 202
                return {"ignored": "the installation is not linked to an organisation of this server"}
            authapi.current_tenant.set(owner)
        elif ev is not None and not (await run_in_threadpool(scm_now)).github_token:
            raise HTTPException(503, "no GitHub token is configured (TIA_GITHUB_TOKEN)")
        await run_in_threadpool(room)
        if st is not None:                                              # closed or merged: recorded, never analysed again
            response.status_code = 202
            return await run_in_threadpool(pr_state_seen, "github", st["clone_url"], st["pr"], st["state"], st.get("title"), st.get("merge_commit"))
        repo = match_repo(svc.list(), ev["clone_url"])
        if repo is None:
            response.status_code = 202
            return await run_in_threadpool(not_registered, "github", ev["full_name"], ev["clone_url"], "pull_request", delivery=x_github_delivery)
        payload = {"provider": "github", "repo": repo.name, "full_name": ev["full_name"], "pr": ev["pr"],
                   "head_sha": ev["head_sha"], "base_ref": ev["base_ref"]}
        tp = tracing.current_traceparent()
        job = jobs.enqueue(tid(), "github_pull_request", {**payload, **({"installation_id": ev["installation_id"]} if ev.get("installation_id") else {}),
                                                          **{k: ev[k] for k in ("title", "head_ref") if ev.get(k)},
                                                          **({"draft": True} if ev.get("draft") else {}),
                                                          **({"_traceparent": tp} if tp else {})},
                           pr_event_job_key(payload, store.effective_config()), pr_event_group_key(payload))
        store.audit("webhook_accepted", provider="github", delivery=x_github_delivery, repo=ev["full_name"], pr=ev["pr"],
                    action=ev["action"], head=ev["head_sha"], job=job["job_id"], deduplicated=job["deduplicated"])
        if not job["deduplicated"]:                                      # the change in the graph store: queued for this head (plan 5.1)
            await run_in_threadpool(graphsvc.change_state, store, repo.name, ev["pr"], analysis_status="queued", head_commit=ev["head_sha"],
                                    draft=bool(ev.get("draft")), target_branch=ev["base_ref"], **({"title": ev["title"]} if ev.get("title") else {}))
        response.status_code = 202
        return {**job, "repository": repo.name, "pr": ev["pr"]}

    def pr_state_seen(provider: str, url: str, number: int, state: str, title: Optional[str] = None,
                      merge_commit: Optional[str] = None) -> dict:
        """A pull request was merged or closed: record it (the Pull requests list) with its merge commit, analyse it no more (4.2), and
        update the change in the graph store (docs/plans/RETRIEVER-PLAN.md 5.5)."""
        repo = match_repo(svc.list(), url)
        if repo is None:
            return {"ignored": "the repository is not registered"}
        store.upsert_pull_request(repo.name, number, state=state, title=title, merge_commit=merge_commit)
        store.audit("pull_request_state", provider=provider, repo=repo.name, pr=number, state=state, merge_commit=merge_commit)
        graphsvc.change_state(store, repo.name, number, state=state, merge_commit=merge_commit, **({"title": title} if title else {}))
        return {"repository": repo.name, "pr": number, "state": state, **({"merge_commit": merge_commit} if merge_commit else {})}

    # ---- GitLab and Bitbucket (FR-039, AC-036): merge/pull-request events, publishing ------------------------------------------------
    def host_token(provider: str) -> Optional[str]:
        cfg = scmhosts.HostConfig.from_env(provider)
        sec = ctx_for(tid()).secrets
        return cfg.token or (sec.get_text(f"{provider}/token") if sec else None)

    async def scm_host_webhook(provider: str, request: Request, response: Response):
        hcfg = scmhosts.HostConfig.from_env(provider)
        if not hcfg.webhook_secret:
            raise HTTPException(503, f"{provider} receiver is not configured (TIA_{provider.upper()}_WEBHOOK_SECRET)")
        try:
            raw = await authapi.read_capped(request, 5 * 1024 * 1024)
        except authapi.AuthError:
            raise HTTPException(413, "webhook payload too large")
        if not scmhosts.verify(hcfg, request.headers, raw):
            raise HTTPException(401, "invalid webhook signature or token")          # not audited: unauthenticated callers must not fill the log
        try:
            body = json.loads(raw)
            ev = scmhosts.parse_event(hcfg, request.headers, body)
            pev = scmhosts.parse_push(hcfg, request.headers, body) if ev is None else None
            st = scmhosts.parse_state(hcfg, request.headers, body) if ev is None and pev is None else None
        except (ValueError, json.JSONDecodeError) as e:
            raise HTTPException(400, str(e))
        if st is not None:                                              # merged or closed: recorded, never analysed again
            response.status_code = 202
            owner = await run_in_threadpool(installation_tenant, db, scm_namespace(provider, st["full_name"]), provider)
            if owner:
                authapi.current_tenant.set(owner)
            elif await run_in_threadpool(provider_mapped, db, provider):
                return {"ignored": f"the {provider} namespace is not linked to an organisation of this server"}
            await run_in_threadpool(room)
            return await run_in_threadpool(pr_state_seen, provider, st["remote_url"], st["pr"], st["state"], None, st.get("merge_commit"))
        if ev is None and pev is None:
            response.status_code = 202
            return {"ignored": "event needs no analysis"}
        if pev is not None:                                             # a push: rescan the tracked branch (CONSUMER-VALUE-PLAN C.1)
            response.status_code = 202
            owner = await run_in_threadpool(installation_tenant, db, scm_namespace(provider, pev["full_name"]), provider)
            if owner:
                authapi.current_tenant.set(owner)
            elif await run_in_threadpool(provider_mapped, db, provider):
                return {"ignored": f"the {provider} namespace is not linked to an organisation of this server"}
            await run_in_threadpool(room)
            return await run_in_threadpool(on_push, provider, pev)
        # PL-003: the namespace (GitLab top-level group, Bitbucket workspace or project) says whose event this is
        ns = scm_namespace(provider, ev["full_name"])
        owner = await run_in_threadpool(installation_tenant, db, ns, provider)
        if owner:
            authapi.current_tenant.set(owner)
        elif await run_in_threadpool(provider_mapped, db, provider):
            response.status_code = 202                                   # never let an unmapped namespace fall into the default tenant
            return {"ignored": f"the {provider} namespace is not linked to an organisation of this server"}
        await run_in_threadpool(room)
        repo = match_repo(svc.list(), ev["remote_url"])
        if repo is None:
            response.status_code = 202
            return await run_in_threadpool(not_registered, provider, ev["full_name"], ev["remote_url"], ev.get("event") or "pull_request")
        payload = {"provider": provider, "repo": repo.name, "pr": ev["pr"], "head_sha": ev["head_sha"], "base_ref": ev["base_ref"]}
        meta = {k: ev[k] for k in ("full_name", "project_id", "source_ref")}
        tp = tracing.current_traceparent()
        job = jobs.enqueue(tid(), "scm_pull_request", {**payload, "host": meta, **({"_traceparent": tp} if tp else {})},
                           pr_event_job_key(payload, store.effective_config()), pr_event_group_key(payload))
        store.audit("webhook_accepted", provider=provider, repo=ev["full_name"], pr=ev["pr"], action=ev["event"], head=ev["head_sha"],
                    job=job["job_id"], deduplicated=job["deduplicated"])
        if not job["deduplicated"]:
            await run_in_threadpool(graphsvc.change_state, store, repo.name, ev["pr"], analysis_status="queued", head_commit=ev["head_sha"],
                                    target_branch=ev["base_ref"])
        response.status_code = 202
        return {**job, "repository": repo.name, "pr": ev["pr"]}

    @app.post("/api/v1/webhooks/gitlab")
    async def gitlab_webhook(request: Request, response: Response):
        """GitLab merge request events (secret token). Answers at once; the analysis is queued."""
        return await scm_host_webhook("gitlab", request, response)

    @app.post("/api/v1/webhooks/bitbucket")
    async def bitbucket_webhook(request: Request, response: Response):
        """Bitbucket Cloud and Data Center pull-request events (HMAC signature). Answers at once; the analysis is queued."""
        return await scm_host_webhook("bitbucket", request, response)

    def publish_host(rep, aid, repo, body):
        hcfg = scmhosts.HostConfig.from_env(repo.provider)
        token = host_token(repo.provider)
        if not token:
            raise HTTPException(503, f"no {repo.provider} token is configured (TIA_{repo.provider.upper()}_TOKEN, or the tenant's stored {repo.provider}/token)")
        full = scmhosts.full_name(hcfg, repo.url)
        if not full:
            raise HTTPException(400, f"repository '{repo.name}' is not on the configured {repo.provider} host")
        if rep["change"]["repository"] != repo.name:
            raise HTTPException(400, f"analysis {aid} is of '{rep['change']['repository']}', not '{repo.name}'")
        head = body.head_sha or rep["change"]["proposed_revision"]
        from .publish import audience_view
        scm_t = with_tenant_config(scm_now(), store.effective_config())
        view = audience_view(rep, repo.name, scm_t, [repo.name] if auth.required else None)
        try:
            res = scmhosts.publish(hcfg, token, rep, view, full, body.pr, head, scm_t.public_url)
        except scmhosts.ScmHostError as e:
            raise HTTPException(502 if not e.permanent else 400, str(e))
        audit_publication(store, provider=repo.provider, full_name=full, pr=body.pr, analysis_id=aid, result=res)
        return {"analysis_id": aid, "repository": repo.name, "pr": body.pr, "head_sha": head, **res}

    @app.post("/api/v1/webhooks/ado")
    async def ado_webhook(request: Request, response: Response):
        """Azure DevOps service hooks (pull request created / updated). Answers at once; the analysis is queued."""
        if not ado_cfg.receiving:
            raise HTTPException(503, "Azure DevOps receiver is not configured (TIA_ADO_HOOK_USERNAME / TIA_ADO_HOOK_PASSWORD)")
        try:
            raw = await authapi.read_capped(request, 5 * 1024 * 1024)
        except authapi.AuthError:
            raise HTTPException(413, "service-hook payload too large")
        if not ado_mod.verify_basic(ado_cfg, request.headers.get("authorization")):
            raise HTTPException(401, "invalid service-hook credentials")        # not audited: unauthenticated callers must not fill the log
        try:
            body = json.loads(raw)
            ev = ado_mod.parse_pull_request_event(body)
            pev = ado_mod.parse_push_event(body) if ev is None else None
            st = ado_mod.parse_pull_request_state(body) if ev is None and pev is None else None
        except ValueError as e:
            raise HTTPException(400, str(e))
        if st is not None:                                              # completed or abandoned: recorded, never analysed again
            response.status_code = 202
            coll = ((body.get("resourceContainers") or {}).get("collection") or (body.get("resourceContainers") or {}).get("account") or {}).get("id")
            owner = await run_in_threadpool(installation_tenant, db, str(coll), "ado") if coll else None
            if owner:
                authapi.current_tenant.set(owner)
            elif await run_in_threadpool(provider_mapped, db, "ado"):
                return {"ignored": "the Azure DevOps organisation is not linked to an organisation of this server"}
            await run_in_threadpool(room)
            return await run_in_threadpool(pr_state_seen, "ado", st["remote_url"], st["pr"], st["state"], None, st.get("merge_commit"))
        if pev is not None:                                             # a push: rescan the tracked branch (CONSUMER-VALUE-PLAN C.1)
            response.status_code = 202
            coll = ((body.get("resourceContainers") or {}).get("collection") or (body.get("resourceContainers") or {}).get("account") or {}).get("id")
            owner = await run_in_threadpool(installation_tenant, db, str(coll), "ado") if coll else None
            if owner:
                authapi.current_tenant.set(owner)
            elif await run_in_threadpool(provider_mapped, db, "ado"):
                return {"ignored": "the Azure DevOps organisation is not linked to an organisation of this server"}
            await run_in_threadpool(room)
            return await run_in_threadpool(on_push, "ado", pev)
        if ev is None:
            response.status_code = 202
            return {"ignored": "event needs no analysis"}
        if not ado_mod.allowed_host(ado_cfg, ev["base_url"]):
            raise HTTPException(400, "the event's organisation is not on an Azure DevOps host this server will call")
        owner = await run_in_threadpool(installation_tenant, db, ev["collection_id"], "ado") if ev.get("collection_id") else None
        if owner:
            authapi.current_tenant.set(owner)                                   # the organisation is mapped to a tenant: its events go there
        elif await run_in_threadpool(provider_mapped, db, "ado"):
            response.status_code = 202                                          # PL-003: never into the default tenant once organisations are mapped
            return {"ignored": "the Azure DevOps organisation is not linked to an organisation of this server"}
        await run_in_threadpool(room)
        repo = match_repo(svc.list(), ev["remote_url"])
        if repo is None:
            response.status_code = 202
            return await run_in_threadpool(not_registered, "ado", f"{ev['project']}/{ev['repository']}", ev["remote_url"], ev.get("event") or "pull_request")
        payload = {"provider": "ado", "repo": repo.name, "pr": ev["pr"], "head_sha": ev["head_sha"], "base_ref": ev["base_ref"]}
        ado_meta = {k: ev[k] for k in ("base_url", "project", "repository_id", "repository")}
        tp = tracing.current_traceparent()
        job = jobs.enqueue(tid(), "ado_pull_request", {**payload, "ado": ado_meta, **({"_traceparent": tp} if tp else {})},
                           pr_event_job_key(payload, store.effective_config()), pr_event_group_key(payload))
        store.audit("webhook_accepted", provider="ado", repo=f"{ev['project']}/{ev['repository']}", pr=ev["pr"], action=ev["event"], head=ev["head_sha"],
                    job=job["job_id"], deduplicated=job["deduplicated"])
        if not job["deduplicated"]:
            await run_in_threadpool(graphsvc.change_state, store, repo.name, ev["pr"], analysis_status="queued", head_commit=ev["head_sha"],
                                    target_branch=ev["base_ref"])
        response.status_code = 202
        return {**job, "repository": repo.name, "pr": ev["pr"]}

    def job_visible(j: dict, pl: Optional[dict]) -> bool:
        """A job names its repository in the payload; a Knowledge Fabric bridge job names none and covers every repository of the tenant,
        so it is visible to a principal who may read all of them."""
        if j["kind"] in KF_JOB_KINDS:
            return all_readable()
        return not pl or visible(pl.get("target") or pl.get("repo") or "")

    @app.get("/api/v1/jobs/{job_id}")
    def job_status(job_id: str):
        j = jobs.get(tid(), job_id, with_payload=True)
        pl = j.pop("payload", None) if j else None
        if not j or not job_visible(j, pl):
            raise HTTPException(404, "unknown job")
        return {**j, "is_latest": jobs.is_latest(tid(), job_id)}

    @app.delete("/api/v1/jobs/{job_id}")
    def job_cancel(job_id: str):
        j = jobs.get(tid(), job_id, with_payload=True)
        pl = (j or {}).get("payload") or {}
        if j and not job_visible(j, pl):
            raise HTTPException(404, "unknown job")
        p = current_principal.get()
        if j and j["kind"] in KF_JOB_KINDS and p is not None and p.kind != "system" and not rbac.allows(p.roles, "repo_write"):
            raise HTTPException(403, "cancelling a Knowledge Fabric bridge job needs the engineer role (the poll chain is re-created "
                                     "automatically within 10 minutes)")
        r = jobs.cancel(tid(), job_id)
        if not r:
            raise HTTPException(409, "job is not queued or running")
        store.audit("job_cancelled", job=job_id, result=r)
        return {"job_id": job_id, "result": r}

    def get(aid: str, h):
        rep = store.get_analysis(aid)
        if not rep or not visible(rep["change"]["repository"]):
            raise HTTPException(404, "unknown analysis id")
        return redact(rep, audience(h))

    @app.get("/api/v1/impact-analyses/{aid}")
    def report(aid: str, x_tia_readable_repos: Optional[str] = Header(None)):
        return get(aid, x_tia_readable_repos)

    PAGE_HEADERS = {"Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'; "
                                               "frame-ancestors 'none'",
                    "X-Content-Type-Options": "nosniff", "Referrer-Policy": "no-referrer", "Cache-Control": "private, no-cache"}

    @app.get("/analyses/{aid}", response_class=HTMLResponse, include_in_schema=False)
    def analysis_page(aid: str, x_tia_readable_repos: Optional[str] = Header(None)):
        """The shareable report page (UC1-16) that the PR comment and check run link to. Same access rule as the JSON API."""
        rep = store.get_analysis(aid)
        if not rep or not visible(rep["change"]["repository"]):
            return HTMLResponse(not_found_page(), status_code=404, headers=PAGE_HEADERS)
        return HTMLResponse(render_page(redact(rep, audience(x_tia_readable_repos)), f"/api/v1/impact-analyses/{_url_quote(aid)}"),
                            headers=PAGE_HEADERS)

    @app.get("/api/v1/impact-analyses/{aid}/graph")
    def analysis_graph(aid: str, x_tia_readable_repos: Optional[str] = Header(None)):
        return restrict(impact_overlay(get(aid, x_tia_readable_repos)), audience(x_tia_readable_repos))

    @app.get("/api/v1/impact-analyses/{aid}/comment", response_class=PlainTextResponse)
    def comment(aid: str, x_tia_readable_repos: Optional[str] = Header(None)):
        return render_comment(get(aid, x_tia_readable_repos))

    @app.get("/api/v1/impact-analyses/{aid}/evidence")
    def evidence(aid: str, x_tia_readable_repos: Optional[str] = Header(None)):
        """AC-015: the evidence snapshot and the exact evidence path behind every material finding."""
        rep = store.get_analysis(aid)
        snap = store.get_snapshot(rep.get("evidence_snapshot_id", "")) if rep else None
        if not rep or not snap or not visible(rep["change"]["repository"]):
            raise HTTPException(404, "unknown analysis, or it has no materialised evidence snapshot")
        ok = audience(x_tia_readable_repos)
        return evidence_view(redact(rep, ok), redact_snapshot(snap, ok))

    @app.post("/api/v1/impact-analyses/{aid}/publish")
    def publish(aid: str, body: PublishIn):
        """Post (or update in place) the advisory comment and check run for a stored analysis on a GitHub pull request."""
        rep = store.get_analysis(aid)
        if not rep or not visible(rep["change"]["repository"]):
            raise HTTPException(404, "unknown analysis id")
        repo = next((r for r in svc.list() if r.name == body.repository and visible(r.name)), None)
        if repo is None:
            raise HTTPException(404, f"repository '{body.repository}' is not registered")
        remote = ado_mod.parse_remote(repo.url) if repo.provider == "ado" else None
        if remote is not None:
            return publish_ado(rep, aid, repo, remote, body)
        if repo.provider in ("gitlab", "bitbucket"):
            return publish_host(rep, aid, repo, body)
        full_name = github_full_name(repo.url)
        if not full_name:
            raise HTTPException(400, f"repository '{repo.name}' has no GitHub or Azure DevOps remote to publish to")
        if rep["change"]["repository"] != repo.name:
            raise HTTPException(400, f"analysis {aid} is of '{rep['change']['repository']}', not '{repo.name}'")
        head = body.head_sha or rep["change"]["proposed_revision"]
        if not re.fullmatch(r"[0-9a-f]{40}", head):
            raise HTTPException(400, "head_sha must be a full 40-character commit sha")
        try:
            scm_t = dataclasses.replace(with_tenant_config(scm_now(), store.effective_config()),
                                        github_token=github_token(repo.url) if tokens.uses_app else scm_now().github_token)
            res = publish_to_github(rep, target_repo=repo.name, full_name=full_name, pr=body.pr, head_sha=head, scm=scm_t,
                                    comment=body.comment, check_run=body.check_run,
                                    comment_repos=comment_scope(ctx_for(tid()).access, svc, scm_t, repo.name, auth.required))
        except PublishError as e:
            raise HTTPException(503 if "TIA_GITHUB_TOKEN" in str(e) else 502, str(e))
        audit_publication(store, provider="github", full_name=full_name, pr=body.pr, analysis_id=aid, result=res)
        return {"analysis_id": aid, "repository": repo.name, "pr": body.pr, "head_sha": head, **res}

    def publish_ado(rep, aid, repo, remote, body):
        token = ado_cfg.token or (ctx_for(tid()).secrets.get_text("ado/token") if ctx_for(tid()).secrets else None)
        if not token:
            raise HTTPException(503, "no Azure DevOps token is configured (TIA_ADO_TOKEN, or the tenant's stored ado/token)")
        if not ado_mod.allowed_host(ado_cfg, remote["base_url"]):
            raise HTTPException(400, "the repository is not on an Azure DevOps host this server will call")
        scm_t = with_tenant_config(scm_now(), store.effective_config())
        from .publish import audience_view
        view = audience_view(rep, repo.name, scm_t, [repo.name] if auth.required else None)     # no Azure DevOps permission mirror: the target only
        try:
            res = ado_mod.publish(ado_cfg, token, rep, view, {**remote, "repository_id": remote["repository"], "pr": body.pr}, scm_t.public_url)
        except AdoError as e:
            raise HTTPException(502, str(e))
        from .publish import audit_publication
        audit_publication(store, provider="ado", full_name=f"{remote['project']}/{remote['repository']}", pr=body.pr, analysis_id=aid,
                          result={"comment": res["comment"], "check_run": res["status"]})
        return {"analysis_id": aid, "repository": repo.name, "pr": body.pr, **res}

    @app.post("/api/v1/impact-analyses/{aid}/reproduce")
    def reproduce_analysis(aid: str, x_tia_readable_repos: Optional[str] = Header(None)):
        """Re-run the analysis on its pinned snapshot; the result must be identical (AC-015)."""
        get(aid, None)                                                  # 404 for an analysis of a repository the caller cannot read
        r = wrap(reproduce, svc, store, aid)
        return {**r, "report": redact(r["report"], audience(x_tia_readable_repos))}

    @app.get("/api/v1/evidence-snapshots/{sid}")
    def snapshot(sid: str, x_tia_readable_repos: Optional[str] = Header(None)):
        snap = store.get_snapshot(sid)
        if not snap:
            raise HTTPException(404, "unknown evidence snapshot")
        return redact_snapshot(snap, audience(x_tia_readable_repos))

    @app.get("/api/v1/impact-analyses/{aid}/paths")
    def paths(aid: str, x_tia_readable_repos: Optional[str] = Header(None)):
        return [{"finding": f["id"], "component": f["component"], "evidence_status": f["evidence_status"],
                 "path": f["path"], "path_edges": f["path_edges"]} for f in get(aid, x_tia_readable_repos)["findings"]]

    @app.get("/api/v1/impact-analyses/{aid}/unknowns")
    def unknowns(aid: str, x_tia_readable_repos: Optional[str] = Header(None)):
        return get(aid, x_tia_readable_repos)["unknowns"]

    return app
