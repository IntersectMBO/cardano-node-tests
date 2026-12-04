"""Tests for rotation-aware log searches, ignore rules and expected messages checks."""

import logging
import os
import pathlib as pl
import re
import typing as tp
from collections import deque

import pytest

from cardano_node_tests.utils import cluster_nodes
from cardano_node_tests.utils import configuration
from cardano_node_tests.utils import framework_log
from cardano_node_tests.utils import log_errors
from cardano_node_tests.utils import logfiles
from cardano_node_tests.utils import temptools


class TestLogCursor:
    """Check independent incremental tail cursors and polling searches."""

    def test_position(self, tmp_path: pl.Path, monkeypatch: pytest.MonkeyPatch):
        """Record a byte offset, inode and wall-clock timestamp from one stat call."""
        logfile = tmp_path / "node.stdout"
        logfile.write_text("λ\n", encoding="utf-8")
        monkeypatch.setattr(logfiles.time, "time", lambda: 123.0)
        position = logfiles.get_log_position(logfile)
        assert position == (3, logfile.stat().st_ino, 123.0)

    def test_find_msgs(self, tmp_path: pl.Path):
        """Match multiple regexes, collapse duplicates and exclude old content."""
        logfile = tmp_path / "node.stdout"
        logfile.write_text("old\n", encoding="utf-8")
        offset, inode, timestamp = logfiles.get_log_position(logfile)
        with logfile.open("a", encoding="utf-8") as out:
            out.write("new 42\nother\n")
        found = logfiles.find_msgs(
            regexes=["old", r"new \d+", r"new \d+", "other", "missing"],
            logfile=logfile,
            seek_offset=offset,
            inode=inode,
            timestamp=timestamp,
        )
        assert found == {r"new \d+", "other"}

    def test_empty_regexes(self, tmp_path: pl.Path):
        """An empty message set needs no file search."""
        assert (
            logfiles.find_msgs(
                regexes=(), logfile=tmp_path / "missing", seek_offset=0, inode=0, timestamp=0
            )
            == set()
        )

    def test_append_during_search(self, tmp_path: pl.Path, monkeypatch: pytest.MonkeyPatch):
        """An append made during a search is still searched in the next round."""
        logfile = tmp_path / "node.stdout"
        logfile.write_text("old\n", encoding="utf-8")
        searches = logfiles.init_searches([logfile])
        cursor = searches[logfile]
        with logfile.open("a", encoding="utf-8") as out:
            out.write("first\n")
        before_search_size = logfile.stat().st_size
        real_search = logfiles.find_msgs_in_logs

        def append_after_read(**kwargs: tp.Any) -> list[str]:
            """Append after the reader finishes but before it returns its result."""
            lines = real_search(**kwargs)
            with logfile.open("a", encoding="utf-8") as out:
                out.write("second\n")
            return lines

        monkeypatch.setattr(logfiles, "find_msgs_in_logs", append_after_read)
        errors: dict[pl.Path, str] = {}
        assert logfiles.search_lines_round(
            searches=searches, regex="first|second", log_errors=errors
        ) == {logfile: ["first"]}
        assert cursor.seek_offset == before_search_size
        monkeypatch.setattr(logfiles, "find_msgs_in_logs", real_search)
        assert logfiles.search_lines_round(
            searches=searches, regex="first|second", log_errors=errors
        ) == {logfile: ["second"]}
        assert cursor.found == set()
        assert not errors
        assert not list(tmp_path.glob(".*.offset"))

    @pytest.mark.parametrize("intermediate_mtime", [100, 200])
    def test_closing_cursor_across_rotation(self, tmp_path: pl.Path, intermediate_mtime: int):
        """Read through a rotated closing cursor and leave later lines for the next scan."""
        logfile = tmp_path / "node.stdout"
        logfile.write_text("old\n", encoding="utf-8")
        searches = logfiles.init_searches([logfile])
        with logfile.open("a", encoding="utf-8") as out:
            out.write("before rotation\n")
        logfile.rename(tmp_path / "node.stdout.3")
        logfile.write_text("between rotations\n", encoding="utf-8")
        logfile.rename(tmp_path / "node.stdout.2")
        logfile.write_text("before cutoff\n", encoding="utf-8")
        ends = logfiles.init_searches([logfile])
        with logfile.open("a", encoding="utf-8") as out:
            out.write("after cutoff\n")
        logfile.rename(tmp_path / "node.stdout.1")
        logfile.write_text("after rotation\n", encoding="utf-8")
        # Neither equal timestamps nor a backward clock step may hide a rotation.
        for path in tmp_path.glob("node.stdout*"):
            os.utime(path, (100, 100))
        os.utime(tmp_path / "node.stdout.2", (intermediate_mtime, intermediate_mtime))

        errors: dict[pl.Path, str] = {}
        assert logfiles.search_lines_round(
            searches=searches, ends=ends, regex="old|before|between|after", log_errors=errors
        ) == {logfile: ["before rotation", "between rotations", "before cutoff"]}
        assert searches[logfile] == ends[logfile]
        assert logfiles.search_lines_round(
            searches=searches, regex="old|before|after", log_errors=errors
        ) == {logfile: ["after cutoff", "after rotation"]}
        assert not errors

    def test_numbered_live_log_cutoff(self, tmp_path: pl.Path):
        """Read the backup before the live file even when the live name ends in a number."""
        logfile = tmp_path / "node.2"
        logfile.write_text("old\n", encoding="utf-8")
        searches = logfiles.init_searches([logfile])
        with logfile.open("a", encoding="utf-8") as out:
            out.write("before rotation\n")
        logfile.rename(tmp_path / "node.2.1")
        logfile.write_text("after rotation\n", encoding="utf-8")
        (tmp_path / "node.2.other.1").write_text("unrelated\n", encoding="utf-8")
        ends = logfiles.init_searches([logfile])

        errors: dict[pl.Path, str] = {}
        assert logfiles.search_lines_round(
            searches=searches, ends=ends, regex=".", log_errors=errors
        ) == {logfile: ["before rotation", "after rotation"]}
        assert not errors

    def test_cutoff_without_opening_inode(self, tmp_path: pl.Path):
        """Stop at the closing inode even if the newer file has an earlier mtime."""
        logfile = tmp_path / "node.stdout"
        logfile.write_text("before cutoff\n", encoding="utf-8")
        end = logfiles.init_searches([logfile])[logfile]
        rotated = logfile.rename(tmp_path / "node.stdout.1")
        logfile.write_text("after cutoff\n", encoding="utf-8")
        os.utime(rotated, (200, 200))
        os.utime(logfile, (100, 100))

        assert logfiles.find_msgs_in_logs(
            logfile=logfile, regex="cutoff", seek_offset=0, timestamp=0, end=end
        ) == ["before cutoff"]

    @pytest.mark.parametrize("rotate_cutoff", [False, True])
    def test_json_line_across_rotation_and_cutoff(self, tmp_path: pl.Path, rotate_cutoff: bool):
        """Match split records only after the next file completes the line."""
        logfile = tmp_path / "node.stdout"
        logfile.write_text("old\n", encoding="utf-8")
        searches = logfiles.init_searches([logfile])
        with logfile.open("a", encoding="utf-8") as out:
            out.write('{"kind":"VoteAcquired"')
        rotated = logfile.rename(tmp_path / "node.stdout.1")
        logfile.write_text(',"seat":', encoding="utf-8")
        ends = logfiles.init_searches([logfile])
        errors: dict[pl.Path, str] = {}
        assert logfiles.search_lines_round(
            searches=searches,
            ends=ends,
            regex="VoteAcquired",
            log_errors=errors,
            join_rotated_lines=True,
        ) == {logfile: []}
        assert searches[logfile].inode == rotated.stat().st_ino
        assert searches[logfile].seek_offset == len(b"old\n")
        if rotate_cutoff:
            rotated.rename(tmp_path / "node.stdout.2")
            cutoff_file = logfile.rename(rotated)
            os.utime(cutoff_file, (100, 100))
        with logfile.open("a", encoding="utf-8") as out:
            out.write("0}\n")
        assert logfiles.search_lines_round(
            searches=searches, regex="VoteAcquired", log_errors=errors, join_rotated_lines=True
        ) == {logfile: ['{"kind":"VoteAcquired","seat":0}']}
        assert not errors

    @pytest.mark.parametrize("before_rotation", ["", '"seat":0,'])
    def test_joined_scan_opens_inside_split_record(self, tmp_path: pl.Path, before_rotation: str):
        """Discard the whole opening record even when its newline is in the next file."""
        logfile = tmp_path / "node.stdout"
        logfile.write_text("old\n{", encoding="utf-8")
        searches = logfiles.init_searches([logfile])
        opening = logfiles.get_log_position(logfile)
        with logfile.open("a", encoding="utf-8") as out:
            out.write(before_rotation)
        logfile.rename(tmp_path / "node.stdout.1")
        logfile.write_text('"kind":"VoteAcquired"', encoding="utf-8")

        errors: dict[pl.Path, str] = {}
        assert logfiles.search_lines_round(
            searches=searches, regex="VoteAcquired", log_errors=errors, join_rotated_lines=True
        ) == {logfile: []}
        assert (searches[logfile].seek_offset, searches[logfile].inode) == opening[:2]

        next_vote = '{"kind":"VoteAcquired","seat":1}'
        with logfile.open("a", encoding="utf-8") as out:
            out.write(f"}}\n{next_vote}\n")
        assert logfiles.search_lines_round(
            searches=searches, regex="VoteAcquired", log_errors=errors, join_rotated_lines=True
        ) == {logfile: [next_vote]}
        assert not errors

    def test_unbounded_joined_scan_keeps_partial_line(self, tmp_path: pl.Path):
        """Resume an unfinished record at the start of its line on the next poll."""
        logfile = tmp_path / "node.stdout"
        logfile.write_text("old\n", encoding="utf-8")
        searches = logfiles.init_searches([logfile])
        with logfile.open("a", encoding="utf-8") as out:
            out.write('{"kind":"VoteAcquired"')

        errors: dict[pl.Path, str] = {}
        assert logfiles.search_lines_round(
            searches=searches, regex="VoteAcquired", log_errors=errors, join_rotated_lines=True
        ) == {logfile: []}
        assert searches[logfile].seek_offset == len(b"old\n")

        with logfile.open("a", encoding="utf-8") as out:
            out.write("}\n")
        assert logfiles.search_lines_round(
            searches=searches, regex="VoteAcquired", log_errors=errors, join_rotated_lines=True
        ) == {logfile: ['{"kind":"VoteAcquired"}']}
        assert not errors

    @pytest.mark.parametrize("backup_tail", ["{", "previous record\n"])
    def test_joined_scan_cursor_after_rotation(self, tmp_path: pl.Path, backup_tail: str):
        """At byte zero, discard a continuation but retain a record that starts there."""
        logfile = tmp_path / "node.stdout"
        logfile.write_text(backup_tail, encoding="utf-8")
        logfile.rename(tmp_path / "node.stdout.1")
        logfile.touch()
        searches = logfiles.init_searches([logfile])
        errors: dict[pl.Path, str] = {}

        assert logfiles.search_lines_round(
            searches=searches, regex="VoteAcquired", log_errors=errors, join_rotated_lines=True
        ) == {logfile: []}
        assert searches[logfile].seek_offset == 0

        vote = '{"kind":"VoteAcquired","seat":1}'
        continuation = '"kind":"VoteAcquired","seat":0}\n' if backup_tail == "{" else ""
        logfile.write_text(f"{continuation}{vote}\n", encoding="utf-8")
        assert logfiles.search_lines_round(
            searches=searches, regex="VoteAcquired", log_errors=errors, join_rotated_lines=True
        ) == {logfile: [vote]}
        assert not errors

    @pytest.mark.parametrize("move_after_snapshot", [False, True])
    def test_joined_scan_retries_during_rollover(
        self, tmp_path: pl.Path, monkeypatch: pytest.MonkeyPatch, move_after_snapshot: bool
    ):
        """Retry when the preceding rotation moves but the live inode has not moved yet."""
        logfile = tmp_path / "node.stdout"
        backup = tmp_path / "node.stdout.1"
        older_backup = tmp_path / "node.stdout.2"
        backup.write_text("{", encoding="utf-8")
        logfile.touch()
        searches = logfiles.init_searches([logfile])
        logfile.write_text('"kind":"VoteAcquired","seat":0}\n', encoding="utf-8")
        vote = '{"kind":"VoteAcquired","seat":1}'

        def finish_rollover(_delay: float) -> None:
            logfile.rename(backup)
            logfile.write_text(f"{vote}\n", encoding="utf-8")

        monkeypatch.setattr(logfiles.time, "sleep", finish_rollover)
        if move_after_snapshot:
            take_snapshot = logfiles._log_rotation_snapshot

            def snapshot_then_move(
                path: pl.Path, *, numbered_order: bool
            ) -> list[logfiles.RotableLog]:
                snapshot = take_snapshot(path, numbered_order=numbered_order)
                if not older_backup.exists():
                    backup.rename(older_backup)
                return snapshot

            monkeypatch.setattr(logfiles, "_log_rotation_snapshot", snapshot_then_move)
        else:
            backup.rename(older_backup)

        errors: dict[pl.Path, str] = {}
        assert logfiles.search_lines_round(
            searches=searches, regex="VoteAcquired", log_errors=errors, join_rotated_lines=True
        ) == {logfile: [vote]}
        assert not errors

    def test_closing_cursor_in_partial_line(self, tmp_path: pl.Path):
        """Resume from the start of a line that was incomplete at cutoff."""
        logfile = tmp_path / "node.stdout"
        logfile.write_text("old\n", encoding="utf-8")
        searches = logfiles.init_searches([logfile])
        with logfile.open("a", encoding="utf-8") as out:
            out.write("first\npartial")
        ends = logfiles.init_searches([logfile])
        with logfile.open("a", encoding="utf-8") as out:
            out.write(" line\n")

        errors: dict[pl.Path, str] = {}
        assert logfiles.search_lines_round(
            searches=searches, ends=ends, regex="first|partial", log_errors=errors
        ) == {logfile: ["first"]}
        assert searches[logfile].seek_offset == len(b"old\nfirst\n")
        assert logfiles.search_lines_round(
            searches=searches, regex="first|partial", log_errors=errors
        ) == {logfile: ["partial line"]}
        assert not errors

    def test_cursor_capture_during_rotation(
        self, tmp_path: pl.Path, monkeypatch: pytest.MonkeyPatch
    ):
        """Retry cursor capture after a rotation has briefly removed the live path."""
        logfile = tmp_path / "node.stdout"
        logfile.write_text("old\n", encoding="utf-8")
        logfile.rename(tmp_path / "node.stdout.1")

        def reopen_log(_delay: float) -> None:
            logfile.write_text("new\n", encoding="utf-8")

        monkeypatch.setattr(logfiles.time, "sleep", reopen_log)
        cursor = logfiles.init_searches([logfile])[logfile]
        assert cursor.inode == logfile.stat().st_ino
        assert cursor.seek_offset == len(b"new\n")

    def test_rotation(self, tmp_path: pl.Path):
        """Follow the old inode after rotation and include the new live file."""
        logfile = tmp_path / "node.stdout"
        logfile.write_text("old\n", encoding="utf-8")
        searches = logfiles.init_searches([logfile])
        with logfile.open("a", encoding="utf-8") as out:
            out.write("rotated\n")
        logfile.rename(tmp_path / "node.stdout.1")
        logfile.write_text("live\n", encoding="utf-8")
        errors: dict[pl.Path, str] = {}
        logfiles.search_round(
            searches=searches,
            missing_msgs=lambda cursor: {"old", "rotated", "live"} - cursor.found,
            log_errors=errors,
        )
        assert searches[logfile].found == {"rotated", "live"}
        assert searches[logfile].inode == logfile.stat().st_ino
        assert not errors

    @pytest.mark.parametrize("fail_at", ("position", "search"))
    def test_failure_and_recovery(
        self, tmp_path: pl.Path, monkeypatch: pytest.MonkeyPatch, fail_at: str
    ):
        """Failures keep cursors and only the latest per-file error; recovery clears it."""
        paths = [tmp_path / "node1.stdout", tmp_path / "node2.stdout"]
        for path in paths:
            path.write_text("old\n", encoding="utf-8")
        searches = logfiles.init_searches(paths)
        initial = [(s.seek_offset, s.inode, s.timestamp) for s in searches.values()]
        for path in paths:
            with path.open("a", encoding="utf-8") as out:
                out.write("new\n")
        target = "get_log_position" if fail_at == "position" else "find_msgs"
        original = getattr(logfiles, target)
        failure = "first rotation"

        def fail(*_args: tp.Any, **_kwargs: tp.Any) -> tp.NoReturn:
            """Simulate rotation exhausting the reader's retries."""
            raise FileNotFoundError(failure)

        monkeypatch.setattr(logfiles, target, fail)
        errors: dict[pl.Path, str] = {}
        for failure in ("first rotation", "last rotation"):
            logfiles.search_round(
                searches=searches, missing_msgs=lambda s: {"new"} - s.found, log_errors=errors
            )
            assert [(s.seek_offset, s.inode, s.timestamp) for s in searches.values()] == initial
            assert all(not s.found for s in searches.values())
            assert len(errors) == 2
            assert all(failure in error for error in errors.values())

        monkeypatch.setattr(logfiles, target, original)
        logfiles.search_round(
            searches=searches, missing_msgs=lambda s: {"new"} - s.found, log_errors=errors
        )
        assert not errors
        assert all(s.found == {"new"} for s in searches.values())
        assert all(s.seek_offset == path.stat().st_size for path, s in searches.items())

    def test_skip_complete_cursor(self, tmp_path: pl.Path):
        """A cursor with no missing messages is not touched, even if its file is gone."""
        logfile = tmp_path / "node.stdout"
        logfile.touch()
        searches = logfiles.init_searches([logfile])
        searches[logfile].found.add("done")
        logfile.unlink()
        errors: dict[pl.Path, str] = {}
        logfiles.search_round(
            searches=searches, missing_msgs=lambda s: {"done"} - s.found, log_errors=errors
        )
        assert not errors

    def test_expired_deadline(self, tmp_path: pl.Path, monkeypatch: pytest.MonkeyPatch):
        """A caller-started search still gets one final round after its deadline."""
        logfile = tmp_path / "node.stdout"
        logfile.write_text("old\n", encoding="utf-8")
        searches = logfiles.init_searches([logfile])
        with logfile.open("a", encoding="utf-8") as out:
            out.write("new\n")
        monkeypatch.setattr(logfiles.time, "monotonic", lambda: 10.0)
        errors = logfiles.search_logs_until(
            searches=searches, regexes=["new", "missing"], deadline=9, search_step_sec=30
        )
        assert searches[logfile].found == {"new"}
        assert not errors

    @pytest.mark.parametrize("stop_on", ((), ("stop",)))
    def test_wait_for_msgs(
        self, tmp_path: pl.Path, monkeypatch: pytest.MonkeyPatch, stop_on: tuple[str, ...]
    ):
        """Wait only for new content, cap sleep at the deadline, and honor stop_on."""
        logfile = tmp_path / "node.stdout"
        logfile.write_text("old\n", encoding="utf-8")
        sleeps: list[float] = []

        def sleep(seconds: float) -> None:
            """Write the outcome during the first polling delay."""
            sleeps.append(seconds)
            with logfile.open("a", encoding="utf-8") as out:
                out.write("stop\n" if stop_on else "new\n")

        monkeypatch.setattr(logfiles.time, "sleep", sleep)
        monkeypatch.setattr(logfiles.time, "monotonic", lambda: 10.0)
        found, errors = logfiles.wait_for_msgs(
            logfile=logfile, regexes=["new"], stop_on=stop_on, deadline=12, search_step_sec=30
        )
        assert found == ({"stop"} if stop_on else {"new"})
        assert sleeps == [2.0]
        assert not errors

    @pytest.mark.parametrize("stop_on", ((), ("stop",)))
    def test_search_logs_until(
        self, tmp_path: pl.Path, monkeypatch: pytest.MonkeyPatch, stop_on: tuple[str, ...]
    ):
        """Require all logs to match, unless a stop message appears in any log."""
        paths = [tmp_path / "node1.stdout", tmp_path / "node2.stdout"]
        for path in paths:
            path.touch()
        searches = logfiles.init_searches(paths)
        paths[0].write_text("new\n", encoding="utf-8")
        sleeps: list[float] = []

        def sleep(seconds: float) -> None:
            """Supply the second log's outcome after one configured delay."""
            sleeps.append(seconds)
            paths[1].write_text("stop\n" if stop_on else "new\n", encoding="utf-8")

        monkeypatch.setattr(logfiles.time, "sleep", sleep)
        monkeypatch.setattr(logfiles.time, "monotonic", lambda: 10.0)
        errors = logfiles.search_logs_until(
            searches=searches, regexes=["new"], stop_on=stop_on, deadline=20, search_step_sec=3
        )
        assert searches[paths[0]].found == {"new"}
        assert searches[paths[1]].found == ({"stop"} if stop_on else {"new"})
        assert sleeps == [3.0]
        assert not errors


