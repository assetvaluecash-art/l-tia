-- Very large repositories (docs/ADMIN-GUIDE.md 18j): a scan saves its file cards batch by batch, and a retried scan reads only what is
-- left. checkpoint counts the file cards a job has saved over all its attempts; claim_checkpoint is what it had when the current attempt
-- started. An attempt that fails, or whose worker dies, after saving more is re-queued without using up one of the job's attempts (resumes
-- counts those, up to a limit), so a long scan interrupted again and again still finishes.
alter table jobs add column checkpoint bigint not null default 0;
alter table jobs add column claim_checkpoint bigint not null default 0;
alter table jobs add column resumes int not null default 0;
