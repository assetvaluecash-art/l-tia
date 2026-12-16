-- Ask TIA conversations (docs/plans/CONSUMER-VALUE-PLAN.md A.2). A conversation belongs to the person who started it (every query also
-- filters on `principal`), lives at most `retention.chat_days` (default 30), and keeps each turn's full ranked rows so "show me the rest",
-- "the second one" and the CSV export never ask the graph again. Rows are re-filtered through the reader's current access on every page.
create table chat_conversations (
    tenant_id   uuid not null references tenants(id),
    id          uuid not null,
    principal   text not null,
    title       text,
    created_at  timestamptz not null default now(),
    updated_at  timestamptz not null default now(),
    primary key (tenant_id, id)
);
create index chat_conversations_by_principal on chat_conversations (tenant_id, principal, updated_at desc);

create table chat_turns (
    tenant_id       uuid not null references tenants(id),
    conversation_id uuid not null,
    seq             integer not null,
    created_at      timestamptz not null default now(),
    question        text not null,
    status          text not null,
    intent          jsonb,
    context         jsonb,                      -- what the next question may refer to: components, rows, analysis, intent
    graph_version   text,
    rows            jsonb not null default '[]'::jsonb,
    rows_total      integer not null default 0,
    answer          jsonb not null,             -- the answer as sent (without rows beyond the first page)
    primary key (tenant_id, conversation_id, seq),
    foreign key (tenant_id, conversation_id) references chat_conversations (tenant_id, id) on delete cascade
);

alter table chat_conversations enable row level security;
alter table chat_conversations force row level security;
create policy tenant_isolation on chat_conversations
    using (tenant_id = nullif(current_setting('tia.tenant_id', true), '')::uuid)
    with check (tenant_id = nullif(current_setting('tia.tenant_id', true), '')::uuid);
alter table chat_turns enable row level security;
alter table chat_turns force row level security;
create policy tenant_isolation on chat_turns
    using (tenant_id = nullif(current_setting('tia.tenant_id', true), '')::uuid)
    with check (tenant_id = nullif(current_setting('tia.tenant_id', true), '')::uuid);
grant select, insert, update, delete on chat_conversations, chat_turns to tia_app;
