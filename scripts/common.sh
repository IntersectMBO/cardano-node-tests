#!/usr/bin/env bash

is_truthy() {
  local val="${1:-}"
  val=${val,,}

  case "$val" in
    1 | true | yes | y | on | enabled )
      return 0
      ;;
    *)
      return 1
      ;;
  esac
}

is_venv_active() {
  [ -n "${VIRTUAL_ENV:-}" ]
}

# Run a pytest command or runner in the foreground and append its output to a log.
# Usage: run_with_pytest_log <log_file> <command> [<args> ...]
run_with_pytest_log() {
  local log_file="${1:?Missing pytest log path}"
  shift
  local pytest_colors="${PY_COLORS:-}"
  local -a pipeline_status=(0 0)

  # Pytest sees a pipe, so use the original stdout for its automatic color choice.
  if [[ "$pytest_colors" != 0 && "$pytest_colors" != 1 && -t 1 &&
        -z "${NO_COLOR:-}" && "${TERM:-}" != dumb ]]; then
    pytest_colors=1
  fi

  # Let signals reach pytest while tee drains its final output.
  PY_COLORS="$pytest_colors" PYTHONUNBUFFERED=1 "$@" 2>&1 | (
    trap '' SIGTERM
    exec tee --ignore-interrupts --append -- "$log_file"
  ) || pipeline_status=("${PIPESTATUS[@]}")

  if [ "${pipeline_status[0]}" -ne 0 ]; then
    return "${pipeline_status[0]}"
  fi
  if [ "${pipeline_status[1]}" -ne 0 ]; then
    # Distinguish a logging error from pytest's test failure status (1).
    return 3
  fi
}

# Copy the artifacts for the current pytest invocation and remove its timestamp file.
collect_pytest_artifacts() {
  local destination="${1:?Missing artifacts directory}"
  local pytest_stamp="${2:?Missing pytest timestamp file}"
  ./runner/copy_artifacts.sh "$destination" "$pytest_stamp" || :
  rm -f "$pytest_stamp"
}

# Save logs from active clusters when pytest did not take a cluster snapshot.
collect_cluster_logs() {
  local workdir="${1:?Missing workdir}" logs_dir="${2:?Missing artifacts directory}/cluster_logs"
  local state_dir log_file destination
  local -a logs

  for state_dir in "$workdir"/state-cluster*; do
    [ -d "$state_dir" ] || continue
    logs=()
    for log_file in "$state_dir"/*.{stdout,stderr,log} "$state_dir"/*.{stdout,stderr,log}.[0-9]*; do
      if [ -f "$log_file" ]; then
        logs+=("$log_file")
      fi
    done
    [ "${#logs[@]}" -ne 0 ] || continue

    destination="$logs_dir/${state_dir##*/}"
    mkdir -p "$destination" || continue
    cp -- "${logs[@]}" "$destination/" || :
  done
}

# Check that the given path is a usable executable: a regular non-empty file
# (or a symlink to one) with the executable bit set. Rules out directories,
# dangling symlinks, empty files and symlinks to directories (e.g. a
# `nix build -o` result pointing to a store output dir).
is_usable_binary() {
  local bin="${1:?Missing binary path}"
  [ -f "$bin" ] && [ -s "$bin" ] && [ -x "$bin" ]
}

# Report that an existing binary (given as an absolute path, typically in the
# `.bin` dir) will be used instead of a built one, and log its version
# (best effort) for traceability.
# Fails when the binary cannot run at all (e.g. wrong architecture, missing
# dynamic libraries, or crashing on startup), because such a binary would
# still shadow working ones on PATH.
report_existing_binary() {
  local bin="${1:?Missing binary path}"
  local rc=0 ver
  echo "Using existing binary '$bin'"
  # Probe from `/` so a binary that writes state files to its cwd on startup
  # cannot pollute the caller's working directory.
  ver="$(cd / && timeout -k 5 10 "$bin" --version </dev/null 2>&1)" || rc="$?"
  ver="${ver%%$'\n'*}"
  # 124 is a `--version` timeout and 137 its SIGKILL escalation (both
  # tolerated, same as a binary that doesn't support `--version`); other
  # 125+ statuses mean the binary could not run (126/127) or died from
  # a signal (128+N), or `timeout` itself failed (125).
  if [ "$rc" -ge 125 ] && [ "$rc" -ne 137 ]; then
    echo "Error: '$bin' is not runnable (exit status ${rc}): ${ver:-no output}" >&2
    return 1
  fi
  if [ "$rc" -eq 124 ] || [ "$rc" -eq 137 ]; then
    ver="unknown ('--version' timed out)"
  elif [ "$rc" -ne 0 ]; then
    ver="unknown ('--version' exited ${rc}: ${ver:-no output})"
  fi
  echo "  version: ${ver:-unknown}"
}

