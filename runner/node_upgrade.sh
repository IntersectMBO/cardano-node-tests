#! /usr/bin/env -S nix develop --accept-flake-config .#base -c bash
# shellcheck shell=bash disable=SC2317

# controlling environment variables:
# BASE_TAR_URL - URL of a tarball with binaries for base revision
# BASE_REVISION - revision of cardano-node to upgrade from (alternative to BASE_TAR_URL)
# UPGRADE_REVISION - revision of cardano-node to upgrade to
# UPGRADE_CLI_REVISION - revision of cardano-cli to upgrade to (optional)
# BASE_PROT_VER - starting protocol version: 11 (Conway, default) or 12 (Dijkstra)
# UPGRADE_PROT_VER - target protocol version; defaults to BASE_PROT_VER (binary-only upgrade).
#   Set BASE_PROT_VER=11 and UPGRADE_PROT_VER=12 to hard-fork from Conway to Dijkstra.

set -Eeuo pipefail
# shellcheck disable=SC2016
_err_string='echo "Error at line $LINENO"'
# shellcheck disable=SC2064
trap "$_err_string" ERR

if [[ -z "${BASE_TAR_URL:-}" && -z "${BASE_REVISION:-}" ]]; then
  echo "BASE_TAR_URL or BASE_REVISION must be set"
  exit 1
fi

nix --version
df -h .

retval=0

REPODIR="$(cd "$(dirname "$0")/.." && pwd)" || { echo "Cannot determine repo dir, exiting." >&2; exit 1; }
export REPODIR
cd "$REPODIR"

./runner/node_upgrade_pytest.sh validate || exit "$?"

export WORKDIR="$REPODIR/run_workdir"

# shellcheck disable=SC1091
. scripts/common.sh

if is_venv_active; then
  echo "This script should be run outside of any virtual environment." >&2
  exit 1
fi

# Refuse to start if another testrun is already using this workdir.
acquire_workdir_lock "$WORKDIR" || exit 1

# shellcheck disable=SC1091
. runner/stop_cluster_instances.sh

_cleanup() {
  # stop all running cluster instances
  stop_instances "$WORKDIR" || :
}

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
# last cleanup on Ctrl+C or error
trap '_last_cleanup; exit 130' SIGINT
# shellcheck disable=SC2064
trap "${_err_string}; _last_cleanup" ERR

_cleanup

# create clean workdir
rm -rf "${WORKDIR:?}"
mkdir -p "$WORKDIR"

export PYTHONPYCACHEPREFIX="${WORKDIR}/__pycache__"

export TMPDIR="$WORKDIR/tmp"
mkdir -p "$TMPDIR"

export CARDANO_NODE_SOCKET_PATH_CI="$WORKDIR/state-cluster0/bft1.socket"

export ARTIFACTS_DIR="${WORKDIR}/artifacts"
mkdir -p "$ARTIFACTS_DIR"

export COVERAGE_DIR="${WORKDIR}/cli_coverage"
mkdir -p "$COVERAGE_DIR"

export SCHEDULING_LOG="${WORKDIR}/scheduling.log"
: > "$SCHEDULING_LOG"

export USE_EXTERNAL_CLUSTER=true FORBID_RESPIN=true CLUSTERS_COUNT=1 TEST_THREADS=10 NUM_POOLS="${NUM_POOLS:-4}"

# A local run has no CI run id. Give all its steps one id, so the tcache
# stores them as one testrun.
TCACHE_RUN_ID="local-$(TZ=UTC printf '%(%Y%m%dT%H%M%SZ)T' -1)-$(printf '%08x' "$SRANDOM")"
export TCACHE_RUN_ID

echo "::endgroup::"  # end group for "Script setup"

echo "::group::Nix env setup step1"
printf "start: %(%H:%M:%S)T\n" -1

# shellcheck disable=SC1091
. runner/source_cardano_node.sh

# Prepare cardano-node for the base revision.
# If BASE_TAR_URL is set, instead of using nix, download and extract binaries for base revision
# from a published tarball.
PATH_PREPEND_BASE=""
if [ -z "${BASE_TAR_URL:-}" ]; then
  if [ -z "${BASE_REVISION:-}" ]; then
    echo "Either BASE_TAR_URL or BASE_REVISION must be set"
    exit 1
  fi
  cardano_bins_build_all "$BASE_REVISION" "" "_base"
  PATH_PREPEND_BASE="$(cardano_bins_print_path_prepend "" "_base")"
fi

# Prepare cardano-node for the upgrade revision
cardano_bins_build_all "${UPGRADE_REVISION:-"master"}" "${UPGRADE_CLI_REVISION:-}" "_upgrade"
PATH_PREPEND_UPGRADE="$(cardano_bins_print_path_prepend "${UPGRADE_CLI_REVISION:-}" "_upgrade")"

