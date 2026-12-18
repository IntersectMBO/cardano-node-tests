#!/usr/bin/env bash
# shellcheck shell=bash disable=SC2317

REPODIR="$(cd "$(dirname "$0")/.." && pwd)" || { echo "Cannot determine repo dir, exiting." >&2; exit 1; }
readonly REPODIR

# Keep the Nix base environment when available, but allow a host-tools run.
use_nix=false
if type -P nix >/dev/null; then
  use_nix=true
  if [ "${_REGRESSION_NIX_BASE:-}" != 1 ]; then
    cd "$REPODIR" || exit 1
    _REGRESSION_NIX_BASE=1 exec nix develop --accept-flake-config .#base \
      -c bash "$REPODIR/runner/regression.sh" "$@"
  fi
fi
unset _REGRESSION_NIX_BASE

set -Eeuo pipefail

# shellcheck disable=SC2016
_err_string='echo "Error at line $LINENO"'
# shellcheck disable=SC2064
trap "$_err_string" ERR

cd "$REPODIR"

if "$use_nix"; then
  nix --version
else
  echo "Nix not found on PATH; using host tools."

  # Source build helpers can keep calling nix; they only reach it if a
  # required binary has not been supplied.
  nix() {
    echo "Error: 'nix $1' was requested, but Nix is not on PATH." >&2
    echo "Install Nix or supply prebuilt binaries via .bin, NODE_TAR_URL or DBSYNC_TAR_URL." >&2
    return 127
  }
fi

testenv_command=(bash -c)
if "$use_nix"; then
  testenv_command=(nix develop --accept-flake-config .#testenv --command bash -c)
fi

df -h .
retval=0

export WORKDIR="$REPODIR/run_workdir"

# Usable executables in `.bin` take priority and their builds are skipped,
# except that NODE_TAR_URL disallows .bin overrides for cardano-node,
# cardano-cli, cardano-submit-api and bech32. For db-sync, the repo or release
# tarball is still needed for the schema files.
# Bin dirs are appended to PATH_PREPEND in setup order. Release tarballs can
# contain several executables, so set up CLI overrides first and db-sync last.
BIN_DIR="${REPODIR}/.bin"
readonly BIN_DIR
export PATH_PREPEND="$BIN_DIR"

# shellcheck disable=SC1091
. scripts/common.sh

if is_venv_active; then
  echo "This script should be run outside of any virtual environment." >&2
  exit 1
fi

# `run_tests.sh` runs the same check, but only after the whole dependency setup,
# so a typo would be reported ~an hour later. Exit code 3 matches the one used
# there.
assert_deselect_file || exit 3

# Validate before stopping clusters or clearing artifacts.
MONITOR_INTERVAL="${MONITOR_INTERVAL:-60}"
if ! [[ "$MONITOR_INTERVAL" =~ ^[1-9][0-9]*$ ]]; then
  echo "MONITOR_INTERVAL must be a positive integer number of seconds." >&2
  exit 3
fi

# Categorize `.bin` entries. Usable executables take priority on PATH. Entries
# that PATH lookup cannot use (no exec bit, directories, dangling symlinks)
# are merely ignored. An executable regular file that is not a usable binary
# (e.g. an empty file) would still shadow the built binaries on PATH, so it is
# a fatal error.
_bin_usable=()
_bin_ignored=()
_bin_dangerous=()
for _f in "$BIN_DIR"/*; do
  { [ -e "$_f" ] || [ -L "$_f" ]; } || continue  # skip unmatched glob
  if is_usable_binary "$_f"; then
    _bin_usable+=("${_f##*/}")
  elif [ -f "$_f" ] && [ -x "$_f" ]; then
    _bin_dangerous+=("${_f##*/}")
  else
    _bin_ignored+=("${_f##*/}")
  fi
done
if [ "${#_bin_dangerous[@]}" -gt 0 ]; then
  {
    echo "Error: executable but unusable entries in ${BIN_DIR} would shadow the built binaries on PATH:"
    printf '%s\n' "${_bin_dangerous[@]}"
  } >&2
  exit 1
