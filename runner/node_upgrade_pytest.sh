#!/usr/bin/env bash

set -Eeuo pipefail
trap 'echo "Error at line $LINENO"' ERR
trap 'exit 130' SIGINT
trap 'exit 143' SIGTERM

retval=0
step="$1"

readonly BASE_PROT_VER="${BASE_PROT_VER:-11}"
readonly TARGET_PROT_VER="${UPGRADE_PROT_VER:-$BASE_PROT_VER}"

# Print the era name for a protocol version supported by upgrade testing.
prot_ver_to_era() {
  case "$1" in
    11) echo "conway" ;;
    12) echo "dijkstra" ;;
    *) return 1 ;;
  esac
}

base_era="$(prot_ver_to_era "$BASE_PROT_VER")" || {
  echo "Unsupported BASE_PROT_VER '$BASE_PROT_VER'; expected 11 (Conway) or 12 (Dijkstra)" >&2
  exit 6
}
target_era="$(prot_ver_to_era "$TARGET_PROT_VER")" || {
  echo "Unsupported UPGRADE_PROT_VER '$TARGET_PROT_VER'; expected 11 (Conway) or 12 (Dijkstra)" >&2
  exit 6
}
if [ "$TARGET_PROT_VER" -lt "$BASE_PROT_VER" ]; then
  echo "Cannot downgrade from protocol version $BASE_PROT_VER to $TARGET_PROT_VER" >&2
  exit 6
fi
if [ "$step" = "validate" ]; then
  exit 0
fi

export CARDANO_NODE_SOCKET_PATH="$CARDANO_NODE_SOCKET_PATH_CI"
state_cluster="${CARDANO_NODE_SOCKET_PATH_CI%/*}"

# Era of CLI commands. Unless overridden by the user, it matches the era the cluster is
# currently in, i.e. it is switched to the target era once the hard fork is done.
user_command_era="${COMMAND_ERA:-}"
export COMMAND_ERA="${user_command_era:-"$base_era"}"

: "${WORKDIR:?WORKDIR environment variable must be set}"
cluster_scripts_dir="$WORKDIR/cluster0_${base_era}"

# init dir for step1 binaries
readonly STEP1_BIN="$WORKDIR/step1-bin"

# shellcheck disable=SC1091
. scripts/common.sh

# Check the active protocol before running tests or changing any node configs.
check_protocol_version() {
  local expected="$1"
  local current
  current="$(cardano-cli latest query protocol-parameters \
    --testnet-magic "$NETWORK_MAGIC" | jq -er '.protocolVersion.major')" || {
    echo "Could not query the active protocol version in $step" >&2
    return 1
  }
  if [ "$current" != "$expected" ]; then
    echo "Unexpected protocol version '$current' in $step, expected '$expected'" >&2
    return 1
  fi
}

