"""Roles, permissions and the route table (PL-002). Deny by default: a route that is not listed here is refused to everyone, and
tests/test_auth.py fails if the API registers a route this table does not classify.

Roles (PRD PL-002): viewer, engineer, release_manager, auditor, administrator. A person may hold several; permissions are the union.
"""
from __future__ import annotations

ROLES = ("viewer", "engineer", "release_manager", "auditor", "administrator", "scanner")

PERMISSIONS = {
    "read": {"viewer", "engineer", "release_manager", "auditor", "administrator"},        # reports, graph, evidence, repositories, jobs, config
    "analyze": {"engineer", "release_manager", "administrator"},                            # run/reproduce/cancel analyses, publish to the PR
    "repo_write": {"engineer", "release_manager", "administrator"},                         # register, sync, discover, upload, rescan
    "repo_delete": {"administrator"},
    "evidence_write": {"engineer", "release_manager", "administrator"},                     # push CI results, coverage, telemetry, deployments
    "kf_review": {"engineer", "release_manager", "administrator"},                          # decide uncertain links between code and Knowledge Fabric
    "config_write": {"release_manager", "administrator"},                                    # severity, materiality, limits, criticality, audience
    "audit_read": {"auditor", "administrator"},
    "access_sync": {"release_manager", "administrator"},                                     # refresh the mirror of the source-code host's permissions
    "admin": {"administrator"},                                                              # identity providers, users, tokens, sessions, access
    "scan_upload": {"scanner", "administrator"},                                             # the Code Scanner sends cards (a service token)
}

PUBLIC = "public"                    # no credentials needed (health, the sign-in flow, the static shell, signed webhooks)
AUTHENTICATED = "authenticated"     # any signed-in principal, whatever its roles

