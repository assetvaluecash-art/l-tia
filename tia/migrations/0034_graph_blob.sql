-- A large graph (Apache Fineract: 73,000 nodes, 250,000 edges) stored as JSONB took over a minute to write and as long to read back:
-- it is stored as compressed JSON bytes instead (data then holds only a marker). Small graphs keep their JSONB form.
alter table graph_versions add column blob bytea;
-- the same for a large repository extract (Fineract: 66 MB of JSON)
alter table extractions add column blob bytea;
