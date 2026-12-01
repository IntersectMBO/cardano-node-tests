"""Rotation-aware log searches and checks for expected messages and errors."""

import contextlib
import dataclasses
import fnmatch
import functools
import glob
import io
import itertools
import logging
import math
import os
import pathlib as pl
import re
import re._parser as re_parser  # The same parser the `re` module itself uses
import time
import typing as tp
from collections import deque

from cardano_node_tests.utils import cluster_nodes
from cardano_node_tests.utils import configuration
from cardano_node_tests.utils import framework_log
from cardano_node_tests.utils import locking
from cardano_node_tests.utils import temptools

LOGGER = logging.getLogger(__name__)


@functools.lru_cache(maxsize=1000)
def _warn_once(message: str) -> None:
    """Log the warning at most once per process (while it stays in the LRU cache).

    The ignore rules files are parsed again in every log search, so a warning about
    a malformed record would be logged again in every log search. The LRU cache keeps
    the deduplication memory bounded - after eviction, the warning can be logged again.
    """
    LOGGER.warning("%s", message)


BUFFER_SIZE = 512 * 1024  # 512 KB buffer
ROTATED_RE = re.compile(r".+\.[0-9]+$")  # Detect rotated log file
# NOTE: The regex needs to be unanchored.
ERRORS_RE = re.compile("error|fail", re.IGNORECASE)
ERRORS_IGNORE_FILE_NAME = ".errors_to_ignore"

ERRORS_IGNORED = [
    # New tracing system
    r"\]\(Debug,",
    r"\]\(Info,",
    # Old tracing system
    ":Debug:",
    ":Info:",
    # Allowed errors - new tracing
    "Forge.Loop.DidntAdoptBlock",
    # Allowed errors
    "Event: LedgerUpdate",
    "trace.*ErrorPolicy",
    "ErrorPolicySuspendConsumer",
    "Connection Attempt Exception",
    "EKGServerStartupError",
    "ExceededTimeLimit",
    "Failed to start all required subscriptions",
    "TraceDidntAdoptBlock",
    "failedScripts",
    "closed when reading data, waiting on next header",
    "IOException writev: resource vanished",
    r"IOException Network\.Socket\.recvBuf: resource vanished",
    # tx-generator allowed errors
    "BenchTxSubDebug",
    "BenchTxSubSummary",
    "QRT Last Message",
    # tx-firehose allowed errors - it is a load generator, not the system under test.
    # A chain switch can drop its in-flight tx and invalidate its fund set. It then
    # rejects until `--max-consecutive-errors` is reached, exits, and is restarted
    # with a freshly queried fund set.
    "TxFirehose.Submit.Reject",
    "TxFirehose.Build.Fail",
    "TxFirehose.Exit.MaxErrors",
    "tx-firehose: [0-9]+ consecutive rejects",
    "tx-firehose failed, retrying",
    # Its connection drops when a test restarts the nodes; it is then restarted
    "tx-firehose: IOException .*resource vanished",
    # Can happen when single postgres instance is used for multiple db-sync services
    "db-sync-node.*could not serialize access",
    # Can happen on p2p when node is shutting down
    "AsyncCancelled",
    # The ledger metrics thread can query ChainDB after it closes during shutdown.
    # TODO: remove once https://github.com/IntersectMBO/cardano-node/issues/6781 is fixed.
    r'cardano-node: ExceptionInLinkedThread "ThreadId [0-9]+" \(ClosedDBError\b',
    # DB-Sync table name
    "OffChainPoolFetchError",
    # DB-Sync table name
    "OffChainVoteFetchError",
    # DB-Sync table name (lowercase)
    "off_chain_vote_fetch_error",
    # TODO: p2p failures on testnet
    "PeerStatusChangeFailure",
    # TODO: p2p failures on testnet - PeerMonitoringError
    "DeactivationTimeout",
    # TODO: p2p failures on testnet
    "PeerMonitoringError .* MuxError",
    # Harmless when whole network is shutting down
    "SubscriberWorkerCancelled, .*SubscriptionWorker exiting",
    # TODO: see node issue https://github.com/IntersectMBO/cardano-node/issues/5312
    "DiffusionError thread killed",
    # TODO: connection to other node before the other node is started
    r"AcquireConnectionError Network\.Socket\.connect",
    # TODO: Leios announcement past the forecast horizon of our immutable tip, which
    # tears down the connection. The horizon is 3k/f slots, and on a testnet with a low
    # `k` the immutable tip can legitimately lag further behind than that by chance.
    "ReactToAnnouncementError .*OutsideHorizon",
    "expected change in the serialization format",
]
# Already removed from the list above:
# * Workaround for node issue https://github.com/IntersectMBO/cardano-node/issues/4369
#   "MAIN THREAD FAILED"


def _get_ignored_error_regexes() -> list[str]:
    """Return regexes of errors that are ignored in all log files.

    The environment-specific regexes are added lazily, so the cluster type is
    determined on first use rather than at import time, and the module doesn't
    mutate `ERRORS_IGNORED` on import.
    """
    errors_ignored = list(ERRORS_IGNORED)

    if (os.environ.get("GITHUB_ACTIONS") or "").lower() == "true":
        # We sometimes see this error on CI. It seems time is not synced properly
        # on GitHub runners.
        errors_ignored.append("TraceBlockFromFuture")

    if configuration.HAS_TX_LOAD_GENERATOR:
        # The forge loop forecasts the ledger view from the tip of the chain the node has
        # selected, and the forecast reaches only `3k/f` slots past that tip. A node that
        # is busy with the Tx load can fall further behind than that, and then it just
        # skips the slot it was about to forge and recovers as soon as it catches up.
        errors_ignored.extend(
            (
                r"Forge\.Loop\.NoLedgerView",
                "TraceNoLedgerView",
            )
        )

    if cluster_nodes.get_cluster_type().is_testnet:
        errors_ignored.extend(
            (
                # We can get this error when some clients are old, or are using wrong
                # network magic.
                "TrHandshakeClientError",
                "TracePromoteWarmBigLedgerPeerAborted",
            )
        )

    return errors_ignored


# Errors that are ignored if there are expected messages in the log file before the error
ERRORS_LOOK_BACK_LINES = 10
ERRORS_LOOK_BACK_MAP = {
    r"Forge\.Loop\.NoLedgerState": "Switched to a fork",  # can happen on a fork switch
}

# Relevant errors from supervisord.log
# NOTE: The regex needs to be unanchored.
SUPERVISORD_ERRORS_RE = re.compile("not expected|FATAL", re.IGNORECASE)


@dataclasses.dataclass(frozen=True)
class RotableLog:
    logfile: pl.Path
    seek: int
    timestamp: float
    inode: int


@dataclasses.dataclass
class LogCursor:
    """In-memory tail search position and matches, independent of error-checker offsets."""

    seek_offset: int
    inode: int | None
    timestamp: float
    found: set[str] = dataclasses.field(default_factory=set)


def _retry_search[T](search_func: tp.Callable[[], T]) -> T:
    """Re-try `search_func` if `FileNotFoundError` is raised.

    Log files can get rotated while searching through them. In that case, we need to re-try
    the whole search, as current findings are no longer valid.
    """
    attempts = 2
    for t in range(1, attempts + 1):
        try:
            return search_func()
        except FileNotFoundError:
            if t >= attempts:
                raise
            # Let the file system settle after rotation before retrying. In practice, the rotation
            # should be very quick, but this is to be safe and avoid flakiness in tests.
            time.sleep(2)

    raise RuntimeError  # Unreachable, here for linters instead of return


