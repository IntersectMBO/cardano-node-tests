"""Rotation-aware log searches and checks for expected messages."""

import contextlib
import dataclasses
import fnmatch
import functools
import glob
import hashlib
import io
import itertools
import logging
import math
import os
import pathlib as pl
import re
import re._parser as re_parser  # The same parser the `re` module itself uses
import stat
import tempfile
import time
import typing as tp
from collections import deque

LOGGER = logging.getLogger(__name__)

BUFFER_SIZE = 512 * 1024  # 512 KB buffer
_ROTATION_RETRY_DELAY = 2
ROTATED_RE = re.compile(r".+\.[0-9]+$")  # Detect rotated log file
# Date and optional time suffixes from logging.handlers.TimedRotatingFileHandler.
_TIMED_BACKUP_SUFFIX_RE = re.compile(
    r"\.[0-9]{4}-[0-9]{2}-[0-9]{2}(?:_[0-9]{2}(?:-[0-9]{2}){0,2})?"
)


@dataclasses.dataclass(frozen=True)
class RotableLog:
    """A log version and the byte offset to start reading it from."""

    logfile: pl.Path
    seek: int
    timestamp: float
    inode: int


@dataclasses.dataclass
class LogCursor:
    """In-memory tail search position and matches, independent of persisted offsets."""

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
            time.sleep(_ROTATION_RETRY_DELAY)

    raise RuntimeError  # Unreachable, here for linters instead of return


def _rotation_index(logfile: pl.Path, *, live_log: pl.Path) -> int:
    """Return the numbered backup index relative to the full live log name.

    A higher index means an older version of the log file (e.g. "node.stdout.2" was
    rotated before "node.stdout.1").
    """
    basename, _, suffix = logfile.name.rpartition(".")
    return int(suffix) if basename == live_log.name and suffix.isdecimal() else 0


def _live_log_identity(logfile: pl.Path) -> tuple[int, int] | None:
    """Return the live log's device and inode, or None during rollover."""
    try:
        log_stat = logfile.stat()
    except FileNotFoundError:
        return None
    return log_stat.st_dev, log_stat.st_ino