@pytest.fixture(autouse=True)
def _reset_logged_warnings():
    """Reset the warn-once dedup cache, so tests don't depend on the execution order."""
    log_errors._warn_once.cache_clear()


@pytest.fixture
def cluster_env(tmp_path: pl.Path, monkeypatch: pytest.MonkeyPatch) -> cluster_nodes.ClusterEnv:
    """Return a `ClusterEnv` pointing to a temp state dir.

    Patch `get_cluster_env` and `get_basetemp` so that both the ignore rules files
    and the lock file land under `tmp_path`.
    """
    state_dir = tmp_path / "state-cluster0"
    state_dir.mkdir()
    env = cluster_nodes.ClusterEnv(
        socket_path=state_dir / "relay1.socket",
        state_dir=state_dir,
        work_dir=tmp_path,
        instance_num=0,
        cluster_era="conway",
        command_era="conway",
    )
    monkeypatch.setattr(cluster_nodes, "get_cluster_env", lambda: env)
    monkeypatch.setattr(temptools, "get_basetemp", lambda: tmp_path)
    return env


def test_ignore_rules_roundtrip(cluster_env: cluster_nodes.ClusterEnv):
    """Check that a rule written by `add_ignore_rule` is parsed back unchanged.

    The regex contains ";;", the separator used in the rules file format. The parser
    must split only on the first two separators, so the regex survives the round trip
    (and comes back without a trailing newline).
    """
    log_errors.add_ignore_rule(
        files_glob="*.stdout", regex="err;;or.*fai;;l", ignore_file_id="test_id"
    )

    rules = log_errors._get_ignore_rules(cluster_env=cluster_env, timestamp=1000.0)
    assert rules == [("*.stdout", "err;;or.*fai;;l")]


@pytest.mark.parametrize(
    ("skip_after", "expected_kept"),
    (
        pytest.param(0.0, True, id="no_expiry"),
        pytest.param(999.0, False, id="expired"),
        pytest.param(1000.0, True, id="boundary"),
        pytest.param(1001.0, True, id="not_expired"),
    ),
)
def test_ignore_rules_expiry(
    cluster_env: cluster_nodes.ClusterEnv, skip_after: float, expected_kept: bool
):
    """Check rule expiration against the timestamp of the last log check.

    A rule expires only when `0 < skip_after < timestamp`. A rule with `skip_after=0.0`
    never expires.
    """
    log_errors.add_ignore_rule(
        files_glob="*", regex="foo", ignore_file_id="test_id", skip_after=skip_after
    )

    rules = log_errors._get_ignore_rules(cluster_env=cluster_env, timestamp=1000.0)
    assert rules == ([("*", "foo")] if expected_kept else [])


