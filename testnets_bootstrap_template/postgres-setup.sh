#!/usr/bin/env bash

set -euo pipefail

if ! type -P createdb dropdb >/dev/null; then
  # Try the Nix shell once, even if it still lacks the client tools.
  if [ "${_BOOTSTRAP_POSTGRES_NIX:-}" != 1 ] && type -P nix >/dev/null; then
    export _BOOTSTRAP_POSTGRES_NIX=1
    exec nix develop --accept-flake-config github:IntersectMBO/cardano-node-tests#postgres \
      -i -k _BOOTSTRAP_POSTGRES_NIX -k CARDANO_NODE_SOCKET_PATH -k PGHOST -k PGPORT -k PGUSER \
      --no-write-lock-file -c bash "$0" "$@"
  fi
  echo "Error: database setup requires createdb and dropdb on PATH." >&2
  exit 1
fi

socket_path="$(readlink -m "$CARDANO_NODE_SOCKET_PATH")"
state_cluster="${socket_path%/*}"
database_name="dbsync0"

pgpassfile="$state_cluster/pgpass"
export PGHOST="${PGHOST:-localhost}"
export PGPORT="${PGPORT:-5432}"
export PGUSER="${PGUSER:-postgres}"

echo "Deleting db $database_name"
dropdb --if-exists "$database_name" > /dev/null
echo "Setting up db $database_name"
createdb -T template0 --owner="$PGUSER" --encoding=UTF8 "$database_name"

echo "${PGHOST}:${PGPORT}:${database_name}:${PGUSER}:secret" > "$pgpassfile"
chmod 600 "$pgpassfile"