# (METHOD, route template as FastAPI registers it) -> permission | PUBLIC | AUTHENTICATED
ROUTES = {
    ("GET", "/"): PUBLIC, ("GET", "/spec-check"): PUBLIC, ("GET", "/api/v1/spec-check"): "read", ("GET", "/healthz"): PUBLIC, ("GET", "/readyz"): PUBLIC, ("GET", "/api/v1/health"): PUBLIC,
    ("GET", "/metrics"): PUBLIC,                                           # has its own token / loopback rule
    ("POST", "/api/v1/webhooks/github"): PUBLIC,                           # authenticated by HMAC signature
    ("POST", "/api/v1/webhooks/ado"): PUBLIC,                              # authenticated by the service hook's basic-auth credentials
    ("POST", "/api/v1/webhooks/gitlab"): PUBLIC,                           # authenticated by the webhook's secret token
    ("POST", "/api/v1/webhooks/bitbucket"): PUBLIC,                        # authenticated by HMAC signature
    ("POST", "/api/v1/webhooks/kf-review"): PUBLIC,                        # Knowledge Fabric's review screen; authenticated by HMAC signature
    ("GET", "/auth/options"): PUBLIC, ("GET", "/auth/login"): PUBLIC, ("GET", "/auth/callback"): PUBLIC,
    ("POST", "/auth/saml/acs"): PUBLIC, ("GET", "/auth/saml/metadata"): PUBLIC,
    ("GET", "/auth/me"): PUBLIC,                                           # answers {authenticated: false} instead of 401, for the UI shell
    ("POST", "/auth/logout"): AUTHENTICATED,
    ("GET", "/api/v1/me"): AUTHENTICATED,
    ("POST", "/query/tia"): "read",                                        # Knowledge Fabric V2 agents: a finished report as a QueryResponse
    ("POST", "/query/tia/resolve"): "read",                                # exact lookup of the anchors a router found in a question
    ("GET", "/api/v1/config"): PUBLIC,
    ("GET", "/api/v1/tenant"): "read",
    # tenant configuration
    ("GET", "/api/v1/tenant/config"): "read", ("GET", "/api/v1/tenant/config/versions"): "read",
    ("GET", "/api/v1/tenant/config/versions/{n}"): "read", ("GET", "/api/v1/tenant/config/diff"): "read",
    ("POST", "/api/v1/tenant/config/validate"): "read",
    ("PUT", "/api/v1/tenant/config"): "config_write", ("POST", "/api/v1/tenant/config/versions/{n}/restore"): "config_write",
    # repositories and uploads
    ("GET", "/api/v1/repositories"): "read", ("GET", "/api/v1/repositories/{name}/revisions"): "read",
    ("POST", "/api/v1/repositories"): "repo_write", ("POST", "/api/v1/repositories/discover"): "repo_write",
    ("POST", "/api/v1/repositories/{name}/sync"): "repo_write", ("PUT", "/api/v1/repositories/{name}/upload"): "repo_write",
    ("DELETE", "/api/v1/repositories/{name}"): "repo_delete",
    ("POST", "/api/v1/uploads"): "repo_write", ("POST", "/api/v1/uploads/{uid}/files"): "repo_write",
    ("PUT", "/api/v1/uploads/{uid}/archive"): "repo_write", ("POST", "/api/v1/uploads/{uid}/commit"): "repo_write",
    ("DELETE", "/api/v1/uploads/{uid}"): "repo_write",
    # audit
    ("GET", "/api/v1/audit"): "audit_read", ("GET", "/api/v1/audit/verify"): "audit_read",
    ("GET", "/api/v1/audit/report"): "audit_read",
    # releases, temporal views, incidents (FR-011, FR-030 to FR-032)
    ("POST", "/api/v1/releases"): "evidence_write", ("GET", "/api/v1/releases"): "read", ("GET", "/api/v1/releases/compare"): "read",
    ("GET", "/api/v1/releases/{name}/consumers"): "read", ("GET", "/api/v1/environments/at"): "read",
    ("POST", "/api/v1/incidents"): "evidence_write", ("POST", "/api/v1/incidents/{iid}/links"): "evidence_write",
    ("GET", "/api/v1/incidents/{iid}/investigation"): "read",
    # calibration, trends, team coordination (FR-043 to FR-045)
    ("POST", "/api/v1/impact-analyses/{aid}/verdicts"): "evidence_write", ("GET", "/api/v1/calibration"): "read", ("GET", "/api/v1/trends"): "read",
    ("GET", "/api/v1/impact-analyses/{aid}/coordination"): "read", ("GET", "/api/v1/impact-analyses/{aid}/findings"): "read", ("POST", "/api/v1/impact-analyses/{aid}/notifications"): "evidence_write",
    ("POST", "/api/v1/impact-analyses/{aid}/acknowledgements"): "evidence_write",
    # graph
    ("GET", "/api/v1/graph"): "read", ("GET", "/api/v1/graph/versions"): "read", ("GET", "/api/v1/graph/versions/{gid}"): "read",
    ("GET", "/api/v1/graph/relationships"): "read", ("GET", "/api/v1/graph/stats"): "read", ("GET", "/api/v1/graph/shared-components"): "read",
    ("GET", "/api/v1/automation/api"): "read", ("GET", "/api/v1/automation/ui"): "read", ("GET", "/api/v1/coverage"): "read",
    ("POST", "/api/v1/coverage/test-case"): "read",
    # ingested evidence (FR-022 to FR-029)
    ("POST", "/api/v1/evidence/test-results"): "evidence_write", ("POST", "/api/v1/evidence/coverage"): "evidence_write",
    ("POST", "/api/v1/evidence/runtime"): "evidence_write", ("POST", "/api/v1/evidence/deployments"): "evidence_write",
    ("POST", "/api/v1/evidence/builds"): "evidence_write",
    ("GET", "/api/v1/impact-analyses/{aid}/policy"): "read", ("POST", "/api/v1/impact-analyses/{aid}/approvals"): "analyze",
    ("POST", "/api/v1/registry/import"): "config_write",
    ("POST", "/api/v1/impact-analyses/{aid}/change-record"): "analyze",
    ("POST", "/mcp"): "read",                                              # MCP tools are read-only (FR-037)
    ("GET", "/api/v1/usage"): "admin",
    ("GET", "/api/v1/evidence"): "read", ("DELETE", "/api/v1/evidence/{rid}"): "evidence_write", ("GET", "/api/v1/environments"): "read", ("POST", "/api/v1/graph/rescan"): "repo_write", ("POST", "/api/v1/graph/neo4j-sync"): "repo_write", ("POST", "/api/v1/graph/kf-links"): "config_write", ("GET", "/api/v1/graph/ontology"): "read", ("GET", "/api/v1/kf/customers"): "config_write", ("POST", "/api/v1/kf/relink"): "repo_write", ("GET", "/api/v1/kf/links"): "read", ("GET", "/api/v1/kf/gaps"): "read", ("GET", "/api/v1/kf/status"): "read", ("PATCH", "/api/v1/kf/settings"): "config_write", ("GET", "/api/v1/kf/overlay"): "read", ("GET", "/api/v1/kf/node"): "read", ("GET", "/api/v1/kf/decisions"): "read", ("GET", "/api/v1/kf/review-measures"): "read", ("GET", "/api/v1/kf/scope-options"): "read", ("GET", "/api/v1/kf/repository-scopes"): "read", ("PUT", "/api/v1/repositories/{name}/kf-scope"): "config_write",("DELETE", "/api/v1/kf/links"): "config_write",("GET", "/api/v1/kf/rule-proposals"): "read", ("POST", "/api/v1/kf/rule-proposals/{proposal_id}"): "repo_write", ("GET", "/api/v1/kf/catalog"): "read", ("GET", "/api/v1/kf/products"): "read", ("PUT", "/api/v1/kf/products/{repository}"): "config_write", ("GET", "/api/v1/kf/reviews"): "read", ("GET", "/api/v1/kf/reviews/{item_id}"): "read", ("GET", "/api/v1/kf/reviews/{item_id}/history"): "read", ("POST", "/api/v1/kf/reviews/{item_id}/decision"): "kf_review", ("POST", "/api/v1/kf/reviews/decisions"): "kf_review", ("POST", "/api/v1/graph/registry-match"): "read", ("GET", "/api/v1/graph/flows"): "read", ("POST", "/api/v1/automation/script"): "read",
    # analyses
    ("POST", "/api/v1/impact-analyses"): "analyze", ("GET", "/api/v1/jobs/{job_id}"): "read", ("DELETE", "/api/v1/jobs/{job_id}"): "analyze",
    ("GET", "/api/v1/impact-analyses/{aid}"): "read", ("GET", "/analyses/{aid}"): "read",
    ("GET", "/api/v1/impact-analyses/{aid}/tester-pack"): "read", ("GET", "/api/v1/graph/query"): "read", ("GET", "/api/v1/graph/endpoint"): "read",
    ("POST", "/api/v1/chat"): "read", ("GET", "/api/v1/chat/status"): "read",          # Ask TIA (tia.chat): reads only
    ("GET", "/api/v1/chat/conversations"): "read", ("GET", "/api/v1/chat/conversations/{cid}"): "read",
    ("DELETE", "/api/v1/chat/conversations/{cid}"): "read", ("POST", "/api/v1/chat/conversations/{cid}/turns/{seq}/page"): "read",
    ("GET", "/api/v1/chat/conversations/{cid}/turns/{seq}/rows.csv"): "read",                  # the caller's own conversations only (A.2)
    ("POST", "/api/v1/ask"): "read", ("GET", "/api/v1/ask/schema"): "read", ("GET", "/api/v1/ask/intents"): "read",   # the retriever: reads only
    # the graph store (tia.graphdb): its state and kept versions are reads; rebuilding, the overlay backfill and the parity check cover
    # every repository of the organisation and run work, like the Neo4j sync
    ("GET", "/api/v1/graph/store"): "read", ("GET", "/api/v1/graph/store/versions"): "read", ("POST", "/api/v1/graph/store/rebuild"): "repo_write",
    ("POST", "/api/v1/graph/store/backfill"): "repo_write", ("GET", "/api/v1/graph/store/parity"): "repo_write",
    ("GET", "/api/v1/chat/unread-words"): "config_write", ("POST", "/api/v1/chat/vocabulary"): "config_write",        # A.8
    ("GET", "/api/v1/freshness"): "read",                                                   # CONSUMER-VALUE-PLAN C.4
    ("GET", "/api/v1/repositories/discovered"): "repo_write", ("POST", "/api/v1/repositories/discovered/decision"): "repo_write",   # C.3
    ("GET", "/api/v1/impact-analyses/{aid}/graph"): "read", ("GET", "/api/v1/impact-analyses/{aid}/comment"): "read",
    ("GET", "/api/v1/impact-analyses/{aid}/evidence"): "read", ("GET", "/api/v1/impact-analyses/{aid}/paths"): "read",
    ("GET", "/api/v1/impact-analyses/{aid}/unknowns"): "read", ("GET", "/api/v1/evidence-snapshots/{sid}"): "read",
    ("POST", "/api/v1/impact-analyses/{aid}/publish"): "analyze", ("POST", "/api/v1/impact-analyses/{aid}/reproduce"): "analyze",
    # administration
    ("GET", "/api/v1/admin/idps"): "admin", ("POST", "/api/v1/admin/idps"): "admin", ("PUT", "/api/v1/admin/idps/{iid}"): "admin",
    ("DELETE", "/api/v1/admin/idps/{iid}"): "admin",
    ("GET", "/api/v1/admin/users"): "admin", ("PUT", "/api/v1/admin/users/{uid}"): "admin",
    ("GET", "/api/v1/admin/tokens"): "admin", ("POST", "/api/v1/admin/tokens"): "admin", ("DELETE", "/api/v1/admin/tokens/{tid}"): "admin",
    ("GET", "/api/v1/admin/sessions"): "admin", ("DELETE", "/api/v1/admin/sessions/{sid}"): "admin",
    ("GET", "/api/v1/admin/github/installations"): "admin", ("POST", "/api/v1/admin/github/installations"): "admin",
    ("DELETE", "/api/v1/admin/github/installations/{iid}"): "admin",
    ("GET", "/api/v1/admin/repo-access"): "admin", ("PUT", "/api/v1/admin/repo-access/{name}"): "admin",
    ("POST", "/api/v1/admin/repo-access/sync"): "access_sync",
    # no stored code: cards, scans, the Code Scanner, pull requests and test pyramids (CARDS-AND-PR-TESTING-PLAN)
    ("GET", "/api/v1/repositories/{name}/cards"): "read", ("POST", "/api/v1/repositories/{name}/scan"): "repo_write",
    ("GET", "/api/v1/scans"): "read", ("GET", "/api/v1/scans/{scan_id}"): "read",
    ("GET", "/api/v1/admin/stored-code"): "admin", ("POST", "/api/v1/admin/remove-stored-code"): "admin",
    ("POST", "/api/v1/admin/cards/prune"): "admin", ("POST", "/api/v1/admin/purge-unregistered"): "admin",
    ("GET", "/api/v1/pull-requests"): "read", ("GET", "/api/v1/pull-requests/{repository}/{number}"): "read",
    ("POST", "/api/v1/scans"): "scan_upload", ("POST", "/api/v1/scans/{scan_id}/have"): "scan_upload",
    ("PUT", "/api/v1/scans/{scan_id}/cards"): "scan_upload", ("PUT", "/api/v1/scans/{scan_id}/commit"): "scan_upload",
    ("POST", "/api/v1/scans/{scan_id}/stage"): "scan_upload", ("POST", "/api/v1/scans/{scan_id}/complete"): "scan_upload",
    ("GET", "/api/v1/impact-analyses/{aid}/test-pyramid"): "read", ("POST", "/api/v1/impact-analyses/{aid}/test-pyramid/results"): "evidence_write",
    ("POST", "/api/v1/impact-analyses/{aid}/test-pyramid/results/ctrf"): "evidence_write",
    ("GET", "/api/v1/impact-analyses/{aid}/agent-plan"): "read", ("GET", "/api/v1/agent-plan"): "read",
    ("GET", "/api/v1/agent-plan/schema"): "read",
}

# Static assets and generated docs are not API routes; they are served without credentials (they contain no tenant data).
STATIC_PREFIXES = ("/vendor/",)
UNLISTED_OK = {"/openapi.json", "/docs", "/docs/oauth2-redirect", "/redoc"}


def roles_for(permission: str) -> set:
    return PERMISSIONS.get(permission, set())


def allows(roles, permission: str) -> bool:
    return bool(set(roles) & roles_for(permission))


def classify(method: str, template: str):
    """The permission a route needs; None means unlisted, which is refused."""
    return ROUTES.get((method.upper(), template))


def valid_roles(roles) -> list:
    out = []
    for r in roles:
        if r not in ROLES:
            raise ValueError(f"unknown role '{r}'; roles are {', '.join(ROLES)}")
        if r not in out:
            out.append(r)
    return out
