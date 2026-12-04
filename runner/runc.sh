#!/usr/bin/env bash
# Build a container image and run tests inside it.
# Run with -h/--help for usage details.
#
# See:
# * NixOS: <https://hub.docker.com/r/nixos/nix/tags>
# * Alpine: <https://hub.docker.com/_/alpine/tags>
# * Ubuntu: <https://hub.docker.com/_/ubuntu/tags>
# * Debian: <https://hub.docker.com/_/debian/tags>
# * Mint: <https://hub.docker.com/u/linuxmintd>

set -Eeuo pipefail

script_dir="$(cd "$(dirname "$0")" && pwd)"
# shellcheck source=runner/gh-env.sh
source "$script_dir/gh-env.sh"

default_mint_version="22.3"

container_type=""     # empty = auto-detect
container_version="latest"
mint_version="$default_mint_version"
no_nix=0
extra_mounts=()
container_env=()
container_name=""
startup_guard=""

usage() {
  local script_name
  script_name="$(basename "$0")"

  cat <<USAGE
Usage: $script_name [OPTIONS] [--] command [args...]

Build a container image and run tests inside it.

The command and its arguments are passed through to the container as
argv (via env(1), so leading NAME=value tokens are applied as
environment variables for the command).  No extra shell escaping is
required.  If you need shell features like pipes, redirections, or
variable expansion, wrap the command explicitly, e.g.
'-- bash -c "cmd1 | cmd2"'.

Options:
  -h, --help                        Show this help message and exit.
  --no-nix                          Run without Nix or a /nix mount. Defaults to
                                    Alpine; incompatible with --nixos-container.
  --env-file=PATH                   Load container environment variables from a
                                    GitHub Actions environment file (NAME=value
                                    or multiline NAME<<DELIMITER). Values are
                                    literal, not shell-expanded. Repeatable;
                                    later files override earlier ones. Leading
                                    NAME=value command arguments override files.
                                    A leading ~/ in PATH expands to HOME.
  --nixos-container[=VERSION]       Force use of a NixOS container (/nix
                                    pre-installed inside it, host /nix not
                                    required).  VERSION defaults to 'latest'.
  --ubuntu-container[=VERSION]      Use Ubuntu (requires host /nix unless --no-nix).
                                    VERSION is the image tag, e.g. '24.04'.
                                    VERSION defaults to 'latest'.
  --debian-container[=VERSION]      Use Debian (requires host /nix unless --no-nix).
                                    VERSION is the image tag, e.g. 'bookworm'.
                                    VERSION defaults to 'stable'.
  --mint-container[=VERSION]        Use Linux Mint (requires host /nix unless
                                    --no-nix).  VERSION is the Mint version and
                                    defaults to '${default_mint_version}'.
                                    amd64 hosts only.
  --container-name=NAME             Name the container so it can be stopped
                                    from another process.
  --startup-guard=PATH              Coordinate noninteractive startup through a
                                    lock file. Nonempty contents cancel startup.
                                    Requires --container-name, flock, and timeout.
                                    A timed-out startup also marks the file.
                                    The caller must remove the container.
  --extra-mount=HOST_PATH:CONTAINER_PATH[:OPTIONS]
                                    Bind-mount an additional path from the host
                                    into the container.  Both paths must be
                                    absolute and the host path must exist.
                                    OPTIONS are passed to the container manager
                                    (e.g. 'ro').  Can be specified multiple
                                    times.

Examples:
  $script_name NODE_REV="10.7.0" UTXO_BACKEND=disk ./runner/regression.sh
  $script_name --nixos-container NODE_REV="10.7.0" UTXO_BACKEND=disk ./runner/regression.sh
  $script_name --ubuntu-container=24.04 NODE_REV="10.7.0" UTXO_BACKEND=disk ./runner/regression.sh
  $script_name --env-file=tests.env ./runner/regression.sh
USAGE
}

# Exit with a usage error when an --option=VALUE argument has an empty VALUE.
require_value() {
  if [ -z "${1#*=}" ]; then
    echo "Error: ${1%%=*} requires a non-empty value." >&2
    exit 2
  fi
}

