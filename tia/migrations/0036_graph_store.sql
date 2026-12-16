-- The graph store and live pull requests (docs/plans/RETRIEVER-PLAN.md 5.5, 5.6, 5.7):
--   pull_requests records the merge commit, whether the pull request is a draft, the newest analysis attempt's state and the state of its
--   overlay in Neo4j, so the Pull requests section shows the analysis and the graph side by side;
--   jobs gain a priority: pull-request analyses and overlay jobs first, then landscape work, then baseline scans and rebuilds.
alter table pull_requests add column if not exists merge_commit text;
alter table pull_requests add column if not exists draft boolean not null default false;
alter table pull_requests add column if not exists analysis_status text
    check (analysis_status is null or analysis_status in ('queued', 'running', 'done', 'failed'));
alter table pull_requests add column if not exists analysis_failure text;
alter table pull_requests add column if not exists overlay_seq integer;
alter table pull_requests add column if not exists overlay_written_at timestamptz;
alter table pull_requests add column if not exists overlay_error text;

alter table jobs add column if not exists priority smallint not null default 5;
create index if not exists jobs_claim_priority on jobs (priority, created_at) where status = 'queued';
