#!/usr/bin/env bash

set -euo pipefail

if [ "$#" -ne 2 ]; then
  echo "Usage: $0 <artifacts_dir> <output_dir>" >&2
  exit 1
fi

artifacts_dir="$1"
output_dir="$2"
new_dir="${output_dir}/testing_artifacts"
artifacts_tar="${output_dir}/testing_artifacts.tar.xz"

# Cancellation can reach this script again after the normal save.
for path in "$new_dir" "$artifacts_tar"; do
  if [ -e "$path" ] || [ -L "$path" ]; then
    echo "Refusing to overwrite '$path'." >&2
    exit 1
  fi
done

if [ "$(echo "$artifacts_dir"/*)" = "$artifacts_dir/*" ]; then
  echo "No artifacts found in $artifacts_dir" >&2
  exit 1
fi

mkdir -p "$output_dir" || { echo "Cannot create $output_dir" >&2; exit 1; }

mv -T -- "$artifacts_dir" "$new_dir" || { echo "Cannot move $artifacts_dir to $new_dir" >&2; exit 1; }

echo "Creating artifacts archive $artifacts_tar"
tar -C "$output_dir" -cJf "$artifacts_tar" testing_artifacts