# Callback for parse_gh_env_file. Explicit -e assignments apply to the entrypoint.
# shellcheck disable=SC2329
add_container_env() {
  container_env+=("-e" "$1=$2")
}

while [ $# -gt 0 ]; do
  case "$1" in
    -h|--help)            usage; exit 0 ;;
    --no-nix)             no_nix=1; shift ;;
    --env-file)
      if [ $# -lt 2 ] || [ -z "$2" ]; then
        echo "Error: --env-file requires a file path." >&2
        exit 2
      fi
      parse_gh_env_file "$2" add_container_env
      shift 2
      ;;
    --env-file=*) require_value "$1"; parse_gh_env_file "${1#*=}" add_container_env; shift ;;
    --nixos-container)    container_type="nixos";  container_version="latest"; shift ;;
    --nixos-container=*)  require_value "$1"; container_type="nixos";  container_version="${1#*=}"; shift ;;
    --ubuntu-container)   container_type="ubuntu"; container_version="latest"; shift ;;
    --ubuntu-container=*) require_value "$1"; container_type="ubuntu"; container_version="${1#*=}"; shift ;;
    --debian-container)   container_type="debian"; container_version="stable"; shift ;;
    --debian-container=*) require_value "$1"; container_type="debian"; container_version="${1#*=}"; shift ;;
    --mint-container)     container_type="mint";   mint_version="$default_mint_version"; shift ;;
    --mint-container=*)   require_value "$1"; container_type="mint"; mint_version="${1#*=}"; shift ;;
    --container-name=*)   require_value "$1"; container_name="${1#*=}"; shift ;;
    --startup-guard=*)    require_value "$1"; startup_guard="${1#*=}"; shift ;;
    --extra-mount)
      echo "Error: --extra-mount requires a value: --extra-mount=HOST_PATH:CONTAINER_PATH[:OPTIONS]." >&2
      exit 2
      ;;
    --extra-mount=*)
      mount_spec="${1#*=}"
      if [[ ! "$mount_spec" =~ ^/[^:]+:/[^:]+(:[a-zA-Z,]+)?$ ]]; then
        echo "Error: --extra-mount expects absolute HOST_PATH:CONTAINER_PATH, got '$mount_spec'." >&2
        exit 2
      fi
      if [ ! -e "${mount_spec%%:*}" ]; then
        echo "Error: --extra-mount host path '${mount_spec%%:*}' does not exist." >&2
        exit 2
      fi
      extra_mounts+=("-v" "$mount_spec")
      shift
      ;;
    --) shift; break ;;
    -*) echo "Error: Unknown option '$1'. Use -h for help." >&2; exit 2 ;;
    *) break ;;
  esac
done

