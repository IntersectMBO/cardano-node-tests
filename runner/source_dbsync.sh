#!/bin/bash

stop_postgres() {
  local pg_dir="${WORKDIR:?}/postgres"
  stop_postgres_instance "$pg_dir" || return 1
  rm -f "$pg_dir/postgres.pid" || return 1

  # Discard the public-testnet copy so a container run leaves no data owned
  # by its PostgreSQL user in the bind-mounted workdir.
  if [ "${1:-}" = "--discard" ] && [ -d "$pg_dir" ]; then
    if [ -f "$pg_dir/postgres.log" ]; then
      mv "$pg_dir/postgres.log" "$WORKDIR/postgres.log" || return 1
    fi
    rm -rf "$pg_dir"
  fi
}

_dbsync_tarball_is_available() {
  local url="${1:?"URL parameter is required"}"
  local status_code
  status_code="$(curl -o /dev/null -s -w "%{http_code}" -I "$url")" || return 1

  case "$status_code" in
      200|302)
          return 0
          ;;
      *)
          return 1
          ;;
  esac
}

_dbsync_download() (
  local tar_url="$1"
  local dbsync_tar_file="dbsync_bins.tar.gz"
  cd "$WORKDIR" || return 1

  # Download db-sync. The tarball is always downloaded (it also provides the
  # schema files), but binaries from the `BIN_DIR` directory still take PATH
  # priority over the downloaded ones.
  curl -sSL "$tar_url" > "$dbsync_tar_file" || return 1
  rm -rf dbsync_download || return 1
  mkdir -p dbsync_download || return 1
  tar -C dbsync_download -xzf "$dbsync_tar_file" || return 1
  rm -f "$dbsync_tar_file" || return 1
  rm -f db-sync-node || return 1
  ln -s dbsync_download db-sync-node || return 1
  rm -f smash-server || rm -f smash-server/bin/cardano-smash-server || return 1
  mkdir -p smash-server/bin || return 1
  ln -s "${WORKDIR}/dbsync_download/bin/cardano-smash-server" smash-server/bin/cardano-smash-server || return 1

  # Report `BIN_DIR` binaries that will shadow the downloaded ones on PATH
  if [ -n "${BIN_DIR:-}" ] && is_usable_binary "${BIN_DIR}/cardano-db-sync"; then
    report_existing_binary "${BIN_DIR}/cardano-db-sync" || return 1
    echo "NOTE: db-sync schema files are taken from the release tarball;" \
      "make sure they match the binary version above"
  fi
  if [ -n "${BIN_DIR:-}" ] && is_usable_binary "${BIN_DIR}/cardano-smash-server"; then
    report_existing_binary "${BIN_DIR}/cardano-smash-server" || return 1
  fi
)

_dbsync_build() (
  local dbsync_from_bin_dir="$1"
  cd "$WORKDIR" || return 1

  # Clone the repo for the schema files even when the builds can be skipped.
  case "$DBSYNC_REV" in
    "master" )
      if [ ! -e cardano-db-sync ]; then
        git clone --depth 1 https://github.com/IntersectMBO/cardano-db-sync.git || return 1
      fi

      cd cardano-db-sync || return 1
      git fetch origin master || return 1
      ;;

    * )
      if [ ! -e cardano-db-sync ]; then
        git clone https://github.com/IntersectMBO/cardano-db-sync.git || return 1
      fi

      cd cardano-db-sync || return 1
      git fetch || return 1
      ;;
  esac

  git stash || return 1
  git checkout "$DBSYNC_REV" || return 1
  git rev-parse HEAD || return 1

  if [ "$dbsync_from_bin_dir" -eq 1 ]; then
    echo "Skipping build of 'cardano-db-sync'"
    report_existing_binary "${BIN_DIR}/cardano-db-sync" || return 1
    echo "NOTE: db-sync schema files are taken from DBSYNC_REV=${DBSYNC_REV};" \
      "make sure they match the binary version above"
  else
    nix build --accept-flake-config .#cardano-db-sync -o "${WORKDIR}/db-sync-node" \
      || nix build --accept-flake-config .#cardano-db-sync:exe:cardano-db-sync -o "${WORKDIR}/db-sync-node" \
      || return 1
  fi
)