def _rotation_index(logfile: pl.Path, *, live_log: pl.Path) -> int:
    """Return the numbered backup index relative to the full live log name.

    A higher index means an older version of the log file (e.g. "node.stdout.2" was
    rotated before "node.stdout.1").
    """
    basename, _, suffix = logfile.name.rpartition(".")
    return int(suffix) if basename == live_log.name and suffix.isdecimal() else 0


def _log_rotation_snapshot(logfile: pl.Path, *, numbered_order: bool) -> list[RotableLog]:
    """Capture log inodes in the requested rotation order."""
    # Escape glob metacharacters in the live filename.
    paths = logfile.parent.glob(f"{glob.escape(logfile.name)}*")
    return sorted(
        (
            RotableLog(logfile=f, seek=0, timestamp=(st := f.stat()).st_mtime, inode=st.st_ino)
            for f in paths
            if not numbered_order or f == logfile or _rotation_index(f, live_log=logfile) > 0
        ),
        key=lambda r: (
            0.0 if numbered_order else r.timestamp,
            -_rotation_index(r.logfile, live_log=logfile),
        ),
    )


def _get_rotated_logs(
    logfile: pl.Path,
    *,
    seek: int = 0,
    timestamp: float = 0.0,
    inode: int | None = None,
    end: LogCursor | None = None,
    numbered_order: bool = False,
    snapshot: list[RotableLog] | None = None,
) -> list[RotableLog]:
    """Return list of versions of the log file (list of `RotableLog`).

    When the seek offset was recorded for a log file and the log file was rotated,
    the seek offset now belongs to the rotated file and the "live" log file has seek offset 0.
    Rotation is expected to rename the log file (as supervisord does), so the rotated file
    keeps its inode.

    When `inode` of the log file the `seek` offset was recorded for is known, the seek offset
    is applied to the file with the matching inode. With an `end` cursor, the result stops at
    that file in numbered rotation order, independent of modification time.
    A known start inode also limits the result to files from that point on.
    Missing endpoints in a numbered search raise FileNotFoundError. In other searches
    the seek offset is discarded when its file is no longer retained.

    Without a start inode, the seek offset is applied to the first included file.
    Use `numbered_order` to also follow rotation order on an unbounded read.
    Such a read includes every rotation from the start inode onward.
    A supplied snapshot must already be in the requested order.

    The live log file and the files identified by the start and end inodes are always
    included, even when their modification time is not newer than `timestamp`. Already searched
    content is excluded by the seek offset, so this cannot report anything twice, and it
    protects against filesystems with coarse timestamps, where a line appended shortly
    after the search start can get a modification time that is not newer than the recorded
    search start time.
    """
    end_inode = end.inode if end is not None else None
    numbered_order |= end is not None
    from_start_inode = inode is not None and numbered_order
    records = (
        _log_rotation_snapshot(logfile, numbered_order=numbered_order)
        if snapshot is None
        else snapshot
    )
    logfile_records = [
        r
        for r in records
        if numbered_order or r.timestamp > timestamp or r.logfile == logfile or r.inode == inode
    ]

    if end is not None:
        end_index = next(
            (i for i, rec in enumerate(logfile_records) if rec.inode == end_inode), None
        )
        if end_index is None:
            msg = f"Log file containing the cutoff for '{logfile}' is no longer retained"
            raise FileNotFoundError(msg)
        logfile_records = logfile_records[: end_index + 1]

    if inode is not None:
        for i, rec in enumerate(logfile_records):
            if rec.inode == inode:
                logfile_records[i] = dataclasses.replace(rec, seek=seek)
                return logfile_records[i:] if from_start_inode else logfile_records
        if from_start_inode:
            msg = f"Log file containing the start for '{logfile}' is no longer retained"
            raise FileNotFoundError(msg)
    else:
        if numbered_order:
            # Use mtime to find the start of a historical slice, then follow
            # all intervening files regardless of their mtimes.
            start_index = next(
                (
                    i
                    for i, rec in enumerate(logfile_records)
                    if rec.timestamp > timestamp or rec.logfile == logfile or rec.inode == end_inode
                ),
                len(logfile_records),
            )
            logfile_records = logfile_records[start_index:]
        # The seek offset belongs to the first included file.
        if logfile_records:
            logfile_records[0] = dataclasses.replace(logfile_records[0], seek=seek)

    return logfile_records


def _validate_inode(log: RotableLog) -> None:
    """Validate that the log file has not been rotated since the record was created."""
    current_inode = log.logfile.stat().st_ino
    if log.inode != current_inode:
        msg = f"Log file {log.logfile} was rotated during search."
        raise FileNotFoundError(msg)


def _get_ignore_rules_lock_file(instance_num: int) -> pl.Path:
    """Return path to the lock file for ignored errors rules."""
    return temptools.get_basetemp() / f"{ERRORS_IGNORE_FILE_NAME}_{instance_num}.lock"


def _get_ignore_rules(
    cluster_env: cluster_nodes.ClusterEnv, timestamp: float
) -> list[tuple[str, str]]:
    """Get rules (file glob and regex) for ignored errors.

    Malformed rule records are skipped with a warning. Skipping a rule can only lead to
    reporting previously ignored errors, while a crash would abort the whole log check.
    """
    rules: list[tuple[str, str]] = []
    lock_file = _get_ignore_rules_lock_file(instance_num=cluster_env.instance_num)

    with locking.FileLockIfXdist(lock_file):
        for rules_file in cluster_env.state_dir.glob(f"{ERRORS_IGNORE_FILE_NAME}_*"):
            with open(rules_file, encoding="utf-8") as infile:
                for line in infile:
                    if not line.strip():
                        continue
                    # Split on the first two separators only, so the regex itself may contain ";;"
                    parts = line.split(";;", maxsplit=2)
                    if len(parts) != 3:
                        # A malformed line must not crash the whole log check. Skipping the
                        # rule can only lead to reporting the previously ignored errors.
                        _warn_once(f"Skipping malformed ignore rule in '{rules_file}': {line!r}")
                        continue
                    files_glob, skip_after_str, regex = parts
                    try:
                        skip_after = float(skip_after_str)
                        # Reject nan/inf/negative - they would silently turn the expire
                        # time into "never expire"
                        if not (math.isfinite(skip_after) and skip_after >= 0):
                            raise ValueError
                    except ValueError:
                        _warn_once(f"Skipping malformed ignore rule in '{rules_file}': {line!r}")
                        continue
                    # Skip the rule if it is expired. The `timestamp` is the start time of the
                    # last log search, so the expire time is compared to the time when the log
                    # file was last checked.
                    if 0 < skip_after < timestamp:
                        continue
                    rules.append((files_glob, regex.rstrip("\n")))

    return rules


def _get_offset_file(logfile: pl.Path) -> pl.Path:
    """Return path to the file that stores the seek offset for the given log file."""
    return logfile.parent / f".{logfile.name}.offset"