if [ $# -eq 0 ]; then
  echo "Error: No command provided." >&2
  usage >&2
  exit 2
fi
if [[ -n "$startup_guard" && -z "$container_name" ]]; then
  echo "Error: --startup-guard requires --container-name." >&2
  exit 2
fi

if [ "$no_nix" -eq 1 ] && [ "$container_type" = "nixos" ]; then
  echo "Error: --no-nix cannot be combined with --nixos-container." >&2
  exit 2
fi

if [ -z "$container_type" ]; then
  if [ "$no_nix" -eq 1 ] || [ -d "/nix" ]; then
    container_type="alpine"
  else
    container_type="nixos"
  fi
fi
if command -v podman > /dev/null; then
  container_manager="podman"
elif command -v docker > /dev/null; then
  container_manager="docker"
else
  echo "Neither podman nor docker are installed. Please install one of them and try again." >&2
  exit 1
fi

REPO_DIR="$(cd "$script_dir/.." && pwd)"
readonly REPO_DIR

# When running from a git worktree, .git is a file referencing the main repo's
# .git directory.  The path it points to won't exist inside the container unless
# we also mount the main .git directory at the same absolute path.
# Appends to the global extra_mounts array when a main .git dir must be mounted.
add_worktree_git_mount() {
  local repo_dir="$1"
  local gitdir main_git_dir

  [ -f "$repo_dir/.git" ] || return 0
  # `exit` after the first match keeps this to the first `gitdir:` line. One process, so the
  # status is awk's own and an unreadable `.git` still aborts under `errexit`.
  gitdir="$(awk '/^gitdir: /{print substr($0, 9); exit}' "$repo_dir/.git")"
  if [ -z "$gitdir" ]; then
    echo "Warning: '$repo_dir/.git' has no 'gitdir:' line; git will not work inside the container." >&2
    return 0
  fi
  if [[ "$gitdir" != /* ]]; then
    gitdir="$repo_dir/$gitdir"
  fi
  # Strip the trailing /worktrees/<name> to get the main .git dir
  main_git_dir="${gitdir%/worktrees/*}"
  if [ ! -d "$main_git_dir" ]; then
    echo "Warning: main git dir '$main_git_dir' not found; git will not work inside the container." >&2
    return 0
  fi
  echo "Git worktree detected; mounting main .git: $main_git_dir"
  extra_mounts+=("-v" "$main_git_dir:$main_git_dir")
}

add_worktree_git_mount "$REPO_DIR"

# Mount destinations are container paths. Normalize components without looking
# up symlinks on the host or depending on GNU realpath options.
normalize_absolute_path() {
  local component normalized=""
  while IFS= read -r -d / component; do
    case "$component" in
      ""|.) ;;
      ..) normalized="${normalized%/*}" ;;
      *) normalized="$normalized/$component" ;;
    esac
  done < <(printf '%s/' "$1")
  printf '%s\n' "${normalized:-/}"
}

mount_sources=()
mount_targets=()
if [ "$no_nix" -eq 1 ]; then
  mount_sources+=("$(readlink -f -- "$REPO_DIR")")
  mount_targets+=("$REPO_DIR")
  for mount_spec in "${extra_mounts[@]}"; do
    [ "$mount_spec" != "-v" ] || continue
    mount_source="$(readlink -f -- "${mount_spec%%:*}")"
    mount_target="${mount_spec#*:}"
    mount_target="$(normalize_absolute_path "${mount_target%%:*}")"
    if [[ "${mount_spec%%:*}/" == /nix/* || "${mount_source}/" == /nix/* || "${mount_target}/" == /nix/* ]]; then
      echo "Error: --no-nix cannot mount /nix: $mount_spec" >&2
      exit 2
    fi
    mount_sources+=("$mount_source")
    mount_targets+=("$mount_target")
  done
fi

# List container paths for a resolved host directory. The entrypoint compares
# these paths with .bin after mounting, so the kernel follows every link.
mounted_bin_paths() {
  local host_dir="${1%/}/" index source_prefix
  for index in "${!mount_sources[@]}"; do
    source_prefix="${mount_sources[index]%/}/"
    if [[ "$host_dir" == "$source_prefix"* ]]; then
      normalize_absolute_path "${mount_targets[index]}/${host_dir#"$source_prefix"}"
    fi
  done
}

# Check embedded dependency paths rather than letting the host resolve libraries
# that may live in different places in the selected container.
check_no_nix_binary() {
  local binary="$1" file_type="$2" elf_info
  case "$file_type" in
    *ELF*)
      if ! command -v readelf >/dev/null 2>&1; then
        echo "cannot inspect ELF dependencies: 'readelf' not installed"
        return 1
      fi
      if ! elf_info="$(LC_ALL=C readelf -W -l -d "$binary" 2>&1)"; then
        echo "cannot inspect ELF dependencies: ${elf_info%%$'\n'*}"
        return 1
      fi
      if [[ "$elf_info" == *"/nix/"* ]]; then
        echo "ELF loader or dynamic dependencies reference /nix"
        return 1
      fi
      ;;
    *script*|*text*)
      if LC_ALL=C grep -Fq '/nix/' "$binary"; then
        echo "script references /nix"
        return 1
      fi
      ;;
  esac
}

# Validate .bin contents for container compatibility.
# * Containers with the host /nix bind-mounted (alpine, ubuntu, debian, mint):
#   symlinks into /nix and binaries whose dynamic deps all live under /nix work.
# * NixOS containers with their own separate /nix store: host /nix paths do not
#   exist inside, so only statically-linked binaries work.
# * Containers without Nix: use regular files compatible with the selected
#   image, without loader, library, or script paths into /nix.
# Symlinks are always checked; other entries that are non-regular, empty, or
# exec-bit-less are ignored.
validate_bin_dir() {
  local bin_dir="$1"
  local container_type="$2"
  local no_nix="$3"
  local bad=()
  local entries=()
  local f link_target direct real b perms file_out file_rc ldd_out ldd_rc glob_restore reason

  if [ "$no_nix" -eq 1 ] && [ -L "$bin_dir" ]; then
    link_target="$(readlink -- "$bin_dir")" || return 1
    direct="$link_target"
    if [[ "$direct" != /* ]]; then
      direct="${bin_dir%/*}/$direct"
    fi
    direct="$(normalize_absolute_path "$direct")"
    real="$(readlink -f -- "$bin_dir")" || real=""
    if [[ "$link_target/" == /nix/* || "$direct/" == /nix/* || "$real/" == /nix/* ]]; then
      echo "Error: '$bin_dir' points into /nix, which is unavailable with --no-nix." >&2
      return 1
    fi
    # A stale link is equivalent to an absent .bin directory. For an existing
    # directory, check that the container sees the same target before running.
    [ -d "$bin_dir" ] || return 0
    bin_mount_paths="$(mounted_bin_paths "$real")"
    if [ -z "$bin_mount_paths" ]; then
      echo "Error: '$bin_dir' points to an unmounted directory: '$real'." >&2
      echo "Copy the binaries into .bin or mount the target at its original path with --extra-mount." >&2
      return 1
    fi
  fi
  if [ ! -d "$bin_dir" ]; then
    return 0
  fi
  if [ ! -r "$bin_dir" ] || [ ! -x "$bin_dir" ]; then
    echo "Error: cannot access '$bin_dir'; unable to validate its contents." >&2
    return 1
  fi

  # Collect all entries (including dotfiles) via globbing; combined with the
  # access check above, this cannot silently miss entries the way an
  # unchecked pipeline could.
  glob_restore="$(shopt -p nullglob dotglob || true)"
  shopt -s nullglob dotglob
  entries=("$bin_dir"/*)
  eval "$glob_restore"

  if [ ${#entries[@]} -eq 0 ]; then
    return 0
  fi

  for f in "${entries[@]}"; do
    # Broken symlink or non-existent
    if [ ! -e "$f" ]; then
      bad+=("$(basename "$f") (broken symlink)")
      continue
    fi
    # For symlinks, only the direct (one-hop) target is checked: intermediate
    # symlinks pointing outside /nix are not guaranteed to exist in the
    # container even if the fully-resolved path is under /nix, so only direct
    # /nix targets are supported.
    if [ -L "$f" ]; then
      direct=$(readlink "$f")
      if [ "$no_nix" -eq 1 ]; then
        bad+=("$(basename "$f") -> $direct (symlinks are unsupported with --no-nix)")
      elif [[ "$direct" == /nix/* ]]; then
        if [ "$container_type" = "nixos" ]; then
          # NixOS container has its own /nix store; host /nix paths will not exist inside it.
          bad+=("$(basename "$f") -> $direct (symlink to host /nix path; will not work in NixOS container with separate /nix store)")
        fi
      else
        bad+=("$(basename "$f") -> $direct (symlink does not point directly into /nix)")
      fi
      continue
    fi
    real="$f"
    # Non-regular, empty, or exec-bit-less entries cannot misbehave in the
    # container: they cannot run at all, or (empty files) fail or no-op
    # identically inside and outside.  Skip them.
    # PATH lookup in the container runs as root, for which any exec bit
    # counts, so test the mode bits rather than the host user's access
    # ([ -x ] would miss e.g. a root-owned 0700 file).
    # Fail closed: if stat fails or emits something non-octal, validate the
    # entry anyway.
    perms="$(stat -c '%a' "$real" 2>/dev/null || echo 777)"
    [[ "$perms" =~ ^[0-7]+$ ]] || perms=777
    if ! { [ -f "$real" ] && [ -s "$real" ] && (( 8#$perms & 8#111 )); }; then
      continue
    fi
    if [ ! -r "$real" ]; then
      bad+=("$(basename "$f") (not readable; cannot verify)")
      continue
    fi
    # Classify regular files with file(1).  Only dynamically-linked ELF
    # binaries need dependency checks; statically-linked (incl. static-pie)
    # binaries work anywhere and non-ELF entries have no dynamic deps.
    if command -v file >/dev/null 2>&1; then
      file_rc=0
      # LC_ALL=C for stable output; capture stderr so failures are diagnosable.
      file_out="$(LC_ALL=C file -b "$real" 2>&1)" || file_rc=$?
      if [ "$file_rc" -ne 0 ] || [ -z "$file_out" ]; then
        bad+=("$(basename "$f") (cannot verify binary type: file(1) failed: ${file_out%%$'\n'*})")
        continue
      fi
      if [ "$no_nix" -eq 1 ]; then
        if ! reason="$(check_no_nix_binary "$real" "$file_out")"; then
          bad+=("$(basename "$f") ($reason)")
        fi
        continue
      fi
      case "$file_out" in
        *ELF*dynamically\ linked*) ;;
        *) continue ;;
      esac
      if [ "$container_type" = "nixos" ]; then
        # NixOS container has its own /nix store; dynamic deps (whether under
        # the host /nix or system paths) will not exist inside it.
        bad+=("$(basename "$f") -> $real (dynamically linked; its deps will not exist in NixOS container with separate /nix store)")
        continue
      fi
    elif [ "$container_type" = "nixos" ] || [ "$no_nix" -eq 1 ]; then
      bad+=("$(basename "$f") (cannot verify binary type: 'file' not installed)")
      continue
    fi
    # Dynamically-linked (or, without file(1), unclassified) entry: check
    # that all dynamic deps live under the bind-mounted /nix.
    if ! command -v ldd >/dev/null 2>&1; then
      bad+=("$(basename "$f") -> $real (cannot verify dynamic deps: 'ldd' not installed)")
      continue
    fi
    ldd_rc=0
    # Capture stderr too: glibc ldd prints 'not a dynamic executable' there.
    # LC_ALL=C keeps the messages untranslated for the pattern match below.
    ldd_out="$(LC_ALL=C ldd "$real" 2>&1)" || ldd_rc=$?
    if [ -z "$ldd_out" ]; then
      if [ "$ldd_rc" -ne 0 ]; then
        bad+=("$(basename "$f") -> $real (cannot verify dynamic deps: ldd failed)")
      fi
      continue
    fi
    if grep -Evq '^[[:space:]]*(/nix/|[^[:space:]]+[[:space:]]*=>[[:space:]]*/nix/|linux-vdso|statically linked|ldd: warning:|.*not a dynamic executable)' \
        <<<"$ldd_out"; then
      bad+=("$(basename "$f") -> $real (dynamic deps outside /nix or unrecognized ldd output)")
    fi
  done

  if [ ${#bad[@]} -gt 0 ]; then
    echo "Error: the following .bin/ entries will not work inside the container:" >&2
    for b in "${bad[@]}"; do echo "  $b" >&2; done
    if [ "$no_nix" -eq 1 ]; then
      echo "With --no-nix, .bin must contain regular executables compatible with the selected image and independent of /nix." >&2
    elif [ "$container_type" = "nixos" ]; then
      echo "NixOS containers use their own /nix store; only statically-linked binaries are supported there." >&2
    else
      echo "Only symlinks into the bind-mounted host /nix and statically-linked binaries are supported." >&2
    fi
    return 1
  fi
}

# Select the base image and tag for the requested distro.
select_image() {
  local container_type="$1"
  local container_version="$2"
  local mint_version="$3"
  local host_arch

  case "$container_type" in
    nixos)
      BASE_IMAGE="docker.io/nixos/nix:${container_version}"
      tag="cardano-tests-nixos"
      echo "NixOS container selected; /nix is provided by the base image."
      ;;
    alpine)
      BASE_IMAGE="docker.io/library/alpine:${container_version}"
      tag="cardano-tests-alpine"
      ;;
    ubuntu|debian|mint)
      tag="cardano-tests-${container_type}"
      case "$container_type" in
        ubuntu) BASE_IMAGE="docker.io/library/ubuntu:${container_version}" ;;
        debian) BASE_IMAGE="docker.io/library/debian:${container_version}" ;;
        mint)
          host_arch="$(uname -m)"
          if [ "$host_arch" != "x86_64" ]; then
            echo "Error: Mint images are amd64-only; host architecture is ${host_arch}." >&2
            return 1
          fi
          BASE_IMAGE="docker.io/linuxmintd/mint${mint_version}-amd64:latest"
          ;;
      esac
      ;;
    *)
      echo "Error: Unknown container type '${container_type}'. Expected one of: nixos, alpine, ubuntu, debian, or mint." >&2
      return 1
      ;;
  esac
}

