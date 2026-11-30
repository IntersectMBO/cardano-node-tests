#!/usr/bin/env python3
"""Emit a testrun statistics document for upload to the tcache.

Usage:
    stats-json <allure-results-dir> [options]

This script adds the run identity, software versions and CLI coverage to
the Allure results summary.
"""

import argparse
import datetime
import json
import os
import pathlib as pl
import re
import subprocess
import sys
import typing as tp
import uuid

if not __package__:
    # Prefer this checkout over any installed copy when run as a script.
    sys.path.insert(0, str(pl.Path(__file__).resolve().parents[1]))

from cardano_node_tests.utils import allure_results

SCHEMA = 1
DEFAULT_STEP = "main"
DEFAULT_TESTRUN_NAME = "local"
DEFAULT_PROJECT = "cardano-node-tests"

# Allure timestamps are milliseconds since the epoch.
MS_PER_SECOND = 1000


def _utc_now() -> datetime.datetime:
    """Return the current time as a tz-aware UTC datetime.

    Returns:
        The current UTC time.
    """
    return datetime.datetime.now(tz=datetime.UTC)


def _local_run_id() -> str:
    """Build a run id, with no host or user name, for a run that was given none.

    Returns:
        A sortable id, e.g. `local-20260929T120000Z-1a2b3c4d`.
    """
    stamp = _utc_now().strftime("%Y%m%dT%H%M%SZ")
    return f"local-{stamp}-{uuid.uuid4().hex[:8]}"


def _project() -> str:
    """Return the project the testrun belongs to.

    Returns:
        The CI repository name, else the default.
    """
    repository = os.environ.get("GITHUB_REPOSITORY")
    if repository:
        return repository.rsplit("/", maxsplit=1)[-1]
    return DEFAULT_PROJECT


def _scrub(name: str) -> str:
    """Keep only ASCII letters, digits, `_` and `-` in a testrun name.

    The same set the workflows keep with `${CI_TESTRUN_NAME//[!a-zA-Z0-9_-]/}`,
    without depending on the locale.

    Args:
        name: The raw name.

    Returns:
        The scrubbed name.
    """
    return re.sub(r"[^A-Za-z0-9_-]", "", name)


def _typed_testrun_name() -> str:
    """Return the testrun name typed for a manual run, scrubbed.

    Returns:
        The scrubbed name, or an empty string when none was typed.
    """
    return _scrub(os.environ.get("CI_TESTRUN_NAME", ""))


def _identity(step: str) -> dict[str, str]:
    """Gather the five fields that identify a testrun.

    Args:
        step: The step name, for the upgrade path.

    Returns:
        The identity fields.
    """
    on_ci = bool(os.environ.get("GITHUB_ACTIONS"))
    # A name typed for a release run wins over the default in the workflow's env file.
    testrun_name = (
        _typed_testrun_name()
        or _scrub(os.environ.get("TCACHE_TESTRUN_NAME", ""))
        or DEFAULT_TESTRUN_NAME
    )
    return {
        "project": _project(),
        "testrun_name": testrun_name,
        "run_id": os.environ.get("GITHUB_RUN_ID")
        or os.environ.get("TCACHE_RUN_ID")
        or _local_run_id(),
        "step": step,
        "origin": "ci" if on_ci else "local",
    }


def _tool_version(command: str) -> str | None:
    """Read a tool's version from its `--version` output.

    Args:
        command: The executable to ask.

    Returns:
        The version field, or None when the tool is missing or silent.
    """
    try:
        completed = subprocess.run(
            [command, "--version"], capture_output=True, check=False, text=True, timeout=30
        )
    except (OSError, subprocess.SubprocessError):
        return None
    fields = completed.stdout.split()
    return fields[1] if len(fields) > 1 else None


def _versions() -> dict[str, str | None]:
    """Collect the software versions the counts were produced with.

    Returns:
        A version per tool, with None where the tool is not installed.
    """
    return {
        "cardano_node": _tool_version("cardano-node"),
        "cardano_cli": _tool_version("cardano-cli"),
        "db_sync": _tool_version("cardano-db-sync"),
    }


def _submits(node: dict[str, tp.Any]) -> int:
    """Sum the `transaction submit` invocations in a coverage report subtree.

    Args:
        node: A subtree of the CLI coverage report.

    Returns:
        The number of times `transaction submit` ran, in every era group.
    """
    total = 0
    for key, child in node.items():
        if not isinstance(child, dict):
            continue
        submit = child.get("submit") if key == "transaction" else None
        if isinstance(submit, dict):
            total += int(submit.get("_count_submit", 0))
        total += _submits(child)
    return total


