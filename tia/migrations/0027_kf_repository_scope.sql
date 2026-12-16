-- The Knowledge Fabric ingestion scope of each repository (docs/plans/KF-PRODUCTION-HARDENING-PLAN.md step 5). Knowledge Fabric 2.5 never
-- ingests anything without an explicit customer, domain and product line ("never inferred from document content"); TIA scans a repository
-- under the domain(s) and product line(s) a person selected for it the same way, and links its code only inside them.
create table kf_repository_scope (
    tenant_id   uuid not null references tenants(id),
    repo        text not null,
    scope       jsonb not null default '[]'::jsonb,     -- [{"domain", "product_line_id", "product_line", "function"?}], at most 5
    nature      text not null default 'technology_artifacts' check (nature in ('technology_artifacts', 'qe_assets')),
    verified    boolean not null default false,         -- the choices were checked against Knowledge Fabric's configured list
    set_by      text,
    set_at      timestamptz not null default now(),
    primary key (tenant_id, repo)
);
alter table kf_repository_scope enable row level security;
alter table kf_repository_scope force row level security;
create policy tenant_isolation on kf_repository_scope
    using (tenant_id = nullif(current_setting('tia.tenant_id', true), '')::uuid)
    with check (tenant_id = nullif(current_setting('tia.tenant_id', true), '')::uuid);
grant select, insert, update, delete on kf_repository_scope to tia_app;
