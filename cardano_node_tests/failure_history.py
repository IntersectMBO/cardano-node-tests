#!/usr/bin/env python3
"""Summarize the failures of earlier testruns for preliminary failure analysis.

Usage:
    failure_history.py <junit-xml-dir>

Each `<job_id>.xml` file in the directory is the JUnit XML of one earlier
failed testrun. For each of them, newest first, prints the run timestamp and
one line per failed/broken test (capped, with a '+N more' tail).

The JUnit files are too large for the AI failure analysis in CI to read, so
this gives it a digest it can compare the current failures with.
"""

import pathlib
import sys
import xml.etree.ElementTree as ET

# Cap the failed/broken enumeration so a mass-failure run cannot flood the
# consumer.
ENUM_LIMIT = 40
MSG_WIDTH = 100


def _get_failures(testsuite: ET.Element) -> list[str]:
    """Return one line per failed/broken test, sorted by test name.

    Args:
        testsuite: The JUnit `testsuite` element.

    Returns:
        Lines in the "<status>: <test name>: <message head>" form.
    """
    failures = []
    for testcase in testsuite.iter("testcase"):
        name = f"{testcase.get('classname')}.{testcase.get('name')}"
        for status, tag in (("failed", "failure"), ("broken", "error")):
            outcome = testcase.find(tag)
            if outcome is None:
                continue
            msg_lines = (outcome.get("message") or "").splitlines()
            msg_head = msg_lines[0] if msg_lines else ""
            failures.append((name, f"{status}: {name}: {msg_head[:MSG_WIDTH]}"))
    return [line for _, line in sorted(failures)]


def summarize_dir(history_dir: pathlib.Path) -> None:
    """Print a failure summary for every JUnit XML file in the directory.

    Args:
        history_dir: Directory with `<job_id>.xml` JUnit files.
    """
    runs: list[tuple[str, str, ET.Element]] = []
    for xml_file in history_dir.glob("*.xml"):
        runs.extend(
            (testsuite.get("timestamp") or "", xml_file.stem, testsuite)
            for testsuite in ET.parse(xml_file).getroot().iter("testsuite")
        )

    if not runs:
        print("No earlier failed testruns.")
        return

    for timestamp, job_id, testsuite in sorted(runs, reverse=True):
        print(f"== run {job_id}, started {timestamp} ==")
        failures = _get_failures(testsuite)
        for line in failures[:ENUM_LIMIT]:
            print(line)
        if len(failures) > ENUM_LIMIT:
            print(f"... +{len(failures) - ENUM_LIMIT} more failed/broken tests not listed")


def main() -> int:
    """Summarize the earlier testruns stored in the directory given on the command line.

    Returns:
        Process exit code: 0 on success, 2 on usage error.
    """
    if len(sys.argv) != 2:
        print(__doc__, file=sys.stderr)
        return 2

    summarize_dir(pathlib.Path(sys.argv[1]))
    return 0


if __name__ == "__main__":
    sys.exit(main())