def _read_offset_file(offset_file: pl.Path) -> tuple[int, int | None, float | None]:
    """Return the seek offset, the inode and the timestamp of the last search.

    The inode belongs to the log file the seek offset was recorded for. The timestamp
    is the time when the last search started reading the log files.

    The inode (or the timestamp) is `None` when the offset file has no such record or
    when the record is not valid. The seek offset is 0 when the offset file is missing
    or unreadable.
    """
    try:
        with open(offset_file, encoding="utf-8") as infile:
            seek_str = infile.readline().strip()
            inode_str = infile.readline().strip()
            timestamp_str = infile.readline().strip()
    except FileNotFoundError:
        LOGGER.debug("Offset file '%s' does not exist.", offset_file)
        return 0, None, None
    except Exception:
        LOGGER.warning("Cannot read offset file '%s'.", offset_file, exc_info=True)
        return 0, None, None

    try:
        seek = int(seek_str)
    except ValueError:
        LOGGER.warning("Invalid seek offset in offset file '%s'.", offset_file)
        return 0, None, None

    try:
        inode = int(inode_str) if inode_str else None
    except ValueError:
        # A valid seek offset with an unknown inode degrades to the oldest-file behavior
        LOGGER.warning("Invalid inode in offset file '%s'.", offset_file)
        inode = None

    try:
        timestamp = float(timestamp_str) if timestamp_str else None
        # Reject nan/inf - such timestamp would permanently exclude all files from searches
        if timestamp is not None and not (math.isfinite(timestamp) and timestamp >= 0):
            raise ValueError
    except ValueError:
        # An invalid timestamp degrades to the offset file modification time
        LOGGER.warning("Invalid timestamp in offset file '%s'.", offset_file)
        timestamp = None

    return seek, inode, timestamp


def _write_offset_file(offset_file: pl.Path, *, seek: int, inode: int, timestamp: float) -> None:
    """Store the seek offset, the inode of the log file the offset belongs to and the timestamp.

    The timestamp is the time when the search started reading the log files, **not** the time
    the search finished. Lines can be appended to a log file while it is being searched. When
    the time of the search start is compared with the log file modification time, such log
    file is included in the next search.

    Write to a temp file first and rename, so that an interrupted write cannot leave
    a partial record.
    """
    tmp_file = offset_file.parent / f"{offset_file.name}.tmp"
    tmp_file.write_text(f"{seek}\n{inode}\n{timestamp}\n", encoding="utf-8")
    tmp_file.replace(offset_file)


def _load_search_state(logfile: pl.Path) -> tuple[int, float, int | None]:
    """Return the seek offset, the timestamp of the last search and the inode.

    The seek offset says where to start searching the log file. The timestamp of the last
    search is read from the offset file, with fallback to the offset file modification time.
    The inode belongs to the log file the seek offset was recorded for.

    When there is no offset file, the log file was not searched yet and `(0, 0.0, None)`
    is returned.
    """
    offset_file = _get_offset_file(logfile=logfile)
    if offset_file.exists():
        seek, inode, timestamp = _read_offset_file(offset_file=offset_file)
        if timestamp is None:
            timestamp = offset_file.stat().st_mtime
    else:
        seek, timestamp, inode = 0, 0.0, None
    return seek, timestamp, inode


def _get_ignore_regex(
    ignore_rules: list[tuple[str, str]], regexes: list[str], logfile: pl.Path
) -> str:
    """Combine together regex for the given log file using file specific and global ignore rules.

    Regexes that match an empty string or that cannot be combined into the alternation
    (they don't compile, they use global inline flags that are not valid mid-pattern, or
    they conflict with other rules, e.g. on a redefined group name) are skipped with
    a warning. Skipping a regex can only lead to reporting previously ignored errors,
    while a bad regex in the alternation would crash every log check on compile.
    """
    regex_set = set(regexes)
    for record in ignore_rules:
        files_glob, regex = record
        if fnmatch.filter([logfile.name], files_glob):
            regex_set.add(regex)

    valid_regexes: list[str] = []
    # Sorted iteration makes the outcome deterministic when regexes conflict
    for regex in sorted(regex_set):
        try:
            compiled = re.compile(regex)
        except re.error as err:
            _warn_once(f"Skipping ignore regex that is not valid: {regex!r}: {err}")
            continue
        if compiled.search(""):
            _warn_once(
                f"Skipping ignore regex that matches an empty string, as it would suppress "
                f"all errors: {regex!r}"
            )
            continue
        valid_regexes.append(regex)
        combined = "x|" + "|".join(valid_regexes)
        try:
            # Compile the actual combination, so that also conflicts between the rules
            # (e.g. a redefined group name) and global inline flags that are not valid
            # mid-pattern are caught. The "x|" prefix makes sure no regex relies on being
            # the first branch of the alternation. Compile also as bytes - the log search
            # compiles the combined regex as bytes, and e.g. the "\\N{...}" escape is
            # valid only in str regexes.
            re.compile(combined)
            re.compile(combined.encode("utf-8"))
        except re.error as err:
            valid_regexes.pop()
            _warn_once(f"Skipping ignore regex that cannot be combined: {regex!r}: {err}")
            continue

    return "|".join(valid_regexes) or "nothing_to_ignore"


def _resume_at_line_boundary(
    fb: tp.BinaryIO, pos: int, size: int, *, join_rotated_lines: bool = False
) -> bool:
    """Seek to the scan start and report whether to discard the first joined line."""
    if pos <= 0:
        fb.seek(0, io.SEEK_SET)
        return False
    if pos >= size and not join_rotated_lines:
        fb.seek(size, io.SEEK_SET)
        return False

    fb.seek(pos - 1, io.SEEK_SET)
    prev = fb.read(1)
    if prev in (b"\n", b"\r"):
        # If we're exactly between CRLF, consume the '\n' so we start at the next line.
        fb.seek(pos, io.SEEK_SET)
        nxt = fb.read(1)
        if prev == b"\r" and nxt == b"\n":
            # We were at CR|LF — already consumed the '\n', good.
            return False
        # Otherwise we moved forward; rewind one byte to pos
        fb.seek(pos, io.SEEK_SET)
        return False

    # Joined reads discard the line after finding its end, possibly in a backup's successor.
    if join_rotated_lines:
        return True
    fb.readline()
    return False


def _joined_log_snapshot(logfile: pl.Path) -> list[RotableLog]:
    """Reject gaps indicating that a joined stream may be mid-rollover."""
    snapshot = _log_rotation_snapshot(logfile, numbered_order=True)
    if not snapshot or any(
        _rotation_index(log.logfile, live_log=logfile) != index
        for index, log in enumerate(reversed(snapshot))
    ):
        msg = f"Incomplete log rotation sequence for '{logfile}'"
        raise FileNotFoundError(msg)
    return snapshot


def _starts_with_line_suffix(*, snapshot: list[RotableLog], start_log: RotableLog) -> bool:
    """Check the last nonempty predecessor in the reader's rotation snapshot."""
    preceding = itertools.takewhile(lambda log: log.inode != start_log.inode, snapshot)
    for previous in reversed(list(preceding)):
        with previous.logfile.open("rb") as fb:
            if os.fstat(fb.fileno()).st_ino != previous.inode:
                msg = f"Log file '{previous.logfile}' was rotated during search."
                raise FileNotFoundError(msg)
            last_byte = b""
            if fb.seek(0, io.SEEK_END):
                fb.seek(-1, io.SEEK_END)
                last_byte = fb.read(1)
            _validate_inode(previous)
            if last_byte:
                return last_byte not in (b"\n", b"\r")
    return False


def _split_complete_lines(buf: bytes) -> tuple[list[bytes], bytes]:
    """Return (complete_lines_without_newline, leftover_tail).

    Handles LF/CRLF/CR line endings. A trailing CR is deferred as an incomplete tail,
    as it can be the first half of a CRLF pair split across chunk boundaries.
    """
    parts = buf.splitlines(keepends=True)
    if not parts:
        return [], b""
    # Determine if the last piece ends with a newline. A trailing "\r" can be the first
    # half of a "\r\n" pair split across chunk boundaries, so treat the line as
    # incomplete - the next chunk (or the end-of-file handling) completes it. Otherwise
    # the second half of the pair would become a spurious empty line.
    last = parts[-1]
    complete = parts if last.endswith(b"\n") else parts[:-1]
    leftover = b"" if complete is parts else last

    # Strip line endings
    out: list[bytes] = []
    for ln in complete:
        stripped_ln = ln
        if stripped_ln.endswith(b"\n"):
            stripped_ln = stripped_ln[:-1]
        if stripped_ln.endswith(b"\r"):
            stripped_ln = stripped_ln[:-1]
        out.append(stripped_ln)
    return out, leftover


