#!/bin/sh
# Entrypoint for running regression tests inside a container.
#
# Executes the command inside the repo directory (REPO_DIR env var). For Nix
# runs, it first sources the profile from the mounted or built-in /nix store.
#
# The command is run via env(1), so leading NAME=value arguments become
# environment variables for the command itself.
#
# Usage (via runc.sh):
#   ./runc.sh -- NODE_REV=10.7.0 MARKEXPR='not long' ./runner/regression.sh

set -eu

if [ "${RUNNER_NO_NIX:-0}" != 1 ]; then
  # Set up nix config: enable flakes and nix-command.
  mkdir -p /root/.config/nix
  cat > /root/.config/nix/nix.conf << 'EOF'
experimental-features = nix-command flakes
allow-import-from-derivation = true
substituters = https://cache.nixos.org https://cache.iog.io
trusted-public-keys = hydra.iohk.io:f/Ea+s+dFdN+3Y/G+FDgSq+a5NEWhJGzdjvKNGv0/EQ= cache.nixos.org-1:6NCHdD59X431o0gWypbMrAURkbJ16ZPMQFGspcDShjY=
EOF

  # Search the multi-user profile, then the legacy system and per-root profiles.
  for _nix_profile in \
    "/nix/var/nix/profiles/default/etc/profile.d/nix-daemon.sh" \
    "/nix/var/nix/profiles/default/etc/profile.d/nix.sh" \
    "/root/.nix-profile/etc/profile.d/nix.sh"
  do
    if [ -f "$_nix_profile" ]; then
      # shellcheck source=/dev/null
      . "$_nix_profile"
      break
    fi
  done

  if ! command -v nix > /dev/null; then
    echo "ERROR: 'nix' not found in PATH after sourcing nix profile." \
         "Either mount /nix from the host or ensure the image is NixOS."
    exit 1
  fi
fi

cd "${REPO_DIR:?REPO_DIR is not set}" || exit 1

if [ "${RUNNER_NO_NIX:-0}" = 1 ] && [ -n "${RUNNER_BIN_MOUNT_PATHS:-}" ]; then
  bin_target_visible=false
  while IFS= read -r mount_path; do
    if [ -d .bin ] && [ .bin -ef "$mount_path" ]; then
      bin_target_visible=true
      break
    fi
  done << EOF
$RUNNER_BIN_MOUNT_PATHS
EOF
  if ! "$bin_target_visible"; then
    echo "Error: '$REPO_DIR/.bin' does not resolve to its mounted target in the container." >&2
    echo "Copy the binaries into .bin or use --extra-mount at the path reached by the symlink." >&2
    exit 1
  fi
fi

# A bind-mounted checkout may be owned by a different UID. Nix's libgit2
# reads the global Git config, and the base image may not have git installed.
# Quote the exact path so spaces, quotes, and backslashes are preserved.
escaped_repo_dir="$(
  printf '%s\n' "$REPO_DIR" |
    sed 's/[\\"]/\\&/g' |
    awk 'NR > 1 { printf "\\n" } { printf "%s", $0 }'
)"
printf '\n[safe]\n\tdirectory = "%s"\n' "$escaped_repo_dir" >> "${HOME:-/root}/.gitconfig"

# Use env(1) so leading NAME=value arguments are applied as environment
# variables for the command, matching the behaviour of a plain shell command
# line without needing bash -c (which would require the caller to pre-quote
# everything into a single string).
exec env -- "$@"
