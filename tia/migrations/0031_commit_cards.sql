-- Commit cards (docs/plans/CARDS-AND-PR-TESTING-PLAN.md 1.1): TIA keeps no source code. What an analysis needs about a commit once the
-- scan that read it is over is kept here: its parents, the first line of its message and the issue keys it names (never the message
-- itself, never the author), the files at that commit with their git blob ids (the per-file cards in file_extracts are keyed by blob id),
-- and the configuration fingerprints (configuration keys with a keyed fingerprint of each value, never the value, and the configuration
-- reads of each function). A change record is what a scan saw between two commits: the commits in base..head with their first lines and
-- issue keys, so a later analysis of the same change needs no code.
create table commit_cards (
    tenant_id    uuid not null references tenants(id),
    repo         text not null,
    commit       text not null,
    parents      jsonb not null default '[]',
    committed_at timestamptz,
    subject      text,
    issue_keys   jsonb not null default '[]',
    tree         jsonb not null,                   -- path -> blob id (regular files)
    config       jsonb,                            -- configuration fingerprints and reads (configkeys.snapshot), per exclude patterns
    source       text not null default 'temporary', -- temporary (TIA's scan workspace) | scanner (the customer's Code Scanner) | local
    created_at   timestamptz not null default now(),
    primary key (tenant_id, repo, commit)
);
create index commit_cards_recent on commit_cards (tenant_id, repo, created_at desc);

create table change_records (
    tenant_id   uuid not null references tenants(id),
    repo        text not null,
    base        text not null,
    head        text not null,
    commits     jsonb not null default '[]',       -- [{commit, subject, issue_keys}] in base..head, newest first
    created_at  timestamptz not null default now(),
    primary key (tenant_id, repo, base, head)
);

alter table commit_cards enable row level security;
alter table commit_cards force row level security;
create policy tenant_isolation on commit_cards
    using (tenant_id = nullif(current_setting('tia.tenant_id', true), '')::uuid)
    with check (tenant_id = nullif(current_setting('tia.tenant_id', true), '')::uuid);
grant select, insert, update, delete on commit_cards to tia_app;

alter table change_records enable row level security;
alter table change_records force row level security;
create policy tenant_isolation on change_records
    using (tenant_id = nullif(current_setting('tia.tenant_id', true), '')::uuid)
    with check (tenant_id = nullif(current_setting('tia.tenant_id', true), '')::uuid);
grant select, insert, update, delete on change_records to tia_app;