@pytest.mark.parametrize(
    "malformed_line",
    (
        pytest.param("not a rule", id="no_separator"),
        pytest.param("*.stdout;;no regex part", id="one_separator"),
        pytest.param("*.stdout;;not_a_float;;regex", id="invalid_expire_time"),
        pytest.param("*.stdout;;nan;;regex", id="nan_expire_time"),
        pytest.param("*.stdout;;inf;;regex", id="inf_expire_time"),
        pytest.param("*.stdout;;-1.0;;regex", id="negative_expire_time"),
    ),
)
def test_ignore_rules_skip_malformed_lines(
    cluster_env: cluster_nodes.ClusterEnv,
    caplog: pytest.LogCaptureFixture,
    malformed_line: str,
):
    """Check that a malformed line is skipped with a warning and doesn't crash the parsing.

    A crash while parsing ignore rules would abort the whole log check and poison every
    subsequent log check on the cluster instance. Valid rules on other lines are still
    parsed. Blank lines are skipped silently.
    """
    rules_file = cluster_env.state_dir / f"{log_errors.ERRORS_IGNORE_FILE_NAME}_test_id"
    rules_file.write_text(f"\n{malformed_line}\n*.stdout;;0.0;;valid\n", encoding="utf-8")

    with caplog.at_level(logging.WARNING):
        rules = log_errors._get_ignore_rules(cluster_env=cluster_env, timestamp=1000.0)

    assert rules == [("*.stdout", "valid")]
    malformed_warnings = [r for r in caplog.records if "malformed ignore rule" in r.message]
    assert len(malformed_warnings) == 1

    # Repeated parsing must not log the same warning again
    with caplog.at_level(logging.WARNING):
        log_errors._get_ignore_rules(cluster_env=cluster_env, timestamp=1000.0)
    malformed_warnings = [r for r in caplog.records if "malformed ignore rule" in r.message]
    assert len(malformed_warnings) == 1


@pytest.mark.parametrize(
    ("files_glob", "regex", "match"),
    (
        pytest.param("*.std;;out", "regex", "must not", id="separator_in_glob"),
        pytest.param("*.std\nout", "regex", "must not", id="newline_in_glob"),
        pytest.param("*.stdout", "re\ngex", "must not", id="newline_in_regex"),
        pytest.param("*.stdout", "re\rgex", "must not", id="carriage_return_in_regex"),
        pytest.param("*.stdout", "", "empty string", id="empty_regex"),
        pytest.param("*.stdout", "a*|foo", "empty string", id="matches_empty_string"),
        pytest.param("*.stdout", "foo(", "not valid", id="regex_not_valid"),
        pytest.param("*.stdout", "(?i)foo", "not valid", id="global_flag_mid_pattern"),
        pytest.param("*.stdout", r"\N{BULLET}err", "not valid", id="str_only_escape"),
    ),
)
def test_add_ignore_rule_validation(
    cluster_env: cluster_nodes.ClusterEnv, files_glob: str, regex: str, match: str
):
    """Check that a hazardous ignore rule is rejected and nothing is written.

    A files glob with ";;" or a newline in the glob or the regex would corrupt the
    line-based rules file format. A regex matching an empty string would suppress all
    errors for the matching files. A regex that doesn't compile, or that cannot be
    combined into an alternation with other rules, would crash every log check.
    """
    with pytest.raises(ValueError, match=match):
        log_errors.add_ignore_rule(files_glob=files_glob, regex=regex, ignore_file_id="test_id")

    assert not list(cluster_env.state_dir.glob(f"{log_errors.ERRORS_IGNORE_FILE_NAME}_*"))


@pytest.mark.parametrize("skip_after", (float("nan"), float("inf"), -1.0))
@pytest.mark.usefixtures("cluster_env")
def test_add_ignore_rule_invalid_skip_after(skip_after: float):
    """Check that a non-finite or negative rule expire time is rejected.

    Such expire time would silently turn "expire after X" into "never expire".
    """
    with pytest.raises(ValueError, match="skip_after"):
        log_errors.add_ignore_rule(
            files_glob="*.stdout", regex="foo", ignore_file_id="test_id", skip_after=skip_after
        )


def test_ignore_rules_multiple_files(cluster_env: cluster_nodes.ClusterEnv):
    """Check that rules are collected from all ignore files in the state dir."""
    log_errors.add_ignore_rule(files_glob="*.stdout", regex="foo", ignore_file_id="id1")
    log_errors.add_ignore_rule(files_glob="*.stderr", regex="bar", ignore_file_id="id2")

    rules = log_errors._get_ignore_rules(cluster_env=cluster_env, timestamp=1000.0)
    assert sorted(rules) == [("*.stderr", "bar"), ("*.stdout", "foo")]


def test_ignore_rules_append_same_file(cluster_env: cluster_nodes.ClusterEnv):
    """Check that rules with the same id are appended to a single file and all parsed."""
    log_errors.add_ignore_rule(files_glob="*.stdout", regex="foo", ignore_file_id="id1")
    log_errors.add_ignore_rule(files_glob="*.stderr", regex="bar", ignore_file_id="id1")

    rules_files = list(cluster_env.state_dir.glob(f"{log_errors.ERRORS_IGNORE_FILE_NAME}_*"))
    assert len(rules_files) == 1

    rules = log_errors._get_ignore_rules(cluster_env=cluster_env, timestamp=1000.0)
    assert rules == [("*.stdout", "foo"), ("*.stderr", "bar")]


def test_clean_ignore_rules(cluster_env: cluster_nodes.ClusterEnv):
    """Check that `clean_ignore_rules` removes only the file with the given id."""
    log_errors.add_ignore_rule(files_glob="*", regex="foo", ignore_file_id="id1")
    log_errors.add_ignore_rule(files_glob="*", regex="bar", ignore_file_id="id2")

    log_errors.clean_ignore_rules(ignore_file_id="id1")

    assert not (cluster_env.state_dir / f"{log_errors.ERRORS_IGNORE_FILE_NAME}_id1").exists()
    rules = log_errors._get_ignore_rules(cluster_env=cluster_env, timestamp=1000.0)
    assert rules == [("*", "bar")]


def test_expect_messages_with_current_directory(tmp_path: pl.Path, monkeypatch: pytest.MonkeyPatch):
    """Find expected messages when the log directory is given as Path('.')."""
    monkeypatch.chdir(tmp_path)
    logfile = _write_log(state_dir=tmp_path, name="node.stdout", content="before\n")

    with (
        logfiles.expect_messages([("*.stdout", "expected message")], state_dir=pl.Path()),
        logfile.open("a", encoding="utf-8") as outfile,
    ):
        outfile.write("expected message\n")


def test_expect_errors_checks_new_lines(cluster_env: cluster_nodes.ClusterEnv):
    """Ignore expected errors during scanning and require a new occurrence in the context."""
    logfile = _write_log(
        state_dir=cluster_env.state_dir, name="node1.stdout", content="expected error\n"
    )
    expected_errors = [("*.stdout", "expected error")]

    with log_errors.expect_errors(expected_errors, worker_id="id1"):
        with logfile.open("a", encoding="utf-8") as infile:
            infile.write("expected error\n")
        assert log_errors.search_cluster_logs() == []

    with (
        pytest.raises(AssertionError, match="No line matching `expected error`"),
        log_errors.expect_errors(expected_errors, worker_id="id1"),
    ):
        pass


@pytest.mark.parametrize(
    ("ignore_rules", "regexes", "expected"),
    (
        pytest.param([("node1.stdout", "foo")], [], "foo", id="glob_match"),
        pytest.param([("*.stderr", "foo")], [], "nothing_to_ignore", id="glob_no_match"),
        pytest.param([], [], "nothing_to_ignore", id="empty"),
        pytest.param([("*.stdout", "foo")], ["foo"], "foo", id="dedup"),
    ),
)
def test_get_ignore_regex(ignore_rules: list[tuple[str, str]], regexes: list[str], expected: str):
    """Check combining of global regexes and file-specific ignore rules.

    Rules are applied only when their file glob matches the log file name, duplicates
    are folded, and an empty result falls back to a placeholder regex.
    """
    regex = log_errors._get_ignore_regex(
        ignore_rules=ignore_rules, regexes=regexes, logfile=pl.Path("/tmp/node1.stdout")
    )
    assert regex == expected


def test_get_ignore_regex_multiple():
    """Check that multiple applicable regexes are combined into an alternation."""
    regex = log_errors._get_ignore_regex(
        ignore_rules=[("*.stdout", "foo")], regexes=["bar"], logfile=pl.Path("/tmp/node1.stdout")
    )
    assert sorted(regex.split("|")) == ["bar", "foo"]


def test_get_ignore_regex_skips_hazardous(caplog: pytest.LogCaptureFixture):
    """Check that hazardous regexes from ignore rules are skipped with a warning.

    An empty regex (or a regex matching an empty string) would suppress all errors for
    the matching files. A regex that doesn't compile, that uses global inline flags that
    are not valid mid-pattern, or that conflicts with another rule (a redefined group
    name - the first rule in sorted order wins) would crash every log check on compile.
    Such regexes can appear in hand-edited rules files. Valid regexes are kept.
    """
    with caplog.at_level(logging.WARNING):
        regex = log_errors._get_ignore_regex(
            ignore_rules=[
                ("*.stdout", ""),
                ("*.stdout", "b*|bar"),
                ("*.stdout", "unbalanced("),
                ("*.stdout", "(?s)dotall"),
                ("*.stdout", "(?P<g>aaa)"),
                ("*.stdout", "(?P<g>bbb)"),
                ("*.stdout", r"\N{BULLET}err"),
                ("*.stdout", "kept1"),
            ],
            regexes=["kept2"],
            logfile=pl.Path("/tmp/node1.stdout"),
        )

    assert sorted(regex.split("|")) == ["(?P<g>aaa)", "kept1", "kept2"]
    assert re.compile(f"x|{regex}")
    skip_warnings = [r for r in caplog.records if "Skipping ignore regex" in r.message]
    assert len(skip_warnings) == 6


def _write_log(state_dir: pl.Path, name: str, content: str) -> pl.Path:
    """Create a log file with the given content and return its path."""
    logfile = state_dir / name
    logfile.write_text(content, encoding="utf-8")
    return logfile


def test_check_msgs_present(tmp_path: pl.Path):
    """Check that no errors are reported when the expected message is in the log."""
    logfile = _write_log(state_dir=tmp_path, name="node1.stdout", content="foo\nexpected msg\n")

    errors = logfiles.check_msgs_presence_in_logs(
        regex_pairs=[("*.stdout", "expected msg")],
        seek_offsets={str(logfile): (0, logfile.stat().st_ino)},
        state_dir=tmp_path,
        timestamp=0.0,
    )
    assert errors == []


def test_check_msgs_missing(tmp_path: pl.Path):
    """Check that a missing expected message is reported."""
    logfile = _write_log(state_dir=tmp_path, name="node1.stdout", content="foo\nbar\n")

    errors = logfiles.check_msgs_presence_in_logs(
        regex_pairs=[("*.stdout", "expected msg")],
        seek_offsets={str(logfile): (0, logfile.stat().st_ino)},
        state_dir=tmp_path,
        timestamp=0.0,
    )
    assert len(errors) == 1
    assert "No line matching" in errors[0]


def test_check_msgs_no_files_matched(tmp_path: pl.Path):
    """Check that a glob matching no log file is reported instead of silently passing."""
    logfile = _write_log(state_dir=tmp_path, name="node1.stdout", content="foo\n")

    errors = logfiles.check_msgs_presence_in_logs(
        regex_pairs=[("*.stderr", "expected msg")],
        seek_offsets={str(logfile): (0, logfile.stat().st_ino)},
        state_dir=tmp_path,
        timestamp=0.0,
    )
    assert errors == [f"No files matched glob '*.stderr' in '{tmp_path}'."]


