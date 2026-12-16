-- Pull requests TIA has seen (docs/plans/CARDS-AND-PR-TESTING-PLAN.md 4.2): their state (open, merged, closed), the newest head commit and
-- the newest analysis, for the "Pull requests" section and "since the last push". Updated by every pull-request event; a closed pull
-- request is not analysed again.
create table pull_requests (
    tenant_id        uuid not null references tenants(id),
    repo             text not null,
    number           integer not null,
    title            text,
    state            text not null default 'open' check (state in ('open', 'merged', 'closed')),
    head_commit      text,
    target_branch    text,
    branch           text,
    last_event_at    timestamptz not null default now(),
    latest_analysis  text,
    previous_analysis text,
    created_at       timestamptz not null default now(),
    primary key (tenant_id, repo, number)
);
create index pull_requests_recent on pull_requests (tenant_id, last_event_at desc);

alter table pull_requests enable row level security;
alter table pull_requests force row level security;
create policy tenant_isolation on pull_requests
    using (tenant_id = nullif(current_setting('tia.tenant_id', true), '')::uuid)
    with check (tenant_id = nullif(current_setting('tia.tenant_id', true), '')::uuid);
grant select, insert, update, delete on pull_requests to tia_app;