def _bytes_flags(flags: int) -> int:
    """Remove flags that are invalid for bytes patterns."""
    return flags & ~(re.UNICODE | re.LOCALE)


def _compile_bytes_from_pattern(
    pat: re.Pattern[str] | None, *, encoding: str = "utf-8"
) -> re.Pattern[bytes] | None:
    """Compile a *string* regex as a *bytes* regex, sanitizing flags.

    Note: IGNORECASE on bytes is ASCII-only.
    """
    if pat is None:
        return None
    bpat = pat.pattern.encode(encoding)
    bflags = _bytes_flags(pat.flags)
    return re.compile(bpat, bflags)


def _compile_bytes_from_str(
    pat: str, *, flags: int = 0, encoding: str = "utf-8"
) -> re.Pattern[bytes]:
    """Compile a *string* regex as a *bytes* regex, sanitizing flags.

    Note: IGNORECASE on bytes is ASCII-only.
    """
    return re.compile(pat.encode(encoding), _bytes_flags(flags))


def _compile_look_back_map_bytes(
    m: dict[str, str] | None, *, flags: int = 0, encoding: str = "utf-8"
) -> list[tuple[re.Pattern[bytes], re.Pattern[bytes]]]:
    """Compile {error_regex: preceding_regex} to bytes regex pairs (flags sanitized)."""
    if not m:
        return []
    bflags = _bytes_flags(flags)
    return [
        (re.compile(err.encode(encoding), bflags), re.compile(prev.encode(encoding), bflags))
        for err, prev in m.items()
    ]


def _should_ignore_error(
    line_b: bytes, lookback: deque[bytes], pairs: list[tuple[re.Pattern[bytes], re.Pattern[bytes]]]
) -> bool:
    """Return True if line matches an 'error' key and a preceding regex is in the look-back.

    All pairs are checked - a line can match the 'error' key of multiple pairs, and it is
    enough when any of them has its preceding message in the look-back buffer.
    """
    return any(
        err_pat_b.search(line_b) and any(prev_pat_b.search(prev_b) for prev_b in lookback)
        for err_pat_b, prev_pat_b in pairs
    )


def _validated_start(seek: int | None, size: int) -> int:
    """Return a safe starting byte offset.

    - If seek is None, negative, or beyond EOF -> start at 0
    - Otherwise -> start at seek
    """
    if seek is None or seek < 0 or seek > size:
        return 0
    return seek


def _search_log_lines(  # noqa: C901
    logfile: pl.Path,
    rotated_logs: list[RotableLog],
    errors_re: re.Pattern[str],  # The error regex needs to be unanchored
    *,
    errors_ignored_re: re.Pattern[str] | None = None,
    look_back_map: dict[str, str] | None = None,
    look_back_lines: int = 10,
    encoding: str = "utf-8",
) -> list[tuple[pl.Path, str]]:
    """Search for error lines, ignoring mapped errors when a preceding message appears.

    - Uses binary I/O + byte offsets for correctness and speed.
    - Decodes only matched lines for output.
    - Persists the search state for the live logfile: a byte offset at a line boundary,
      the file inode and the search start time.
    - An unterminated final line of the live logfile is not searched. It is searched by
      a later search, once the line is complete or the file is rotated. When the line is
      never completed (e.g. the writer died mid-line and the file is never rotated), the
      line is never searched. A final line terminated by a bare CR also counts as
      unterminated. An unterminated final line of a rotated log file will never be
      completed, so it is searched right away.
    """
    errs_b = _compile_bytes_from_pattern(pat=errors_re, encoding=encoding)
    if not errs_b:
        return []
    ign_b = _compile_bytes_from_pattern(pat=errors_ignored_re, encoding=encoding)
    lb_pairs = _compile_look_back_map_bytes(
        m=look_back_map, flags=errors_re.flags, encoding=encoding
    )

    results: list[tuple[pl.Path, str]] = []
    last_offset_bytes = -1
    last_inode = -1
    # Time when this search starts reading the log files. Recorded in the offset file, so
    # the next search doesn't skip lines that were appended while this search was running.
    search_start = time.time()

    def _check_line(line_b: bytes, look_back: deque[bytes], path: pl.Path) -> None:
        is_reported = not (
            # Fast ignore
            (ign_b and ign_b.search(line_b))
            # Not an error
            or not errs_b.search(line_b)
            # Error, but ignored because of a preceding message in the look-back buffer
            or (
                lb_pairs and _should_ignore_error(line_b=line_b, lookback=look_back, pairs=lb_pairs)
            )
        )
        look_back.append(line_b)
        if is_reported:
            # Report: decode only now
            line = line_b.decode(encoding, errors="surrogateescape")
            results.append((path, line))

    # The look-back buffer is shared by all versions of the log file. The versions are
    # sorted from oldest to newest, so lines at the end of a rotated log file are the
    # look-back context for lines at the beginning of the next version of the log file.
    # The buffer holds only lines read by this search - lines before the seek offset or
    # in versions that were already fully searched are not part of the context.
    look_back: deque[bytes] = deque(maxlen=look_back_lines)

    for rec in rotated_logs:
        path = rec.logfile
        size = path.stat().st_size
        start = _validated_start(seek=rec.seek, size=size)

        with path.open("rb", buffering=BUFFER_SIZE) as fb:
            _validate_inode(rec)
            _resume_at_line_boundary(fb=fb, pos=start, size=size)

            leftover = b""

            while True:
                chunk = fb.read(BUFFER_SIZE)
                if not chunk:
                    break

                buf = leftover + chunk

                # Fast prefilter: is there *any* error token in this chunk?
                # Safe only when the error regex is unanchored.
                has_error_in_chunk = bool(errs_b.search(buf))

                lines_b, leftover = _split_complete_lines(buf=buf)

                if not has_error_in_chunk:
                    # No error candidates: just update look-back (cheap) and continue.
                    # (Deque will keep only the last look_back_lines lines.)
                    for ln in lines_b:
                        look_back.append(ln)
                    continue

                for line_b in lines_b:
                    _check_line(line_b=line_b, look_back=look_back, path=path)

            # An unterminated final line of a rotated log file will never be completed.
            # Search it now, otherwise it would never be searched. A trailing CR is
            # a line terminator here - at the end of a rotated file it can no longer be
            # the first half of a CRLF pair.
            if leftover and path != logfile:
                _check_line(line_b=leftover.rstrip(b"\r"), look_back=look_back, path=path)

            # Persist next offset for the "live" logfile at a line boundary
            if path == logfile:
                cur = fb.tell()
                last_offset_bytes = cur - len(leftover)
                last_inode = rec.inode

    if last_offset_bytes >= 0:
        offset_file = _get_offset_file(logfile=logfile)
        _write_offset_file(
            offset_file=offset_file,
            seek=last_offset_bytes,
            inode=last_inode,
            # Clamp to the current time in case the clock stepped backward during the search
            timestamp=min(search_start, time.time()),
        )

    return results