# Assert that all given commands are available on PATH and resolve to usable
# binaries.
# Usage: assert_cmds_available <command> [<command> ...]
assert_cmds_available() {
  local cmd bin found_all=1
  for cmd in "$@"; do
    if ! bin="$(command -v "$cmd")"; then
      echo "Error: required command '$cmd' not found on PATH." >&2
      found_all=0
    elif ! is_usable_binary "$bin"; then
      echo "Error: required command '$cmd' resolves to unusable '$bin'." >&2
      found_all=0
    fi
  done
  [ "$found_all" -eq 1 ]
}

# Assert that `DESELECT_FROM_FILE`, if set to a non-empty value, points to an
# existing file. An unset or empty value means "deselect nothing" and is not an
# error, so only a typo can make this fail.
assert_deselect_file() {
  [ -n "${DESELECT_FROM_FILE:-}" ] || return 0
  if [ ! -f "$DESELECT_FROM_FILE" ]; then
    echo "Error: deselect file '$DESELECT_FROM_FILE' not found." >&2
    echo "Use 'DESELECT_FROM_FILE=' to run without deselecting any tests." >&2
    return 1
  fi
}

# Acquire an exclusive, non-blocking lock tied to the given workdir to prevent
# concurrent testruns from clobbering each other's workdir. The lock is held
# for the lifetime of the calling shell; it is released automatically on exit.
# The lock file lives next to the workdir so that wiping the workdir does not
# drop the lock.
# If <fd_var_name> is given, the lock FD number is written into a variable of
# that name in the caller's scope. Long-lived background processes spawned by
# the caller can then close the inherited FD (e.g. `exec {LOCK_FD}>&-`) so the
# lock is released even if they outlive the parent shell.
# Usage: acquire_workdir_lock <workdir> [<fd_var_name>]
acquire_workdir_lock() {
  local workdir="${1:?acquire_workdir_lock requires a workdir argument}"
  # Internal local is prefixed with `_aw_` to avoid shadowing the caller's
  # output variable, which is passed by name.
  local _aw_out_var="${2:-}"
  local lockfile="${workdir}.lock"
  local lockfd

  if ! command -v flock >/dev/null 2>&1; then
    echo "Error: 'flock' is required for testrun locking but was not found." >&2
    return 1
  fi

  # Open lock file in the current shell so the lock outlives this function.
  if ! exec {lockfd}>"$lockfile"; then
    echo "Error: failed to open lock file '$lockfile' for writing." >&2
    return 1
  fi

  if ! flock -n "$lockfd"; then
    echo "Error: another testrun appears to be in progress." >&2
    echo "Lock '$lockfile' is held by another process; refusing to start a new testrun." >&2
    echo "If no testrun is running, simply retry (the lock is released automatically when the holding process exits)." >&2
    exec {lockfd}>&-
    return 1
  fi

  if [ -n "$_aw_out_var" ]; then
    printf -v "$_aw_out_var" '%s' "$lockfd"
  fi
}

# Namespace inode numbers can repeat across boots or hosts.
postgres_pid_namespace() {
  local boot_id pid_namespace
  IFS= read -r boot_id < /proc/sys/kernel/random/boot_id || return 1
  pid_namespace="$(readlink /proc/self/ns/pid)" || return 1
  printf '%s %s\n' "$boot_id" "$pid_namespace"
}

# A missing or reused PID only tells us it is safe to clean up in the
# namespace where PostgreSQL started.
check_postgres_pid_namespace() {
  local pg_dir="$1" current_namespace saved_namespace
  [ -f "$pg_dir/data/postmaster.pid" ] || return 0

  if ! current_namespace="$(postgres_pid_namespace)" ||
      ! saved_namespace="$(cat "$pg_dir/pid-namespace" 2>/dev/null)" ||
      [ "$current_namespace" != "$saved_namespace" ]; then
    echo "Error: cannot verify the PID namespace for PostgreSQL in '$pg_dir/data'." >&2
    echo "Stop PostgreSQL in its original environment before retrying." >&2
    return 1
  fi
}

# Stop only a server whose PID namespace, postmaster PID and command line match.
stop_postgres_instance() {
  local pg_dir data_dir pid_file pid cmdline
  pg_dir="$(readlink -m "$1")" || return 1
  data_dir="$pg_dir/data"
  pid_file="$data_dir/postmaster.pid"
  [ -f "$pid_file" ] || return 0
  check_postgres_pid_namespace "$pg_dir" || return 1

  if ! IFS= read -r pid < "$pid_file" || [[ ! "$pid" =~ ^[1-9][0-9]*$ ]]; then
    echo "Error: could not read a valid PostgreSQL PID from '$pid_file'." >&2
    return 1
  fi
  if ! cmdline="$(ps -ww -o args= -p "$pid")"; then
    kill -0 "$pid" 2>/dev/null || return 0
    echo "Error: could not inspect process $pid from '$pid_file'." >&2
    return 1
  fi
  case "${cmdline%% *}" in
    postgres|*/postgres) ;;
    *) return 0 ;; # The PID was reused by another process.
  esac
  case "${cmdline#* }" in
    "-D $data_dir"|"-D $data_dir -k $pg_dir") ;;
    *)
      echo "Error: PostgreSQL PID $pid does not match '$data_dir'; refusing to stop it." >&2
      return 1
      ;;
  esac

  echo "Stopping PostgreSQL in '$data_dir'"
  # PostgreSQL treats SIGINT as a fast, clean shutdown.
  kill -INT "$pid" || return 1
  for _ in {1..10}; do
    if [ ! -f "$pid_file" ] || ! kill -0 "$pid" 2>/dev/null; then
      return 0
    fi
    sleep 1
  done
  echo "Error: PostgreSQL PID $pid did not stop; leaving '$data_dir' intact." >&2
  return 1
}

