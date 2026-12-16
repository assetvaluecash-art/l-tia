-- The words of Ask TIA questions that matched nothing in the code (docs/plans/CONSUMER-VALUE-PLAN.md A.8, the learning loop without a model).
-- Only single words and how often they were asked are kept, never the question: an administrator sees "fetcher (12), payout (7)" and adds
-- the organisation's word to the vocabulary (configuration chat.vocabulary) in one click.
create table chat_unread_words (
    tenant_id   uuid not null references tenants(id),
    word        text not null,
    asked       integer not null default 1,
    last_seen   timestamptz not null default now(),
    primary key (tenant_id, word)
);
alter table chat_unread_words enable row level security;
alter table chat_unread_words force row level security;
create policy tenant_isolation on chat_unread_words
    using (tenant_id = nullif(current_setting('tia.tenant_id', true), '')::uuid)
    with check (tenant_id = nullif(current_setting('tia.tenant_id', true), '')::uuid);
grant select, insert, update, delete on chat_unread_words to tia_app;
