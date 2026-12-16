-- Repositories that send webhook events to TIA but are not registered (docs/plans/CONSUMER-VALUE-PLAN.md C.3). Before, such an event was
-- answered 202 and audited, and nobody using TIA saw it; a cross-service answer could then say "used by 0 components" while the repository
-- that uses the component was simply never scanned. Now each one is listed for registration in one click. Only events whose organisation
-- is known (a GitHub App installation, a mapped GitLab/Bitbucket namespace, the tenant's own receiver) are recorded.
create table discovered_repositories (
    tenant_id   uuid not null references tenants(id),
    provider    text not null,
    full_name   text not null,
    clone_url   text not null,
    first_seen  timestamptz not null default now(),
    last_seen   timestamptz not null default now(),
    events      integer not null default 1,
    last_event  text,
    status      text not null default 'new' check (status in ('new', 'ignored', 'registered')),
    decided_by  text,
    decided_at  timestamptz,
    primary key (tenant_id, provider, full_name)
);
alter table discovered_repositories enable row level security;
alter table discovered_repositories force row level security;
create policy tenant_isolation on discovered_repositories
    using (tenant_id = nullif(current_setting('tia.tenant_id', true), '')::uuid)
    with check (tenant_id = nullif(current_setting('tia.tenant_id', true), '')::uuid);
grant select, insert, update, delete on discovered_repositories to tia_app;

-- The scheduled sweep (CONSUMER-VALUE-PLAN C.2) is started by the worker's watchdog. The worker may not read the tenant registry, so this
-- function tells it only which organisations are active; whether one has a remote repository is then read under that organisation's own
-- row-level security (as every job does).
create function tia_active_tenants()
returns setof uuid
language sql stable security definer set search_path = public, pg_temp
as $$ select x.id from tenants x where x.status = 'active' $$;
revoke all on function tia_active_tenants() from public;
grant execute on function tia_active_tenants() to tia_worker;