def add_ignore_rule(
    *, files_glob: str, regex: str, ignore_file_id: str, skip_after: float = 0.0
) -> None:
    r"""Add ignore rule for expected errors.

    Args:
        files_glob: A glob matching files that the `regex` should apply to.
        regex: A regex that should be ignored.
        ignore_file_id: The id of a ignore file the ignore rule will be added to.

            NOTE: When `ignore_file_id` matches pytest-xdist worker id (the `worker_id` fixture),
            the rule will be deleted during the test teardown.

        skip_after: The time in seconds after which the rule will expire. This is to avoid
            reporting the ignored errors in subsequent tests. It can take several seconds for the
            errors to appear in log files and we don't want to wait for them after each test.

            NOTE: The rule will expire **only** when there are no yet to be searched log messages
            that were created before the `skip_after` time.

    Raises:
        ValueError: When the rule cannot be stored in the rules file format (";;" in the
            file glob, a line break in the file glob or in the regex), when the regex is
            not valid or cannot be combined with other rules, when the regex matches an
            empty string (it would suppress all errors for the matching files), or when
            the `skip_after` value is not a non-negative finite number.

    NOTE: Conflicts between rules that fail compilation of the combined ignore regex
    (e.g. two rules redefining the same group name) cannot be detected here. Such rules
    are skipped with a warning when the combined ignore regex is built. Avoid numeric
    backreferences (e.g. "\1") - group numbers shift in the combined regex, so the
    backreference can silently bind to a group of a different rule.
    """
    if ";;" in files_glob:
        msg = f"The files glob must not contain ';;': {files_glob!r}"
        raise ValueError(msg)
    if any(char in files_glob or char in regex for char in "\r\n"):
        msg = (
            f"The files glob and the regex must not contain line breaks: {files_glob!r}, {regex!r}"
        )
        raise ValueError(msg)
    try:
        compiled = re.compile(regex)
        # Compile also in an alternation context, as the rule is combined with other rules.
        # This rejects global inline flags that are not valid mid-pattern. Compile also as
        # bytes - the log search compiles the combined regex as bytes, and e.g. the
        # "\\N{...}" escape is valid only in str regexes.
        re.compile(f"x|{regex}")
        re.compile(f"x|{regex}".encode())
    except re.error as err:
        msg = f"The regex is not valid or cannot be combined with other rules: {regex!r}: {err}"
        raise ValueError(msg) from err
    if compiled.search(""):
        msg = (
            f"The regex must not match an empty string, as it would suppress all errors: {regex!r}"
        )
        raise ValueError(msg)
    if not (math.isfinite(skip_after) and skip_after >= 0):
        msg = f"The `skip_after` value must be a non-negative finite number: {skip_after!r}"
        raise ValueError(msg)

    cluster_env = cluster_nodes.get_cluster_env()
    rules_file = cluster_env.state_dir / f"{ERRORS_IGNORE_FILE_NAME}_{ignore_file_id}"
    lock_file = _get_ignore_rules_lock_file(instance_num=cluster_env.instance_num)

    with locking.FileLockIfXdist(lock_file), open(rules_file, "a", encoding="utf-8") as infile:
        infile.write(f"{files_glob};;{skip_after};;{regex}\n")


def find_msgs_in_logs(
    *,
    regex: str,
    logfile: pl.Path,
    seek_offset: int,
    timestamp: float,
    inode: int | None = None,
    only_first: bool = False,
    encoding: str = "utf-8",
    end: LogCursor | None = None,
    join_rotated_lines: bool = False,
) -> list[str]:
    """Find messages in log using a *byte* seek offset (binary mode).

    Reads in binary for speed, resumes at a line boundary near `seek_offset`,
    matches with a bytes regex, and decodes only matching lines.

    Args:
        regex: Regular expression (interpreted as UTF-8 when compiled to bytes).
        logfile: Path to the primary log file.
        seek_offset: Byte offset to resume from (start of a line or 0).
        timestamp: Timestamp used by `_get_rotated_logs(...)`.
        inode: Inode of the log file the `seek_offset` was recorded for (optional).
        only_first: If True, return immediately after the first match.
        encoding: Text encoding used to decode matched lines (default: "utf-8").
        end: Optional exclusive byte cutoff in a live or rotated log.
        join_rotated_lines: Treat adjacent rotations as chunks of the same stream.

    Returns:
        Matching log lines (decoded to str, without trailing newlines). An unterminated
        final line of the live log file is not searched, so a truncated line is never
        returned for it. An unterminated final line of a rotated log file is searched
        unless the cutoff is in that file or rotations are joined.

    Raises:
        FileNotFoundError: When the log file keeps getting rotated during the search.
            Unlike the error-aggregating searches, the failure is propagated - the
            caller needs the matching lines, and an empty result would be misread
            as "no matches".
    """
    lines, _ = _find_msgs_in_logs(
        regex=regex,
        logfile=logfile,
        seek_offset=seek_offset,
        timestamp=timestamp,
        inode=inode,
        only_first=only_first,
        encoding=encoding,
        end=end,
        join_rotated_lines=join_rotated_lines,
    )
    return lines


def _find_msgs_in_logs(
    *,
    regex: str,
    logfile: pl.Path,
    seek_offset: int,
    timestamp: float,
    inode: int | None,
    end: LogCursor | None,
    only_first: bool = False,
    encoding: str = "utf-8",
    join_rotated_lines: bool = False,
) -> tuple[list[str], tuple[int, int | None]]:
    """Read matching lines and return the position after the last complete line."""
    # Compile as BYTES regex for speed; note: \w/\b are ASCII-only in bytes mode.
    regex_b = _compile_bytes_from_str(pat=regex)

    def _search() -> tuple[list[str], tuple[int, int | None]]:
        lines_found: list[str] = []
        position = (seek_offset, inode)
        leftover = b""

        snapshot = _joined_log_snapshot(logfile) if join_rotated_lines else None
        rotated_logs = _get_rotated_logs(
            logfile=logfile,
            seek=seek_offset,
            timestamp=timestamp,
            inode=inode,
            end=end,
            numbered_order=join_rotated_lines,
            snapshot=snapshot,
        )
        # A cursor at byte zero may have been captured between two writes
        # of the same line, after the first write rotated into a backup.
        discard_initial = bool(
            snapshot
            and rotated_logs
            and rotated_logs[0].seek == 0
            and _starts_with_line_suffix(snapshot=snapshot, start_log=rotated_logs[0])
        )
        for logfile_rec in rotated_logs:
            path = logfile_rec.logfile
            size = path.stat().st_size
            cutoff = end.seek_offset if end is not None and logfile_rec.inode == end.inode else None
            start = _validated_start(seek=logfile_rec.seek, size=size)

            with path.open("rb", buffering=BUFFER_SIZE) as fb:
                _validate_inode(logfile_rec)
                discard_initial |= _resume_at_line_boundary(
                    fb=fb, pos=start, size=size, join_rotated_lines=join_rotated_lines
                )
                file_start = fb.tell()

                while True:
                    read_size = (
                        BUFFER_SIZE
                        if cutoff is None
                        else min(BUFFER_SIZE, max(0, cutoff - fb.tell()))
                    )
                    chunk = fb.read(read_size)
                    if not chunk:
                        break

                    buf = leftover + chunk
                    lines_b, leftover = _split_complete_lines(buf=buf)
                    complete_lines = lines_b[1:] if discard_initial else lines_b
                    discard_initial = discard_initial and not lines_b
                    for line_b in complete_lines:
                        if regex_b.search(line_b):
                            line = line_b.decode(encoding, errors="surrogateescape")
                            lines_found.append(line)
                            if only_first:
                                return lines_found, position

                # An unterminated final line of a rotated log file is its final content,
                # so search it as well (a trailing CR is a line terminator here). An
                # unterminated final line of the live log file is skipped - it is
                # searched once complete, and a truncated line must not be returned to
                # callers that parse the line content.
                if (
                    leftover
                    and not join_rotated_lines
                    and cutoff is None
                    and path != logfile
                    and regex_b.search(leftover.rstrip(b"\r"))
                ):
                    lines_found.append(
                        leftover.rstrip(b"\r").decode(encoding, errors="surrogateescape")
                    )
                    if only_first:
                        return lines_found, position
                # An incomplete line may have started in a preceding inode.
                read_end = min(cutoff, fb.tell()) if cutoff is not None else fb.tell()
                position = (
                    (read_end - len(leftover), logfile_rec.inode)
                    if not discard_initial and len(leftover) <= fb.tell() - file_start
                    else position
                )
                leftover = leftover if join_rotated_lines else b""
        return lines_found, position

    return _retry_search(_search)


