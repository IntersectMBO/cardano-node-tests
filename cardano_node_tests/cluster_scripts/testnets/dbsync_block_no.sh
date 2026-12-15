#!/usr/bin/env bash

set -euo pipefail

SOCKET_PATH="$(readlink -m "$CARDANO_NODE_SOCKET_PATH")"
readonly SOCKET_PATH
readonly STATE_CLUSTER="${SOCKET_PATH%/*}"
readonly INSTANCE_NUM="${STATE_CLUSTER##*/state-cluster}"
readonly DATABASE_NAME="dbsync${INSTANCE_NUM}"

export PGPASSFILE="$STATE_CLUSTER/pgpass"
export PGHOST="${PGHOST:-localhost}"
export PGPORT="${PGPORT:-5432}"
export PGUSER="${PGUSER:-postgres}"

args=(-X -w -A -t -d "$DATABASE_NAME" -c "SELECT block_no FROM public.block ORDER BY ID DESC LIMIT 1;")
if type -P psql >/dev/null; then
  exec psql "${args[@]}"
elif type -P nix >/dev/null; then
  exec nix develop --accept-flake-config github:IntersectMBO/cardano-node-tests#postgres \
    -i -k PGHOST -k PGPORT -k PGUSER -k PGPASSFILE -k PGCONNECT_TIMEOUT -c psql "${args[@]}"
fi

echo "Error: db-sync block checks require psql or Nix on PATH." >&2
exit 1