# Verify that VIRTUAL_ENV is activated and points to .venv inside the given top dir.
# Compares canonicalized paths to tolerate symlinks and trailing slashes.
# Usage: assert_correct_venv <top_dir>
assert_correct_venv() {
  local top_dir="$1"
  local expected actual
  if ! is_venv_active; then
    echo "Error: no virtual env is activated; expected '$top_dir/.venv'." >&2
    return 1
  fi
  expected="$(readlink -f -- "$top_dir/.venv" 2>/dev/null || echo "$top_dir/.venv")"
  actual="$(readlink -f -- "$VIRTUAL_ENV" 2>/dev/null || echo "$VIRTUAL_ENV")"
  if [ "$actual" != "$expected" ]; then
    echo "Error: wrong virtual env activated: VIRTUAL_ENV='$VIRTUAL_ENV', expected '$top_dir/.venv'." >&2
    return 1
  fi
}

filter_out_nix(){
  if [[ :"${PYTHONPATH:-}": == */nix/store/* ]]; then
    # Filter out nix python packages from PYTHONPATH.
    # This avoids conflicts between nix-installed packages and python virtual environment packages.
    PYTHONPATH="$(echo "${PYTHONPATH:-}" | tr ":" "\n" | grep -v "/nix/store/.*/site-packages" | tr "\n" ":" | sed 's/:*$//' || :)"
  fi
  if [ -n "${PYTHONPATH:-}" ]; then
    export PYTHONPATH
  else
    unset PYTHONPATH
  fi
}

sync_test_venv() {
  local glibc_version
  local -a extras=(--extra n2n-submit --extra create-script-context)
  # uv selects the manylinux or musllinux wheel. Older glibc cannot use either.
  if glibc_version="$(getconf GNU_LIBC_VERSION 2>/dev/null)" &&
     [[ "$glibc_version" =~ ^glibc\ ([0-9]+)\.([0-9]+)$ ]]; then
    if (( BASH_REMATCH[1] < 2 || ( BASH_REMATCH[1] == 2 && BASH_REMATCH[2] < 28 ) )); then
      extras=()
    elif [ "$(uname -m)" = aarch64 ]; then
      # create-script-context 0.1.0 has an ARM64 musllinux wheel but no ARM64 manylinux wheel.
      extras=(--extra n2n-submit)
    fi
  fi
  uv sync "$@" "${extras[@]}"
}

get_node_version() {
  local version _
  read -r _ version _ < <(cardano-node --version 2>/dev/null)
  [ -n "$version" ] || return 1
  printf '%s\n' "$version"
}

version_parse() {
  # Limitation: minor and patch must be < 1000, else they overflow into the next field.
  local v="${1:?"Missing version"}"
  local major minor patch
  IFS=. read -r major minor patch <<< "$v"
  major="${major%%[!0-9]*}"
  minor="${minor%%[!0-9]*}"
  patch="${patch%%[!0-9]*}"
  printf '%d\n' "$((10#${major:-0} * 1000000 + 10#${minor:-0} * 1000 + 10#${patch:-0}))"
}

# Send SIGTERM, wait up to 5s for exit, escalate to SIGKILL if still alive.
# Returns 0 if the process is gone, 1 if it survived even SIGKILL.
# Note: `wait` only reaps direct children of the calling shell; for non-children
# the function still returns correctly but cannot harvest the zombie.
kill_and_wait() {
  local pid="${1:?Missing PID}"
  if ! kill -0 "$pid" 2>/dev/null; then
    return 0
  fi
  if ! kill "$pid"; then
    kill -0 "$pid" 2>/dev/null || return 0
    return 1
  fi
  for _ in {1..5}; do
    kill -0 "$pid" 2>/dev/null || return 0
    sleep 1
  done
  echo "Warning: process $pid did not exit after SIGTERM, sending SIGKILL." >&2
  kill -9 "$pid" 2>/dev/null || true
  wait "$pid" 2>/dev/null || true  # reap if it's a child, ignore error if it's not
  kill -0 "$pid" 2>/dev/null && return 1
  return 0
}