def test_check_msgs_dotted_dir_in_path(tmp_path: pl.Path):
    """Check that log files are not skipped as rotated because of dots in parent dirs.

    Only the file *name* decides whether a file is a rotated log. A parent directory
    like "build.123" must not cause the file to be treated as rotated and skipped,
    which would silently pass the check.
    """
    state_dir = tmp_path / "build.123"
    state_dir.mkdir()
    logfile = _write_log(state_dir=state_dir, name="node1.stdout", content="foo\n")

    errors = logfiles.check_msgs_presence_in_logs(
        regex_pairs=[("*.stdout", "expected msg")],
        seek_offsets={str(logfile): (0, logfile.stat().st_ino)},
        state_dir=state_dir,
        timestamp=0.0,
    )
    assert len(errors) == 1
    assert "No line matching" in errors[0]


def test_check_msgs_rotated_file_skipped(tmp_path: pl.Path):
    """Check that rotated log files in the offsets mapping are not searched directly.

    Rotated files are searched via `_get_rotated_logs` of the live log file, so a
    rotated file name in the offsets mapping is skipped and doesn't produce an error
    on its own.
    """
    logfile = _write_log(state_dir=tmp_path, name="node1.stdout", content="expected msg\n")
    rotated = _write_log(state_dir=tmp_path, name="node1.stdout.1", content="foo\n")

    errors = logfiles.check_msgs_presence_in_logs(
        regex_pairs=[("*.stdout*", "expected msg")],
        seek_offsets={
            str(logfile): (0, logfile.stat().st_ino),
            str(rotated): (0, rotated.stat().st_ino),
        },
        state_dir=tmp_path,
        timestamp=0.0,
    )
    assert errors == []


def test_check_msgs_only_rotated_matched(tmp_path: pl.Path):
    """Check that a glob matching only rotated log files is reported.

    Rotated files are filtered out before the "no files matched" check, so a glob
    whose only matches are rotated file names is reported as matching no files.
    """
    rotated = _write_log(state_dir=tmp_path, name="node1.stdout.1", content="expected msg\n")

    errors = logfiles.check_msgs_presence_in_logs(
        regex_pairs=[("*.stdout*", "expected msg")],
        seek_offsets={str(rotated): (0, rotated.stat().st_ino)},
        state_dir=tmp_path,
        timestamp=0.0,
    )
    assert len(errors) == 1
    assert "No files matched glob" in errors[0]


def test_check_msgs_dotted_file_name(tmp_path: pl.Path):
    """Check that a live log file with dots and digits in its name is not skipped.

    A name like "node-1.2.stdout" must not be treated as a rotated log file - only
    names *ending* with a dot and digits are rotated logs.
    """
    logfile = _write_log(state_dir=tmp_path, name="node-1.2.stdout", content="expected msg\n")

    errors = logfiles.check_msgs_presence_in_logs(
        regex_pairs=[("*.stdout", "expected msg")],
        seek_offsets={str(logfile): (0, logfile.stat().st_ino)},
        state_dir=tmp_path,
        timestamp=0.0,
    )
    assert errors == []


def test_check_msgs_found_in_rotated(tmp_path: pl.Path):
    """Check that the expected message is found in a rotated version of the log file.

    The search of a live log file traverses its rotated versions, so a message that
    was rotated away is still found.
    """
    rotated = _write_log(state_dir=tmp_path, name="node1.stdout.1", content="expected msg\n")
    logfile = _write_log(state_dir=tmp_path, name="node1.stdout", content="foo\n")
    # Make the rotated file older than the live file
    live_mtime = logfile.stat().st_mtime
    os.utime(rotated, (live_mtime - 10, live_mtime - 10))

    errors = logfiles.check_msgs_presence_in_logs(
        regex_pairs=[("*.stdout", "expected msg")],
        seek_offsets={str(logfile): (0, logfile.stat().st_ino)},
        state_dir=tmp_path,
        timestamp=0.0,
    )
    assert errors == []


@pytest.mark.parametrize("msg_before_offset", (True, False), ids=("before_offset", "after_offset"))
def test_check_msgs_seek_offset(tmp_path: pl.Path, msg_before_offset: bool):
    """Check that the search starts at the recorded seek offset.

    A message before the offset is not found, a message after the offset is found.
    """
    first_line = "expected msg\n" if msg_before_offset else "foo\n"
    second_line = "bar\n" if msg_before_offset else "expected msg\n"
    logfile = _write_log(state_dir=tmp_path, name="node1.stdout", content=first_line + second_line)

    errors = logfiles.check_msgs_presence_in_logs(
        regex_pairs=[("*.stdout", "expected msg")],
        seek_offsets={str(logfile): (len(first_line), logfile.stat().st_ino)},
        state_dir=tmp_path,
        timestamp=0.0,
    )
    if msg_before_offset:
        assert len(errors) == 1
        assert "No line matching" in errors[0]
    else:
        assert errors == []


def test_offset_file_roundtrip(tmp_path: pl.Path):
    """Check that the seek offset, inode and timestamp survive the offset file round trip."""
    offset_file = tmp_path / ".node1.stdout.offset"
    logfiles._write_offset_file(offset_file=offset_file, seek=1234, inode=56, timestamp=789.5)

    assert logfiles._read_offset_file(offset_file=offset_file) == (1234, 56, 789.5)


def test_write_offset_file_preserves_other_cursor(tmp_path: pl.Path):
    """Saving an offset must not overwrite another search's cursor at a distinct path."""
    offset_file = tmp_path / "search.offset"
    other_offset_file = tmp_path / "search.offset.tmp"
    logfiles._write_offset_file(offset_file=other_offset_file, seek=10, inode=20, timestamp=30.0)
    logfiles._write_offset_file(offset_file=offset_file, seek=40, inode=50, timestamp=60.0)

    assert logfiles.load_search_state(offset_file) == (40, 60.0, 50)
    assert logfiles.load_search_state(other_offset_file) == (10, 30.0, 20)
    assert set(tmp_path.iterdir()) == {offset_file, other_offset_file}


@pytest.mark.parametrize(
    ("content", "expected"),
    (
        pytest.param("1234\n", (1234, None, None), id="missing_inode"),
        pytest.param("garbage\n", (0, None, None), id="garbage"),
        pytest.param("123\nabc\n", (123, None, None), id="corrupt_inode"),
        pytest.param("123\n45\n", (123, 45, None), id="missing_timestamp"),
        pytest.param("123\n45\nbad\n", (123, 45, None), id="corrupt_timestamp"),
        pytest.param("123\n45\ninf\n", (123, 45, None), id="inf_timestamp"),
        pytest.param("123\n45\nnan\n", (123, 45, None), id="nan_timestamp"),
        pytest.param("123\n45\n-1.0\n", (123, 45, None), id="negative_timestamp"),
        pytest.param(None, (0, None, None), id="missing_file"),
    ),
)
def test_read_offset_file_fallback(
    tmp_path: pl.Path, content: str | None, expected: tuple[int, int | None, float | None]
):
    """Check reading of an incomplete or invalid or missing offset file."""
    offset_file = tmp_path / ".node1.stdout.offset"
    if content is not None:
        offset_file.write_text(content, encoding="utf-8")

    assert logfiles._read_offset_file(offset_file=offset_file) == expected


def test_rotated_logs_seek_by_inode(tmp_path: pl.Path):
    """Check that the seek offset is applied to the file with the matching inode."""
    rotated = _write_log(state_dir=tmp_path, name="node1.stdout.1", content="old content\n")
    logfile = _write_log(state_dir=tmp_path, name="node1.stdout", content="new content\n")
    live_mtime = logfile.stat().st_mtime
    os.utime(rotated, (live_mtime - 10, live_mtime - 10))

    records = logfiles._get_rotated_logs(
        logfile=logfile, seek=5, timestamp=0.0, inode=rotated.stat().st_ino
    )
    assert [(r.logfile, r.seek) for r in records] == [(rotated, 5), (logfile, 0)]


def test_rotated_logs_unmodified_seek_file_included(tmp_path: pl.Path):
    """Check that the file the seek offset was recorded for is always included.

    The file is included with the seek offset applied even when it was not modified since
    the last search. Content before the seek offset was already searched, so this cannot
    report anything twice, and content appended with a coarse modification time equal to
    the last search time is not lost.
    """
    rotated = _write_log(state_dir=tmp_path, name="node1.stdout.1", content="old content\n")
    logfile = _write_log(state_dir=tmp_path, name="node1.stdout", content="new content\n")
    live_mtime = logfile.stat().st_mtime
    os.utime(rotated, (live_mtime - 10, live_mtime - 10))

    records = logfiles._get_rotated_logs(
        logfile=logfile, seek=5, timestamp=live_mtime - 5, inode=rotated.stat().st_ino
    )
    assert [(r.logfile, r.seek) for r in records] == [(rotated, 5), (logfile, 0)]


def test_rotated_logs_seek_dropped_for_missing_file(tmp_path: pl.Path):
    """Check that the seek offset is dropped when its file no longer exists.

    When no listed file matches the recorded inode, the seek offset must not be applied
    to another file, as that would skip unsearched content.
    """
    rotated = _write_log(state_dir=tmp_path, name="node1.stdout.1", content="old content\n")
    logfile = _write_log(state_dir=tmp_path, name="node1.stdout", content="new content\n")
    live_mtime = logfile.stat().st_mtime
    os.utime(rotated, (live_mtime - 10, live_mtime - 10))
    missing_inode = rotated.stat().st_ino + logfile.stat().st_ino + 1

    records = logfiles._get_rotated_logs(
        logfile=logfile, seek=5, timestamp=0.0, inode=missing_inode
    )
    assert [(r.logfile, r.seek) for r in records] == [(rotated, 0), (logfile, 0)]


def test_rotated_logs_live_file_always_included(tmp_path: pl.Path):
    """Check that the live log file is included even when unmodified since the last search.

    The live log file inode differs from the recorded inode (the file is fresh after
    rotation), so the file is included purely because it is the live log file.
    """
    logfile = _write_log(state_dir=tmp_path, name="node1.stdout", content="content\n")
    live_mtime = logfile.stat().st_mtime

    records = logfiles._get_rotated_logs(
        logfile=logfile, seek=3, timestamp=live_mtime + 10, inode=logfile.stat().st_ino + 1
    )
    assert [(r.logfile, r.seek) for r in records] == [(logfile, 0)]


def test_rotated_logs_live_file_included_without_inode(tmp_path: pl.Path):
    """Check that the unmodified live log file is included also when the inode is unknown."""
    logfile = _write_log(state_dir=tmp_path, name="node1.stdout", content="content\n")
    live_mtime = logfile.stat().st_mtime

    records = logfiles._get_rotated_logs(
        logfile=logfile, seek=3, timestamp=live_mtime + 10, inode=None
    )
    assert [(r.logfile, r.seek) for r in records] == [(logfile, 3)]


def test_rotated_logs_seek_without_inode(tmp_path: pl.Path):
    """Check that without a known inode the seek offset is applied to the oldest file."""
    rotated = _write_log(state_dir=tmp_path, name="node1.stdout.1", content="old content\n")
    logfile = _write_log(state_dir=tmp_path, name="node1.stdout", content="new content\n")
    live_mtime = logfile.stat().st_mtime
    os.utime(rotated, (live_mtime - 10, live_mtime - 10))

    records = logfiles._get_rotated_logs(logfile=logfile, seek=5, timestamp=0.0, inode=None)
    assert [(r.logfile, r.seek) for r in records] == [(rotated, 5), (logfile, 0)]


def _search_cluster_like(logfile: pl.Path) -> list[tuple[pl.Path, str]]:
    """Search for matches starting at the persisted position."""
    offset_file = logfile.parent / "search.offset"
    seek, timestamp, inode = logfiles.load_search_state(offset_file=offset_file)
    return logfiles.search_log_lines(
        logfile=logfile,
        offset_file=offset_file,
        seek=seek,
        timestamp=timestamp,
        inode=inode,
        pattern=re.compile("error"),
        chunk_prefilter=True,
    )