def _commands(coverage_file: pl.Path | None) -> dict[str, int | float | None]:
    """Read the CLI coverage summary written by `runner/cli_coverage.sh`.

    Args:
        coverage_file: Path to `cli_coverage.json`, or None to skip.

    Returns:
        The invocation count, the transaction submission attempts and the coverage
        percentage, all None when the file is missing or empty.
    """
    empty: dict[str, int | float | None] = {"count": None, "submits": None, "coverage_pct": None}
    if coverage_file is None or not coverage_file.is_file():
        return empty
    try:
        report = json.loads(coverage_file.read_text(encoding="utf-8"))
        # One top-level entry, named after the tool it covers.
        tool, covered = next(iter(report.items()))
        count = int(covered[f"_count_{tool}"])
        coverage = float(covered[f"_coverage_{tool}"])
    except (OSError, ValueError, TypeError, KeyError, StopIteration, AttributeError):
        return empty
    return {"count": count, "submits": _submits(covered), "coverage_pct": coverage}


def _timing(summary: allure_results.ResultSummary) -> tuple[str | None, float]:
    """Derive when the testrun started and its wall clock duration.

    Args:
        summary: The Allure results summary with timing bounds.

    Returns:
        Tuple of (ISO-8601 start time or None, duration in seconds).
    """
    if summary.start_ms is None or summary.stop_ms is None:
        return None, 0.0
    began = datetime.datetime.fromtimestamp(summary.start_ms / MS_PER_SECOND, tz=datetime.UTC)
    return began.isoformat(), (summary.stop_ms - summary.start_ms) / MS_PER_SECOND


def build_document(
    results_dir: pl.Path,
    exit_code: int,
    step: str = DEFAULT_STEP,
    coverage_file: pl.Path | None = None,
    filtered: bool = False,
) -> dict[str, tp.Any]:
    """Build the statistics document for one testrun.

    Report unreadable result files on stderr without mixing diagnostics into
    the JSON output.

    Args:
        results_dir: The Allure results directory.
        exit_code: The testrun's exit code.
        step: The step name, for the upgrade path.
        coverage_file: Path to `cli_coverage.json`, or None.
        filtered: True when the run covered only a subset of the tests.

    Returns:
        The document to upload.

    Raises:
        NotADirectoryError: When the results directory does not exist.
    """
    if not results_dir.is_dir():
        err = f"Not a directory: {results_dir}"
        raise NotADirectoryError(err)

    summary = allure_results.summarize(results_dir)
    for fpath, error in summary.read_errors.items():
        print(f"Error: cannot read '{fpath}': {error}", file=sys.stderr)
    began, duration = _timing(summary)

    document = {
        "schema": SCHEMA,
        **_identity(step),
        "timestamp": began or _utc_now().isoformat(),
        "duration": duration,
        "exit_code": exit_code,
        "filtered": filtered,
        "release": bool(_typed_testrun_name()),
        "counts": summary.counts,
        "quality": {
            "never_run": summary.never_run,
            "no_history_id": summary.no_history_id,
            "read_errors": len(summary.read_errors),
        },
        "versions": _versions(),
        "commands": _commands(coverage_file),
    }
    return document


def get_args() -> argparse.Namespace:
    """Parse the command line.

    Returns:
        The parsed arguments.
    """
    parser = argparse.ArgumentParser(description=__doc__.partition("\n")[0])
    parser.add_argument("results_dir", type=pl.Path, help="Allure results directory")
    parser.add_argument("-e", "--exit-code", type=int, default=0, help="the testrun's exit code")
    parser.add_argument("-s", "--step", default=DEFAULT_STEP, help="step name, for upgrade testing")
    parser.add_argument(
        "-c", "--cli-coverage", type=pl.Path, default=None, help="path to cli_coverage.json"
    )
    parser.add_argument(
        "-f", "--filtered", action="store_true", help="the run covered a subset of the tests"
    )
    parser.add_argument(
        "-o", "--output", type=pl.Path, default=None, help="write here instead of stdout"
    )
    return parser.parse_args()


def main() -> int:
    """Write the statistics document.

    Returns:
        0 on success, 1 when the results directory cannot be read.
    """
    args = get_args()
    try:
        document = build_document(
            results_dir=args.results_dir,
            exit_code=args.exit_code,
            step=args.step,
            coverage_file=args.cli_coverage,
            filtered=args.filtered,
        )
    except OSError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    rendered = json.dumps(document, indent=2, sort_keys=True)
    if args.output:
        args.output.write_text(f"{rendered}\n", encoding="utf-8")
    else:
        print(rendered)
    return 0


if __name__ == "__main__":
    sys.exit(main())