# Prepare db-sync binaries and schema files, then export DBSYNC_SCHEMA_DIR and
# update PATH_PREPEND. Requires helpers from scripts/common.sh.
dbsync_setup() {
  : "${WORKDIR:?"WORKDIR must be set to a writable directory"}"
  local helper bin_dir
  for helper in is_truthy is_usable_binary report_existing_binary; do
    if ! command -v "$helper" >/dev/null 2>&1; then
      echo "scripts/common.sh must be sourced before db-sync setup ('$helper' is missing)" >&2
      return 1
    fi
  done

  DBSYNC_TAR_URL="${DBSYNC_TAR_URL:-}"
  if [[ -z "$DBSYNC_TAR_URL" && "${DBSYNC_REV:-}" =~ ^[0-9]+(\.[0-9]+)*$ ]]; then
    DBSYNC_TAR_URL="https://github.com/IntersectMBO/cardano-db-sync/releases/download/${DBSYNC_REV}/cardano-db-sync-${DBSYNC_REV}-linux.tar.gz"
    if _dbsync_tarball_is_available "$DBSYNC_TAR_URL"; then
      echo "Using db-sync tarball from $DBSYNC_TAR_URL"
    else
      DBSYNC_TAR_URL=""
    fi
  fi

  local dbsync_from_bin_dir=0 smash_from_bin_dir=0
  if [ -n "$DBSYNC_TAR_URL" ]; then
    _dbsync_download "$DBSYNC_TAR_URL" || return 1
    DBSYNC_SCHEMA_DIR="${WORKDIR}/db-sync-node/schema"
  else
    case "${DBSYNC_REV:-}" in
      "" )
        echo "The value for DBSYNC_REV cannot be empty" >&2
        return 1
        ;;
      "master" | "HEAD" )
        export DBSYNC_REV="master"
        ;;
    esac

    if [ -n "${BIN_DIR:-}" ] && is_usable_binary "${BIN_DIR}/cardano-db-sync"; then
      dbsync_from_bin_dir=1
    fi
    _dbsync_build "$dbsync_from_bin_dir" || return 1

    if is_truthy "${HAS_SMASH:-}"; then
      # Decide whether to use the override after the db-sync build finishes.
      if [ -n "${BIN_DIR:-}" ] && is_usable_binary "${BIN_DIR}/cardano-smash-server"; then
        echo "Skipping build of 'cardano-smash-server'"
        report_existing_binary "${BIN_DIR}/cardano-smash-server" || return 1
        smash_from_bin_dir=1
      else
        (
          cd "${WORKDIR}/cardano-db-sync" || return 1
          nix build --accept-flake-config .#cardano-smash-server -o "${WORKDIR}/smash-server"
        ) || return 1
      fi
    fi

    mv "${WORKDIR}/cardano-db-sync/schema" "${WORKDIR}/db-sync-schema" || return 1
    # Save space by removing the source code.
    rm -rf "${WORKDIR}/cardano-db-sync" || return 1
    DBSYNC_SCHEMA_DIR="${WORKDIR}/db-sync-schema"
  fi

  if [ "$dbsync_from_bin_dir" -eq 0 ] && [ ! -e "${WORKDIR}/db-sync-node/bin/cardano-db-sync" ]; then
    echo "The 'cardano-db-sync' binary was not found" >&2
    return 1
  fi
  if is_truthy "${HAS_SMASH:-}" && [ "$smash_from_bin_dir" -eq 0 ] \
      && [ ! -e "${WORKDIR}/smash-server/bin/cardano-smash-server" ]; then
    echo "The 'cardano-smash-server' binary was not found" >&2
    return 1
  fi

  # The caller already put BIN_DIR on PATH_PREPEND, ahead of the prepared binaries.
  if [ "$dbsync_from_bin_dir" -eq 0 ]; then
    bin_dir="$(readlink -f "${WORKDIR}/db-sync-node/bin")" || return 1
    PATH_PREPEND="${PATH_PREPEND:+"${PATH_PREPEND}:"}${bin_dir}"
  fi
  if [ "$smash_from_bin_dir" -eq 0 ] && [ -e "${WORKDIR}/smash-server/bin/cardano-smash-server" ]; then
    bin_dir="$(readlink -f "${WORKDIR}/smash-server/bin")" || return 1
    PATH_PREPEND="${PATH_PREPEND:+"${PATH_PREPEND}:"}${bin_dir}"
  fi
  export PATH_PREPEND DBSYNC_SCHEMA_DIR

  # Remove migration files that create indexes.
  if [ -n "${DBSYNC_SKIP_INDEXES:-}" ]; then
    chmod -R u+w "$DBSYNC_SCHEMA_DIR" || return 1
    rm -f "$DBSYNC_SCHEMA_DIR"/migration-4-000* || return 1
  fi
}

_setup_postgres_user() {
  # In containers the runner runs as root, but PostgreSQL requires an unprivileged user.
  if ! id -u postgres >/dev/null 2>&1; then
    useradd -M -U postgres || return 1
  fi

  mkdir -p "$WORKDIR/postgres" || return 1
  chown postgres: "$WORKDIR/postgres" || return 1
}

_dbsync_start_postgres_nix() {
  if [ "$UID" -eq 0 ]; then
    _setup_postgres_user || return 1
    nix develop --accept-flake-config .#postgres -i -k PGHOST -k PGPORT -k PGUSER -k PG_INITDB_LOCALE -c \
      "$(type -P setpriv)" --reuid=postgres --regid="$(id -g postgres)" --init-groups \
      "$REPODIR/scripts/postgres-start.sh" "$WORKDIR/postgres" -k
  else
    ./scripts/postgres-start-nix.sh "$WORKDIR/postgres" -k
  fi
}

_dbsync_start_postgres_system() {
  if ! type -P initdb postgres psql >/dev/null; then
    echo "PostgreSQL server and client tools (initdb, postgres, psql) must be on PATH when Nix is unavailable." >&2
    return 1
  fi

  if [ "$UID" -eq 0 ]; then
    _setup_postgres_user || return 1
    runuser -u postgres -- env "PATH=$PATH" ./scripts/postgres-start.sh "$WORKDIR/postgres" -k
  else
    ./scripts/postgres-start.sh "$WORKDIR/postgres" -k
  fi
}

# Export the connection settings for the runner and start its PostgreSQL instance.
start_postgres() {
  : "${WORKDIR:?"WORKDIR must be set to a writable directory"}"
  : "${REPODIR:?"REPODIR must be set to the root of the cardano-node-tests repository"}"
  export PGHOST=localhost PGUSER=postgres
  if [ -n "${BOOTSTRAP_DIR:-}" ]; then
    export PGPORT="${PGPORT:-5432}"
    unset PGHOSTADDR PGSERVICE
  else
    export PGPORT=5432
  fi

  (
    cd "$REPODIR" || return 1
    # Close the inherited lock FD so PostgreSQL cannot keep the lock held.
    if [ -n "${lock_fd:-}" ]; then
      exec {lock_fd}>&-
    fi
    # Look for the executable: the regression runner defines a fallback nix function.
    if type -P nix >/dev/null; then
      _dbsync_start_postgres_nix
    else
      _dbsync_start_postgres_system
    fi
  )
}