# Prepare cardano-cli for the upgrade revision if UPGRADE_CLI_REVISION is set
if [ -n "${UPGRADE_CLI_REVISION:-}" ]; then
  # shellcheck disable=SC1091
  . runner/source_cardano_cli.sh
  cardano_cli_build "$UPGRADE_CLI_REVISION" "_upgrade"
  PATH_PREPEND_UPGRADE="$(cardano_cli_print_path_prepend "_upgrade")${PATH_PREPEND_UPGRADE}"
fi

export PATH_PREPEND_BASE
export PATH_PREPEND_UPGRADE

# optimize nix store if running in GitHub Actions
if [ -n "${GITHUB_ACTIONS:-}" ]; then
  nix store gc || :
fi

# shellcheck disable=SC2329
_cancel_run() {
  trap '' SIGINT SIGTERM
  collect_cluster_logs "$WORKDIR" "$ARTIFACTS_DIR"
  _cleanup
  ./runner/save_artifacts.sh "$ARTIFACTS_DIR" "$WORKDIR" || :
  exit "$1"
}
trap '_cancel_run 130' SIGINT
trap '_cancel_run 143' SIGTERM

# Run in the foreground so pytest inherits stdin and receives terminal Ctrl+C.
# shellcheck disable=SC2016
nix develop --accept-flake-config .#testenv --command bash -c '
  set -euo pipefail
  trap "exit 130" SIGINT
  trap "exit 143" SIGTERM
  : > "$WORKDIR/.nix_setup"
  echo "::endgroup::"  # end group for "Nix env setup"

  echo "::group::Python venv setup step1"
  printf "start: %(%H:%M:%S)T\n" -1
  . runner/setup_venv.sh clean
  export PATH="${PATH_PREPEND_BASE}${PATH}"
  echo "::endgroup::"  # end group for "Python venv setup step1"

  echo "::group::🧪 Testrun Step1"
  printf "start: %(%H:%M:%S)T\n" -1
  df -h .
  # prepare scripts for stating cluster instance, start cluster instance, run smoke tests
  retval=0
  ./runner/node_upgrade_pytest.sh step1 || retval="$?"
  # retval 0 == all tests passed; 1 == some tests failed; > 1 == some runtime error and we do not want to continue
  [ "$retval" -le 1 ] || exit "$retval"
  echo "::endgroup::"  # end group for "Testrun Step1"

  echo "::group::Python venv setup steps 2 & 3"
  printf "start: %(%H:%M:%S)T\n" -1
  . runner/setup_venv.sh clean
  export PATH="${PATH_PREPEND_UPGRADE}${PATH}"
  echo "::endgroup::"  # end group for "Python venv setup steps 2 & 3"

  echo "::group::🧪 Testrun Step2"
  printf "start: %(%H:%M:%S)T\n" -1
  df -h .
  # update cluster nodes, run smoke tests
  retval=0
  ./runner/node_upgrade_pytest.sh step2 || retval="$?"
  [ "$retval" -le 1 ] || exit "$retval"
  echo "::endgroup::"  # end group for "Testrun Step2"

  echo "::group::🧪 Testrun Step3"
  printf "start: %(%H:%M:%S)T\n" -1
  df -h .
  # update the rest of cluster nodes, run smoke tests
  retval=0
  ./runner/node_upgrade_pytest.sh step3 || retval="$?"
  echo "::endgroup::"  # end group for "Testrun Step3"

  echo "::group::Teardown cluster & collect artifacts"
  printf "start: %(%H:%M:%S)T\n" -1
  df -h .
  ./runner/node_upgrade_pytest.sh finish || :
  exit $retval
' || retval="$?"

if [ ! -e "$WORKDIR/.nix_setup" ]; then
  echo "Nix env setup failed, exiting"
  exit 1
fi

# Early runner failures can happen before pytest has collected any node logs.
if [ "$retval" -gt 1 ]; then
  collect_cluster_logs "$WORKDIR" "$ARTIFACTS_DIR" || :
fi

# grep testing artifacts for errors
./runner/grep_errors.sh "$ARTIFACTS_DIR" "${WORKDIR}/errors_all.log"

_last_cleanup

# Save testing artifacts. Best-effort - a failure here must not override the testrun
# exit code.
./runner/save_artifacts.sh "$ARTIFACTS_DIR" "$WORKDIR" || :

if [ "$retval" -eq 0 ]; then
  echo "### Testrun PASSED (exit code: $retval) ###"
else
  echo "### Testrun FAILED (exit code: $retval) ###"
fi

exit "$retval"
