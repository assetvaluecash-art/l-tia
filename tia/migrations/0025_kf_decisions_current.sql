-- The current decision on each (TIA item, Knowledge Fabric target) pair (docs/plans/KF-PRODUCTION-HARDENING-PLAN.md 2.6). Decisions used to
-- be re-derived from the newest 20,000 kf_link_decision evidence records, so older ones silently stopped applying. Each decision record
-- now also updates this row in the same transaction; the evidence records stay the history.
create table kf_decisions_current (
    tenant_id   uuid not null references tenants(id),
    tia_id      text not null,
    target      text not null,
    kind        text not null,
    decision    text not null,
    approvals   jsonb not null default '[]'::jsonb,
    by_actor    text,
    at          text,
    comment     text,
    label       text,
    kf_name     text,
    rel         text,
    expr        text,
    place       jsonb,
    item_id     text,
    record_id   bigint,
    updated_at  timestamptz not null default now(),
    primary key (tenant_id, tia_id, target)
);
create index kf_decisions_by_item on kf_decisions_current (tenant_id, item_id) where item_id is not null;
alter table kf_decisions_current enable row level security;
alter table kf_decisions_current force row level security;
create policy tenant_isolation on kf_decisions_current
    using (tenant_id = nullif(current_setting('tia.tenant_id', true), '')::uuid)
    with check (tenant_id = nullif(current_setting('tia.tenant_id', true), '')::uuid);
grant select, insert, update, delete on kf_decisions_current to tia_app;

-- tenants whose existing decision records were folded into kf_decisions_current (done once, by the application, on first use)
create table kf_decisions_backfill (
    tenant_id     uuid primary key references tenants(id),
    backfilled_at timestamptz not null default now(),
    records       integer not null default 0
);
alter table kf_decisions_backfill enable row level security;
alter table kf_decisions_backfill force row level security;
create policy tenant_isolation on kf_decisions_backfill
    using (tenant_id = nullif(current_setting('tia.tenant_id', true), '')::uuid)
    with check (tenant_id = nullif(current_setting('tia.tenant_id', true), '')::uuid);
grant select, insert on kf_decisions_backfill to tia_app;

-- the decision history of one review item, read by index instead of filtering every decision record (review finding L7)
create index evidence_kf_decision_item on evidence_records (tenant_id, (data ->> 'item_id')) where kind = 'kf_link_decision';