# NOTE: 'fn ... || exit 1' disables errexit inside the function body, so every
# failure path in these functions must be (and is) explicitly checked.
select_image "$container_type" "$container_version" "$mint_version" || exit 1
nix_mounts=()
if [ "$no_nix" -eq 1 ]; then
  tag="${tag}-no-nix"
elif [ "$container_type" != "nixos" ]; then
  if [ ! -d "/nix" ]; then
    echo "Error: Host /nix not found; use --no-nix or --nixos-container." >&2
    exit 1
  fi
  echo "Host /nix found; mounting into ${container_type} container."
  nix_mounts+=("-v" "/nix:/nix")
fi
bin_mount_paths=""
validate_bin_dir "$REPO_DIR/.bin" "$container_type" "$no_nix" || exit 1

echo "Using base image:  $BASE_IMAGE"
echo "Building image:    $tag"
echo "Repository:        $REPO_DIR"
echo "Command:           $*"
echo

$container_manager build "$script_dir" \
  --pull \
  -f "$script_dir/Dockerfile" \
  --build-arg BASE_IMAGE="$BASE_IMAGE" \
  --build-arg RUNNER_NO_NIX="$no_nix" \
  -t "$tag"

tty_flag=()
if [ -t 0 ] && [ -t 1 ]; then
  tty_flag=("-t")
