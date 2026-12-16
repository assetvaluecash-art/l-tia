"""Operator commands for the Knowledge Fabric bridge that need more than the tenant registry (docs/plans/KF-PRODUCTION-HARDENING-PLAN.md).

    python -m tia.kfadmin review-secret <tenant>              the secret Knowledge Fabric signs this tenant's review callbacks with
    python -m tia.kfadmin scope-migrate <tenant> [--apply]    fill each repository's ingestion scope from its product mapping (dry run first)

The binding itself is in the tenant registry: python -m tia.tenants kf-bind / kf-confirm / kf-unbind / kf-bindings. Connection: TIA_ADMIN_DATABASE_URL
(like python -m tia.tenants); scope-migrate also needs NEO4J_URI, NEO4J_USER and NEO4J_PASSWORD (Knowledge Fabric's database).
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import uuid
from contextlib import contextmanager

from .tenants import TenantError, Tenants


def _runtime_role_db(dsn: str, max_size: int = 2):
    """The admin connection used as the runtime role: every transaction switches to tia_app (no BYPASSRLS) before setting the tenant, so
    tenant-bound code (tia.store) sees exactly one tenant's rows, as in the running service."""
    from .db import Database

    class _DB(Database):
        @contextmanager
        def tx(self, tenant_id):
            with self.pool.connection() as conn:
                with conn.transaction():
                    conn.execute("set local role tia_app")
                    conn.execute("select set_config('tia.tenant_id', %s, true)", (str(uuid.UUID(str(tenant_id))),))
                    yield conn
    return _DB(dsn, max_size=max_size)


def review_secret(admin_dsn: str, ref: str) -> dict:
    """The secret Knowledge Fabric signs this tenant's review callbacks with: derived from TIA_KF_REVIEW_WEBHOOK_SECRET and the tenant id, so
    each tenant's secret differs and none is stored (plan 1.3). Give it to the Knowledge Fabric team for this customer only."""
    from .kfinbox import tenant_secret, webhook_secret
    master = webhook_secret()
    if not master:
        raise TenantError("set TIA_KF_REVIEW_WEBHOOK_SECRET first")
    t = Tenants(admin_dsn).get(ref)
    return {"tenant": t["name"], "kf_review_secret": tenant_secret(master, str(t["id"]))}


def scope_migrate(admin_dsn: str, ref: str, apply: bool = False) -> dict:
    """Ingestion scopes for a tenant configured the old way (plan 5.8): a dry run first, apply=True to save."""
    from . import neo4jgraph
    from .analysis_service import kf_scope_migrate
    from .store import Store
    import psycopg
    t = Tenants(admin_dsn).get(ref)
    with psycopg.connect(admin_dsn) as c:
        repos = [r[0] for r in c.execute("select name from repositories where tenant_id = %s", (t["id"],)).fetchall()]
    cfg = neo4jgraph.config_from_env()
    if cfg is None:
        raise TenantError("set NEO4J_URI, NEO4J_USER and NEO4J_PASSWORD: the product lines are matched to Knowledge Fabric's business tree")
    db = _runtime_role_db(admin_dsn)
    try:
        store = Store(db, str(t["id"]))
        b = store.kf_binding()
        if b["state"] != "confirmed":
            raise TenantError("bind the tenant to its Knowledge Fabric customer first (python -m tia.tenants kf-bind / kf-confirm)")
        drv = neo4jgraph.connect(cfg)
        try:
            catalog = neo4jgraph.kf_catalog(drv, b["customer_id"], b["kf_tenant_id"], cfg["database"])
        finally:
            drv.close()
        return {"tenant": t["name"], **kf_scope_migrate(store, repos, catalog, dry_run=not apply)}
    finally:
        db.close()


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="python -m tia.kfadmin", description=__doc__.split("\n\n")[0])
    from .credentials import env_secret
    ap.add_argument("--admin-dsn", default=env_secret("TIA_ADMIN_DATABASE_URL"), help="admin DSN (default: $TIA_ADMIN_DATABASE_URL or _FILE)")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("review-secret").add_argument("tenant")
    p = sub.add_parser("scope-migrate")
    p.add_argument("tenant")
    p.add_argument("--apply", action="store_true", help="save the scopes (default: a dry run that only reports)")
    a = ap.parse_args(argv)
    if not a.admin_dsn:
        print("an admin DSN is required (--admin-dsn or TIA_ADMIN_DATABASE_URL)", file=sys.stderr)
        return 2
    try:
        out = review_secret(a.admin_dsn, a.tenant) if a.cmd == "review-secret" else scope_migrate(a.admin_dsn, a.tenant, a.apply)
    except TenantError as e:
        print(str(e), file=sys.stderr)
        return 1
    print(json.dumps(out, indent=2, default=str))
    return 0


if __name__ == "__main__":
    sys.exit(main())
