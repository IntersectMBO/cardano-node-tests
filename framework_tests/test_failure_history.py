"""Tests for the summary of earlier failed testruns."""

from cardano_node_tests import failure_history

_OLDER_RUN = """<?xml version="1.0" encoding="utf-8"?>
<testsuites name="pytest tests">
<testsuite name="pytest" errors="1" failures="1" skipped="1" tests="4"
           timestamp="2026-12-02T03:28:11.000000+00:00">
<testcase classname="tests.test_tx.TestTx" name="test_passed" time="1.0"/>
<testcase classname="tests.test_tx.TestTx" name="test_skipped" time="0.0">
<skipped type="pytest.skip" message="not in this era">details</skipped>
</testcase>
<testcase classname="tests.test_tx.TestTx" name="test_fee" time="2.0">
<failure message="AssertionError: Fee not found&#10;assert None">trace</failure>
</testcase>
<testcase classname="tests.test_pools.TestPool" name="test_setup" time="3.0">
<error message="RuntimeError: cluster is dead">trace</error>
</testcase>
</testsuite>
</testsuites>
"""

_NEWER_RUN = """<?xml version="1.0" encoding="utf-8"?>
<testsuites name="pytest tests">
<testsuite name="pytest" errors="0" failures="1" skipped="0" tests="1"
           timestamp="2026-12-03T03:33:17.000000+00:00">
<testcase classname="tests.test_tx.TestTx" name="test_fee" time="2.0">
<failure message="AssertionError: Fee not found">trace</failure>
</testcase>
</testsuite>
</testsuites>
"""

_LONG_NAME = "test_delegate_deregister[build_raw-plutus_v2-reference_script]@long"


def test_runs_newest_first_with_failed_and_broken_tests(tmp_path, capsys):
    """List only the failed and broken tests of every run, the newest run first."""
    (tmp_path / "701.xml").write_text(_OLDER_RUN, encoding="utf-8")
    (tmp_path / "702.xml").write_text(_NEWER_RUN, encoding="utf-8")

    failure_history.summarize_dir(tmp_path)

    assert capsys.readouterr().out.splitlines() == [
        "== run 702, started 2026-12-03T03:33:17.000000+00:00 ==",
        "failed: tests.test_tx.TestTx.test_fee: AssertionError: Fee not found",
        "== run 701, started 2026-12-02T03:28:11.000000+00:00 ==",
        "broken: tests.test_pools.TestPool.test_setup: RuntimeError: cluster is dead",
        "failed: tests.test_tx.TestTx.test_fee: AssertionError: Fee not found",
    ]


def test_long_message_is_cut_and_test_name_is_kept(tmp_path, capsys):
    """Cut a long message head, not the test name in front of it."""
    (tmp_path / "5.xml").write_text(
        '<testsuites><testsuite timestamp="2026-12-03T00:00:00+00:00">'
        f'<testcase classname="tests.TestDelegateAddr" name="{_LONG_NAME}">'
        f'<failure message="CLIError: {"x" * 300}">trace</failure></testcase>'
        "</testsuite></testsuites>",
        encoding="utf-8",
    )

    failure_history.summarize_dir(tmp_path)

    assert capsys.readouterr().out.splitlines()[1] == (
        f"failed: tests.TestDelegateAddr.{_LONG_NAME}: CLIError: {'x' * 90}"
    )


def test_mass_failure_is_capped(tmp_path, capsys):
    """Stop listing failures at the limit and say how many were left out."""
    testcases = "".join(
        f'<testcase classname="tests.TestMany" name="test_{num:02d}">'
        '<failure message="boom">trace</failure></testcase>'
        for num in range(43)
    )
    (tmp_path / "9.xml").write_text(
        f'<testsuites><testsuite timestamp="2026-12-03T00:00:00+00:00">{testcases}'
        "</testsuite></testsuites>",
        encoding="utf-8",
    )

    failure_history.summarize_dir(tmp_path)

    lines = capsys.readouterr().out.splitlines()
    assert len(lines) == 42
    assert lines[40] == "failed: tests.TestMany.test_39: boom"
    assert lines[41] == "... +3 more failed/broken tests not listed"


def test_no_earlier_runs(tmp_path, capsys):
    """Say so when the history holds no testrun."""
    failure_history.summarize_dir(tmp_path)

    assert capsys.readouterr().out == "No earlier failed testruns.\n"