fi
if [ -n "${NODE_TAR_URL:-}" ]; then
  for _exe in cardano-node cardano-cli cardano-submit-api bech32; do
    if is_usable_binary "$BIN_DIR/$_exe"; then
      echo "Error: NODE_TAR_URL cannot be used with '$BIN_DIR/$_exe'. Move it out of .bin or unset NODE_TAR_URL." >&2
      exit 1
    fi
  done
  unset _exe
fi
if [ "${#_bin_usable[@]}" -gt 0 ]; then
  echo
  echo "WARNING: using following binaries from ${BIN_DIR}:"
  printf '%s\n' "${_bin_usable[@]}"
  echo
fi
if [ "${#_bin_ignored[@]}" -gt 0 ]; then
  echo "WARNING: ignoring unusable entries in ${BIN_DIR} (not an executable regular file; invisible to PATH lookup):"
  printf '%s\n' "${_bin_ignored[@]}"
  echo
fi
unset _bin_usable _bin_ignored _bin_dangerous _f

if ! "$use_nix"; then
  assert_cmds_available curl jq python3 uv xz || exit 3
fi

# Refuse to start if another testrun is already using this workdir.
# `lock_fd` is set so background processes (e.g. monitor_system) can drop the
# inherited lock FD and not keep the lock alive if they outlive this script.
acquire_workdir_lock "$WORKDIR" lock_fd || exit 1

# shellcheck disable=SC1091
. runner/stop_cluster_instances.sh
# shellcheck disable=SC1091
. runner/source_dbsync.sh

# Stop services left over from an interrupted run before removing their state.
stop_instances "$WORKDIR"
stop_postgres || exit 1

# create clean workdir
rm -rf "${WORKDIR:?}"
mkdir -p "$WORKDIR"

if [ -n "${TESTRUN_NAME:-}" ]; then
  printf '%s\n' "$TESTRUN_NAME" > "$WORKDIR/testrun_name.txt"
fi

export PYTHONPYCACHEPREFIX="${WORKDIR}/__pycache__"

export TMPDIR="$WORKDIR/tmp"
mkdir -p "$TMPDIR"

export ARTIFACTS_DIR="${WORKDIR}/artifacts"
export COVERAGE_DIR="${WORKDIR}/cli_coverage"
export REPORTS_DIR="${WORKDIR}/reports"
# Create the dirs upfront so that consumers like `grep_errors.sh` don't fail
# (and mask the real exit code) when a setup error prevents the testrun from
# ever starting.
mkdir -p "$ARTIFACTS_DIR" "$COVERAGE_DIR" "$REPORTS_DIR"

export SCHEDULING_LOG="${WORKDIR}/scheduling.log"
: > "$SCHEDULING_LOG"

MARKEXPR="${MARKEXPR:-}"
if [ "$MARKEXPR" = "all" ]; then
  unset MARKEXPR
elif [ "$MARKEXPR" = "conway only" ]; then
  unset MARKEXPR
  export TESTS_DIR="cardano_node_tests/tests/tests_conway"
elif [ "$MARKEXPR" = "dbsync config" ]; then
  export CLUSTERS_COUNT=1
  export MARKEXPR="(dbsync and smoke) or dbsync_config"
fi

if [ -n "${CLUSTERS_COUNT:-}" ]; then
  export CLUSTERS_COUNT
fi

if [ "${CI_CLUSTER_ERA:-}" = "conway 10" ]; then
  export PROTOCOL_VERSION=10
elif [ "${CI_CLUSTER_ERA:-}" = "dijkstra 12" ]; then
  export PROTOCOL_VERSION=12
  export COMMAND_ERA=dijkstra
fi

# Decrease the number of tests per cluster if we are using the "disk" (LMDB) UTxO backend to avoid
# having too many concurrent readers.
if [ -z "${MAX_TESTS_PER_CLUSTER:-}" ] && [[ "${UTXO_BACKEND:-}" = "disk"* ]]; then
  export MAX_TESTS_PER_CLUSTER=5
fi

if [ -n "${TESTNET_VARIANT:-}" ]; then
  export TESTNET_VARIANT
elif is_truthy "${CI_BYRON_CLUSTER:-}"; then
  export TESTNET_VARIANT="local_slow"
fi

if [ "${CI_CONSENSUS_MODE:-}" = "Genesis" ]; then
  export USE_GENESIS_MODE=true
fi