def test_search_log_lines_offset_persistence(tmp_path: pl.Path):
    """Check that repeated searches report each error only once."""
    logfile = _write_log(state_dir=tmp_path, name="node1.stdout", content="ok\nerror one\n")

    errors = _search_cluster_like(logfile=logfile)
    assert [e[1] for e in errors] == ["error one"]

    # Second search must start where the first search ended
    errors = _search_cluster_like(logfile=logfile)
    assert errors == []

    with open(logfile, "a", encoding="utf-8") as outfile:
        outfile.write("error two\n")
    # Make sure the log file modification time is newer than the recorded search time
    # even on filesystems with coarse timestamps.
    offset_mtime = (tmp_path / "search.offset").stat().st_mtime
    os.utime(logfile, (offset_mtime + 10, offset_mtime + 10))

    errors = _search_cluster_like(logfile=logfile)
    assert [e[1] for e in errors] == ["error two"]


def test_search_log_lines_after_rotation(tmp_path: pl.Path):
    """Check that errors at the beginning of a fresh log file are found after rotation.

    After the log file was searched and then rotated without further writes, the recorded
    seek offset belongs to the rotated file. The offset must not be applied to the fresh
    live log file, so errors at its beginning are reported.
    """
    logfile = _write_log(state_dir=tmp_path, name="node1.stdout", content="ok\nerror one\n")

    errors = _search_cluster_like(logfile=logfile)
    assert [e[1] for e in errors] == ["error one"]

    # Rotate: rename the searched file and let its mtime predate the last search
    rotated = tmp_path / "node1.stdout.1"
    logfile.rename(rotated)
    offset_mtime = (tmp_path / "search.offset").stat().st_mtime
    os.utime(rotated, (offset_mtime - 10, offset_mtime - 10))

    # The fresh live log file has an error at its beginning and is larger than the
    # recorded seek offset, so a misapplied offset would skip the error.
    _write_log(state_dir=tmp_path, name="node1.stdout", content="error two\n" + "padding\n" * 5)
    # Make sure the log file modification time is newer than the recorded search time
    # even on filesystems with coarse timestamps.
    os.utime(logfile, (offset_mtime + 10, offset_mtime + 10))

    errors = _search_cluster_like(logfile=logfile)
    assert [e[1] for e in errors] == ["error two"]


@pytest.mark.parametrize("evict_backup", [False, True])
def test_search_log_lines_preserves_matches_during_rollover(
    tmp_path: pl.Path, monkeypatch: pytest.MonkeyPatch, evict_backup: bool
):
    """Report each match once, even if rollover evicts a backup that was read."""
    logfile = _write_log(state_dir=tmp_path, name="node.stdout", content="error one\n")
    assert _search_cluster_like(logfile) == [(logfile, "error one")]

    with logfile.open("a", encoding="utf-8") as outfile:
        outfile.write("error two")
    backup = logfile.rename(tmp_path / "node.stdout.1")

    def reopen_log(_delay: float = 0.0) -> None:
        logfile.write_text("error three\n", encoding="utf-8")
        if evict_backup:
            backup.unlink()

    monkeypatch.setattr(logfiles.time, "sleep", reopen_log)
    matches = _search_cluster_like(logfile)
    if not logfile.exists():
        reopen_log()
    matches.extend(_search_cluster_like(logfile))

    assert matches == [(backup, "error two"), (logfile, "error three")]
    assert _search_cluster_like(logfile) == []


def test_search_log_lines_does_not_repeat_backup_discovered_during_scan(
    tmp_path: pl.Path, monkeypatch: pytest.MonkeyPatch
):
    """Do not reread a backup older than the saved inode just because its mtime is newer."""
    logfile = _write_log(state_dir=tmp_path, name="node.stdout", content="error live\n")
    backup = _write_log(state_dir=tmp_path, name="node.stdout.1", content="error backup\n")
    os.utime(backup, (100.0, 100.0))
    os.utime(logfile, (110.0, 110.0))
    monkeypatch.setattr(logfiles.time, "time", lambda: 90.0)
    assert _search_cluster_like(logfile) == [(backup, "error backup"), (logfile, "error live")]

    monkeypatch.setattr(logfiles.time, "time", lambda: 120.0)
    assert _search_cluster_like(logfile) == []


def test_search_log_lines_finds_first_unterminated_line_after_rotation(tmp_path: pl.Path):
    """Keep a zero-offset backup eligible even if its mtime predates the checkpoint."""
    logfile = _write_log(state_dir=tmp_path, name="node.stdout", content="error incomplete")
    os.utime(logfile, (1.0, 1.0))
    assert _search_cluster_like(logfile) == []

    backup = logfile.rename(tmp_path / "node.stdout.1")
    logfile.write_text("ordinary line\n", encoding="utf-8")

    assert _search_cluster_like(logfile) == [(backup, "error incomplete")]
    assert _search_cluster_like(logfile) == []


def test_search_log_lines_retries_if_rollover_changes_live_inode_during_discovery(
    tmp_path: pl.Path, monkeypatch: pytest.MonkeyPatch
):
    """Retry a snapshot taken across the first rollover, when the backup was not listed."""
    logfile = _write_log(state_dir=tmp_path, name="node.stdout", content="error before rollover\n")
    backup = tmp_path / "node.stdout.1"
    glob_paths = pl.Path.glob

    def rotate_after_listing(path: pl.Path, pattern: str) -> tp.Iterator[pl.Path]:
        paths = list(glob_paths(path, pattern))
        if path == tmp_path and pattern == "node.stdout*" and not backup.exists():
            logfile.rename(backup)
            logfile.write_text("ordinary line\n", encoding="utf-8")
        return iter(paths)

    monkeypatch.setattr(pl.Path, "glob", rotate_after_listing)
    monkeypatch.setattr(logfiles.time, "sleep", lambda _delay: None)
    assert _search_cluster_like(logfile) == [(backup, "error before rollover")]
    assert _search_cluster_like(logfile) == []


@pytest.mark.parametrize("dated_mtime", [10.0, 110.0])
def test_search_log_lines_keeps_numbered_backups_with_dated_backups(
    tmp_path: pl.Path, monkeypatch: pytest.MonkeyPatch, dated_mtime: float
):
    """Scan newer numbered backups even when their mtime equals the saved timestamp."""
    logfile = _write_log(state_dir=tmp_path, name="node.stdout", content="error previous\n")
    dated = _write_log(state_dir=tmp_path, name="node.stdout.2026-12-03", content="error dated\n")
    os.utime(dated, (10.0, 10.0))
    monkeypatch.setattr(logfiles.time, "time", lambda: 100.0)
    assert _search_cluster_like(logfile) == [(dated, "error dated"), (logfile, "error previous")]

    logfile.rename(tmp_path / "node.stdout.2")
    backup = _write_log(state_dir=tmp_path, name="node.stdout.1", content="error backup\n")
    os.utime(backup, (100.0, 100.0))
    os.utime(dated, (dated_mtime, dated_mtime))
    logfile.write_text("ordinary line\n", encoding="utf-8")
    monkeypatch.setattr(logfiles.time, "time", lambda: 120.0)

    expected = [(backup, "error backup")]
    if dated_mtime > 100.0:
        expected.append((dated, "error dated"))
    assert sorted(_search_cluster_like(logfile)) == sorted(expected)


def test_search_log_lines_handles_reused_inode(tmp_path: pl.Path):
    """A replacement live log must not hide an unread backup or inherit its seek offset."""
    logfile = _write_log(state_dir=tmp_path, name="node.stdout", content="error previous\n")
    assert _search_cluster_like(logfile) == [(logfile, "error previous")]

    evicted = logfile.rename(tmp_path / "evicted.log")
    backup = _write_log(state_dir=tmp_path, name="node.stdout.1", content="error backup\n")
    logfile.write_text("error live\nordinary line\n", encoding="utf-8")
    evicted.unlink()

    # Model inode reuse without depending on the filesystem's inode allocator.
    offset_file = tmp_path / "search.offset"
    saved = offset_file.read_text(encoding="utf-8").splitlines(keepends=True)
    saved[1] = f"{logfile.stat().st_ino}\n"
    offset_file.write_text("".join(saved), encoding="utf-8")
    timestamp = float(saved[2]) + 1
    os.utime(backup, (timestamp, timestamp))

    assert _search_cluster_like(logfile) == [(backup, "error backup"), (logfile, "error live")]


def test_rotated_logs_seek_on_live(tmp_path: pl.Path):
    """Check that the seek offset is applied to the live file when its inode matches.

    The live log file is not the oldest file in the list, so this checks that the inode
    matching is not limited to the oldest file.
    """
    rotated = _write_log(state_dir=tmp_path, name="node1.stdout.1", content="old content\n")
    logfile = _write_log(state_dir=tmp_path, name="node1.stdout", content="new content\n")
    live_mtime = logfile.stat().st_mtime
    os.utime(rotated, (live_mtime - 10, live_mtime - 10))

    records = logfiles._get_rotated_logs(
        logfile=logfile, seek=5, timestamp=0.0, inode=logfile.stat().st_ino
    )
    assert [(r.logfile, r.seek) for r in records] == [(rotated, 0), (logfile, 5)]


def test_search_log_lines_rotation_with_new_content(tmp_path: pl.Path):
    """Check the search through a rotated file with unsearched content and a fresh live file.

    Content that was appended to the log file after the last search and then rotated away
    is searched (starting at the recorded seek offset), together with the whole fresh live
    log file. Already searched content is not reported again. The new search state is
    recorded for the live log file.
    """
    logfile = _write_log(state_dir=tmp_path, name="node1.stdout", content="ok\nerror one\n")

    errors = _search_cluster_like(logfile=logfile)
    assert [e[1] for e in errors] == ["error one"]

    # Append new content and rotate. The renamed file keeps its inode and modification time.
    with open(logfile, "a", encoding="utf-8") as outfile:
        outfile.write("error two\n")
    rotated = tmp_path / "node1.stdout.1"
    logfile.rename(rotated)
    live_content = "error three\n"
    _write_log(state_dir=tmp_path, name="node1.stdout", content=live_content)

    # Make sure the log file modification times are newer than the recorded search time
    # even on filesystems with coarse timestamps, and that the rotated file is older
    # than the live file.
    offset_file = tmp_path / "search.offset"
    offset_mtime = offset_file.stat().st_mtime
    os.utime(rotated, (offset_mtime + 5, offset_mtime + 5))
    os.utime(logfile, (offset_mtime + 10, offset_mtime + 10))

    errors = _search_cluster_like(logfile=logfile)
    assert [e[1] for e in errors] == ["error two", "error three"]

    # The new search state belongs to the live log file
    seek, inode, timestamp = logfiles._read_offset_file(offset_file=offset_file)
    assert (seek, inode) == (len(live_content), logfile.stat().st_ino)
    assert timestamp is not None


def test_load_search_state_stored_timestamp(tmp_path: pl.Path):
    """Check that the timestamp of the last search is read from the offset file."""
    offset_file = tmp_path / "search.offset"
    logfiles._write_offset_file(offset_file=offset_file, seek=3, inode=7, timestamp=123.5)

    assert logfiles.load_search_state(offset_file=offset_file) == (3, 123.5, 7)


def test_load_search_state_mtime_fallback(tmp_path: pl.Path):
    """Check the fallback to the offset file modification time.

    When the offset file has no timestamp record, the modification time of the offset
    file is used as the timestamp of the last search.
    """
    offset_file = tmp_path / "search.offset"
    offset_file.write_text("3\n7\n", encoding="utf-8")

    assert logfiles.load_search_state(offset_file=offset_file) == (
        3,
        offset_file.stat().st_mtime,
        7,
    )


def test_search_log_lines_appended_during_search(tmp_path: pl.Path):
    """Check that lines appended to the log file during a search are not lost.

    A line can be appended to the log file after the search read the file but before
    the search state was recorded. The log file modification time then predates the
    offset file, but is newer than the recorded search start time, so the file is
    included in the next search.
    """
    logfile = _write_log(state_dir=tmp_path, name="node1.stdout", content="ok\nerror one\n")

    errors = _search_cluster_like(logfile=logfile)
    assert [e[1] for e in errors] == ["error one"]

    # Simulate the line appended while the previous search was running: the log file
    # modification time predates the offset file, but is after the recorded search start.
    with open(logfile, "a", encoding="utf-8") as outfile:
        outfile.write("error two\n")
    offset_file = tmp_path / "search.offset"
    offset_mtime = offset_file.stat().st_mtime
    seek, inode, _ = logfiles._read_offset_file(offset_file=offset_file)
    assert inode is not None
    logfiles._write_offset_file(
        offset_file=offset_file, seek=seek, inode=inode, timestamp=offset_mtime - 10
    )
    os.utime(logfile, (offset_mtime - 5, offset_mtime - 5))

    errors = _search_cluster_like(logfile=logfile)
    assert [e[1] for e in errors] == ["error two"]