def get_log_position(logfile: pl.Path) -> tuple[int, int, float]:
    """Return the current log end as (byte offset, inode, wall-clock timestamp).

    A single stat call keeps the offset and inode tied to the same file even when
    the log is rotated between calls.
    """
    logfile_stat = logfile.stat()
    return logfile_stat.st_size, logfile_stat.st_ino, time.time()


def find_msgs(
    *,
    regexes: tp.Collection[str],
    logfile: pl.Path,
    seek_offset: int,
    inode: int,
    timestamp: float,
) -> set[str]:
    """Return the message regexes present after a rotation-aware log position.

    Args:
        regexes: Message regexes to search for; duplicates are collapsed.
        logfile: Path to the live log file.
        seek_offset: Byte offset to start the search at.
        inode: Inode of the file the offset belongs to.
        timestamp: Wall-clock time the offset was recorded at.

    Returns:
        The subset of regexes matching at least one complete log line.
    """
    regexes = frozenset(regexes)
    if not regexes:
        return set()
    lines = find_msgs_in_logs(
        regex="|".join(f"(?:{r})" for r in regexes),
        logfile=logfile,
        seek_offset=seek_offset,
        timestamp=timestamp,
        inode=inode,
    )
    found: set[str] = set()
    for line in lines:
        for regex in regexes:
            if regex not in found and re.search(regex, line):
                found.add(regex)
        if len(found) == len(regexes):
            break
    return found


def init_searches(logfiles_list: tp.Iterable[pl.Path]) -> dict[pl.Path, LogCursor]:
    """Capture current log ends, retrying if a live path is briefly missing."""
    searches: dict[pl.Path, LogCursor] = {}
    for logfile in logfiles_list:
        seek_offset, inode, timestamp = _retry_search(functools.partial(get_log_position, logfile))
        searches[logfile] = LogCursor(seek_offset=seek_offset, inode=inode, timestamp=timestamp)
    return searches


def _search_one[T](
    *,
    logfile: pl.Path,
    search: LogCursor,
    search_func: tp.Callable[..., T],
    log_errors: dict[pl.Path, str],
    advance: bool = True,
) -> T | None:
    """Search one tail, optionally advancing its cursor on success.

    Args:
        logfile: Path to the live log file.
        search: Cursor updated in place.
        search_func: Search accepting logfile, seek_offset, inode and timestamp keywords.
        log_errors: Last error per file; removed when a later search recovers.
        advance: Advance to the captured live end. A bounded caller can update
            the cursor using the offset returned by its reader instead.

    Returns:
        The search result, or None if rotation prevents the search.
    """
    try:
        # Record before searching so concurrent appends are not skipped next round.
        next_position = get_log_position(logfile) if advance else None
        result = search_func(
            logfile=logfile,
            seek_offset=search.seek_offset,
            inode=search.inode,
            timestamp=search.timestamp,
        )
    except FileNotFoundError as err:
        # Keep the cursor so the same content is retried after rotation settles.
        msg = f"Cannot search '{logfile}': {err}"
        LOGGER.warning("%s", msg)
        log_errors[logfile] = msg
        return None

    log_errors.pop(logfile, None)
    if next_position is not None:
        search.seek_offset, search.inode, search.timestamp = next_position
    return result


def search_round(
    *,
    searches: dict[pl.Path, LogCursor],
    missing_msgs: tp.Callable[[LogCursor], tp.Collection[str]],
    log_errors: dict[pl.Path, str],
) -> None:
    """Search new content of each log, accumulating matches in its cursor.

    Args:
        searches: Per-file cursors, updated in place.
        missing_msgs: Returns the regexes still needed for a cursor.
        log_errors: Last error per file, replaced on failure and removed on recovery.
    """
    for logfile, search in searches.items():
        missing = missing_msgs(search)
        if not missing:
            continue
        found = _search_one(
            logfile=logfile,
            search=search,
            search_func=functools.partial(find_msgs, regexes=missing),
            log_errors=log_errors,
        )
        if found is not None:
            search.found |= found


def search_lines_round(
    *,
    searches: dict[pl.Path, LogCursor],
    regex: str,
    log_errors: dict[pl.Path, str],
    ends: dict[pl.Path, LogCursor] | None = None,
    join_rotated_lines: bool = False,
) -> dict[pl.Path, list[str]]:
    """Return matching new lines per log, advancing cursors but not their found sets.

    Args:
        searches: Per-file cursors, updated in place.
        regex: Regex to search for.
        log_errors: Last error per file, updated as by search_round.
        ends: Optional closing cursor for each log, recorded before reading.
            Any line split by this cursor is left for the next scan.
        join_rotated_lines: Match complete lines across files from the same stream
            and leave any unfinished line for the next scan.

    Returns:
        Matching lines per file, or an empty list for a failed search.
    """
    new_lines: dict[pl.Path, list[str]] = {}
    for logfile, search in searches.items():
        if ends is None and not join_rotated_lines:
            new_lines[logfile] = (
                _search_one(
                    logfile=logfile,
                    search=search,
                    search_func=functools.partial(find_msgs_in_logs, regex=regex),
                    log_errors=log_errors,
                )
                or []
            )
            continue
        end = ends[logfile] if ends is not None else None
        scan_timestamp = end.timestamp if end is not None else time.time()
        result = _search_one(
            logfile=logfile,
            search=search,
            search_func=functools.partial(
                _find_msgs_in_logs, regex=regex, end=end, join_rotated_lines=join_rotated_lines
            ),
            log_errors=log_errors,
            advance=False,
        )
        if result is None:
            new_lines[logfile] = []
            continue
        new_lines[logfile], (search.seek_offset, search.inode) = result
        search.timestamp = scan_timestamp
    return new_lines


def wait_for_msgs(
    *,
    logfile: pl.Path,
    regexes: tp.Collection[str],
    deadline: float,
    search_step_sec: float,
    stop_on: tp.Collection[str] = (),
) -> tuple[set[str], list[str]]:
    """Search newly appended messages until all are found or the deadline passes.

    Args:
        logfile: Path to the live log file.
        regexes: Message regexes to search for.
        deadline: Monotonic deadline; a final round runs even if it has passed.
        search_step_sec: Seconds between rounds, capped by the remaining time.
        stop_on: Additional regexes; any match ends the search early.

    Returns:
        Found regexes (including stop_on matches) and unrecovered per-file errors.
    """
    searches = init_searches([logfile])
    log_errors: dict[pl.Path, str] = {}
    all_msgs = frozenset(regexes)
    stop_msgs = frozenset(stop_on)
    searched_msgs = all_msgs | stop_msgs
    while True:
        time.sleep(min(search_step_sec, max(0.0, deadline - time.monotonic())))
        search_round(
            searches=searches,
            missing_msgs=lambda search: searched_msgs - search.found,
            log_errors=log_errors,
        )
        found = searches[logfile].found
        if all_msgs <= found or found & stop_msgs or time.monotonic() >= deadline:
            break
    return searches[logfile].found, list(log_errors.values())