def _log_rotation_snapshot(logfile: pl.Path, *, numbered_order: bool) -> list[RotableLog]:
    """Capture the live log and backups with numbered or timed suffixes."""
    live_identity = _live_log_identity(logfile)
    # Escape glob metacharacters in the live filename.
    paths = logfile.parent.glob(f"{glob.escape(logfile.name)}*")
    records = []
    for path in paths:
        if path != logfile:
            suffix = path.name.removeprefix(logfile.name)
            if _rotation_index(path, live_log=logfile) <= 0 and (
                numbered_order or not _TIMED_BACKUP_SUFFIX_RE.fullmatch(suffix)
            ):
                continue
        path_stat = path.stat()
        if stat.S_ISREG(path_stat.st_mode):
            records.append(
                RotableLog(
                    logfile=path, seek=0, timestamp=path_stat.st_mtime, inode=path_stat.st_ino
                )
            )
    if _live_log_identity(logfile) != live_identity:
        msg = f"Log file {logfile} was rotated during discovery."
        raise FileNotFoundError(msg)

    return sorted(
        records,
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
    pending_inode: int | None = None,
    end: LogCursor | None = None,
    numbered_order: bool = False,
    snapshot: list[RotableLog] | None = None,
) -> list[RotableLog]:
    """Return the live log and its backups as `RotableLog` records.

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
    A `pending_inode` also keeps the backup with an unfinished line eligible for a full read.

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
        if numbered_order
        or r.timestamp > timestamp
        or r.logfile == logfile
        or r.inode in (inode, pending_inode)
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


def _checkpoint_fingerprint(fb: tp.BinaryIO, seek: int) -> str:
    """Sample both ends of the processed bytes so renames and appends preserve the fingerprint."""
    file_stat = os.fstat(fb.fileno())
    if seek == 0:
        # An empty file has no bytes to verify.
        return f"{file_stat.st_dev}:empty:{file_stat.st_mtime_ns}" if not file_stat.st_size else ""
    if file_stat.st_size < seek:
        return ""
    sample_size = 4096
    fb.seek(0)
    digest = hashlib.sha256(fb.read(min(seek, sample_size)))
    if seek > sample_size:
        fb.seek(max(sample_size, seek - sample_size))
        digest.update(fb.read(min(seek - sample_size, sample_size)))
    return f"{file_stat.st_dev}:{digest.hexdigest()}"


def _get_scan_logs(
    logfile: pl.Path,
    *,
    seek: int,
    timestamp: float,
    inode: int | None,
    fingerprint: str | None,
    pending_inode: int | None,
) -> tuple[list[RotableLog], bool, bool]:
    """Return scan candidates, whether to restore look-back, and whether to use numbered order."""
    snapshot = _log_rotation_snapshot(logfile, numbered_order=False)
    numbered_indices = {logfile: 0}
    for rec in snapshot:
        index = _rotation_index(rec.logfile, live_log=logfile)
        if index:
            numbered_indices[rec.logfile] = index

    numbered = not any(
        rec.logfile not in numbered_indices
        and (rec.timestamp > timestamp or rec.inode in (inode, pending_inode))
        for rec in snapshot
    )
    if numbered:
        snapshot = [rec for rec in snapshot if rec.logfile in numbered_indices]

    # Keep timed backups in their mtime slots, but order the numbered backups
    # by index. Read the live log last so it becomes the checkpoint.
    snapshot.sort(key=lambda rec: rec.logfile == logfile)
    numbered_records = iter(
        sorted(
            (rec for rec in snapshot if rec.logfile in numbered_indices),
            key=lambda rec: -numbered_indices[rec.logfile],
        )
    )
    snapshot = [
        next(numbered_records) if rec.logfile in numbered_indices else rec for rec in snapshot
    ]

    verified = False
    saved = next((rec for rec in snapshot if rec.inode == inode), None)
    if fingerprint and saved is not None:
        with saved.logfile.open("rb") as fb:
            _validate_inode(saved)
            verified = _checkpoint_fingerprint(fb, seek) == fingerprint
        if verified and saved.logfile in numbered_indices:
            saved_index = numbered_indices[saved.logfile]
            logs = [
                dataclasses.replace(rec, seek=seek) if rec is saved else rec
                for rec in snapshot
                if (
                    numbered_indices[rec.logfile] <= saved_index
                    if rec.logfile in numbered_indices
                    else rec.timestamp > timestamp or rec.inode == pending_inode
                )
            ]
            return logs, numbered, numbered

    # Legacy offsets can still resume by inode, but cannot prove that older backups
    # were already scanned. A failed fingerprint check invalidates a nonzero offset.
    # At zero the inode can safely make an older backup eligible for a full scan.
    use_saved_offset = verified or fingerprint is None
    logs = _get_rotated_logs(
        logfile,
        seek=seek if use_saved_offset else 0,
        timestamp=timestamp,
        inode=inode if use_saved_offset or seek == 0 else None,
        pending_inode=pending_inode,
        snapshot=snapshot,
    )
    # A timed checkpoint can seed look-back only if the scan starts there, reads
    # all following records, and mtime order agrees with the dated suffixes.
    timed_names = [rec.logfile.name for rec in snapshot if rec.logfile not in numbered_indices]
    restore_look_back = (
        verified
        and saved is not None
        and timed_names == sorted(timed_names)
        and [rec.logfile for rec in logs]
        == [rec.logfile for rec in snapshot[snapshot.index(saved) :]]
    )
    return logs, restore_look_back, numbered


def _validate_inode(log: RotableLog) -> None:
    """Validate that the log file has not been rotated since the record was created."""
    current_inode = log.logfile.stat().st_ino
    if log.inode != current_inode:
        msg = f"Log file {log.logfile} was rotated during search."
        raise FileNotFoundError(msg)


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


def _read_offset_checkpoint(
    offset_file: pl.Path, *, seek: int, inode: int, timestamp: float
) -> tuple[str | None, list[bytes], int | None]:
    """Read the checkpoint fingerprint, look-back context and optional pending inode."""
    header = f"{seek}\n{inode}\n{timestamp}\n"
    try:
        with offset_file.open(encoding="utf-8") as infile:
            if infile.read(len(header)) == header:
                marker = infile.readline().rstrip("\n")
                if marker.startswith("fingerprint "):
                    fingerprint, _, pending = marker.removeprefix("fingerprint ").partition(" ")
                    look_back = [bytes.fromhex(line) for line in infile]
                    return fingerprint, look_back, int(pending) if pending else None
    except FileNotFoundError:
        pass
    except (OSError, ValueError):
        LOGGER.warning("Cannot read checkpoint data in '%s'.", offset_file, exc_info=True)
    return None, [], None


def _write_offset_file(
    offset_file: pl.Path,
    *,
    seek: int,
    inode: int,
    timestamp: float,
    fingerprint: str | None = None,
    look_back: tp.Iterable[bytes] = (),
    pending_inode: int | None = None,
) -> None:
    """Store a search position and optional look-back context and pending inode.

    The timestamp is the time when the search began, **not** the time
    it finished. Lines can be appended to a log file while it is being searched. When
    the time of the search start is compared with the log file modification time, such log
    file is included in the next search.

    Write to a unique temporary file in the same directory, then atomically replace
    the destination so an interrupted write cannot leave a partial record.
    """
    tmp_file = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=offset_file.parent, prefix=".log-offset-", delete=False
        ) as tmp:
            tmp_file = pl.Path(tmp.name)
            tmp.write(f"{seek}\n{inode}\n{timestamp}\n")
            if fingerprint is not None:
                pending = f" {pending_inode}" if pending_inode is not None else ""
                tmp.write(f"fingerprint {fingerprint}{pending}\n")
                for line in look_back:
                    tmp.write(f"{line.hex()}\n")
        tmp_file.replace(offset_file)
    finally:
        if tmp_file is not None:
            tmp_file.unlink(missing_ok=True)


def load_search_state(offset_file: pl.Path) -> tuple[int, float, int | None]:
    """Load the seek offset, timestamp and inode from the caller's offset file.

    The seek offset says where to start searching the log file. The timestamp of the last
    search is read from the offset file, with fallback to the offset file modification time.
    The inode belongs to the log file the seek offset was recorded for.

    When there is no offset file, the log file was not searched yet and `(0, 0.0, None)`
    is returned.
    """
    if offset_file.exists():
        seek, inode, timestamp = _read_offset_file(offset_file=offset_file)
        if timestamp is None:
            timestamp = offset_file.stat().st_mtime
    else:
        seek, timestamp, inode = 0, 0.0, None
    return seek, timestamp, inode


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


def _compile_bytes_from_str(
    pat: str, *, flags: int = 0, encoding: str = "utf-8"
) -> re.Pattern[bytes]:
    """Compile a *string* regex as a *bytes* regex, sanitizing flags.

    Note: IGNORECASE on bytes is ASCII-only.
    """
    return re.compile(pat.encode(encoding), _bytes_flags(flags))


def _compile_look_back_map_bytes(
    look_back_map: dict[str, str] | None, *, flags: int = 0, encoding: str = "utf-8"
) -> list[tuple[re.Pattern[bytes], re.Pattern[bytes]]]:
    """Compile {line_regex: preceding_regex} to bytes regex pairs."""
    if not look_back_map:
        return []
    bflags = _bytes_flags(flags)
    return [
        (re.compile(line.encode(encoding), bflags), re.compile(prev.encode(encoding), bflags))
        for line, prev in look_back_map.items()
    ]


def _matches_look_back_rule(
    line_b: bytes, lookback: deque[bytes], pairs: list[tuple[re.Pattern[bytes], re.Pattern[bytes]]]
) -> bool:
    """Return True if any pair matches the current line and a preceding line."""
    return any(
        line_pat_b.search(line_b) and any(prev_pat_b.search(prev_b) for prev_b in lookback)
        for line_pat_b, prev_pat_b in pairs
    )


def _validated_start(seek: int | None, size: int) -> int:
    """Return a safe starting byte offset.

    - If seek is None, negative, or beyond EOF -> start at 0
    - Otherwise -> start at seek
    """
    if seek is None or seek < 0 or seek > size:
        return 0
    return seek


def search_log_lines(
    *,
    logfile: pl.Path,
    pattern: re.Pattern[str],
    offset_file: pl.Path | None = None,
    seek: int = 0,
    timestamp: float = 0.0,
    inode: int | None = None,
    ignore_pattern: re.Pattern[str] | None = None,
    look_back_map: dict[str, str] | None = None,
    look_back_lines: int = 1,
    encoding: str = "utf-8",
    chunk_prefilter: bool = False,
) -> list[tuple[pl.Path, str]]:
    """Find matching lines from a given position and optionally save the next position.

    Numbered backups are read in rotation-index order. A verified numbered
    checkpoint limits the scan to that backup and newer numbered logs. Timed
    backups are selected by modification time. An unterminated final line of the
    live log is deferred until the line is complete or the file rotates. A trailing
    bare CR also counts as unterminated.

    If the live log is missing or has no complete lines yet after rotation, save
    the position and look-back context at the end of the last backup read. Also
    remember the inode of an unfinished live log so rotation cannot hide its line.

    Args:
        logfile: Path to the live log file.
        pattern: Regex to match against each line, compiled as bytes for the search.
        offset_file: Caller-owned path for saving the next position. Use a distinct
            path for each independent search, separate from the live log and its
            backups. By default no position is saved.
        seek: Starting byte offset, as returned by `load_search_state`.
        timestamp: Start time of the previous search, used to select rotated files.
        inode: Inode of the file that the starting offset belongs to.
        ignore_pattern: Optional regex that excludes matching lines.
        look_back_map: Line regexes mapped to preceding-line regexes that suppress them.
            Both use the flags from `pattern`.
        look_back_lines: Number of preceding lines to consider across rotations.
            Defaults to the immediately preceding line. Pass 0 to disable look-back.
        encoding: Encoding for regexes and decoded results.
        chunk_prefilter: Skip chunks with no match. Enable only if a match on a
            line always implies a match in the containing chunk (e.g. literal tokens).

    Returns:
        Pairs of the path that contained each match and its decoded line.

    Raises:
        FileNotFoundError: If rotation prevents the search from completing after retrying.
    """
    pattern_b = _compile_bytes_from_str(pat=pattern.pattern, flags=pattern.flags, encoding=encoding)
    ignore_b = (
        _compile_bytes_from_str(
            pat=ignore_pattern.pattern, flags=ignore_pattern.flags, encoding=encoding
        )
        if ignore_pattern is not None
        else None
    )
    lb_pairs = _compile_look_back_map_bytes(
        look_back_map=look_back_map, flags=pattern.flags, encoding=encoding
    )
    fingerprint = None
    saved_look_back: list[bytes] = []
    pending_inode = None
    if offset_file is not None and inode is not None:
        fingerprint, saved_look_back, pending_inode = _read_offset_checkpoint(
            offset_file, seek=seek, inode=inode, timestamp=timestamp
        )

    discover_logs = functools.partial(
        _get_scan_logs,
        logfile,
        seek=seek,
        timestamp=timestamp,
        inode=inode,
        fingerprint=fingerprint,
        pending_inode=pending_inode,
    )

    def _search() -> list[tuple[pl.Path, str]]:
        # Capture the timestamp before discovery so the next search can see
        # backups created while this snapshot was being scanned.
        search_start = time.time()
        rotated_logs, restore_look_back, numbered = discover_logs()
        if numbered and lb_pairs and look_back_lines:
            indices = (_rotation_index(rec.logfile, live_log=logfile) for rec in rotated_logs)
            if any(older - newer != 1 for older, newer in itertools.pairwise(indices)):
                # Supervisor shifts its numbered backups before renaming the live log.
                # Give that rollover a chance to finish before breaking look-back continuity.
                time.sleep(_ROTATION_RETRY_DELAY)
                rotated_logs, restore_look_back, numbered = discover_logs()
        return _search_log_lines(
            logfile=logfile,
            offset_file=offset_file,
            rotated_logs=rotated_logs,
            pattern_b=pattern_b,
            ignore_b=ignore_b,
            lb_pairs=lb_pairs,
            look_back_lines=look_back_lines,
            saved_look_back=saved_look_back if restore_look_back else [],
            numbered=numbered,
            encoding=encoding,
            chunk_prefilter=chunk_prefilter,
            search_start=search_start,
        )

    return _retry_search(_search)


def _search_log_lines(  # noqa: C901
    *,
    logfile: pl.Path,
    offset_file: pl.Path | None,
    rotated_logs: list[RotableLog],
    pattern_b: re.Pattern[bytes],
    ignore_b: re.Pattern[bytes] | None,
    lb_pairs: list[tuple[re.Pattern[bytes], re.Pattern[bytes]]],
    look_back_lines: int,
    saved_look_back: list[bytes],
    numbered: bool,
    encoding: str,
    chunk_prefilter: bool,
    search_start: float,
) -> list[tuple[pl.Path, str]]:
    """Search a rotation snapshot and save the next byte offset if requested."""
    results: list[tuple[pl.Path, str]] = []
    checkpoint = None
    next_fingerprint = ""
    next_seek = 0
    pending_inode = None

    def _check_line(line_b: bytes, path: pl.Path) -> None:
        is_match = not (
            (ignore_b and ignore_b.search(line_b))
            or not pattern_b.search(line_b)
            or (
                lb_pairs
                and _matches_look_back_rule(line_b=line_b, lookback=look_back, pairs=lb_pairs)
            )
        )
        look_back.append(line_b)
        if is_match:
            line = line_b.decode(encoding, errors="surrogateescape")
            results.append((path, line))

    # The look-back buffer is shared by all versions of the log file. The versions are
    # sorted from oldest to newest, so lines at the end of a rotated log file are the
    # look-back context for lines at the beginning of the next version of the log file.
    # A backup checkpoint can also carry context from the previous search if rollover
    # interrupted it before the live log could be read.
    look_back = deque(saved_look_back, maxlen=look_back_lines)
    previous_index = None

    for rec in rotated_logs:
        path = rec.logfile
        index = _rotation_index(path, live_log=logfile)
        if numbered and previous_index is not None and previous_index - index != 1:
            look_back.clear()
        previous_index = index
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

                lines_b, leftover = _split_complete_lines(buf=buf)

                if chunk_prefilter and not pattern_b.search(buf):
                    # No candidates, but these lines can still supply context for later matches.
                    look_back.extend(lines_b)
                    continue

                for line_b in lines_b:
                    _check_line(line_b=line_b, path=path)

            # An unterminated final line of a rotated log file will never be completed.
            # Search it now, otherwise it would never be searched. A trailing CR is
            # a line terminator here - at the end of a rotated file it can no longer be
            # the first half of a CRLF pair.
            if leftover and path != logfile:
                _check_line(line_b=leftover.rstrip(b"\r"), path=path)

            if offset_file is not None:
                # Only a live log can have an incomplete line left to read.
                end = fb.tell() - (len(leftover) if path == logfile else 0)
                # Keep the backup checkpoint if the replacement has no complete line yet.
                if end or checkpoint is None or path != logfile:
                    checkpoint = rec
                    next_seek = end
                    next_fingerprint = _checkpoint_fingerprint(fb, end)
                elif leftover:
                    pending_inode = rec.inode

    if offset_file is not None and checkpoint is not None:
        _write_offset_file(
            offset_file=offset_file,
            seek=next_seek,
            inode=checkpoint.inode,
            # Clamp to the current time in case the clock stepped backward during the search
            timestamp=min(search_start, time.time()),
            fingerprint=next_fingerprint,
            look_back=look_back if checkpoint.logfile != logfile and lb_pairs else (),
            pending_inode=pending_inode,
        )

    return results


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

    Backups use `.N` or the standard `TimedRotatingFileHandler` suffixes
    (`.YYYY-MM-DD` with optional `_HH`, `_HH-MM`, or `_HH-MM-SS`).
    Bounded and joined searches require numbered backups.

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
            The caller needs the matching lines; an empty result would be misread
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
def expect_messages(
    regex_pairs: list[tuple[str, str]], *, state_dir: pl.Path
) -> tp.Generator[None]:
    """Assert that the expected messages appear in logs during the context.

    Args:
        regex_pairs: Pairs of file globs and regexes expected in each matching log.
        state_dir: Root directory for globs, made absolute on context entry.
    """
    state_dir = state_dir.absolute()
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