def test_search_log_lines_coarse_mtime(tmp_path: pl.Path):
    """Check that a line appended in the same coarse time tick as the search is not lost.

    On filesystems with coarse timestamps, a line appended shortly after the search start
    can get a modification time equal to the recorded search start time. The live log file
    is searched from the seek offset regardless of its modification time, so the line is
    found by the next search.
    """
    logfile = _write_log(state_dir=tmp_path, name="node1.stdout", content="ok\nerror one\n")

    errors = _search_cluster_like(logfile=logfile)
    assert [e[1] for e in errors] == ["error one"]

    with open(logfile, "a", encoding="utf-8") as outfile:
        outfile.write("error two\n")
    # Simulate a coarse filesystem timestamp: the log file modification time is exactly
    # the recorded search start time, so the `mtime > timestamp` check filters it out.
    offset_file = tmp_path / "search.offset"
    _seek, _inode, stored_timestamp = logfiles._read_offset_file(offset_file=offset_file)
    assert stored_timestamp is not None
    os.utime(logfile, (stored_timestamp, stored_timestamp))

    errors = _search_cluster_like(logfile=logfile)
    assert [e[1] for e in errors] == ["error two"]


def test_check_msgs_unterminated_line(tmp_path: pl.Path):
    """Check that the expected message is found in an unterminated final line."""
    logfile = _write_log(state_dir=tmp_path, name="node1.stdout", content="foo\nexpected msg")

    errors = logfiles.check_msgs_presence_in_logs(
        regex_pairs=[("*.stdout", "expected msg")],
        seek_offsets={str(logfile): (0, logfile.stat().st_ino)},
        state_dir=tmp_path,
        timestamp=0.0,
    )
    assert errors == []


def test_find_msgs_unterminated_live(tmp_path: pl.Path):
    """Check that an unterminated final line of the live log file is not returned.

    Callers parse the content of the returned lines, so a truncated line must not
    be returned.
    """
    logfile = _write_log(state_dir=tmp_path, name="node1.stdout", content="msg one\nmsg two")

    lines = logfiles.find_msgs_in_logs(
        regex="msg",
        logfile=logfile,
        seek_offset=0,
        timestamp=0.0,
        inode=logfile.stat().st_ino,
    )
    assert lines == ["msg one"]


def test_find_msgs_unterminated_rotated(tmp_path: pl.Path):
    """Check that an unterminated final line of a rotated log file is returned.

    A rotated log file will never be appended to, so its unterminated final line is
    the file's final content.
    """
    rotated = _write_log(state_dir=tmp_path, name="node1.stdout.1", content="msg one\nmsg two")
    logfile = _write_log(state_dir=tmp_path, name="node1.stdout", content="other\n")
    live_mtime = logfile.stat().st_mtime
    os.utime(rotated, (live_mtime - 10, live_mtime - 10))

    lines = logfiles.find_msgs_in_logs(
        regex="msg",
        logfile=logfile,
        seek_offset=0,
        timestamp=0.0,
        inode=rotated.stat().st_ino,
    )
    assert lines == ["msg one", "msg two"]

    lines = logfiles.find_msgs_in_logs(
        regex="msg",
        logfile=logfile,
        seek_offset=0,
        timestamp=0.0,
        inode=rotated.stat().st_ino,
        only_first=True,
    )
    assert lines == ["msg one"]


def test_search_log_lines_unterminated_rotated(tmp_path: pl.Path):
    """Check that an unterminated final line of a rotated log file is searched.

    A rotated log file will never be appended to, so its unterminated final line is
    complete and must be searched right away.
    """
    rotated = _write_log(state_dir=tmp_path, name="node1.stdout.1", content="foo\nerror one")
    logfile = _write_log(state_dir=tmp_path, name="node1.stdout", content="ok\n")
    live_mtime = logfile.stat().st_mtime
    os.utime(rotated, (live_mtime - 10, live_mtime - 10))

    errors = _search_cluster_like(logfile=logfile)
    assert errors == [(rotated, "error one")]


def test_search_log_lines_unterminated_live(tmp_path: pl.Path):
    """Check that an unterminated final line of the live log file is not searched early.

    The line is searched (exactly once) by a later search, when it is complete. This
    avoids reporting a line whose ignored part was not flushed to the file yet.
    """
    logfile = _write_log(state_dir=tmp_path, name="node1.stdout", content="ok\nerror one")

    errors = _search_cluster_like(logfile=logfile)
    assert errors == []

    # Complete the line
    with open(logfile, "a", encoding="utf-8") as outfile:
        outfile.write(" done\n")

    errors = _search_cluster_like(logfile=logfile)
    assert [e[1] for e in errors] == ["error one done"]

    errors = _search_cluster_like(logfile=logfile)
    assert errors == []


def test_check_msgs_unterminated_line_anchored(tmp_path: pl.Path):
    """Check that an end-anchored regex is not searched in an unterminated final line.

    A match of an end-anchored regex in an incomplete line doesn't imply a match in the
    complete line, so the incomplete line must not count as message presence.
    """
    logfile = _write_log(state_dir=tmp_path, name="node1.stdout", content="foo\nexpected msg")

    errors = logfiles.check_msgs_presence_in_logs(
        regex_pairs=[("*.stdout", "expected msg$")],
        seek_offsets={str(logfile): (0, logfile.stat().st_ino)},
        state_dir=tmp_path,
        timestamp=0.0,
    )
    assert len(errors) == 1
    assert "No line matching" in errors[0]


def _search_cluster_like_ignores(logfile: pl.Path) -> list[tuple[pl.Path, str]]:
    """Search the log file for errors with ignore rules and a look-back map."""
    offset_file = logfile.parent / "search.offset"
    seek, timestamp, inode = logfiles.load_search_state(offset_file=offset_file)
    return logfiles.search_log_lines(
        logfile=logfile,
        offset_file=offset_file,
        seek=seek,
        timestamp=timestamp,
        inode=inode,
        pattern=re.compile("error"),
        ignore_pattern=re.compile("harmless"),
        look_back_map={"error mapped": "trigger msg"},
        look_back_lines=10,
        chunk_prefilter=True,
    )


@pytest.mark.parametrize(
    ("content", "expected"),
    (
        pytest.param("foo\nerror one harmless", [], id="ignore_rule"),
        pytest.param("trigger msg\nerror mapped one", [], id="look_back_suppressed"),
        pytest.param("foo\nerror mapped one", ["error mapped one"], id="look_back_reported"),
        pytest.param("foo\nerror one", ["error one"], id="reported"),
    ),
)
def test_search_log_lines_unterminated_rotated_ignores(
    tmp_path: pl.Path, content: str, expected: list[str]
):
    """Check that ignore rules and the look-back map apply to an unterminated final line.

    The unterminated final line of a rotated log file goes through the same checks as
    complete lines: the combined ignore regex, the error regex and the look-back map.
    """
    rotated = _write_log(state_dir=tmp_path, name="node1.stdout.1", content=content)
    logfile = _write_log(state_dir=tmp_path, name="node1.stdout", content="ok\n")
    live_mtime = logfile.stat().st_mtime
    os.utime(rotated, (live_mtime - 10, live_mtime - 10))

    errors = _search_cluster_like_ignores(logfile=logfile)
    assert [e[1] for e in errors] == expected


@pytest.mark.parametrize(
    ("pattern", "expected"),
    (
        pytest.param("msg", False, id="plain"),
        pytest.param("msg$", True, id="dollar"),
        pytest.param(r"msg\$", False, id="escaped_dollar"),
        pytest.param(r"msg\Z", True, id="end_of_string"),
        pytest.param(r"\bmsg", True, id="word_boundary"),
        pytest.param(r"\Bmsg", True, id="non_word_boundary"),
        pytest.param(r"msg\\b", False, id="escaped_backslash"),
        pytest.param(r"msg\\\b", True, id="escaped_backslash_boundary"),
        pytest.param("[]]msg", False, id="literal_bracket_in_class"),
        pytest.param("(?#[)msg$", True, id="bracket_in_comment"),
        pytest.param("(?#[)msg$[$]", True, id="bracket_in_comment_reclosed"),
        pytest.param("(?x)msg # comment $\n", False, id="verbose_comment_dollar"),
        pytest.param("(?<=a$)msg", True, id="anchor_in_lookbehind"),
        pytest.param("[$]msg", False, id="dollar_in_class"),
        pytest.param(r"[\b]msg", False, id="backspace_in_class"),
        pytest.param("msg(?=foo)", True, id="lookahead"),
        pytest.param("msg(?!foo)", True, id="negative_lookahead"),
        pytest.param("(?:msg)", False, id="non_capturing_group"),
        pytest.param("(?<=foo)msg", False, id="lookbehind"),
    ),
)
def test_constrains_match_end(pattern: str, expected: bool):
    """Check the detection of regexes that constrain what follows the match.

    Escaped literals and characters inside character classes are not anchors.
    """
    regex_b = re.compile(pattern.encode("utf-8"))
    assert logfiles._constrains_match_end(regex_b) is expected


def test_search_cluster_logs_first_search_expiry(cluster_env: cluster_nodes.ClusterEnv):
    """Check that ignore rules apply to the first search of a log file.

    A log file that was not searched yet may contain ignored errors from any time in
    the past. An ignore rule must not expire for such file, even when its expire time
    already passed. For further searches the rule is expired.
    """
    logfile = _write_log(
        state_dir=cluster_env.state_dir, name="node1.stdout", content="ignored error one\n"
    )
    # The expire time is far in the past
    log_errors.add_ignore_rule(
        files_glob="*.stdout", regex="ignored error", ignore_file_id="id1", skip_after=100.0
    )

    # First search: the rule applies to the whole unsearched file history
    assert log_errors.search_cluster_logs() == []

    # Further searches: the rule is expired, new occurrences are reported
    with open(logfile, "a", encoding="utf-8") as outfile:
        outfile.write("ignored error two\n")

    errors = log_errors.search_cluster_logs()
    assert [e[1] for e in errors] == ["ignored error two"]


def test_search_log_lines_preserves_cluster_offset(cluster_env: cluster_nodes.ClusterEnv):
    """An independent search must not advance the cluster error checker's offset."""
    earlier = "previous error\n"
    logfile = _write_log(
        state_dir=cluster_env.state_dir,
        name="node1.stdout",
        content=f"{earlier}NodeReady\nunexpected error\n",
    )
    offset_file = logfile.parent / ".node1.stdout.offset"
    saved_offset = f"{len(earlier)}\n{logfile.stat().st_ino}\n0.0\n"
    offset_file.write_text(saved_offset, encoding="utf-8")

    assert logfiles.search_log_lines(logfile=logfile, pattern=re.compile("NodeReady")) == [
        (logfile, "NodeReady")
    ]
    assert offset_file.read_text(encoding="utf-8") == saved_offset
    assert log_errors.search_cluster_logs() == [(logfile, "unexpected error")]
    assert log_errors.search_cluster_logs() == []


def test_search_cluster_logs_excludes_offset_files_from_look_back(
    cluster_env: cluster_nodes.ClusterEnv,
):
    """Keep cursor metadata from displacing the fork-switch message in the look-back."""
    state_dir = cluster_env.state_dir
    files = [
        _write_log(
            state_dir=state_dir,
            name="node1.stdout.1",
            content="Switched to a fork\n" + "filler\n" * 7,
        ),
        _write_log(state_dir=state_dir, name="node1.stdout.offset", content="10\n20\n30.0\n"),
        _write_log(state_dir=state_dir, name="node1.stdout.offset.tmp", content="10\n20\n30.0\n"),
        _write_log(
            state_dir=state_dir, name="node1.stdout", content="Error: Forge.Loop.NoLedgerState\n"
        ),
    ]
    for mtime, path in enumerate(files, start=1):
        os.utime(path, (mtime, mtime))

    assert log_errors.search_cluster_logs() == []