def search_logs_until(
    *,
    searches: dict[pl.Path, LogCursor],
    regexes: tp.Collection[str],
    deadline: float,
    search_step_sec: float,
    stop_on: tp.Collection[str] = (),
) -> list[str]:
    """Continue tail searches until every log has all messages or the deadline passes.

    Args:
        searches: Caller-started per-file cursors, updated in place.
        regexes: Message regexes needed in every log.
        deadline: Monotonic deadline; a final round runs even if it has passed.
        search_step_sec: Seconds between rounds, capped by the remaining time.
        stop_on: Additional regexes; any match in any log ends the search early.

    Returns:
        Unrecovered per-file errors from the last search round.
    """
    log_errors: dict[pl.Path, str] = {}
    all_msgs = frozenset(regexes)
    stop_msgs = frozenset(stop_on)
    searched_msgs = all_msgs | stop_msgs
    while True:
        search_round(
            searches=searches,
            missing_msgs=lambda search: searched_msgs - search.found,
            log_errors=log_errors,
        )
        found_any = {m for s in searches.values() for m in s.found}
        if (
            found_any & stop_msgs
            or all(all_msgs <= s.found for s in searches.values())
            or time.monotonic() >= deadline
        ):
            break
        time.sleep(min(search_step_sec, max(0.0, deadline - time.monotonic())))
    return list(log_errors.values())


def _subpattern_constrains(parsed: tp.Any) -> bool:
    """Return True when the parsed (sub)pattern contains an end anchor or a lookahead."""
    end_anchors = (
        re_parser.AT_END,
        re_parser.AT_END_STRING,
        re_parser.AT_BOUNDARY,
        re_parser.AT_NON_BOUNDARY,
    )
    for op, av in parsed:
        if op is re_parser.AT and av in end_anchors:
            return True
        if op in (re_parser.ASSERT, re_parser.ASSERT_NOT) and av[0] == 1:
            # A lookahead
            return True
        # Recurse into nested subpatterns of any operation (groups, repeats, branches,
        # conditionals, lookbehinds, ...)
        stack = [av]
        while stack:
            item = stack.pop()
            if isinstance(item, re_parser.SubPattern):
                if _subpattern_constrains(parsed=item):
                    return True
            elif isinstance(item, (tuple, list)):
                stack.extend(item)
    return False


def _constrains_match_end(regex_b: re.Pattern[bytes]) -> bool:
    r"""Return True when the regex constrains what follows the match.

    A match in an incomplete line implies a match in the complete line only when the
    regex doesn't rely on what comes after the match. End anchors (`$`, `\Z`), word
    boundaries (`\b`, `\B`) and lookaheads can match an incomplete line while the
    complete line doesn't match (or vice versa), so an incomplete line must not be
    searched with such regexes.

    The pattern is parsed with the stdlib regex parser, so escaped literals, character
    classes, comments and verbose mode are interpreted exactly as by `re` itself.

    The check is a deliberate over-approximation: when in doubt (e.g. the pattern cannot
    be parsed), the regex is reported as constraining, which merely degrades to not
    searching an incomplete line.
    """
    try:
        parsed = re_parser.parse(regex_b.pattern, regex_b.flags)
        return _subpattern_constrains(parsed=parsed)
    except Exception:
        # Unexpected for an already compiled regex (e.g. the shape of the parsed pattern
        # changed in a new Python version) - be conservative
        return True


def check_msgs_presence_in_logs(  # noqa: C901
    regex_pairs: list[tuple[str, str]],
    seek_offsets: tp.Mapping[str, tuple[int, int | None]],
    state_dir: pl.Path,
    timestamp: float,
) -> list[str]:
    """Check if the expected messages are present in logs (byte offsets, binary I/O).

    An expected message found in an unterminated final line counts as present, unless
    the regex constrains what follows the match (see `_constrains_match_end`).

    Args:
        regex_pairs: (glob, regex) pairs.
        seek_offsets: Mapping of absolute log path (str) -> (byte offset, inode or None).
        state_dir: Root directory for globs.
        timestamp: Passed to `_get_rotated_logs`.

    Returns:
        Error messages for missing entries, for globs that matched no log file, and
        for log files that could not be searched.
    """

    def _search(
        start_seek: int, inode: int | None, logfile: str, regex_b: re.Pattern[bytes]
    ) -> bool:
        for rec in _get_rotated_logs(
            logfile=pl.Path(logfile),
            seek=start_seek,
            timestamp=timestamp,
            inode=inode,
        ):
            path = rec.logfile
            size = path.stat().st_size
            pos = _validated_start(seek=rec.seek, size=size)

            with path.open("rb", buffering=BUFFER_SIZE) as fb:
                _validate_inode(rec)
                _resume_at_line_boundary(fb=fb, pos=pos, size=size)

                leftover = b""
                while True:
                    chunk = fb.read(BUFFER_SIZE)
                    if not chunk:
                        break

                    buf = leftover + chunk
                    lines_b, leftover = _split_complete_lines(buf=buf)

                    for line_b in lines_b:
                        if regex_b.search(line_b):
                            return True

                # Search also an unterminated final line. A match in an incomplete line
                # is also a match in the complete line, unless the regex constrains what
                # follows the match.
                if leftover and not _constrains_match_end(regex_b) and regex_b.search(leftover):
                    return True
        return False

    errors: list[str] = []

    for files_glob, regex in regex_pairs:
        # Compile to BYTES regex for speed; note: \w/\b are ASCII-only in bytes mode.
        regex_b = _compile_bytes_from_str(pat=regex)

        # Get list of candidate files by globbing keys of seek_offsets. Skip rotated file
        # names here; `_get_rotated_logs` will include them appropriately. Escape the
        # state dir part, so that glob metacharacters in the path are matched literally.
        pattern = f"{glob.escape(str(state_dir))}/{files_glob}"
        matching_files = [
            f
            for f in fnmatch.filter(seek_offsets, pattern)
            if not ROTATED_RE.match(pl.Path(f).name)
        ]

        if not matching_files:
            errors.append(f"No files matched glob '{files_glob}' in '{state_dir}'.")
            continue

        for logfile in matching_files:
            start_seek, inode = seek_offsets.get(logfile) or (0, None)
            try:
                line_found = _retry_search(
                    functools.partial(
                        _search,
                        start_seek=start_seek,
                        inode=inode,
                        logfile=logfile,
                        regex_b=regex_b,
                    )
                )
            except FileNotFoundError as err:
                # Report the failure instead of raising, so that findings that were
                # already collected for other regexes and files are not lost
                errors.append(f"Cannot search '{logfile}' for `{regex}`: {err}")
                continue
            if not line_found:
                errors.append(f"No line matching `{regex}` found in '{logfile}'.")

    return errors


