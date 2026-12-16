#!/usr/bin/env bash
# Create deploy/secrets/* for Compose (run once on the server).
set -euo pipefail
ROOT="$(cd "$(dirname "$0")" && pwd)"
SEC="$ROOT/secrets"
mkdir -p "$SEC"
umask 077

# hex avoids URL-encoding issues in Postgres DSNs
rand_hex() { openssl rand -hex 24; }

if [[ ! -f "$SEC/db_owner_password" ]]; then
  rand_hex > "$SEC/db_owner_password"
  rand_hex > "$SEC/app_password"
  rand_hex > "$SEC/worker_password"
  rand_hex > "$SEC/audit_key"
  openssl rand -base64 32 | tr -d '\n' > "$SEC/master_key"
  rand_hex > "$SEC/metrics_token"
  rand_hex > "$SEC/backup_key"
fi

if [[ ! -f "$SEC/neo4j_password" ]]; then                 # the graph store (Neo4j): its password, and NEO4J_AUTH for the server
  rand_hex > "$SEC/neo4j_password"
fi
printf 'neo4j/%s' "$(cat "$SEC/neo4j_password")" > "$SEC/neo4j_auth"

OWNER_PW="$(cat "$SEC/db_owner_password")"
APP_PW="$(cat "$SEC/app_password")"
WORKER_PW="$(cat "$SEC/worker_password")"

printf 'postgresql://tia_owner:%s@db:5432/tia' "$OWNER_PW" > "$SEC/admin_dsn"
printf 'postgresql://tia_app:%s@db:5432/tia' "$APP_PW" > "$SEC/app_dsn"
printf 'postgresql://tia_worker:%s@db:5432/tia' "$WORKER_PW" > "$SEC/worker_dsn"

echo "Secrets ready under $SEC"