@pytest.mark.parametrize("backup_state", ["retained", "evicted", "gap"])
@pytest.mark.parametrize("partial_line", [False, True])
def test_search_cluster_logs_resumes_look_back_after_rotation(
    cluster_env: cluster_nodes.ClusterEnv,
    monkeypatch: pytest.MonkeyPatch,
    backup_state: str,
    partial_line: bool,
):
    """Keep the saved look-back window only with an unbroken rotation sequence."""
    state_dir = cluster_env.state_dir
    logfile = _write_log(state_dir=state_dir, name="node.stdout", content="Switched to a fork\n")
    backup = state_dir / "node.stdout.1"
    glob_paths = pl.Path.glob

    def rotate_after_discovery(path: pl.Path, pattern: str) -> tp.Iterator[pl.Path]:
        paths = glob_paths(path, pattern)
        if path == state_dir and pattern == "*.std*":
            discovered = list(paths)
            logfile.rename(backup)
            return iter(discovered)
        return paths

    with monkeypatch.context() as patch:
        patch.setattr(pl.Path, "glob", rotate_after_discovery)
        assert log_errors.search_cluster_logs() == []

    expected_error = "Error: Forge.Loop.NoLedgerState"
    if backup_state == "evicted":
        # The previous backup and intervening logs were evicted by further rotation.
        intermediate = state_dir / "intermediate.log"
        intermediate.write_text("filler\n", encoding="utf-8")
        intermediate.replace(backup)
    if backup_state == "gap":
        backup.rename(state_dir / "node.stdout.2")
        monkeypatch.setattr(logfiles.time, "sleep", lambda _delay: None)
    if partial_line:
        logfile.write_text(expected_error, encoding="utf-8")
        assert log_errors.search_cluster_logs() == []
        with logfile.open("a", encoding="utf-8") as outfile:
            outfile.write("\nunrelated error\n")
    else:
        logfile.write_text(f"{expected_error}\nunrelated error\n", encoding="utf-8")
    expected = [] if backup_state == "retained" else [(logfile, expected_error)]
    assert log_errors.search_cluster_logs() == [*expected, (logfile, "unrelated error")]


def test_search_cluster_logs_retries_before_discarding_look_back(
    cluster_env: cluster_nodes.ClusterEnv, monkeypatch: pytest.MonkeyPatch
):
    """Keep look-back across a gap caused by an in-progress Supervisor rollover."""
    state_dir = cluster_env.state_dir
    _write_log(state_dir=state_dir, name="node.stdout.2", content="Switched to a fork\n")
    logfile = _write_log(
        state_dir=state_dir, name="node.stdout", content="Error: Forge.Loop.NoLedgerState\n"
    )

    def finish_rotation(_delay: float) -> None:
        logfile.rename(state_dir / "node.stdout.1")
        logfile.write_text("unrelated error\n", encoding="utf-8")

    monkeypatch.setattr(logfiles.time, "sleep", finish_rotation)
    assert log_errors.search_cluster_logs() == [(logfile, "unrelated error")]
    assert log_errors.search_cluster_logs() == []


@pytest.mark.parametrize("intervening_mtime", [None, 5.0, 20.0])
def test_search_cluster_logs_restores_contiguous_timed_look_back(
    cluster_env: cluster_nodes.ClusterEnv,
    monkeypatch: pytest.MonkeyPatch,
    intervening_mtime: float | None,
):
    """Carry the timed checkpoint's context only when it is adjacent to the resumed stream."""
    state_dir = cluster_env.state_dir
    trigger = _write_log(
        state_dir=state_dir, name="node.stdout.2026-12-03_12", content="Switched to a fork\n"
    )
    os.utime(trigger, (10.0, 10.0))
    logfile = _write_log(state_dir=state_dir, name="node.stdout", content="")
    monkeypatch.setattr(logfiles.time, "time", lambda: 30.0)
    assert log_errors.search_cluster_logs() == []

    if intervening_mtime is not None:
        backup = _write_log(
            state_dir=state_dir, name="node.stdout.2026-12-03_13", content="filler\n" * 11
        )
        os.utime(backup, (intervening_mtime, intervening_mtime))
    error = "Error: Forge.Loop.NoLedgerState"
    logfile.write_text(f"{error}\n", encoding="utf-8")

    assert log_errors.search_cluster_logs() == (
        [(logfile, error)] if intervening_mtime is not None else []
    )


def test_search_log_lines_default_look_back(tmp_path: pl.Path):
    """A look-back map checks the immediately preceding line by default."""
    logfile = _write_log(
        state_dir=tmp_path,
        name="node1.stdout",
        content="trigger\nerror one\ntrigger\nfiller\nerror two\n",
    )
    assert logfiles.search_log_lines(
        logfile=logfile,
        pattern=re.compile("error"),
        look_back_map={"error": "trigger"},
    ) == [(logfile, "error two")]


def test_look_back_across_rotation(tmp_path: pl.Path):
    """Check that the look-back context spans log file rotation.

    The preceding message that makes a mapped error ignored can be at the end of
    a rotated log file, while the error is at the beginning of the next version of
    the log file.
    """
    rotated = _write_log(state_dir=tmp_path, name="node1.stdout.1", content="foo\ntrigger msg\n")
    logfile = _write_log(state_dir=tmp_path, name="node1.stdout", content="error mapped one\n")
    live_mtime = logfile.stat().st_mtime
    os.utime(rotated, (live_mtime - 10, live_mtime - 10))

    errors = _search_cluster_like_ignores(logfile=logfile)
    assert errors == []


def test_look_back_respects_numbered_order_with_dated_backups(tmp_path: pl.Path):
    """A later trigger must not suppress an older error when backup mtimes disagree."""
    error = "error mapped one"
    older = _write_log(state_dir=tmp_path, name="node1.stdout.2", content=f"{error}\n")
    newer = _write_log(state_dir=tmp_path, name="node1.stdout.1", content="trigger msg\n")
    dated = _write_log(state_dir=tmp_path, name="node1.stdout.2026-12-03", content="dated\n")
    logfile = _write_log(state_dir=tmp_path, name="node1.stdout", content="live\n")
    os.utime(older, (30.0, 30.0))
    os.utime(newer, (20.0, 20.0))
    os.utime(dated, (10.0, 10.0))

    assert _search_cluster_like_ignores(logfile) == [(older, error)]


def test_look_back_window_across_rotation(tmp_path: pl.Path):
    """Check that the look-back window size applies also across log file rotation.

    A preceding message that is further back than the look-back window doesn't make
    the mapped error ignored, even when the window spans a rotated log file.
    """
    filler = "filler\n" * 10
    rotated = _write_log(
        state_dir=tmp_path, name="node1.stdout.1", content=f"trigger msg\n{filler}"
    )
    logfile = _write_log(state_dir=tmp_path, name="node1.stdout", content="error mapped one\n")
    live_mtime = logfile.stat().st_mtime
    os.utime(rotated, (live_mtime - 10, live_mtime - 10))

    errors = _search_cluster_like_ignores(logfile=logfile)
    assert [e[1] for e in errors] == ["error mapped one"]


@pytest.mark.parametrize(
    ("lookback_lines", "expected"),
    (
        pytest.param(["trigger two"], True, id="second_pair_trigger"),
        pytest.param(["trigger one"], True, id="first_pair_trigger"),
        pytest.param(["other line"], False, id="no_trigger"),
    ),
)
def test_matches_look_back_rule_multiple_pairs(lookback_lines: list[str], expected: bool):
    """Check that all look-back pairs are consulted for a line.

    A line can match the 'error' key of multiple pairs. It is ignored when any of the
    matching pairs has its preceding message in the look-back buffer, not just the
    first one.
    """
    pairs = logfiles._compile_look_back_map_bytes(
        look_back_map={"error one": "trigger one", "error": "trigger two"}
    )
    lookback = deque(line.encode("utf-8") for line in lookback_lines)

    assert (
        logfiles._matches_look_back_rule(
            line_b=b"error one happened", lookback=lookback, pairs=pairs
        )
        is expected
    )


def test_rotated_logs_mtime_tiebreak(tmp_path: pl.Path):
    """Check that log file versions with equal modification times are ordered correctly.

    On filesystems with coarse timestamps, the modification times of rotated log files
    can be equal. The rotation index breaks the tie - a higher index is an older file.
    """
    older = _write_log(state_dir=tmp_path, name="node1.stdout.2", content="two\n")
    newer = _write_log(state_dir=tmp_path, name="node1.stdout.1", content="one\n")
    logfile = _write_log(state_dir=tmp_path, name="node1.stdout", content="live\n")
    mtime = logfile.stat().st_mtime
    for f in (older, newer, logfile):
        os.utime(f, (mtime, mtime))

    records = logfiles._get_rotated_logs(logfile=logfile, seek=0, timestamp=0.0, inode=None)
    assert [r.logfile for r in records] == [older, newer, logfile]


@pytest.mark.parametrize(
    ("github_actions", "tx_load_generator", "cluster_type", "extra_regexes"),
    (
        pytest.param("", False, "local", [], id="local"),
        pytest.param("true", False, "local", ["TraceBlockFromFuture"], id="github_actions"),
        pytest.param(
            "",
            True,
            "local",
            [r"Forge\.Loop\.NoLedgerView", "TraceNoLedgerView"],
            id="tx_load_generator",
        ),
        pytest.param(
            "",
            False,
            "testnet",
            ["TrHandshakeClientError", "TracePromoteWarmBigLedgerPeerAborted"],
            id="testnet",
        ),
        pytest.param(
            "true",
            False,
            "testnet",
            [
                "TraceBlockFromFuture",
                "TrHandshakeClientError",
                "TracePromoteWarmBigLedgerPeerAborted",
            ],
            id="github_actions_testnet",
        ),
    ),
)
def test_get_ignored_error_regexes(
    monkeypatch: pytest.MonkeyPatch,
    github_actions: str,
    tx_load_generator: bool,
    cluster_type: str,
    extra_regexes: list[str],
):
    """Check that the ignored error regexes reflect the runtime environment.

    The environment-specific regexes are added lazily based on the current environment,
    not based on the environment seen when the module was imported.
    """
    monkeypatch.setenv("GITHUB_ACTIONS", github_actions)
    monkeypatch.setattr(configuration, "HAS_TX_LOAD_GENERATOR", tx_load_generator)
    cluster_type_obj = (
        cluster_nodes.TestnetCluster()
        if cluster_type == "testnet"
        else cluster_nodes.LocalCluster()
    )
    monkeypatch.setattr(cluster_nodes, "get_cluster_type", lambda: cluster_type_obj)

    regexes = log_errors._get_ignored_error_regexes()

    assert set(log_errors.ERRORS_IGNORED).issubset(regexes)
    for extra in extra_regexes:
        assert extra in regexes
    assert len(regexes) == len(log_errors.ERRORS_IGNORED) + len(extra_regexes)


@pytest.mark.parametrize(
    ("buf", "lines", "leftover"),
    (
        pytest.param(b"a\nb\n", [b"a", b"b"], b"", id="lf"),
        pytest.param(b"a\r\nb\r\n", [b"a", b"b"], b"", id="crlf"),
        pytest.param(b"a\rb\n", [b"a", b"b"], b"", id="cr_mid_buffer"),
        pytest.param(b"a\r\nb", [b"a"], b"b", id="incomplete_tail"),
        pytest.param(b"a\r", [], b"a\r", id="cr_at_chunk_boundary"),
        pytest.param(b"abc", [], b"abc", id="no_line_end"),
        pytest.param(b"", [], b"", id="empty"),
    ),
)
def test_split_complete_lines(buf: bytes, lines: list[bytes], leftover: bytes):
    r"""Check the splitting of a buffer into complete lines and an incomplete tail.

    A trailing "\r" can be the first half of a "\r\n" pair split across chunk
    boundaries, so the line is treated as incomplete. A "\r" in the middle of the
    buffer is a line ending.
    """
    assert logfiles._split_complete_lines(buf=buf) == (lines, leftover)