@contextlib.contextmanager
def expect_errors(regex_pairs: list[tuple[str, str]], *, worker_id: str) -> tp.Generator[None]:
    """Make sure the expected errors are present in logs.

    Context manager.

    Args:
        regex_pairs: [(glob, regex)] - A list of regexes matching strings that need to be present
            in files described by the glob.
        worker_id: The id of the pytest-xdist worker (the `worker_id` fixture) that the test
            is running on.
    """
    state_dir = cluster_nodes.get_cluster_env().state_dir

    glob_list = []
    for files_glob, regex in regex_pairs:
        add_ignore_rule(files_glob=files_glob, regex=regex, ignore_file_id=worker_id)
        glob_list.append(files_glob)
    # Resolve the globs
    _expanded_paths = [list(state_dir.glob(glob_item)) for glob_item in glob_list]
    # Flatten the list
    expanded_paths = list(itertools.chain.from_iterable(_expanded_paths))
    # Record each end-of-file as a starting offset for searching the log file
    # Single `stat` call per file, so the offset (file size) and the inode belong to the
    # same file even when the file is rotated in between.
    seek_offsets = {str(p): ((st := p.stat()).st_size, st.st_ino) for p in expanded_paths}

    timestamp = time.time()

    yield

    errors = check_msgs_presence_in_logs(
        regex_pairs=regex_pairs, seek_offsets=seek_offsets, state_dir=state_dir, timestamp=timestamp
    )
    if errors:
        errors_joined = "\n".join(errors)
        raise AssertionError(errors_joined) from None


@contextlib.contextmanager
def expect_messages(regex_pairs: list[tuple[str, str]]) -> tp.Generator[None]:
    """Make sure the expected messages are present in logs.

    Context manager.

    Args:
        regex_pairs: [(glob, regex)] - A list of regexes matching strings that need to be present
            in files described by the glob.
    """
    state_dir = cluster_nodes.get_cluster_env().state_dir

    glob_list = [r[0] for r in regex_pairs]
    # Resolve the globs
    _expanded_paths = [list(state_dir.glob(glob_item)) for glob_item in glob_list]
    # Flatten the list
    expanded_paths = list(itertools.chain.from_iterable(_expanded_paths))
    # Record each end-of-file as a starting offset for searching the log file
    # Single `stat` call per file, so the offset (file size) and the inode belong to the
    # same file even when the file is rotated in between.
    seek_offsets = {str(p): ((st := p.stat()).st_size, st.st_ino) for p in expanded_paths}

    timestamp = time.time()

    yield

    errors = check_msgs_presence_in_logs(
        regex_pairs=regex_pairs, seek_offsets=seek_offsets, state_dir=state_dir, timestamp=timestamp
    )
    if errors:
        errors_joined = "\n".join(errors)
        raise AssertionError(errors_joined) from None


def search_cluster_logs() -> list[tuple[pl.Path, str]]:
    """Search cluster logs for errors."""
    cluster_env = cluster_nodes.get_cluster_env()
    lock_file = temptools.get_basetemp() / f"search_cluster_{cluster_env.instance_num}.lock"

    def _search(
        logfile: pl.Path, seek: int, timestamp: float, inode: int | None, errors_ignored: str
    ) -> list[tuple[pl.Path, str]]:
        return _search_log_lines(
            logfile=logfile,
            rotated_logs=_get_rotated_logs(
                logfile=logfile, seek=seek, timestamp=timestamp, inode=inode
            ),
            errors_re=ERRORS_RE,
            errors_ignored_re=re.compile(errors_ignored),
            look_back_map=ERRORS_LOOK_BACK_MAP,
        )

    ignored_error_regexes = _get_ignored_error_regexes()

    with locking.FileLockIfXdist(lock_file):
        errors = []
        for logfile in cluster_env.state_dir.glob("*.std*"):
            # Skip if the log file is offset file (or its temp file) or rotated log
            if logfile.name.endswith((".offset", ".offset.tmp")) or ROTATED_RE.match(logfile.name):
                continue

            # Get seek offset (from where to start searching), timestamp of last search
            # and inode of the log file the seek offset was recorded for
            seek, timestamp, inode = _load_search_state(logfile=logfile)

            # Get ignore rules for the log file. A log file that was not searched yet (or
            # whose offset file was lost) has timestamp 0.0, so no rule is expired for it -
            # the whole file is going to be searched and the rules apply to all of it.
            ignore_rules = _get_ignore_rules(cluster_env=cluster_env, timestamp=timestamp)
            errors_ignored = _get_ignore_regex(
                ignore_rules=ignore_rules, regexes=ignored_error_regexes, logfile=logfile
            )

            # Search for errors in the log file
            try:
                errors.extend(
                    _retry_search(
                        functools.partial(
                            _search,
                            logfile=logfile,
                            seek=seek,
                            timestamp=timestamp,
                            inode=inode,
                            errors_ignored=errors_ignored,
                        )
                    )
                )
            except FileNotFoundError as err:
                # Report the failure instead of raising, so that errors that were already
                # found in other log files are not lost
                errors.append((logfile, f"Cannot search the log file: {err}"))

    return errors


def search_framework_log() -> list[tuple[pl.Path, str]]:
    """Search framework log for errors."""
    # It is not necessary to lock the `framework.log` file because there is one log file per worker.
    # Each worker is checking only its own log file.
    logfile = framework_log.get_framework_log_path()

    # Get seek offset (from where to start searching), timestamp of last search
    # and inode of the log file the seek offset was recorded for
    seek, timestamp, inode = _load_search_state(logfile=logfile)

    def _search() -> list[tuple[pl.Path, str]]:
        return _search_log_lines(
            logfile=logfile,
            rotated_logs=_get_rotated_logs(
                logfile=logfile, seek=seek, timestamp=timestamp, inode=inode
            ),
            errors_re=ERRORS_RE,
        )

    # Search for errors in the log file. Report a failure instead of raising, so that
    # errors found by the other log searches are not lost.
    try:
        errors = _retry_search(_search)
    except FileNotFoundError as err:
        errors = [(logfile, f"Cannot search the log file: {err}")]

    return errors


def search_supervisord_logs() -> list[tuple[pl.Path, str]]:
    """Search cluster logs for errors."""
    cluster_env = cluster_nodes.get_cluster_env()
    lock_file = temptools.get_basetemp() / f"search_supervisord_{cluster_env.instance_num}.lock"

    with locking.FileLockIfXdist(lock_file):
        logfile = cluster_env.state_dir / "supervisord.log"

        # Get seek offset (from where to start searching), timestamp of last search
        # and inode of the log file the seek offset was recorded for
        seek, timestamp, inode = _load_search_state(logfile=logfile)

        def _search() -> list[tuple[pl.Path, str]]:
            return _search_log_lines(
                logfile=logfile,
                rotated_logs=_get_rotated_logs(
                    logfile=logfile, seek=seek, timestamp=timestamp, inode=inode
                ),
                errors_re=SUPERVISORD_ERRORS_RE,
            )

        # Search for errors in the log file. Report a failure instead of raising, so that
        # errors found by the other log searches are not lost.
        try:
            errors = _retry_search(_search)
        except FileNotFoundError as err:
            errors = [(logfile, f"Cannot search the log file: {err}")]

    return errors


def clean_ignore_rules(*, ignore_file_id: str) -> None:
    """Cleanup relevant ignore rules file.

    Delete ignore file identified by `ignore_file_id` when it is no longer valid.
    """
    cluster_env = cluster_nodes.get_cluster_env()
    rules_file = cluster_env.state_dir / f"{ERRORS_IGNORE_FILE_NAME}_{ignore_file_id}"
    lock_file = _get_ignore_rules_lock_file(instance_num=cluster_env.instance_num)

    with locking.FileLockIfXdist(lock_file):
        rules_file.unlink(missing_ok=True)


def get_logfiles_errors() -> str:
    """Get errors found in cluster artifacts."""
    errors = search_cluster_logs()
    errors.extend(search_framework_log())
    errors.extend(search_supervisord_logs())
    if not errors:
        return ""

    err = [f"{e[0]}: {e[1]}" for e in errors]
    err_joined = "\n".join(err)
    return err_joined
