#!/usr/bin/env bash

set -Eeuo pipefail
trap 'echo "Error at line $LINENO"' ERR

script_dir="$(cd "$(dirname "$0")" && pwd)"
# shellcheck source=scripts/common.sh
source "$script_dir/common.sh"

usage() {
  echo "Usage: $(basename "$0") [-k|--kill] [-h|--help] postgres_dir"
  echo ""
  echo "Start a PostgreSQL instance in the given directory."
  echo ""
  echo "Arguments:"
  echo "  postgres_dir  Path to the postgres data directory"
  echo ""
  echo "Options:"
  echo "  -k, --kill  Stop the instance in postgres_dir and clear its data before starting"
  echo "  -h, --help  Show this help message"
  exit "${1:-0}"
}

kill_existing=""
postgres_dir=""

for arg in "$@"; do
  case "$arg" in
    -k|--kill) kill_existing=1 ;;
    -h|--help) usage 0 ;;
    -*)
      echo "Error: Unknown option '$arg'" >&2
      usage 2
      ;;
    *)
      if [ -n "$postgres_dir" ]; then
        echo "Error: Unexpected argument '$arg'" >&2
        usage 2
      fi
      postgres_dir="$arg"
      ;;
  esac
done

if [ -z "$postgres_dir" ]; then
  echo "Error: postgres_dir is required" >&2
  usage 2
fi

postgres_dir="$(readlink -m "$postgres_dir")"

# validate postgres_dir basename matches expected postgres directory naming
pg_basename="$(basename "$postgres_dir")"
if [[ ! "$pg_basename" =~ postgres ]]; then
  echo "Error: postgres_dir basename '$pg_basename' must match '*postgres*'" >&2
  exit 1
fi

parent_dir="$(dirname "$postgres_dir")"
if [ ! -d "$parent_dir" ]; then
  echo "Error: parent directory '$parent_dir' does not exist" >&2
  exit 1
fi
if [ ! -w "$parent_dir" ] && [ ! -d "$postgres_dir" ]; then
  echo "Error: parent directory '$parent_dir' is not writable" >&2
  exit 1
fi
if [ -d "$postgres_dir" ] && [ ! -w "$postgres_dir" ]; then
  echo "Error: postgres_dir '$postgres_dir' is not writable" >&2
  exit 1
fi

# set postgres env variables
export PGHOST="${PGHOST:-localhost}"
export PGPORT="${PGPORT:-5432}"
export PGUSER="${PGUSER:-postgres}"

# Stop the requested instance before checking if anything else is using the port.
if [ -n "$kill_existing" ]; then
  stop_postgres_instance "$postgres_dir"
else
  check_postgres_pid_namespace "$postgres_dir"
fi

# An existing postgresql.conf can override PGPORT. Let PostgreSQL check its
# configured port when reusing the database.
if [ -n "$kill_existing" ] || [ ! -e "$postgres_dir/data" ]; then
  if (: >"/dev/tcp/127.0.0.1/$PGPORT") 2>/dev/null || (: >"/dev/tcp/::1/$PGPORT") 2>/dev/null; then
    echo "Error: PostgreSQL cannot start because TCP port $PGPORT is already in use on localhost." >&2
    exit 1
  fi
fi

if [ -n "$kill_existing" ]; then
  rm -rf "$postgres_dir/data"
  rm -f "$postgres_dir"/.*.lock
fi

# setup db
if [ ! -e "$postgres_dir/data" ]; then
  mkdir -p "$postgres_dir/data"
  # C.UTF-8 works in minimal images without extra locale data.
  initdb -D "$postgres_dir/data" --encoding=UTF8 --locale="${PG_INITDB_LOCALE:-C.UTF-8}" -A trust -U "$PGUSER"
fi

# start postgres
pid_namespace="$(postgres_pid_namespace)"
printf '%s\n' "$pid_namespace" > "$postgres_dir/pid-namespace"
postgres -D "$postgres_dir/data" -k "$postgres_dir" > "$postgres_dir/postgres.log" 2>&1 &
psql_pid="$!"
echo "$psql_pid" > "$postgres_dir/postgres.pid"

sleep 5
cat "$postgres_dir/postgres.log"
echo
ps -fp "$psql_pid"
