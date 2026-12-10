#!/usr/bin/env bash

# Download recent failed testruns from the tcache history and summarize their
# failures for the failure analysis. Best effort: it exits non-zero when it
# cannot get the history, so the caller must tolerate a failure.

set -euo pipefail

if [ "$#" -ne 2 ]; then
  echo "Usage: $0 <history_name> <output_dir>" >&2
  exit 1
fi

history_name="$1"
output_dir="$2"

# Older failures are noise for telling a new failure from a recurring one.
history_days=5

tests_repo="$(cd "$(dirname "$0")/.." && pwd)" || { echo "Cannot determine test repo dir, exiting." >&2; exit 1; }

if [ -z "${TCACHE_BASIC_AUTH:-}" ] || [ -z "${TCACHE_URL:-}" ]; then
  echo "TCACHE_BASIC_AUTH or TCACHE_URL is not set, not downloading failure history."
  exit 0
fi

# `TCACHE_URL` is the service base URL.
history_url="${TCACHE_URL%/}/history/${history_name}"

xml_dir="$(mktemp -d)"
# shellcheck disable=SC2064
trap "rm -rf '$xml_dir'" EXIT

echo "Downloading failure history from $history_url"
# Time out so a tcache that never answers cannot hold up the job.
jobs_json="$(curl -s --fail --connect-timeout 10 --max-time 60 \
  -u "$TCACHE_BASIC_AUTH" "${history_url}?days=${history_days}")" || {
  echo "Warning: Failed to list the failure history in tcache (curl exit code $?)." >&2
  exit 1
}
# A proxy with no `/history` route answers 200 with an empty body.
if [ -z "$jobs_json" ]; then
  echo "Warning: The tcache gave an empty answer; is /history routed?" >&2
  exit 1
fi
job_ids="$(jq -r '.[].job_id' <<< "$jobs_json")" || {
  echo "Warning: The tcache answer is not a list of testruns." >&2
  exit 1
}

skipped=()
while IFS= read -r job_id; do
  # The job id becomes a file name. Skip also the earlier attempt of this
  # very run, which is not history.
  case "$job_id" in
    "" | *[!a-zA-Z0-9_-]* | "${GITHUB_RUN_NUMBER:-}" ) continue ;;
  esac
  # One testrun that cannot be downloaded must not cost the rest of the history.
  curl -s --fail --connect-timeout 10 --max-time 60 \
    -u "$TCACHE_BASIC_AUTH" "${history_url}/${job_id}/xml" -o "${xml_dir}/${job_id}.xml" || {
    echo "Warning: Failed to download the testrun '$job_id' from tcache (curl exit code $?), skipping it." >&2
    rm -f "${xml_dir}/${job_id}.xml"
    skipped+=("$job_id")
  }
done <<< "$job_ids"

# With no testrun downloaded, the summary would wrongly say there is no history.
if [ "${#skipped[@]}" -gt 0 ] && ! compgen -G "${xml_dir}/*.xml" > /dev/null; then
  echo "Warning: Failed to download every testrun of the failure history." >&2
  exit 1
fi

mkdir -p "$output_dir"
{
  echo "Failed '${history_name}' testruns of the last ${history_days} days. Testruns that passed are not recorded."
  "${tests_repo}/cardano_node_tests/failure_history.py" "$xml_dir"
  if [ "${#skipped[@]}" -gt 0 ]; then
    echo "Testruns that could not be downloaded and are not listed: ${skipped[*]}"
  fi
} > "${xml_dir}/failure_history.txt"
mv "${xml_dir}/failure_history.txt" "${output_dir}/failure_history.txt"
