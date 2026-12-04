"""Error checks and ignore rules for cluster, framework and supervisord logs."""

import contextlib
import fnmatch
import functools
import logging
import math
import os
import pathlib as pl
import re
import stat
import typing as tp

from cardano_node_tests.utils import cluster_nodes
from cardano_node_tests.utils import configuration
from cardano_node_tests.utils import framework_log
from cardano_node_tests.utils import locking
from cardano_node_tests.utils import logfiles
from cardano_node_tests.utils import temptools

LOGGER = logging.getLogger(__name__)

# Unanchored patterns so they can be used to prefilter chunks of log data.
ERRORS_RE = re.compile("error|fail", re.IGNORECASE)
SUPERVISORD_ERRORS_RE = re.compile("not expected|FATAL", re.IGNORECASE)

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

# GitHub runners sometimes report a block from the future, likely due to clock skew.
GITHUB_ACTIONS_ERRORS_IGNORED = ("TraceBlockFromFuture",)

# The forge loop forecasts the ledger view from the selected chain tip up to
# `3k/f` slots ahead. Under transaction load, the node can fall further behind
# and skip a forge slot before recovering once it catches up.
TX_LOAD_GENERATOR_ERRORS_IGNORED = (
    r"Forge\.Loop\.NoLedgerView",
    "TraceNoLedgerView",
)

TESTNET_ERRORS_IGNORED = (
    # Older clients or clients using the wrong network magic can fail the handshake.
    "TrHandshakeClientError",
    "TracePromoteWarmBigLedgerPeerAborted",
)

# Ignore these errors when their corresponding messages appear in recent log lines.
ERRORS_LOOK_BACK_LINES = 10
ERRORS_LOOK_BACK_MAP = {
    r"Forge\.Loop\.NoLedgerState": "Switched to a fork",  # can happen on a fork switch
}


@functools.lru_cache(maxsize=1000)
def _warn_once(message: str) -> None:
    """Log the warning once while it stays in the bounded process-local cache."""
    LOGGER.warning("%s", message)


def _get_ignored_error_regexes() -> list[str]:
    """Return the global cluster error ignore patterns for the current environment.

    Environment and cluster settings are read at search time. The base list is
    copied so the additional patterns never modify it.
    """
    errors_ignored = list(ERRORS_IGNORED)

    if (os.environ.get("GITHUB_ACTIONS") or "").lower() == "true":
        errors_ignored.extend(GITHUB_ACTIONS_ERRORS_IGNORED)
    if configuration.HAS_TX_LOAD_GENERATOR:
        errors_ignored.extend(TX_LOAD_GENERATOR_ERRORS_IGNORED)
    if cluster_nodes.get_cluster_type().is_testnet:
        errors_ignored.extend(TESTNET_ERRORS_IGNORED)

    return errors_ignored


def _get_ignore_rules_lock_file(instance_num: int) -> pl.Path:
    """Return the lock path shared by readers and writers of a cluster's ignore rules."""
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
                    # The regex itself may contain ";;".
                    parts = line.split(";;", maxsplit=2)
                    if len(parts) != 3:
                        _warn_once(f"Skipping malformed ignore rule in '{rules_file}': {line!r}")
                        continue
                    files_glob, skip_after_str, regex = parts
                    try:
                        skip_after = float(skip_after_str)
                        # Reject values that would silently make the rule never expire.
                        if not (math.isfinite(skip_after) and skip_after >= 0):
                            raise ValueError
                    except ValueError:
                        _warn_once(f"Skipping malformed ignore rule in '{rules_file}': {line!r}")
                        continue
                    # Compare the expiry with the start of the previous log search.
                    if 0 < skip_after < timestamp:
                        continue
                    rules.append((files_glob, regex.rstrip("\n")))

    return rules


def _get_ignore_regex(
    ignore_rules: list[tuple[str, str]], regexes: list[str], logfile: pl.Path
) -> str:
    """Combine the global and file-specific ignore regexes for this log.

    Skip patterns that match an empty string or cannot be compiled as part of the
    alternation, so one bad rule cannot suppress all errors or abort the check.
    """
    regex_set = set(regexes)
    for files_glob, regex in ignore_rules:
        if fnmatch.filter([logfile.name], files_glob):
            regex_set.add(regex)

    valid_regexes: list[str] = []
    # Sorted iteration makes the outcome deterministic when regexes conflict.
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
            # Catch conflicts such as duplicate group names. The prefix also rejects
            # global inline flags, even for the first rule. The search uses bytes, so
            # reject escapes such as "\\N{...}" that only work in str patterns.
            re.compile(combined)
            re.compile(combined.encode("utf-8"))
        except re.error as err:
            valid_regexes.pop()
            _warn_once(f"Skipping ignore regex that cannot be combined: {regex!r}: {err}")
            continue

    return "|".join(valid_regexes) or "nothing_to_ignore"


def add_ignore_rule(
    *, files_glob: str, regex: str, ignore_file_id: str, skip_after: float = 0.0
) -> None:
    r"""Add an ignore rule for expected errors.

    Args:
        files_glob: A glob matching files that the `regex` should apply to.
        regex: A regex that should be ignored.
        ignore_file_id: ID of the ignore rules file. Using the pytest-xdist `worker_id`
            makes the rule eligible for automatic cleanup during test teardown.
        skip_after: Expiration time in epoch seconds, or 0 for no expiration. The rule
            stays active until the last search start time passes this value.

    Raises:
        ValueError: If the rule cannot be stored (";;" in the file glob or a line break
            in the glob or regex), the regex is invalid, cannot be combined with other
            rules or matches an empty string, or `skip_after` is negative or nonfinite.

    Conflicts between rules (such as duplicate group names) are checked when the
    combined regex is built. Avoid numeric backreferences such as "\1", since group
    numbers may shift when the regex is combined with other rules.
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
        # Check that the regex can also be used inside a bytes alternation.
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


def clean_ignore_rules(*, ignore_file_id: str) -> None:
    """Delete the cluster's ignore rules file identified by `ignore_file_id`."""
    cluster_env = cluster_nodes.get_cluster_env()
    rules_file = cluster_env.state_dir / f"{ERRORS_IGNORE_FILE_NAME}_{ignore_file_id}"
    lock_file = _get_ignore_rules_lock_file(instance_num=cluster_env.instance_num)

    with locking.FileLockIfXdist(lock_file):
        rules_file.unlink(missing_ok=True)


