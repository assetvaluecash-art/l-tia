-- Knowledge Fabric customer binding (docs/plans/KF-PRODUCTION-HARDENING-PLAN.md 1.1). Which Knowledge Fabric customer a TIA tenant may use
-- is platform data set by the OPERATOR (python -m tia.tenants kf-bind), like region and plan limits: a tenant's own configuration can no
-- longer choose another company's customer in the shared Neo4j. tia_tenant_kf_binding() returns the CURRENT tenant's binding only.
alter table tenants add column kf_customer_id text check (kf_customer_id is null or length(kf_customer_id) between 1 and 300);
alter table tenants add column kf_tenant_id text check (kf_tenant_id is null or length(kf_tenant_id) between 1 and 200);
alter table tenants add column kf_binding_state text check (kf_binding_state is null or kf_binding_state in ('confirmed', 'unconfirmed'));

-- existing tenants: the customer their configuration names is copied as an UNCONFIRMED binding; the bridge stays off for them until the
-- operator confirms it (python -m tia.tenants kf-bindings lists them)
update tenants t
   set kf_customer_id = v.config -> 'knowledge_fabric' ->> 'customer_id',
       kf_tenant_id = nullif(v.config -> 'knowledge_fabric' ->> 'kf_tenant_id', ''),
       kf_binding_state = 'unconfirmed'
  from (select distinct on (tenant_id) tenant_id, config from tenant_config_versions order by tenant_id, version desc) v
 where v.tenant_id = t.id
   and coalesce(v.config -> 'knowledge_fabric' ->> 'customer_id', '') <> '';

create function tia_tenant_kf_binding()
returns table (customer_id text, kf_tenant_id text, state text)
language sql stable security definer set search_path = public, pg_temp
as $$ select t.kf_customer_id, t.kf_tenant_id, t.kf_binding_state from tenants t
      where t.id = nullif(current_setting('tia.tenant_id', true), '')::uuid $$;
revoke all on function tia_tenant_kf_binding() from public;
grant execute on function tia_tenant_kf_binding() to tia_app;

-- callbacks from Knowledge Fabric's review screen already applied (replay protection, plan 1.3); kept 7 days
create table kf_webhook_events (
    tenant_id   uuid not null references tenants(id),
    event_id    text not null,
    received_at timestamptz not null default now(),
    primary key (tenant_id, event_id)
);
alter table kf_webhook_events enable row level security;
alter table kf_webhook_events force row level security;
create policy tenant_isolation on kf_webhook_events
    using (tenant_id = nullif(current_setting('tia.tenant_id', true), '')::uuid)
    with check (tenant_id = nullif(current_setting('tia.tenant_id', true), '')::uuid);
grant select, insert, delete on kf_webhook_events to tia_app;