export CARDANO_NODE_SOCKET_PATH_CI="$WORKDIR/state-cluster0/bft1.socket"

# assume we run tests on testnet when `BOOTSTRAP_DIR` is set
if [ -n "${BOOTSTRAP_DIR:-}" ]; then
  # Cleanup runs from a separate artifact directory.
  case "$BOOTSTRAP_DIR" in
    /* | '~'*) ;;
    *) BOOTSTRAP_DIR="$REPODIR/$BOOTSTRAP_DIR" ;;
  esac
  export BOOTSTRAP_DIR
  export CARDANO_NODE_SOCKET_PATH_CI="$WORKDIR/state-cluster0/relay1.socket"
  export RUN_TARGET="${RUN_TARGET:-"testnets"}"
  export CLUSTERS_COUNT=1
  export PYTEST_ARTIFACTS_LINK="$WORKDIR/pytest-artifacts"
fi

echo "### Dependencies setup ###"

# setup cardano-cli (use the built-in version by default; a binary in `.bin`
# takes priority over either)
case "${CARDANO_CLI_REV:-}" in
  "" )
    ;;
  "none" )
    unset CARDANO_CLI_REV
    ;;
  * )
    if is_usable_binary "${BIN_DIR}/cardano-cli"; then
      echo "Skipping build of 'cardano-cli'"
      report_existing_binary "${BIN_DIR}/cardano-cli" || exit 1
    else
      # shellcheck disable=SC1091
      . runner/source_cardano_cli.sh
      cardano_cli_build "$CARDANO_CLI_REV"
      _cli_bins="$(cardano_cli_print_path_prepend "")"
      _cli_bins="${_cli_bins%:}"
      if [ -n "$_cli_bins" ]; then
        PATH_PREPEND="${PATH_PREPEND}:${_cli_bins}"
      fi
      export PATH_PREPEND
      unset _cli_bins
    fi
    ;;
esac

# setup cardano-node binaries from a release tarball or a source revision
# shellcheck disable=SC1091
. runner/source_cardano_node.sh
if [ -n "${NODE_TAR_URL:-}" ]; then
  _node_exes=(cardano-node cardano-submit-api bech32)
  if [ -z "${CARDANO_CLI_REV:-}" ]; then _node_exes+=(cardano-cli); fi

  if is_truthy "${ENABLE_TX_GENERATOR:-}"; then
    if is_usable_binary "$BIN_DIR/tx-generator"; then
      report_existing_binary "$BIN_DIR/tx-generator" || exit 1
    else
      _node_exes+=(tx-generator)
    fi
  fi

  _node_bins="$(cardano_bins_download "$NODE_TAR_URL" "${_node_exes[@]}")" || exit 1
  unset _node_exes
else
  case "${NODE_REV:-}" in
    "" | "none" )
      NODE_REV=master
      ;;
  esac
  cardano_bins_build_all "$NODE_REV" "${CARDANO_CLI_REV:-}" "" "$BIN_DIR"
  _node_bins="$(cardano_bins_print_path_prepend "${CARDANO_CLI_REV:-}" "" "$BIN_DIR")"
  _node_bins="${_node_bins%:}"
fi
if [ -n "$_node_bins" ]; then
  PATH_PREPEND="${PATH_PREPEND}:${_node_bins}"
fi
export PATH_PREPEND
unset _node_bins

# setup the standalone tx tools (each disabled by default); every tool lives on
# its own cardano-node ref, so each is built from its own revision.
# Table fields: <tool name>:<enable var>:<revision var>:<default revision>.
# Git refs cannot contain ":", so it is safe as the field separator.
# The names of the enabled tools are recorded in ENABLED_TX_TOOLS, so that the
# testrun step doesn't need to repeat the list of enable variables. The list is
# space-separated, so tool names must not contain whitespace; this is enforced
# below.
# shellcheck disable=SC1091
. runner/source_tx_tool.sh
_tx_tools=(
  "tx-centrifuge:ENABLE_TX_CENTRIFUGE:TX_CENTRIFUGE_REV:bench/leios-11.0.1"
  "tx-firehose:ENABLE_TX_FIREHOSE:TX_FIREHOSE_REV:leios-main"
)
export ENABLED_TX_TOOLS=""
for _tx_tool_spec in "${_tx_tools[@]}"; do
  IFS=":" read -r _tx_tool _tx_enable_var _tx_rev_var _tx_rev_default <<< "$_tx_tool_spec"
  case "$_tx_tool" in
    *[[:space:]]* )
      echo "Tool name '${_tx_tool}' contains whitespace, cannot be recorded in ENABLED_TX_TOOLS." >&2
      exit 1
      ;;
  esac
  is_truthy "${!_tx_enable_var:-}" || continue
  ENABLED_TX_TOOLS="${ENABLED_TX_TOOLS:+"${ENABLED_TX_TOOLS} "}${_tx_tool}"
  if is_usable_binary "${BIN_DIR}/${_tx_tool}"; then
    echo "Skipping build of '${_tx_tool}'"
    report_existing_binary "${BIN_DIR}/${_tx_tool}" || exit 1
    continue
  fi
  # Use the no-colon default so an explicitly empty revision is reported as an
  # error instead of being silently replaced by the default.
  tx_tool_build "$_tx_tool" "${!_tx_rev_var-$_tx_rev_default}"
  _tx_bins="$(tx_tool_print_path_prepend "$_tx_tool")"
  if [ -n "$_tx_bins" ]; then
    PATH_PREPEND="${PATH_PREPEND}:${_tx_bins}"
  fi
  export PATH_PREPEND
  unset _tx_bins
done
unset _tx_tools _tx_tool_spec _tx_tool _tx_enable_var _tx_rev_var _tx_rev_default

# setup dbsync (disabled by default); placed after the node/cli setup so its
# bin dirs come after theirs in PATH_PREPEND
case "${DBSYNC_REV:-}" in
  "" )
    ;;
  "none" )
    unset DBSYNC_REV
    ;;
  * )
    export TEST_THREADS="${TEST_THREADS:-15}" CLUSTERS_COUNT="${CLUSTERS_COUNT:-4}"
    dbsync_setup
    ;;
esac

# optimize nix store if running in GitHub Actions
if "$use_nix" && [ -n "${GITHUB_ACTIONS:-}" ]; then
  nix store gc || :
fi

echo "### Cleanup setup ###"

_cleanup() {
  # stop all running cluster instances
  stop_instances "$WORKDIR"

  if [ -n "${BOOTSTRAP_DIR:-}" ] && [ -n "${DBSYNC_SCHEMA_DIR:-}" ]; then
    stop_postgres --discard || :
  else
    stop_postgres || :
  fi
}

testnet_cleanup_started=false
_cleanup_testnet() {
  if [ -z "${BOOTSTRAP_DIR:-}" ] || "$testnet_cleanup_started"; then
    return 0
  fi
  if [ ! -S "$CARDANO_NODE_SOCKET_PATH_CI" ] &&
     [ ! -f "${CARDANO_NODE_SOCKET_PATH_CI%/*}/addrs_data.pickle" ]; then
    return 0
  fi

  local pytest_current
  if [ ! -d "$PYTEST_ARTIFACTS_LINK" ] ||
     ! pytest_current="$(readlink -e "$PYTEST_ARTIFACTS_LINK")"; then
    echo "Cannot find the current pytest artifacts for testnet cleanup." >&2
    return 1
  fi

  testnet_cleanup_started=true
  echo "::group::Testnet cleanup"
  printf "start: %(%H:%M:%S)T\n" -1

  local status=0
  # shellcheck disable=SC2016
  PYTEST_ARTIFACTS="$pytest_current" "${testenv_command[@]}" '
    set -euo pipefail
    . runner/setup_venv.sh
    export PATH="$PATH_PREPEND":"$PATH"
    export CARDANO_NODE_SOCKET_PATH="$CARDANO_NODE_SOCKET_PATH_CI"
    cleanup_dir="$(mktemp -d "${PYTEST_ARTIFACTS%/*}/cleanup-${PYTEST_ARTIFACTS##*/}-XXXXXXXX")"
    cd "$cleanup_dir"
    testnet-cleanup -a "$PYTEST_ARTIFACTS"
  ' || status="$?"

  echo "::endgroup::"
  if [ "$status" -ne 0 ]; then
    echo "Testnet cleanup failed (exit code: $status)." >&2
  fi
  return "$status"
}