@contextlib.contextmanager
def expect_errors(regex_pairs: list[tuple[str, str]], *, worker_id: str) -> tp.Generator[None]:
    """Register expected errors to ignore and assert that they appear during the context.

    Args:
        regex_pairs: Pairs of file globs and regexes expected in each matching log.
        worker_id: ID of the pytest-xdist worker running the test.
    """
    state_dir = cluster_nodes.get_cluster_env().state_dir
    for files_glob, regex in regex_pairs:
        add_ignore_rule(files_glob=files_glob, regex=regex, ignore_file_id=worker_id)
    with logfiles.expect_messages(regex_pairs, state_dir=state_dir):
        yield


def _get_offset_file(logfile: pl.Path) -> pl.Path:
    """Return the offset file used by the error checker for this log."""
    return logfile.parent / f".{logfile.name}.offset"


def _scan_log(
    logfile: pl.Path,
    *,
    offset_file: pl.Path,
    seek: int,
    timestamp: float,
    inode: int | None,
    pattern: re.Pattern[str],
    ignore_pattern: re.Pattern[str] | None = None,
    look_back_map: dict[str, str] | None = None,
) -> list[tuple[pl.Path, str]]:
    """Return matching errors or a diagnostic if repeated rotation prevents searching."""
    try:
        return logfiles.search_log_lines(
            logfile=logfile,
            offset_file=offset_file,
            seek=seek,
            timestamp=timestamp,
            inode=inode,
            pattern=pattern,
            ignore_pattern=ignore_pattern,
            look_back_map=look_back_map,
            look_back_lines=ERRORS_LOOK_BACK_LINES,
            chunk_prefilter=True,
        )
    except FileNotFoundError as err:
        # Keep collecting errors from other log files.
        return [(logfile, f"Cannot search the log file: {err}")]


def search_cluster_logs() -> list[tuple[pl.Path, str]]:
    """Search cluster logs for errors, applying global and per-test ignore rules."""
    cluster_env = cluster_nodes.get_cluster_env()
    lock_file = temptools.get_basetemp() / f"search_cluster_{cluster_env.instance_num}.lock"
    ignored_error_regexes = _get_ignored_error_regexes()

    with locking.FileLockIfXdist(lock_file):
        errors = []
        for logfile in cluster_env.state_dir.glob("*.std*"):
            if logfile.suffix not in (".stdout", ".stderr"):
                continue
            try:
                if not stat.S_ISREG(logfile.stat().st_mode):
                    continue
            except FileNotFoundError:
                # The live path may have rotated. Let the scanner find its backup.
                pass
            except OSError as err:
                errors.append((logfile, f"Cannot search the log file: {err}"))
                continue

            offset_file = _get_offset_file(logfile=logfile)
            seek, timestamp, inode = logfiles.load_search_state(offset_file=offset_file)
            # With no saved offset, the timestamp is zero and all rules still apply.
            ignore_rules = _get_ignore_rules(cluster_env=cluster_env, timestamp=timestamp)
            errors_ignored = _get_ignore_regex(
                ignore_rules=ignore_rules, regexes=ignored_error_regexes, logfile=logfile
            )
            errors.extend(
                _scan_log(
                    logfile=logfile,
                    offset_file=offset_file,
                    seek=seek,
                    timestamp=timestamp,
                    inode=inode,
                    pattern=ERRORS_RE,
                    ignore_pattern=re.compile(errors_ignored),
                    look_back_map=ERRORS_LOOK_BACK_MAP,
                )
            )
    return errors


def search_framework_log() -> list[tuple[pl.Path, str]]:
    """Search the current worker's framework log for errors."""
    # Each worker checks its own framework log, so no lock is needed.
    logfile = framework_log.get_framework_log_path()
    offset_file = _get_offset_file(logfile=logfile)
    seek, timestamp, inode = logfiles.load_search_state(offset_file=offset_file)
    return _scan_log(
        logfile=logfile,
        offset_file=offset_file,
        seek=seek,
        timestamp=timestamp,
        inode=inode,
        pattern=ERRORS_RE,
    )


def search_supervisord_logs() -> list[tuple[pl.Path, str]]:
    """Search the cluster's supervisord log for errors."""
    cluster_env = cluster_nodes.get_cluster_env()
    lock_file = temptools.get_basetemp() / f"search_supervisord_{cluster_env.instance_num}.lock"

    with locking.FileLockIfXdist(lock_file):
        logfile = cluster_env.state_dir / "supervisord.log"
        offset_file = _get_offset_file(logfile=logfile)
        seek, timestamp, inode = logfiles.load_search_state(offset_file=offset_file)
        return _scan_log(
            logfile=logfile,
            offset_file=offset_file,
            seek=seek,
            timestamp=timestamp,
            inode=inode,
            pattern=SUPERVISORD_ERRORS_RE,
        )


def get_logfiles_errors() -> str:
    """Return all errors found in the cluster, framework and supervisord logs."""
    errors = search_cluster_logs()
    errors.extend(search_framework_log())
    errors.extend(search_supervisord_logs())
    return "\n".join(f"{path}: {line}" for path, line in errors)
