-- Scan progress and scan records (docs/plans/CARDS-AND-PR-TESTING-PLAN.md phase 3).
-- jobs.progress: the stage a running job is in, with counts, for the progress bar ({stage, stages: [{name, state, started_at,
-- finished_at, done, total, note}]}).
-- scan_records: one row per scan, kept as long as the audit log: what was read, what became cards, and when the code was deleted. It is the
-- evidence a security team asks for ("show me you did not keep our code"). Metadata only: no file contents, ever.
alter table jobs add column progress jsonb;

create table scan_records (
    tenant_id          uuid not null references tenants(id),
    id                 uuid not null default gen_random_uuid(),
    repo               text not null,
    commit             text,
    trigger            text not null,               -- baseline | push | pull_request | analysis | merge_base | upload | rescan | retry | scanner
    mode               text not null,               -- temporary | scanner | local
    pull_request       integer,
    job_id             uuid,
    started_at         timestamptz not null default now(),
    finished_at        timestamptz,
    stages             jsonb not null default '[]',
    files              jsonb not null default '{}',  -- {listed, read, reused, downloaded, not_understood: [{path, reason}]}
    cards              jsonb not null default '{}',  -- {new, changed, removed, nodes, edges}
    code_deleted_at    timestamptz,
    deletion_verified  boolean,
    outcome            text not null default 'running'
                       check (outcome in ('running', 'complete', 'complete_with_gaps', 'failed', 'superseded')),
    failed_stage       text,
    error              text,
    primary key (tenant_id, id)
);
create index scan_records_recent on scan_records (tenant_id, started_at desc);
create index scan_records_repo on scan_records (tenant_id, repo, started_at desc);

alter table scan_records enable row level security;
alter table scan_records force row level security;
create policy tenant_isolation on scan_records
    using (tenant_id = nullif(current_setting('tia.tenant_id', true), '')::uuid)
    with check (tenant_id = nullif(current_setting('tia.tenant_id', true), '')::uuid);
grant select, insert, update, delete on scan_records to tia_app;