# shellcheck disable=SC2329
_cancel_run() {
  local exit_code="$1"
  # Redefine the ERR trap to avoid interfering with cleanup
  # shellcheck disable=SC2064
  trap "$_err_string" ERR
  # Ignore further interrupts during cleanup
  trap '' SIGINT SIGTERM

  echo "::endgroup::" # end group for the group that was interrupted
  if [ "$exit_code" -eq 130 ]; then
    _cleanup_testnet || :
  fi
  collect_cluster_logs "$WORKDIR" "$ARTIFACTS_DIR"
  _cleanup || :
  ./runner/save_artifacts.sh "$ARTIFACTS_DIR" "$WORKDIR" || :
  exit "$exit_code"
}
# cleanup on cancellation
trap '_cancel_run 130' SIGINT
trap '_cancel_run 143' SIGTERM

# shellcheck disable=SC2329
_last_cleanup() {
  # Redefine the ERR trap to avoid interfering with cleanup
  # shellcheck disable=SC2064
  trap "$_err_string" ERR
  # Ignore further interrupts during cleanup
  trap '' SIGINT

  _cleanup

  trap - SIGINT
}
# last cleanup on error
# shellcheck disable=SC2064
trap "${_err_string}; _last_cleanup" ERR

if [ -n "${DBSYNC_REV:-}" ] || { [ -n "${BOOTSTRAP_DIR:-}" ] && [ -n "${DBSYNC_SCHEMA_DIR:-}" ]; }; then
  start_postgres
