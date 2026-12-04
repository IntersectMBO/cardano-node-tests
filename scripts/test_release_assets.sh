#!/usr/bin/env bash
# Smoke-test a published cardano-node tarball on Ubuntu, Mint, and Debian.

set -euo pipefail

usage() {
  cat <<EOF
Usage: ${0##*/} --url=RELEASE_TARBALL_URL --artifacts-dir=ARTIFACTS_DIR [--env-file=PATH ...]
       ${0##*/} RELEASE_TARBALL_URL ARTIFACTS_DIR [--env-file=PATH ...]

Run the smoke suite sequentially on Ubuntu, Linux Mint, and Debian
without Nix. Requires an amd64 host with xz, flock, timeout, and either
Podman or Docker.

Use an HTTP(S) URL for a Linux amd64 tarball, or
file:///absolute/path/to/asset.tar.gz for a local copy. The local tarball
is mounted read-only in each container.

Pass --env-file=PATH more than once to load GitHub Actions environment
files in each container. Later files override earlier files. The URL,
run name, test target, and color settings come from this script.

Each distro runs in a detached worktree at the current commit. Results go
under ARTIFACTS_DIR/release-smoke.XXXXXX, in one directory per distro.
Each run name includes the asset filename, distro, and batch ID.
Set RELEASE_WORKTREE_PARENT to a short, existing directory on an
executable filesystem if worktrees cannot run under /tmp.

Passing runs save the standard reports, logs, and archives. Failing runs
save the runner log and an archive of the available run_workdir evidence.
Pytest uses color on a terminal. Set PY_COLORS=0 or 1 to override.

Worktrees are removed after collection. If interrupted or unable to save
results, the script keeps the affected worktree and prints its location.
After the last run, a summary lists each distro's result and artifacts.
Exit status is nonzero if any run or artifact collection fails.
EOF
}

release_url=""
artifacts_dir=""
positional=()
env_file_args=()
while (( $# )); do
  case "$1" in
    -h|--help) usage; exit 0 ;;
    --) shift; positional+=("$@"); break ;;
    --url|--artifacts-dir|--env-file)
      if [[ $# -lt 2 || -z "$2" || "$2" == --* ]]; then
        printf 'Error: %s requires a value.\n' "$1" >&2
        exit 2
      fi
      option="$1"
      value="$2"
      shift 2
      ;;
    --url=*|--artifacts-dir=*|--env-file=*)
      option="${1%%=*}"
      value="${1#*=}"
      shift
      ;;
    -*) printf 'Error: unknown option %s. Use --help for usage.\n' "$1" >&2; exit 2 ;;
    *) positional+=("$1"); shift; continue ;;
  esac
  if [[ -z "$value" ]]; then
    printf 'Error: %s requires a value.\n' "$option" >&2
    exit 2
  fi
  case "$option" in
    --url) release_url="$value" ;;
    --artifacts-dir) artifacts_dir="$value" ;;
    --env-file)
      case "$value" in
        \~/*) value="${HOME:?HOME must be set to expand ~/ in environment file paths}/${value:2}" ;;
        /*) ;;
        *) value="$PWD/$value" ;;
      esac
      if [[ ! -f "$value" || ! -r "$value" ]]; then
        printf 'Error: environment file is not a readable file: %s\n' "$value" >&2
        exit 2
      fi
      env_file_args+=("--env-file=$value")
      ;;
  esac
done

if [[ ${#positional[@]} -eq 2 && -z "$release_url" && -z "$artifacts_dir" ]]; then
  release_url="${positional[0]}"
  artifacts_dir="${positional[1]}"
elif [[ ${#positional[@]} -ne 0 ]]; then
  usage >&2
  exit 2
fi
if [[ -z "$release_url" || -z "$artifacts_dir" ]]; then
  usage >&2
  exit 2
fi
url_without_suffix="${release_url%%[?#]*}"
mount_args=()
case "$release_url" in
  file:///*|file://localhost/*)
    encoded_path="${url_without_suffix#file://}"
    encoded_path="${encoded_path#localhost}"
    archive_path=""
    # Decode URL escapes before passing the host filesystem path to runc.sh.
    while [[ "$encoded_path" == *%* ]]; do
      archive_path+="${encoded_path%%\%*}"
      encoded_path="${encoded_path#*%}"
      hex_byte="${encoded_path:0:2}"
      if [[ ! "$hex_byte" =~ ^[[:xdigit:]]{2}$ || "$hex_byte" == 00 ]]; then
        echo "Error: invalid percent escape in the file URL." >&2
        exit 2
      fi
      printf -v decoded_byte '%b' "\\x$hex_byte"
      archive_path+="$decoded_byte"
      encoded_path="${encoded_path:2}"
    done
    archive_path+="$encoded_path"
    if [[ ! -f "$archive_path" || ! -r "$archive_path" ]]; then
      printf 'Error: local tarball is not a readable file: %s\n' "$archive_path" >&2
      exit 2
    fi
    asset_name="${archive_path##*/}"
    read -r -d '' archive_path < <(realpath -ez -- "$archive_path") || exit 2
    if [[ "$archive_path" == *:* ]]; then
      echo "Error: the local tarball path contains ':', which --extra-mount uses as a separator." >&2
      exit 2
    fi
    # Each container mounts a newly created worktree, so make the host tarball
    # visible even when it lives in the original checkout.
    mount_args=("--extra-mount=$archive_path:/release-asset.tar.gz:ro")
    release_url="file:///release-asset.tar.gz"
    ;;
  *)
    if [[ ! "$release_url" =~ ^https?://[^[:space:]]+$ ]]; then
      echo "Error: supply an HTTP(S) URL or file:///absolute/path/to/asset.tar.gz." >&2
      exit 2
    fi
    asset_name="${url_without_suffix#*://}"
    asset_name="${asset_name##*/}"
    ;;
esac
asset_name="${asset_name%.tar.gz}"
asset_name="${asset_name//[^a-zA-Z0-9._-]/-}"

for tool in xz flock timeout; do
  if ! command -v "$tool" >/dev/null; then
    printf 'Error: %s is required on the host.\n' "$tool" >&2
    exit 1
  fi
done
if command -v podman >/dev/null; then
  container_manager=podman
elif command -v docker >/dev/null; then
  container_manager=docker
else
  echo "Error: Podman or Docker is required on the host." >&2
  exit 1
fi

repo_dir="$(cd -- "$(dirname -- "$0")/.." && pwd -P)"
revision="$(git -C "$repo_dir" rev-parse --verify HEAD)"
worktree_parent="$(realpath -e -- "${RELEASE_WORKTREE_PARENT:-/tmp}")"
mkdir -p -- "$artifacts_dir"
artifacts_dir="$(realpath -- "$artifacts_dir")"
results_dir="$(mktemp -d "$artifacts_dir/release-smoke.XXXXXX")"
# Keep worktree paths short enough for the cluster's Unix sockets.
worktrees_dir="$(mktemp -d "$worktree_parent/cnt.XXXXXX")"
env_file="$worktrees_dir/release.env"
startup_guard="$worktrees_dir/startup"
active_run_pid=""
active_container=""
active_worktree=""
starting_run=false
pending_exit_code=""

# shellcheck disable=SC2329
cleanup() {
  rm -f -- "$env_file" "$startup_guard"
  if ! rmdir -- "$worktrees_dir" 2>/dev/null; then
    printf 'Remaining worktrees are in %s\n' "$worktrees_dir" >&2
  fi
}

# The container may not exist if the job was canceled before creation, or if
# creation failed. Report other engine errors with the affected container name.
container_action() {
  local output status
  if output="$(LC_ALL=C timeout --kill-after=5s 45s "$container_manager" "$@" "$active_container" 2>&1)"; then
    printf '%s\n' "$output"
    return 0
  else
    status=$?
  fi
  case "${output,,}" in
    *"no such container"*|*"no container with name or id "*found*) return 0 ;;
  esac
  printf 'Error: %s %s failed for container %s (exit %s): %s\n' \
    "$container_manager" "$1" "$active_container" "$status" "$output" >&2
  return 1
}

stop_canceled_container() {
  local state running image exit_code
  state="$(container_action inspect --type container --format '{{.State.Running}} {{.Image}}')" ||
    return 1
  [[ -n "$state" ]] || return 0
  read -r running image <<<"$state"
  if [[ "$running" == true ]]; then
    container_action stop --time 30 >/dev/null || return 1
  fi

  exit_code="$(container_action inspect --type container --format '{{.State.ExitCode}}')" ||
    return 1
  # A SIGKILL skips the wrapper's EXIT trap. Repair the bind-mounted worktree
  # from a fresh container using the same local image.
  if [[ "$exit_code" == 137 ]]; then
    # shellcheck disable=SC2016
    if ! timeout --kill-after=5s 45s "$container_manager" \
      run --rm --pull=never --user 0:0 --security-opt label=disable \
      --entrypoint bash -v "$active_worktree:/evidence" "$image" \
      -ec 'chown -hR -- "$(stat -c "%u:%g" /evidence)" /evidence'; then
      printf 'Error: could not restore evidence ownership in %s\n' "$active_worktree" >&2
    fi
  fi
  container_action rm >/dev/null
}

# shellcheck disable=SC2329
cancel_run() {
  local exit_code="$1" worker_signal=TERM
  if [[ "$starting_run" == true ]]; then
    pending_exit_code="$exit_code"
    return
  fi
  trap '' INT TERM
  if [[ -n "$active_run_pid" ]]; then
    # Prevent new requests and give an in-flight create or start time to settle.
    if ! printf 'cancelled\n' >>"$startup_guard" || ! flock -w 10 "$startup_guard" true; then
      printf 'Warning: startup did not settle for container %s; it may appear after cleanup.\n' \
        "$active_container" >&2
      worker_signal=KILL
    fi
    kill -s "$worker_signal" -- "-$active_run_pid" 2>/dev/null || :
    wait "$active_run_pid" 2>/dev/null || :
    stop_canceled_container || :
  fi
  exit "$exit_code"
}

trap cleanup EXIT
trap 'cancel_run 130' INT
trap 'cancel_run 143' TERM

# runc.sh echoes its command line, so pass the URL via an environment file.
printf 'NODE_TAR_URL=%s\n' "$release_url" > "$env_file"
printf 'Results: %s\nTest suite commit: %s\n' "$results_dir" "$revision"

# The runner writes through tee, so pytest cannot detect the host terminal.
pytest_colors=0
if [[ -t 1 && -z "${NO_COLOR:-}" && "${TERM:-}" != dumb ]]; then
  pytest_colors=1
fi

save_standard_artifacts() {
  local run_dir="$1" destination="$2" name
  local archives=(allure-results.tar.xz testing_artifacts.tar.xz)
  local files=()
  for name in testrun-report.html testrun-report.xml "${archives[@]}"; do
    if [[ ! -s "$run_dir/$name" ]]; then
      printf 'Error: missing or empty test artifact: %s\n' "$run_dir/$name" >&2
      return 1
    fi
    files+=("$run_dir/$name")
  done
  for name in "${archives[@]}"; do
    if ! tar -tJf "$run_dir/$name" >/dev/null; then
      printf 'Error: invalid test archive: %s\n' "$run_dir/$name" >&2
      return 1
    fi
  done
  for name in scheduling.log errors_all.log monitor.log \
    cli_coverage.json requirements_coverage.json; do
    if [[ -f "$run_dir/$name" ]]; then
      files+=("$run_dir/$name")
    fi
  done
  cp -- "${files[@]}" "$destination/"
}

run_distro() {
  local distro="$1" image_option="$2"
  local worktree="$active_worktree" destination="$results_dir/$distro"
  local runner_log="$destination/runner.log"
  local archive="$destination/failure-evidence.tar.gz"
  local image_version=""
  local -a status

  if [[ "$image_option" == *=* ]]; then
    image_version="-${image_option#*=}"
  fi
  local testrun_name="${asset_name:-cardano-node}-smoke-${distro}${image_version}-${results_dir##*.}"

  printf '\n=== %s (%s) ===\n' "$testrun_name" "$image_option"
  mkdir -- "$destination" || return 1
  printf '%s\n' "$testrun_name" > "$destination/testrun_name.txt" || return 1
  if ! git -C "$repo_dir" worktree add --detach "$worktree" "$revision" 2>&1 | tee "$runner_log"; then
    printf 'Error: could not set up the %s worktree; see %s\n' "$distro" "$runner_log" >&2
    return 1
  fi

  (
    cd -- "$worktree" || exit 1
    # Return ownership of generated files to the checkout owner on rootful Docker.
    # shellcheck disable=SC2016
    ./runner/runc.sh --no-nix "$image_option" --container-name="$active_container" \
      --startup-guard="$startup_guard" \
      "${env_file_args[@]}" --env-file="$env_file" "${mount_args[@]}" -- \
      RUN_TARGET=testpr "TESTRUN_NAME=$testrun_name" "PY_COLORS=${PY_COLORS:-$pytest_colors}" \
      bash -ec '
        owner="$(stat -c "%u:%g" .)"
        restore_owner() {
          chown -hR -- "$owner" .
        }
        if [[ "$owner" != "$(id -u):$(id -g)" ]]; then
          trap restore_owner EXIT
        fi

        # Docker signals this shell. Wait in a builtin so the trap can
        # interrupt regression and let its usual Ctrl+C cleanup run.
        runner_pid=""
        stop_requested=false
        stop_runner() {
          if [[ -z "$runner_pid" ]]; then
            stop_requested=true
            return
          fi
          trap "" INT TERM
          kill -INT -- "-$runner_pid" 2>/dev/null || :
          wait "$runner_pid" || :
          exit 143
        }
        trap stop_runner INT TERM
        set -m
        ./runner/regression.sh &
        runner_pid=$!
        if [[ "$stop_requested" == true ]]; then
          stop_runner
        fi
        wait "$runner_pid"
      '
  ) </dev/null 2>&1 | tee -a "$runner_log"
  status=("${PIPESTATUS[@]}")
  [[ ! -s "$startup_guard" ]] || return 143
  container_action rm >/dev/null || return 1
  if (( status[1] != 0 )); then
    printf 'Error: could not save %s runner log to %s\n' "$distro" "$runner_log" >&2
    return 1
  fi

  if (( status[0] != 0 )); then
    printf '%s failed (exit %s); evidence: %s\n' "$distro" "${status[0]}" "$destination" |
      tee -a "$runner_log" || return 1
    # Early setup failures can happen before regression.sh creates run_workdir.
    if [[ -d "$worktree/run_workdir" ]]; then
      tar -C "$worktree" --exclude='run_workdir/.venv' --exclude='run_workdir/__pycache__' \
        --exclude='run_workdir/cardano-node-release.*' \
        -czf "$archive.partial" run_workdir || return 1
      mv -- "$archive.partial" "$archive" || return 1
    fi
  else
    save_standard_artifacts "$worktree/run_workdir" "$destination" || return 1
  fi

  # This is a worktree we created; the runner leaves untracked files in it.
  git -C "$repo_dir" worktree remove --force "$worktree" || return 1
  if (( status[0] == 0 )); then
    rm -- "$runner_log" || return 1
    printf '%s passed; artifacts: %s\n' "$distro" "$destination"
  fi
  return "${status[0]}"
}

run_with_cancellation() {
  local result=0
  active_container="cardano-release-smoke-${worktrees_dir##*.}-$$-$1"
  active_worktree="$worktrees_dir/$1"
  # A signal can arrive between spawning the job and recording its PID.
  starting_run=true
  (
    # Keep the runner and tee in the background job's process group.
    set +m
    run_distro "$@"
  ) &
  active_run_pid=$!
  starting_run=false
  if [[ -n "$pending_exit_code" ]]; then
    cancel_run "$pending_exit_code"
  fi
  wait "$active_run_pid" || result=$?
  active_run_pid=""
  if [[ -s "$startup_guard" ]]; then
    # A startup timeout is not proof that the daemon canceled the request.
    printf 'Error: startup is unresolved for container %s; retaining %s.\n' \
      "$active_container" "$active_worktree" >&2
    stop_canceled_container || :
    exit 1
  fi
  return "$result"
}

# Bash parses the whole matrix before starting the first distro. Exit from
# inside the function so it never reads the script again during the run.
run_matrix() {
  local distros=(ubuntu mint debian)
  local image_options=(--ubuntu-container=24.04 --mint-container --debian-container=bookworm)
  local outcomes=()
  local index status failed=0

  # Give each background job its own process group so it can be canceled.
  set -m
  for index in "${!distros[@]}"; do
    status=0
    run_with_cancellation "${distros[index]}" "${image_options[index]}" || status=$?
    if (( status == 0 )); then
      outcomes+=("PASS")
    else
      outcomes+=("FAIL (exit $status)")
      failed=1
    fi
  done

  printf '\n=== Release smoke summary ===\n'
  printf '  %-8s %-16s %s\n' Distro Result 'Artifacts directory'
  for index in "${!distros[@]}"; do
    printf '  %-8s %-16s %s\n' "${distros[index]}" "${outcomes[index]}" "$results_dir/${distros[index]}"
  done
  exit "$failed"
}

run_matrix