# Resolve a migrated copy to avoid comparing the old and new config parsers. Keep the
# copy beside the original so relative genesis paths still resolve to the active files.
validate_active_genesis() (
  local config="$1"
  local check_config
  check_config="$(mktemp "${config%/*}/.genesis-check.XXXXXX.json")" || return 1
  trap 'rm -f -- "$check_config"' EXIT
  cardano-node config migrate "$config" > "$check_config" || return 1
  cardano-node config resolve --config "$check_config" --with-geneses > /dev/null
)

# Set the Dijkstra genesis path and hash for regenerated configs. The live chain must
# already have been checked against the base protocol version.
prepare_dijkstra_genesis() {
  local dry_state_dir="$1"
  if [ "$base_era" = "dijkstra" ]; then
    local config="$state_cluster/config-bft1.json"
    if ! dijkstra_genesis_file="$(jq -er '.DijkstraGenesisFile | strings | select(length > 0)' "$config")" \
      || ! dijkstra_genesis_hash="$(jq -er '.DijkstraGenesisHash | strings | select(length > 0)' "$config")" \
      || [ ! -f "$state_cluster/$dijkstra_genesis_file" ]; then
      echo "Missing active Dijkstra genesis file or hash in $config" >&2
      return 1
    fi
    validate_active_genesis "$config" || {
      echo "The upgrade node must be able to read the original Dijkstra genesis in $step: $state_cluster/$dijkstra_genesis_file" >&2
      return 1
    }
    return 0
  fi

  # In Conway, the upgraded node can use its own Dijkstra genesis and Plutus V4 cost model.
  dijkstra_genesis_file="shelley/genesis.dijkstra-${step}.json"
  cp -f "$dry_state_dir/shelley/genesis.dijkstra.json" "$state_cluster/$dijkstra_genesis_file" \
    || return 1
  dijkstra_genesis_hash="$(cardano-cli latest genesis hash --genesis \
    "$state_cluster/$dijkstra_genesis_file")"
}

# Append output to the step log and collect artifacts on interrupt or when requested.
run_pytest() {
  local artifact_mode="$1"
  shift
  local pytest_stamp pytest_retval=0
  pytest_stamp="$(mktemp)" || exit 6

  # shellcheck disable=SC2329
  cancel_pytest() {
    trap '' SIGINT SIGTERM
    collect_pytest_artifacts "$ARTIFACTS_DIR" "$pytest_stamp" || :
    exit "$1"
  }
  trap 'cancel_pytest 130' SIGINT
  trap 'cancel_pytest 143' SIGTERM
  run_with_pytest_log "$ARTIFACTS_DIR/pytest-$step.log" pytest "$@" || pytest_retval="$?"
  trap 'exit 130' SIGINT
  trap 'exit 143' SIGTERM

  if [ "$artifact_mode" = "collect" ]; then
    collect_pytest_artifacts "$ARTIFACTS_DIR" "$pytest_stamp"
  else
    rm -f "$pytest_stamp"
  fi
  return "$pytest_retval"
}

# Run the update and verify the live model lengths even if the update is skipped.
run_cost_model_setup() {
  local reports_dir="${1:?}"
  run_pytest collect cardano_node_tests/tests/test_node_upgrade.py \
    -n 0 -k "test_update_cost_models or test_verify_cost_models" \
    --alluredir="$reports_dir"
}

#
# STEP1 - start local cluster and run smoke tests for the first time
#

if [ "$step" = "step1" ]; then
  printf "STEP1 start: %(%H:%M:%S)T\n" -1

  export UPGRADE_TESTS_STEP=1
  export PROTOCOL_VERSION="$BASE_PROT_VER"

  reports_dir="${WORKDIR}/reports-step1"
  mkdir -p "$reports_dir"

  if [ -n "${BASE_TAR_URL:-}" ]; then
    # shellcheck disable=SC1091
    . runner/source_cardano_node.sh
    base_rev_bin="$(cardano_bins_download "$BASE_TAR_URL" cardano-node cardano-cli)" || exit 6
    export PATH="${base_rev_bin}:${PATH}"
  fi

  if is_truthy "${CI_BYRON_CLUSTER:-}"; then
    : "${TESTNET_VARIANT:="local_slow"}"
  else
    : "${TESTNET_VARIANT:="local_fast"}"
  fi
  export TESTNET_VARIANT

  # generate local cluster scripts
  prepare-cluster-scripts \
    -d "$cluster_scripts_dir" \
    -t "$TESTNET_VARIANT"

  # try to stop local cluster
  "$cluster_scripts_dir/stop-cluster"
  # start local cluster
  "$cluster_scripts_dir/start-cluster" || exit 6

  NETWORK_MAGIC="$(jq -r '.networkMagic' "$state_cluster/shelley/genesis.json")"
  export NETWORK_MAGIC
  check_protocol_version "$BASE_PROT_VER" || exit 6

  # backup the original cardano binaries
  mkdir -p "$STEP1_BIN"
  ln -s "$(command -v cardano-node)" "$STEP1_BIN/cardano-node-step1"
  ln -s "$(command -v cardano-cli)" "$STEP1_BIN/cardano-cli-step1"

  # backup the original config file
  cp -f "$state_cluster/config-pool3.json" "$state_cluster/config-pool3.step1.json"

  # run smoke tests
  printf "STEP1 tests: %(%H:%M:%S)T\n" -1
  retval=0
  FORCE_SAVE_CLUSTER_ARTIFACTS=true run_pytest collect \
    cardano_node_tests \
    -n "$TEST_THREADS" \
    -m "smoke or upgrade_step1" \
    --cli-coverage-dir="$COVERAGE_DIR" \
    --alluredir="$reports_dir" \
    --html="$WORKDIR/testrun-report-step1.html" \
    --self-contained-html \
    || retval="$?"

  # stop local cluster if tests failed unexpectedly
  [ "$retval" -le 1 ] || "$cluster_scripts_dir/stop-cluster"

  # create results archive for step1
  ./runner/create_results.sh "$reports_dir" "$WORKDIR" allure-results-step1

  # report the step stats to the tcache, without CLI coverage: it is built only
  # in the finish step
  ./runner/report_stats.sh "${WORKDIR}/allure-results-step1" "$retval" "" step1 || :

  printf "STEP1 finish: %(%H:%M:%S)T\n" -1

#
# STEP2 - partly update local cluster and run smoke tests for the second time.
# The pool3 will continue running with the original cardano-node binary.
#

elif [ "$step" = "step2" ]; then
  printf "STEP2 start: %(%H:%M:%S)T\n" -1

  export UPGRADE_TESTS_STEP=2
  export PROTOCOL_VERSION="$BASE_PROT_VER"

  reports_dir="${WORKDIR}/reports-step2"
  mkdir -p "$reports_dir"

  NETWORK_MAGIC="$(jq -r '.networkMagic' "$state_cluster/shelley/genesis.json")"
  export NETWORK_MAGIC

  # add binaries saved in step1 to the PATH
  export PATH="${STEP1_BIN}:${PATH}"
  check_protocol_version "$BASE_PROT_VER" || exit 6

  # Regenerate config and topology files for the running chain's protocol version.
  dry_state_dir="$WORKDIR/dry_config_step2/state-cluster0"
  CARDANO_NODE_SOCKET_PATH="$dry_state_dir/bft1.socket" \
    DRY_RUN=true \
    "$cluster_scripts_dir/start-cluster"

  # Keep the genesis files for eras the chain has already entered.
  byron_genesis_hash="$(jq -r '.ByronGenesisHash' "$state_cluster/config-bft1.json")"
  shelley_genesis_hash="$(jq -r '.ShelleyGenesisHash' "$state_cluster/config-bft1.json")"
  alonzo_genesis_hash="$(jq -r '.AlonzoGenesisHash' "$state_cluster/config-bft1.json")"
  conway_genesis_hash="$(jq -r '.ConwayGenesisHash' "$state_cluster/config-bft1.json")"

  prepare_dijkstra_genesis "$dry_state_dir" || exit 6

  # copy newly generated config files to the cluster state dir
  for conf in "$dry_state_dir"/config-*.json; do
    fname="${conf##*/}"
    nodename="${fname#config-}"
    nodename="${nodename%.json}"

    # use new config on upgraded nodes
    if [ "$fname" != "config-pool3.json" ]; then
      jq \
        --arg base_era "$base_era" \
        --arg byron_hash "$byron_genesis_hash" \
        --arg shelley_hash "$shelley_genesis_hash" \
        --arg alonzo_file "shelley/genesis.alonzo.json" \
        --arg alonzo_hash "$alonzo_genesis_hash" \
        --arg conway_file "shelley/genesis.conway.json" \
        --arg conway_hash "$conway_genesis_hash" \
        --arg dijkstra_file "$dijkstra_genesis_file" \
        --arg dijkstra_hash "$dijkstra_genesis_hash" '
        .ByronGenesisHash = $byron_hash
        | .ShelleyGenesisHash = $shelley_hash
        | .AlonzoGenesisFile = $alonzo_file
        | .AlonzoGenesisHash = $alonzo_hash
        | .ConwayGenesisFile = $conway_file
        | .ConwayGenesisHash = $conway_hash
        | .DijkstraGenesisFile = $dijkstra_file
        | .DijkstraGenesisHash = $dijkstra_hash
        | if $base_era == "conway" then .ExperimentalHardForksEnabled = false else . end
        ' "$conf" > "$state_cluster/$fname"
    fi

    # copy newly generated topology files to the cluster state dir
    cp -f "$dry_state_dir/topology-${nodename}.json" "$state_cluster"
  done

  # run the pool3 with the original cardano-node binary
  cp -f "$state_cluster/cardano-node-pool3" "$state_cluster/cardano-node-pool3.orig"
  sed -i 's/^exec cardano-node /exec cardano-node-step1 /' "$state_cluster/cardano-node-pool3"
  grep -q '^exec cardano-node-step1 ' "$state_cluster/cardano-node-pool3" || {
    echo "Failed to switch pool3 to the original cardano-node binary" >&2
    exit 6
  }

  # Restart local cluster nodes with binaries from new cluster-node version.
  # It is necessary to restart supervisord with new environment.
  "$state_cluster/supervisorctl_local" stop all
  sleep 5
  "$state_cluster/stop-cluster"
  sleep 3
  "$state_cluster/supervisord_start" || exit 6
  sleep 5
  "$state_cluster/supervisorctl_local" start all
  sleep 5
  "$state_cluster/supervisorctl_local" status

  # print path to cardano-node binaries
  echo "pool1 node binary:"
  pool1_pid="$("$state_cluster/supervisorctl_local" pid nodes:pool1)"
  pool1_bin="$(readlink -f "/proc/$pool1_pid/exe")"
  echo "$pool1_bin"
  echo "pool3 node binary:"
  pool3_pid="$("$state_cluster/supervisorctl_local" pid nodes:pool3)"
  pool3_bin="$(readlink -f "/proc/$pool3_pid/exe")"
  echo "$pool3_bin"

  # check that nodes are running
  if [ "$pool1_pid" = 0 ] || [ "$pool3_pid" = 0 ]; then
    echo "Failed to start node" >&2
    exit 6
  fi

  # check that pool3 is still running the original (base) binary, not the upgraded one
  if [ "$pool1_bin" = "$pool3_bin" ]; then
    echo "pool3 is running the same binary as pool1, expected it to stay on the base revision" >&2
    exit 6
  fi

  # Tx submission delay
  sleep 60

  # waiting to make sure the chain is synced
  for _ in {1..10}; do
    sync_progress="$(cardano-cli latest query tip \
      --testnet-magic "$NETWORK_MAGIC" | jq -r '.syncProgress')"
    if [ "$sync_progress" = "100.00" ]; then
      break
    fi
    sleep 5
  done
  [ "$sync_progress" = "100.00" ] || { echo "Failed to sync node" >&2; exit 6; }  # assert

  # Test for ignoring expected errors in log files. Run separately to make sure it runs first.
  err_retval=0
  run_pytest interrupt-only cardano_node_tests/tests/test_node_upgrade.py \
    -k test_ignore_log_errors || err_retval="$?"

  # Install any missing cost model parameters for the base protocol version.
  if ! run_cost_model_setup "$reports_dir"; then
    ./runner/create_results.sh "$reports_dir" "$WORKDIR" allure-results-step2 || :
    exit 6
  fi

  # generate ledger peer snapshot using old node version
  cardano-cli-step1 query ledger-peer-snapshot \
    --testnet-magic "$NETWORK_MAGIC" \
    --socket-path "$state_cluster/pool3.socket" \
    --output-json \
    --out-file "$state_cluster/peer-snapshot-base.json"
  if [ ! -e "$state_cluster/peer-snapshot-base.json" ]; then
    echo "Failed to get peer snapshot from pool3" >&2
    exit 6
  fi

  # run smoke tests
  printf "STEP2 tests: %(%H:%M:%S)T\n" -1
  retval=0
  FORCE_SAVE_CLUSTER_ARTIFACTS=true run_pytest collect \
    cardano_node_tests \
    -n "$TEST_THREADS" \
    -m "smoke or upgrade_step2" \
    --cli-coverage-dir="$COVERAGE_DIR" \
    --alluredir="$reports_dir" \
    --html="$WORKDIR/testrun-report-step2.html" \
    --self-contained-html \
    ||retval="$?"

  # stop local cluster if tests failed unexpectedly
  [ "$retval" -le 1 ] || "$cluster_scripts_dir/stop-cluster"

  # create results archive for step2
  ./runner/create_results.sh "$reports_dir" "$WORKDIR" allure-results-step2

  [ "$err_retval" -gt "$retval" ] && retval=1

  # report the step stats to the tcache
  ./runner/report_stats.sh "${WORKDIR}/allure-results-step2" "$retval" "" step2 || :

  printf "STEP2 finish: %(%H:%M:%S)T\n" -1


#
# STEP3 - finish update of local cluster and run smoke tests for the third time
#

elif [ "$step" = "step3" ]; then
  printf "STEP3 start: %(%H:%M:%S)T\n" -1

  export UPGRADE_TESTS_STEP=3
  export PROTOCOL_VERSION="$BASE_PROT_VER"

  reports_dir="${WORKDIR}/reports-step3"
  mkdir -p "$reports_dir"

  NETWORK_MAGIC="$(jq -r '.networkMagic' "$state_cluster/shelley/genesis.json")"
  export NETWORK_MAGIC
  check_protocol_version "$BASE_PROT_VER" || exit 6

  # Regenerate configs for the current protocol. A hard fork, if requested, happens later.
  dry_state_dir="$WORKDIR/dry_config_step3/state-cluster0"
  CARDANO_NODE_SOCKET_PATH="$dry_state_dir/bft1.socket" \
    DRY_RUN=true \
    "$cluster_scripts_dir/start-cluster"

  # Keep the genesis files for eras the chain has already entered.
  byron_genesis_hash="$(jq -r '.ByronGenesisHash' "$state_cluster/config-bft1.json")"
  shelley_genesis_hash="$(jq -r '.ShelleyGenesisHash' "$state_cluster/config-bft1.json")"
  alonzo_genesis_hash="$(jq -r '.AlonzoGenesisHash' "$state_cluster/config-bft1.json")"
  conway_genesis_hash="$(jq -r '.ConwayGenesisHash' "$state_cluster/config-bft1.json")"

  prepare_dijkstra_genesis "$dry_state_dir" || exit 6

  # copy newly generated topology files to the cluster state dir
  cp -f "$dry_state_dir"/topology-*.json "$state_cluster"

  node_ver="$(version_parse "$(get_node_version)")"
  target_node_ver="$(version_parse "${TARGET_PROT_VER}.0.0")"

  # Experimental protocols and hard forks are needed when the node version is lower than
  # the target protocol version, e.g. for PV11 with node < 11.0.0, or for PV12 with
  # node < 12.0.0.
  experimental_enabled=false
  if ! is_truthy "${TARGET_DISABLE_EXPERIMENTAL:-false}" && [ "$node_ver" -lt "$target_node_ver" ]; then
    experimental_enabled=true
  fi

  for conf in "$dry_state_dir"/config-*.json; do
    fname="${conf##*/}"
    jq \
      --arg byron_hash "$byron_genesis_hash" \
      --arg shelley_hash "$shelley_genesis_hash" \
      --arg alonzo_hash "$alonzo_genesis_hash" \
      --arg conway_hash "$conway_genesis_hash" \
      --arg dijkstra_file "$dijkstra_genesis_file" \
      --arg dijkstra_hash "$dijkstra_genesis_hash" \
      --argjson experimental "$experimental_enabled" '
      .ByronGenesisHash = $byron_hash
      | .ShelleyGenesisHash = $shelley_hash
      | .AlonzoGenesisHash = $alonzo_hash
      | .ConwayGenesisHash = $conway_hash
      | .DijkstraGenesisFile = $dijkstra_file
      | .DijkstraGenesisHash = $dijkstra_hash
      | .ExperimentalProtocolsEnabled = $experimental
      | .ExperimentalHardForksEnabled = $experimental
      | .LeiosMinOfferLead = 30
      ' "$conf" > "$state_cluster/$fname"
  done

  # generate ledger peer snapshot using new node version
  cardano-cli query ledger-peer-snapshot \
    --testnet-magic "$NETWORK_MAGIC" \
    --socket-path "$state_cluster/pool1.socket" \
    --output-json \
    --out-file "$state_cluster/peer-snapshot-upgrade.json"
  if [ ! -e "$state_cluster/peer-snapshot-upgrade.json" ]; then
    echo "Failed to get peer snapshot from pool1" >&2
    exit 6
  fi

  # use the base version snapshot for pool1 and upgrade version snapshot for pool3
  jq '
    .localRoots[] += {"trustable": true}
    | .peerSnapshotFile = "peer-snapshot-base.json"
    ' "$state_cluster/topology-pool1.json" > "$state_cluster/topology-pool1.tmp.json"
  mv -f "$state_cluster/topology-pool1.tmp.json" "$state_cluster/topology-pool1.json"
  jq '
    .localRoots[] += {"trustable": true}
    | .peerSnapshotFile = "peer-snapshot-upgrade.json"
    ' "$state_cluster/topology-pool3.json" > "$state_cluster/topology-pool3.tmp.json"
  mv -f "$state_cluster/topology-pool3.tmp.json" "$state_cluster/topology-pool3.json"

  # set `GenesisMode` for nodes that will use the ledger peer snapshot
  for pool in pool1 pool3; do
    jq '.ConsensusMode = "GenesisMode"' \
      "$state_cluster/config-${pool}.json" > "$state_cluster/config-${pool}.tmp.json"
    mv -f "$state_cluster/config-${pool}.tmp.json" "$state_cluster/config-${pool}.json"
  done

  # use the upgraded cardano-node binary for pool3
  cp -f "$state_cluster/cardano-node-pool3.orig" "$state_cluster/cardano-node-pool3"

  # restart all nodes
  "$state_cluster/supervisorctl_local" restart nodes:
  sleep 10
  "$state_cluster/supervisorctl_local" status

  # print path to cardano-node binaries
  echo "pool1 node binary:"
  pool1_pid="$("$state_cluster/supervisorctl_local" pid nodes:pool1)"
  readlink -f "/proc/$pool1_pid/exe"
  echo "pool3 node binary:"
  pool3_pid="$("$state_cluster/supervisorctl_local" pid nodes:pool3)"
  readlink -f "/proc/$pool3_pid/exe"

  # check that nodes are running
  if [ "$pool1_pid" = 0 ] || [ "$pool3_pid" = 0 ]; then
    echo "Failed to start node" >&2
    exit 6
  fi

  # Tx submission delay
  sleep 60

  # waiting to make sure the chain on pool3 is synced
  for _ in {1..10}; do
    sync_progress="$(cardano-cli latest query tip \
      --testnet-magic "$NETWORK_MAGIC" \
      --socket-path "${state_cluster}/pool3.socket" | jq -r '.syncProgress')"
    if [ "$sync_progress" = "100.00" ]; then
      break
    fi
    sleep 5
  done
  [ "$sync_progress" = "100.00" ] || { echo "Failed to sync node" >&2; exit 6; }  # assert

  # Test for ignoring expected errors in log files. Run separately to make sure it runs first.
  err_retval=0
  run_pytest interrupt-only cardano_node_tests/tests/test_node_upgrade.py \
    -k test_ignore_log_errors || err_retval="$?"

  # Hard fork
  if [ "$TARGET_PROT_VER" -gt "$BASE_PROT_VER" ]; then
    run_pytest interrupt-only cardano_node_tests/tests/test_node_upgrade.py -k test_hardfork \
      || exit 6
  else
    echo "Base and target protocol version are the same ($BASE_PROT_VER), skipping hard fork"
  fi

  # A skipped hard-fork test must not leave the chain on the wrong protocol version.
  check_protocol_version "$TARGET_PROT_VER" || exit 6

  export PROTOCOL_VERSION="$TARGET_PROT_VER"
  export COMMAND_ERA="${user_command_era:-"$target_era"}"

  # Register BLS keys of the pools. The test skips itself when the pools already have them.
  if [ "$target_era" = "dijkstra" ]; then
    run_pytest interrupt-only cardano_node_tests/tests/test_node_upgrade.py \
      -k test_register_pools_bls_keys \
      || exit 6
  fi

  # Install batch7 costing for the Plutus languages supported by the active protocol version.
  if ! run_cost_model_setup "$reports_dir"; then
    ./runner/create_results.sh "$reports_dir" "$WORKDIR" allure-results-step3 || :
    exit 6
  fi

  # Run smoke tests
  printf "STEP3 tests: %(%H:%M:%S)T\n" -1
  retval=0
  FORCE_SAVE_CLUSTER_ARTIFACTS=true run_pytest collect \
    cardano_node_tests \
    -n "$TEST_THREADS" \
    -m "smoke or upgrade_step3" \
    --cli-coverage-dir="$COVERAGE_DIR" \
    --alluredir="$reports_dir" \
    --html="$WORKDIR/testrun-report-step3.html" \
    --self-contained-html \
    ||retval="$?"

  # create results archive for step3
  ./runner/create_results.sh "$reports_dir" "$WORKDIR" allure-results-step3

  [ "$err_retval" -gt "$retval" ] && retval=1

  # report the step stats to the tcache
  ./runner/report_stats.sh "${WORKDIR}/allure-results-step3" "$retval" "" step3 || :

  printf "STEP3 finish: %(%H:%M:%S)T\n" -1

#
# FINISH - teardown cluster, generate reports
#

elif [ "$step" = "finish" ]; then
  # stop local cluster
  "$cluster_scripts_dir/stop-cluster"

  # generate CLI coverage reports
  ./runner/cli_coverage.sh "$COVERAGE_DIR" "${WORKDIR}/cli_coverage.json"

  retval=0
fi

exit "$retval"