fi

echo "::endgroup::"  # end group for "Script setup"

echo "::group::Test environment setup"
printf "start: %(%H:%M:%S)T\n" -1

# Function to monitor host/node resources at the configured sampling interval.
monitor_system() {
  # Drop the inherited workdir lock FD so this background subshell does not
  # keep the lock held if it outlives the parent script.
  if [ -n "${lock_fd:-}" ]; then
    exec {lock_fd}>&-
  fi

  monitor_log="${WORKDIR}/monitor.log"
  : > "$monitor_log"

  set +e  # don't exit on error in this monitoring loop, just log the error and keep going
  trap - ERR EXIT SIGINT # reset traps in this subshell so they don't interfere with the main script's traps

  # shellcheck disable=SC1091
  . runner/monitor_resources.sh

  while true; do
    {
      echo "===== $(date) ====="
      echo "--- CPU ---"
      top -b -n1 | head -5
      echo "--- MEM ---"
      free -h
      echo "--- DISK ---"
      df -h .
      monitor_node_resources "$WORKDIR"
      echo
    } >> "$monitor_log" 2>&1

    sleep "$MONITOR_INTERVAL"
  done
}

# start monitor in background
monitor_system &
mon_pid=$!

# Kill the sleep child first via pkill -P; otherwise the bash subshell stays blocked
# in the foreground sleep and SIGTERM is only handled after sleep returns.
# shellcheck disable=SC2329
kill_monitor() {
  if [ -n "${mon_pid:-}" ]; then
    echo "Stopping monitor with PID $mon_pid"
    pkill -P "$mon_pid" 2>/dev/null || true
    kill_and_wait "$mon_pid" || true
    unset mon_pid
  fi
}

# ensure cleanup on ANY exit (success, error, Ctrl-C, set -e, etc.).
trap 'kill_monitor' EXIT

# Run in the foreground so pytest inherits stdin and receives terminal Ctrl+C.