def test_search_log_lines_crlf_chunk_boundary(tmp_path: pl.Path, monkeypatch: pytest.MonkeyPatch):
    r"""Check the search of a log file with CRLF line endings split across chunks.

    With a two byte read buffer, the "\r\n" pairs get split across chunk boundaries.
    The lines must be reassembled without spurious empty lines - with a look-back window
    of two lines, spurious empty lines would evict the trigger message from the window
    and the mapped error would be wrongly reported.
    """
    monkeypatch.setattr(logfiles, "BUFFER_SIZE", 2)
    logfile = _write_log(
        state_dir=tmp_path,
        name="node1.stdout",
        content="trigger msg\r\nfiller\r\nerror mapped one\r\n",
    )

    errors = logfiles.search_log_lines(
        logfile=logfile,
        pattern=re.compile("error"),
        look_back_map={"error mapped": "trigger msg"},
        look_back_lines=2,
        chunk_prefilter=True,
    )
    assert errors == []


def test_search_log_lines_anchored_pattern(tmp_path: pl.Path):
    """Match anchors against individual lines rather than the whole read buffer."""
    logfile = _write_log(
        state_dir=tmp_path, name="node1.stdout", content="before\nmessage\nafter\n"
    )
    assert logfiles.search_log_lines(logfile=logfile, pattern=re.compile("^message$")) == [
        (logfile, "message")
    ]


def test_search_log_lines_does_not_read_its_offset_file(tmp_path: pl.Path):
    """A search that resumes at EOF must not return its saved position as a match."""
    logfile = _write_log(state_dir=tmp_path, name="node1.stdout", content="ready\n")
    offset_file = logfile.with_name(f"{logfile.name}.offset")
    pattern = re.compile(".+")
    assert logfiles.search_log_lines(logfile=logfile, pattern=pattern, offset_file=offset_file) == [
        (logfile, "ready")
    ]
    seek, timestamp, inode = logfiles.load_search_state(offset_file)
    os.utime(offset_file, (timestamp + 10, timestamp + 10))

    assert (
        logfiles.search_log_lines(
            logfile=logfile,
            pattern=pattern,
            offset_file=offset_file,
            seek=seek,
            timestamp=timestamp,
            inode=inode,
        )
        == []
    )


def test_rotated_logs_glob_metacharacters(tmp_path: pl.Path):
    """Check that glob metacharacters in a log file name are matched literally.

    A log file named e.g. "node[1].stdout" must match itself (and its rotated
    versions), not a file named "node1.stdout".
    """
    logfile = _write_log(state_dir=tmp_path, name="node[1].stdout", content="content\n")
    rotated = _write_log(state_dir=tmp_path, name="node[1].stdout.1", content="old\n")
    _write_log(state_dir=tmp_path, name="node1.stdout", content="other\n")
    live_mtime = logfile.stat().st_mtime
    os.utime(rotated, (live_mtime - 10, live_mtime - 10))

    records = logfiles._get_rotated_logs(logfile=logfile, seek=0, timestamp=0.0, inode=None)
    assert [r.logfile for r in records] == [rotated, logfile]


@pytest.mark.parametrize(
    "suffix",
    ["2026-12-03", "2026-12-03_12", "2026-12-03_12-34", "2026-12-03_12-34-56"],
)
def test_find_msgs_in_logs_reads_timed_backup(tmp_path: pl.Path, suffix: str):
    """Include dated rotations but exclude caller-owned cursor files."""
    logfile = _write_log(state_dir=tmp_path, name="node.stdout", content="live\n")
    _write_log(state_dir=tmp_path, name=f"node.stdout.{suffix}", content="rotated\n")
    _write_log(state_dir=tmp_path, name="node.stdout.offset", content="cursor\n")
    logfiles.search_log_lines(
        logfile=logfile, pattern=re.compile("live"), offset_file=tmp_path / "node.stdout.cursor"
    )

    assert logfiles.find_msgs_in_logs(
        regex=r"rotated|cursor|^[0-9]", logfile=logfile, seek_offset=0, timestamp=0.0
    ) == ["rotated"]


def test_check_msgs_metacharacters_in_state_dir(tmp_path: pl.Path):
    """Check that glob metacharacters in the state dir path are matched literally."""
    state_dir = tmp_path / "state[1]"
    state_dir.mkdir()
    logfile = _write_log(state_dir=state_dir, name="node1.stdout", content="expected msg\n")

    errors = logfiles.check_msgs_presence_in_logs(
        regex_pairs=[("*.stdout", "expected msg")],
        seek_offsets={str(logfile): (0, logfile.stat().st_ino)},
        state_dir=state_dir,
        timestamp=0.0,
    )
    assert errors == []


@pytest.fixture
def _failing_validate_inode(monkeypatch: pytest.MonkeyPatch):
    """Make every log file look permanently rotated and skip the retry sleep."""

    def _raise(log: logfiles.RotableLog) -> None:
        msg = f"Log file {log.logfile} was rotated during search."
        raise FileNotFoundError(msg)

    monkeypatch.setattr(logfiles, "_validate_inode", _raise)
    monkeypatch.setattr(logfiles.time, "sleep", lambda _seconds: None)


@pytest.mark.usefixtures("_failing_validate_inode")
def test_check_msgs_search_failure_reported(tmp_path: pl.Path):
    """Check that a failed search is reported instead of raised.

    When the search of a log file keeps failing (e.g. on repeated rotation), the failure
    must not discard the results that were already collected for other regexes and files.
    """
    logfile = _write_log(state_dir=tmp_path, name="node1.stdout", content="expected msg\n")

    errors = logfiles.check_msgs_presence_in_logs(
        regex_pairs=[("*.stdout", "expected msg"), ("*.stdout", "other msg")],
        seek_offsets={str(logfile): (0, logfile.stat().st_ino)},
        state_dir=tmp_path,
        timestamp=0.0,
    )
    assert len(errors) == 2
    assert all("Cannot search" in e for e in errors)


def test_search_cluster_logs_skips_cursor_directory(cluster_env: cluster_nodes.ClusterEnv):
    """A directory matching the cluster log glob does not prevent checking real logs."""
    logfile = _write_log(
        state_dir=cluster_env.state_dir, name="node.stdout", content="unexpected error\n"
    )
    cursor_dir = cluster_env.state_dir / "cursors.stdout"
    cursor_dir.mkdir()
    logfiles.search_log_lines(
        logfile=logfile, pattern=re.compile("NodeReady"), offset_file=cursor_dir / "search.offset"
    )

    assert log_errors.search_cluster_logs() == [(logfile, "unexpected error")]


def test_search_cluster_logs_skips_caller_cursor(cluster_env: cluster_nodes.ClusterEnv):
    """Cluster log discovery does not create an offset for another search's cursor."""
    state_dir = cluster_env.state_dir
    logfile = _write_log(state_dir=state_dir, name="node.stdout", content="unexpected error\n")
    cursor_file = state_dir / "node.stdout.cursor"
    logfiles.search_log_lines(
        logfile=logfile, pattern=re.compile("NodeReady"), offset_file=cursor_file
    )

    assert log_errors.search_cluster_logs() == [(logfile, "unexpected error")]
    assert not (state_dir / ".node.stdout.cursor.offset").exists()


def test_search_cluster_logs_reports_symlink_loop(cluster_env: cluster_nodes.ClusterEnv):
    """Report an unsearchable log without dropping results from other logs."""
    logfile = _write_log(
        state_dir=cluster_env.state_dir, name="node.stdout", content="unexpected error\n"
    )
    link = cluster_env.state_dir / "broken.stderr"
    link.symlink_to(link.name)

    errors = dict(log_errors.search_cluster_logs())
    assert errors[logfile] == "unexpected error"
    assert errors[link].startswith("Cannot search the log file:")


def test_search_cluster_logs_checks_backup_when_discovered_log_rotates(
    cluster_env: cluster_nodes.ClusterEnv, monkeypatch: pytest.MonkeyPatch
):
    """Check a log discovered just before it is renamed during rotation."""
    state_dir = cluster_env.state_dir
    logfile = _write_log(state_dir=state_dir, name="node.stdout", content="unexpected error\n")
    backup = state_dir / "node.stdout.1"
    glob_paths = pl.Path.glob

    def rotate_after_discovery(path: pl.Path, pattern: str) -> tp.Iterator[pl.Path]:
        paths = glob_paths(path, pattern)
        if path == state_dir and pattern == "*.std*":
            discovered = list(paths)
            logfile.rename(backup)
            return iter(discovered)
        return paths

    monkeypatch.setattr(pl.Path, "glob", rotate_after_discovery)
    assert log_errors.search_cluster_logs() == [(backup, "unexpected error")]


@pytest.mark.usefixtures("_failing_validate_inode")
def test_search_cluster_logs_search_failure_reported(cluster_env: cluster_nodes.ClusterEnv):
    """Check that a failed log file search is reported as an error entry.

    A raise would abort the whole log check and discard errors that were already found
    in other log files.
    """
    logfile = _write_log(
        state_dir=cluster_env.state_dir, name="node1.stdout", content="error one\n"
    )

    errors = log_errors.search_cluster_logs()
    assert len(errors) == 1
    assert errors[0][0] == logfile
    assert "Cannot search the log file" in errors[0][1]


@pytest.mark.usefixtures("_failing_validate_inode")
def test_search_framework_log_failure_reported(tmp_path: pl.Path, monkeypatch: pytest.MonkeyPatch):
    """Check that a failed framework log search is reported as an error entry."""
    logfile = _write_log(state_dir=tmp_path, name="framework.log", content="error one\n")
    monkeypatch.setattr(framework_log, "get_framework_log_path", lambda: logfile)

    errors = log_errors.search_framework_log()
    assert errors == [
        (logfile, f"Cannot search the log file: Log file {logfile} was rotated during search.")
    ]


def test_search_supervisord_logs_reads_timed_backup(cluster_env: cluster_nodes.ClusterEnv):
    """Report retained timed backups in the error checker, once per saved position."""
    state_dir = cluster_env.state_dir
    backup = _write_log(
        state_dir=state_dir, name="supervisord.log.2026-12-03_12", content="FATAL x\n"
    )
    _write_log(state_dir=state_dir, name="supervisord.log", content="ready\n")

    assert log_errors.search_supervisord_logs() == [(backup, "FATAL x")]
    assert log_errors.search_supervisord_logs() == []


@pytest.mark.usefixtures("_failing_validate_inode")
def test_search_supervisord_logs_failure_reported(cluster_env: cluster_nodes.ClusterEnv):
    """Check that a failed supervisord log search is reported as an error entry."""
    logfile = _write_log(
        state_dir=cluster_env.state_dir, name="supervisord.log", content="FATAL x\n"
    )

    errors = log_errors.search_supervisord_logs()
    assert len(errors) == 1
    assert errors[0][0] == logfile
    assert "Cannot search the log file" in errors[0][1]


@pytest.mark.parametrize("evict_checkpoint", [False, True])
def test_search_supervisord_logs_keeps_pending_line_after_timed_rotation(
    cluster_env: cluster_nodes.ClusterEnv, evict_checkpoint: bool
):
    """Scan an unfinished live line after it rotates, even with an older mtime."""
    state_dir = cluster_env.state_dir
    older = _write_log(state_dir=state_dir, name="supervisord.log.2026-12-03_12", content="ready\n")
    logfile = _write_log(state_dir=state_dir, name="supervisord.log", content="FATAL pending")
    os.utime(older, (10, 10))
    os.utime(logfile, (20, 20))
    assert log_errors.search_supervisord_logs() == []

    backup = logfile.rename(state_dir / "supervisord.log.2026-12-03_13")
    if evict_checkpoint:
        older.unlink()
    logfile.write_text("ready\n", encoding="utf-8")

    assert log_errors.search_supervisord_logs() == [(backup, "FATAL pending")]
    assert log_errors.search_supervisord_logs() == []