fi

# `seccomp=unconfined` is needed so GHC's RTS can call io_uring_setup
container_args=()
if [[ -n "$container_name" ]]; then
  container_args+=(--name "$container_name")
fi
container_args+=(
  --security-opt label=disable
  --security-opt seccomp=unconfined
  "${nix_mounts[@]}"
  -v "$REPO_DIR:$REPO_DIR"
  "${extra_mounts[@]}"
  "${container_env[@]}"
  -e "REPO_DIR=$REPO_DIR"
  -e "RUNNER_NO_NIX=$no_nix"
  -e "RUNNER_BIN_MOUNT_PATHS=$bin_mount_paths"
  "$tag"
  "$@"
)

if [[ -z "$startup_guard" ]]; then
  "$container_manager" run --rm -i "${tty_flag[@]}" "${container_args[@]}"
  exit
fi

# Bound the client request while holding the guard. On timeout, the daemon
# may still complete the request, so tell the caller not to remove the worktree.
guarded_startup_request() {
  local status=0
  timeout --foreground --kill-after=5s 30s "$container_manager" "$@" >/dev/null 9>&- || status=$?
  if (( status == 124 || status == 137 )); then
    printf 'unresolved\n' >>"$startup_guard"
    printf 'Error: %s %s timed out for container %s; startup may still complete.\n' \
      "$container_manager" "$1" "$container_name" >&2
  fi
  return "$status"
}

# Cancellation marks the file, then waits for any in-flight create or start
# request to finish. Release the lock before following the container logs.
# The append descriptor is only opened for locking; it does not write.
# shellcheck disable=SC2094
(
  flock -x 9
  [[ ! -s "$startup_guard" ]] || exit 143
  guarded_startup_request create "${container_args[@]}"
  [[ ! -s "$startup_guard" ]] || exit 143
  guarded_startup_request start "$container_name"
) 9>>"$startup_guard"

logs_status=0
"$container_manager" logs --follow "$container_name" || logs_status=$?
container_status="$("$container_manager" wait "$container_name")"
if [[ "$container_status" != 0 ]]; then
  exit "$container_status"
fi
exit "$logs_status"