# shellcheck disable=SC2016
"${testenv_command[@]}" '
  set -euo pipefail
  trap "exit 130" SIGINT
  trap "exit 143" SIGTERM
  echo "::endgroup::"  # end group for "Test environment setup"

  echo "::group::Python venv setup"
  printf "start: %(%H:%M:%S)T\n" -1
  . runner/setup_venv.sh clean
  echo "::endgroup::"  # end group for "Python venv setup"

  echo "::group::🧪 Testrun"
  printf "start: %(%H:%M:%S)T\n" -1
  df -h .
  export PATH="$PATH_PREPEND":"$PATH"
  export CARDANO_NODE_SOCKET_PATH="$CARDANO_NODE_SOCKET_PATH_CI"

  # Source the helpers explicitly rather than relying on setup_venv.sh doing
  # it transitively.
  . scripts/common.sh

  # Re-verify that all required binaries are available on the final PATH.
  # Entries in `.bin` are user-managed and could have changed since the
  # setup-time checks. Exit code 3 distinguishes this setup failure from
  # pytest'\''s "some tests failed" (1).
  _req_cmds=( cardano-node cardano-cli cardano-submit-api bech32 )
  if is_truthy "${ENABLE_TX_GENERATOR:-}"; then _req_cmds+=( tx-generator ); fi
  if [ -n "${DBSYNC_REV:-}" ]; then _req_cmds+=( cardano-db-sync ); fi
  if is_truthy "${HAS_SMASH:-}"; then _req_cmds+=( cardano-smash-server ); fi
  # Word splitting is intended, ENABLED_TX_TOOLS is a space-separated list.
  # shellcheck disable=SC2206
  if [ -n "${ENABLED_TX_TOOLS:-}" ]; then _req_cmds+=( ${ENABLED_TX_TOOLS} ); fi
  assert_cmds_available "${_req_cmds[@]}" || exit 3

  # Leave the public-testnet relay running for the sweep after pytest exits.
  if [ -n "${BOOTSTRAP_DIR:-}" ]; then
    export KEEP_CLUSTERS_RUNNING=1
  fi

  retval=0
  pytest_stamp="$(mktemp)" || exit 3
  cancel_pytest() {
    trap "" SIGINT SIGTERM
    collect_pytest_artifacts "$ARTIFACTS_DIR" "$pytest_stamp" || :
    exit "$1"
  }
  trap "cancel_pytest 130" SIGINT
  trap "cancel_pytest 143" SIGTERM
  ./runner/run_tests.sh "${RUN_TARGET:-"tests"}" || retval="$?"
  df -h .
  echo "::endgroup::"  # end group for "Testrun"

  echo "::group::Collect artifacts & teardown cluster"
  printf "start: %(%H:%M:%S)T\n" -1
  collect_pytest_artifacts "$ARTIFACTS_DIR" "$pytest_stamp"
  trap "exit 130" SIGINT
  trap "exit 143" SIGTERM
  ./runner/cli_coverage.sh "$COVERAGE_DIR" "${WORKDIR}/cli_coverage.json" || :
  ./runner/reqs_coverage.sh "$ARTIFACTS_DIR" "${WORKDIR}/requirements_coverage.json" || :
  ./runner/report_stats.sh "$REPORTS_DIR" "$retval" "${WORKDIR}/cli_coverage.json" || :
  exit "$retval"
' || retval="$?"

# Sweep while the relay is still running, even if pytest failed or timed out.
# Ignore Ctrl+C during the sweep as in the interrupt handler.
trap '' SIGINT
_cleanup_testnet || {
  cleanup_status="$?"
  if [ "$retval" -eq 0 ]; then
    retval="$cleanup_status"
  fi
}
trap '_cancel_run 130' SIGINT

# grep testing artifacts for errors
./runner/grep_errors.sh "$ARTIFACTS_DIR" "${WORKDIR}/errors_all.log"

# Don't stop cluster instances just yet if KEEP_CLUSTERS_RUNNING is set to 1.
# After any key is pressed, resume this script and stop all running cluster instances.
if is_truthy "${KEEP_CLUSTERS_RUNNING:-}"; then
  echo
  echo "KEEP_CLUSTERS_RUNNING is set, leaving clusters running until any key is pressed."
  echo "Press any key to continue..."
  read -r || :
fi

_last_cleanup

# Prepare artifacts

# Move reports to workdir
if [ -e "${REPORTS_DIR}/testrun-report.html" ]; then
  mv "${REPORTS_DIR}"/testrun-report.* "$WORKDIR/"
fi

# Create results archive
./runner/create_results.sh "$REPORTS_DIR" "$WORKDIR" || :

# Save testing artifacts
./runner/save_artifacts.sh "$ARTIFACTS_DIR" "$WORKDIR" || :

kill_monitor

if [ "$retval" -eq 0 ]; then
  echo "### Testrun PASSED (exit code: $retval) ###"
else
  echo "### Testrun FAILED (exit code: $retval) ###"
fi

exit "$retval"
