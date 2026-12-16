-- Every link of the latest Knowledge Fabric bridge run, one row each (docs/plans/KF-PRODUCTION-HARDENING-PLAN.md 4.3). The run record kept
-- only the first 5,000 links of a JSON list sorted by relationship name, so data-entity and test-case links were the first to disappear from
-- the views; now every link is a row, read with paging. Only the latest run's rows are kept (a run replaces them in its transaction).
create table kf_bridge_links (
    tenant_id   uuid not null references tenants(id),
    run_id      bigint not null,
    seq         integer not null,
    from_key    text not null,
    tia_id      text not null,
    rel         text not null,
    to_id       text not null,
    to_label    text not null,
    to_name     text,
    domain      text,
    status      text not null,
    source      text,
    strategy    text,
    service     text,
    repo        text,
    link        jsonb not null,
    primary key (tenant_id, run_id, seq)
);
create index kf_bridge_links_by_tia on kf_bridge_links (tenant_id, tia_id);
create index kf_bridge_links_by_kf on kf_bridge_links (tenant_id, to_id);
create index kf_bridge_links_by_repo on kf_bridge_links (tenant_id, repo, rel);
alter table kf_bridge_links enable row level security;
alter table kf_bridge_links force row level security;
create policy tenant_isolation on kf_bridge_links
    using (tenant_id = nullif(current_setting('tia.tenant_id', true), '')::uuid)
    with check (tenant_id = nullif(current_setting('tia.tenant_id', true), '')::uuid);
grant select, insert, delete on kf_bridge_links to tia_app;

-- the status strip and the poll watchdog look up the newest job of a kind, and the newest bridge failure in the audit log (hardening plan 4.6)
create index if not exists jobs_by_kind on jobs (tenant_id, kind, created_at desc);
create index if not exists audit_by_event on audit_log (tenant_id, event, seq desc);
