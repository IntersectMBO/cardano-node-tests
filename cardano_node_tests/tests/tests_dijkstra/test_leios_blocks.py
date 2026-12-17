"""Tests for Leios endorser blocks (EBs).

The tests check that the node reports the expected Leios activity in its logs. The
Leios trace messages are emitted only in the Dijkstra era, and only when there is
enough Tx load to fill the mempool, so that the block producer has something to put
into an endorser block.

Who may vote on an EB is decided once per epoch by the Leios voting committee, which
the ledger seats from the stake snapshot: the ``leiosCommitteeSize`` pools with the
most stake, largest first, ties broken by ascending pool id. A local testnet has far
fewer pools than the committee has room for, so every pool is normally seated and the
ranking never shows. `TestLeiosCommitteeRank` starts a cluster instance whose committee
has fewer seats than the cluster has pools, which is what makes the ranking, and the
pools it leaves out, observable.

The ranking test also follows delegation-driven replacement and pool retirement
on the same dedicated cluster, checking membership, voting, and own-vote weights.

`TestLeiosEbTxs` follows particular txs from the mempool through an EB and its
certificate into the ledger.
"""

import dataclasses
import datetime
import fractions
import functools
import itertools
import json
import logging
import pathlib as pl
import re
import time
import typing as tp
from collections import Counter
from collections import defaultdict

import allure
import pytest
import pytest_subtests
import yaml
from cardano_clusterlib import clusterlib

from cardano_node_tests.cluster_management import cluster_management
from cardano_node_tests.tests import addrs_common
from cardano_node_tests.tests import common
from cardano_node_tests.tests import delegation
from cardano_node_tests.tests import markers
from cardano_node_tests.tests.tests_dijkstra import bls
from cardano_node_tests.tests.tests_dijkstra import leios
from cardano_node_tests.utils import cluster_nodes
from cardano_node_tests.utils import clusterlib_utils
from cardano_node_tests.utils import configuration
from cardano_node_tests.utils import dbsync_utils
from cardano_node_tests.utils import helpers
from cardano_node_tests.utils import locking
from cardano_node_tests.utils import log_errors
from cardano_node_tests.utils import logfiles
from cardano_node_tests.utils import temptools

LOGGER = logging.getLogger(__name__)

pytestmark = [
    pytest.mark.leios,
    markers.SKIPIF_ON_TESTNET,
    pytest.mark.skipif(bool(leios.SKIP_REASON), reason=leios.SKIP_REASON),
]

_VOTING_MSGS_SET = frozenset(leios.VOTING_MSGS)
_PRE_VOTING_MSGS_SET = frozenset((*leios.VOTING_MSGS, leios.NOT_ON_COMMITTEE_MSG))

EB_LOGS_PEER_VOTE_NAMESPACE = "Consensus.LeiosPeer.VoteAcquired"
EbTraceFormat = tp.Literal["prototype", "leios-kernel", "forge-loop"]
EB_LOGS_MACHINE_BACKEND = "Stdout MachineFormat"
EB_LOGS_STDOUT_BACKENDS = {
    EB_LOGS_MACHINE_BACKEND,
    "Stdout HumanFormatColoured",
    "Stdout HumanFormatUncoloured",
}
EB_LOGS_KERNEL_TRACE_LEVELS = {
    "LeiosNotify.Remote.Receive.BlockAnnouncement": "Debug",
    "Consensus.LeiosKernel.FetchBodyArrival": "Debug",
    EB_LOGS_PEER_VOTE_NAMESPACE: "Debug",
    "Consensus.LeiosKernel.Db.WriteJobDone": "Debug",
    "Consensus.LeiosKernel.BlockAcquired": "Info",
    "Consensus.LeiosKernel.BlockTxsAcquired": "Info",
    "Consensus.LeiosKernel.Voted": "Info",
    "Consensus.LeiosKernel.Certified": "Info",
    "Consensus.LeiosKernel.BlockForged": "Info",
    "Consensus.LeiosKernel.BlockAnnounced": "Info",
    "Consensus.LeiosKernel.BlockCertified": "Info",
}
EB_LOGS_FORGE_LOOP_TRACE_LEVELS = {
    "LeiosNotify.Remote.Receive.BlockAnnouncement": "Debug",
    "LeiosNotify.Remote.Receive.Votes": "Debug",
    "LeiosFetch.Client.BlockArrived": "Debug",
    "Leios.VoteState.VoteAdded": "Debug",
    "LeiosDB.WriteJobDone": "Debug",
    "LeiosFetch.Client.BlockAcquired": "Info",
    "LeiosFetch.Client.BlockTxsAcquired": "Info",
    "Leios.Voting.Voted": "Info",
    leios.VOTE_STATE_CERTIFIED_NAMESPACE: "Info",
    leios.FORGE_LOOP_EB_NAMESPACE: "Info",
    "Forge.Loop.ForgedBlock": "Info",
}
EB_LOGS_PER_POOL_KINDS = (
    "LeiosBlockAcquired",
    "LeiosBlockTxsAcquired",
    "LeiosVoteAcquired",
    "LeiosVoted",
    "LeiosCertified",
)
EB_LOGS_FORGE_KINDS = ("LeiosBlockForged", "LeiosBlockAnnounced", "LeiosBlockCertified")
EB_LOGS_FORGE_LOOP_POOL_KINDS = ("BlockAcquired", "BlockTxsAcquired", "Voted", "Certified")
EB_LOGS_STRUCTURED_RE = (
    r'"kind"\s*:\s*"(?:'
    + "|".join(
        (
            *EB_LOGS_PER_POOL_KINDS,
            *EB_LOGS_FORGE_KINDS,
            "LeiosDbWriteJobDone",
            "LeiosFetchBodyArrival",
            "MsgLeiosBlockAnnouncement",
            *EB_LOGS_FORGE_LOOP_POOL_KINDS,
            "BlockArrived",
            "MsgLeiosVotes",
            "VoteAdded",
            "NotVoted",
            "TraceForgedEndorserBlock",
            "TraceForgedBlock",
        )
    )
    + ')"'
)
EB_LOGS_TEXT_RE = "|".join((*leios.EB_MSGS_ALL_POOLS, *leios.EB_MSGS_ANY_POOL))
EB_LIFECYCLE_RE = "|".join(
    (
        leios.EB_FORGED_RE,
        leios.EB_ANNOUNCED_RE,
        leios.EB_CERTIFIED_RE,
        r'"kind"\s*:\s*"LeiosBlock(?:Forged|Announced|Certified)"',
        leios.FORGE_LOOP_EB_RE,
        leios.FORGE_LOOP_PREPARING_RE,
        leios.FORGE_LOOP_CERTIFYING_RE,
        leios.FORGE_LOOP_CERTIFIED_RE,
        leios.BLOCK_ADOPTED_RE,
        leios.NEW_TIP_RE,
    )
)

# Max number of new blocks to wait for while the expected messages are showing up in
# the logs. Certification of an EB needs a quorum of votes and an RB that announces it,
# so it can take several blocks before all the expected messages are reported.
MAX_WAIT_BLOCKS = 40
# Number of new blocks to wait for between two searches of the logs
WAIT_BLOCKS_STEP = 5
# Max number of new blocks to wait for the certifying RB to settle. A testnet with a big
# `securityParam` would take hours to make the RB immutable, so only the local clusters
# with a small one wait for all of `securityParam`.
MAX_SETTLE_BLOCKS = 20

# The Leios committee size the `small_committee_start_cluster` fixture sets: one seat
# short of the number of pools, so that the committee has to leave exactly one pool out.
SMALL_COMMITTEE_SIZE = configuration.NUM_POOLS - 1
# The numeric oracle enumerates subsets only on this deliberately small committee.
MAX_OBSERVED_COMMITTEE_SIZE = 8
# The prototype retains the last 128 distinct RBs in first-seen vote order.
VOTE_STATE_RB_LIMIT = 128

# The quorum the same fixture sets. A seat is weighted by the pool's share of the
# *active* stake, not by its share of the committee, so a committee that doesn't hold
# every pool cannot reach the default 0.75 - with pools of equal stake its total weight
# is only `SMALL_COMMITTEE_SIZE / NUM_POOLS`. The quorum is lowered along with the
# committee, so that the instance still certifies EBs and the test observes a committee
# that works rather than one that is merely smaller.
#
# That ratio is the bound to keep in mind when changing the committee size: the quorum
# has to stay below `SMALL_COMMITTEE_SIZE / NUM_POOLS`, or nothing can ever be certified
# and the test only ever reports that. One seat short of every pool leaves it at 2/3 or
# better, so 0.5 clears it for any pool count the cluster allows.
SMALL_COMMITTEE_QUORUM = 0.5

# The pool whose node `TestLeiosQuorum` stops. The Tx load generator submits to `pool1`,
# so stopping that one would also stop the load the EBs are made of.
QUORUM_STOPPED_POOL = cluster_management.Resources.POOL3

# Allow the local vote job and its certificate trace to drain at cursor edges and
# after a quorum outage starts. Local votes are cast after 3 sec with a 4-sec window.
# Peer votes can arrive later: this delay does not establish a complete history.
QUORUM_VOTE_SETTLE_SEC = 10

# Number of payment Txs to submit while the quorum is lost
QUORUM_OUTAGE_TXS = 3

# Min number of blocks the running pools must forge while the quorum is lost. With 2/3
# of the stake left, ~12 blocks are expected in `leios.MAX_SEARCH_SEC` on `leios_fast`.
QUORUM_OUTAGE_MIN_BLOCKS = 3

# Max number of seconds to wait for a certificate once the stopped pool is back. The
# node needs to start and catch up with the chain before its votes count again.
QUORUM_RECOVERY_SEARCH_SEC = 2 * leios.MAX_SEARCH_SEC

# How much of an epoch a log search needs: the window itself plus the margin that keeps
# its end away from the epoch boundary.
EPOCH_TAIL_SEC = leios.MAX_SEARCH_SEC + leios.EPOCH_MARGIN_SEC


def _get_cluster_leios(
    cluster_manager: cluster_management.ClusterManager, use_resources: tp.Iterable[str] = ()
) -> clusterlib.ClusterLib:
    """Return a cluster instance that is able to produce Leios endorser blocks.

    All cluster pools are marked as "in use". The tests rely on every cluster pool being on
    the voting committee, and a pool retired by another test would leave it.
    """
    cluster_obj = cluster_manager.get(
        use_resources=[*cluster_management.Resources.ALL_POOLS, *use_resources]
    )
    leios.skip_if_no_ebs(cluster_obj=cluster_obj)
    return cluster_obj


@pytest.fixture
def cluster_leios(cluster_manager: cluster_management.ClusterManager) -> clusterlib.ClusterLib:
    """Return a cluster instance that is able to produce Leios endorser blocks."""
    return _get_cluster_leios(cluster_manager=cluster_manager)


def _eb_trace_format(*, namespaces: set[str]) -> EbTraceFormat:
    """Detect which set of EB traces the node supports."""
    if leios.VOTE_STATE_CERTIFIED_NAMESPACE in namespaces:
        return "forge-loop"
    if EB_LOGS_PEER_VOTE_NAMESPACE in namespaces:
        return "leios-kernel"
    return "prototype"


def _read_eb_trace_options(*, config_file: pl.Path) -> dict[str, dict]:
    """Read trace options from a pool config or its referenced JSON or YAML files."""
    config = yaml.safe_load(config_file.read_text())
    if "Configuration" in config:
        config = config["Configuration"].get("HermodTracing") or {}

    # A node config envelope can refer to a trace file, which can itself redirect up
    # to four times. Each relative reference is based on the file that contains it.
    for _ in range(6):
        tracing = config if isinstance(config, str) else config.get("HermodTracing", config)
        if not isinstance(tracing, str):
            tracing = tracing or {}
            options: dict[str, dict] = config.get(
                "TraceOptions", tracing.get("Options", tracing.get("TraceOptions", {}))
            )
            return options
        config_file = config_file.parent / tracing
        config = yaml.safe_load(config_file.read_text())
    msg = f"Too many tracing config redirects at '{config_file}'."
    raise ValueError(msg)


def _skip_unless_eb_log_traces_enabled(*, trace_levels: dict[str, str], machine_only: bool) -> None:
    """Skip if an existing pool cannot emit the required structured events."""
    state_dir = cluster_nodes.get_cluster_env().state_dir
    pool_configs = [
        state_dir / f"config-{logfile.stem}.json"
        for logfile in sorted(state_dir.glob("pool*.stdout"))
    ]
    if not pool_configs or not all(config_file.is_file() for config_file in pool_configs):
        pytest.skip(f"Cannot check Leios trace settings: pool configs missing in '{state_dir}'.")

    missing = []
    for config_file in pool_configs:
        options = _read_eb_trace_options(config_file=config_file)
        for namespace, level in trace_levels.items():
            # Trace options are inherited from the closest ancestor with that option.
            parts = namespace.split(".")
            parents = (".".join(parts[:depth]) for depth in range(1, len(parts) + 1))
            effective: dict = {}
            for prefix in ("", "_root_", *parents):
                settings = options.get(prefix, {})
                effective.update(
                    (key, value) for key, value in settings.items() if value is not None
                )
            has_level = effective.get("severity") in {level, "Debug"}
            backends = effective.get("backends", [EB_LOGS_MACHINE_BACKEND])
            # The forge-loop checker reads structured events at both severities.
            if machine_only or level == "Debug":
                has_stdout = EB_LOGS_MACHINE_BACKEND in backends
                stdout = EB_LOGS_MACHINE_BACKEND
            else:
                has_stdout = bool(EB_LOGS_STDOUT_BACKENDS.intersection(backends))
                stdout = "a stdout backend"
            if not (has_level and has_stdout):
                missing.append(f"{config_file.name}: {namespace} ({level}, {stdout})")
    if missing:
        pytest.skip(
            "Enable the required Leios trace levels and stdout backends: " + "; ".join(missing)
        )


@pytest.fixture
def cluster_leios_logs(
    cluster_manager: cluster_management.ClusterManager, tmp_path: pl.Path
) -> tuple[clusterlib.ClusterLib, EbTraceFormat]:
    """Return a cluster configured for the node's EB trace format."""
    trace_format = _eb_trace_format(namespaces=leios.trace_namespaces(tmp_path=tmp_path))
    trace_levels = {
        "prototype": {},
        "leios-kernel": EB_LOGS_KERNEL_TRACE_LEVELS,
        "forge-loop": EB_LOGS_FORGE_LOOP_TRACE_LEVELS,
    }[trace_format]
    if configuration.USE_EXTERNAL_CLUSTER or configuration.FORBID_RESPIN:
        cluster_obj = _get_cluster_leios(cluster_manager=cluster_manager)
        if trace_levels:
            _skip_unless_eb_log_traces_enabled(
                trace_levels=trace_levels, machine_only=trace_format == "forge-loop"
            )
        return cluster_obj, trace_format

    scriptsdir = tmp_path / "leios_logs"
    startup = cluster_nodes.get_cluster_type().cluster_scripts.copy_scripts_files(
        destdir=scriptsdir
    )
    genesis = json.loads(startup.genesis_spec.read_text())
    leios.skip_if_no_ebs_in_genesis(genesis=genesis)

    if trace_levels:
        config_file = scriptsdir / "template-config.json"
        config = json.loads(config_file.read_text())
        trace_options = config["TraceOptions"]
        for namespace, level in trace_levels.items():
            trace_options.setdefault(namespace, {}).update(
                severity=level, backends=[EB_LOGS_MACHINE_BACKEND]
            )
        helpers.write_json(out_file=config_file, content=config)

    cluster_obj = cluster_manager.get(
        lock_resources=[cluster_management.Resources.CLUSTER],
        cleanup=True,
        scriptsdir=scriptsdir,
    )
    return cluster_obj, trace_format


@pytest.fixture
def cluster_leios_perf(
    cluster_manager: cluster_management.ClusterManager,
) -> clusterlib.ClusterLib:
    """Return a cluster instance that is able to produce Leios endorser blocks.

    Mark also the performance as "in use", so tests generating heavy load don't run at the
    same time and don't take the block space.
    """
    return _get_cluster_leios(
        cluster_manager=cluster_manager, use_resources=[cluster_management.Resources.PERF]
    )


@pytest.fixture(scope="module")
def small_committee_start_cluster(tmp_path_factory: pytest.TempPathFactory) -> pl.Path:
    """Return startup scripts whose Leios committee has no room for every pool.

    The committee size and the quorum are Dijkstra protocol parameters, so they are set
    in the Dijkstra genesis spec and not in the Shelley one the other custom cluster
    fixtures edit.
    """
    shared_tmp = temptools.get_pytest_shared_tmp()

    # Need to lock because this same fixture can run on several workers in parallel
    with locking.FileLockIfXdist(f"{shared_tmp}/startup_files_small_leios_committee.lock"):
        destdir = shared_tmp / "startup_files_small_leios_committee"
        destdir.mkdir(exist_ok=True)

        # Return the existing scripts dir if it was already generated by another worker
        destdir_ls = list(destdir.glob("start-cluster*"))
        if destdir_ls:
            return destdir_ls[0].parent

        startup_files = cluster_nodes.get_cluster_type().cluster_scripts.copy_scripts_files(
            destdir=destdir
        )
        genesis_spec_file = startup_files.genesis_spec.parent / "genesis.dijkstra.spec.json"
        with open(genesis_spec_file, encoding="utf-8") as fp_in:
            genesis_spec = json.load(fp_in)

        genesis_spec["leiosCommitteeSize"] = SMALL_COMMITTEE_SIZE
        genesis_spec["leiosQuorumStakeThreshold"] = SMALL_COMMITTEE_QUORUM

        with open(genesis_spec_file, "w", encoding="utf-8") as fp_out:
            json.dump(genesis_spec, fp_out)

        available_traces = leios.trace_namespaces(
            tmp_path=tmp_path_factory.mktemp("committee_traces")
        )
        trace_format = _eb_trace_format(namespaces=available_traces)
        check_acquired = SMALL_COMMITTEE_SIZE <= MAX_OBSERVED_COMMITTEE_SIZE
        namespaces: dict[str, str] = {}
        if trace_format == "forge-loop":
            # Voted identifies the local seat, but VoteAdded reports its weight.
            namespaces = {"Leios.Voting.Voted": "Info", "Leios.VoteState.VoteAdded": "Debug"}
            if check_acquired:
                # The forge trace anchors the vote tally to the announcing RB.
                namespaces.update(
                    {
                        leios.VOTE_STATE_CERTIFIED_NAMESPACE: "Info",
                        leios.FORGE_LOOP_EB_NAMESPACE: "Info",
                    }
                )
        elif check_acquired:
            namespaces = {
                namespace: "Debug"
                for namespace in ("Consensus.LeiosKernel.VoteAcquired", EB_LOGS_PEER_VOTE_NAMESPACE)
                if namespace in available_traces
            }
            namespaces["Consensus.LeiosKernel.BlockAnnounced"] = "Info"

        if namespaces:
            config_file = destdir / "template-config.json"
            config = json.loads(config_file.read_text())
            for namespace, severity in namespaces.items():
                config["TraceOptions"].setdefault(namespace, {}).update(
                    severity=severity, backends=[EB_LOGS_MACHINE_BACKEND]
                )
            helpers.write_json(out_file=config_file, content=config)

        return startup_files.start_script.parent


@pytest.fixture
def cluster_small_committee(
    cluster_manager: cluster_management.ClusterManager,
    small_committee_start_cluster: pl.Path,
) -> clusterlib.ClusterLib:
    """Return a cluster instance whose Leios committee has no room for every pool.

    Check genesis constraints off the startup scripts before starting the dedicated
    cluster. Check committee query capabilities as soon as that cluster is available,
    before waiting for epochs or searching its logs.
    """
    with open(small_committee_start_cluster / "genesis.spec.json", encoding="utf-8") as in_fp:
        genesis_spec = json.load(in_fp)
    leios.skip_if_no_ebs_in_genesis(genesis=genesis_spec)

    # The whole log search has to fit into a single epoch, so that a vote cast in the
    # next epoch - by a committee this test never read - cannot land in it
    epoch_length_sec = float(genesis_spec["epochLength"]) * float(genesis_spec["slotLength"])
    if epoch_length_sec <= EPOCH_TAIL_SEC:
        pytest.skip(
            f"An epoch takes only {epoch_length_sec:.0f} sec on the "
            f"'{configuration.TESTNET_VARIANT}' testnet variant, which is not enough for "
            f"the {EPOCH_TAIL_SEC} sec search window"
        )

    cluster_obj = cluster_manager.get(
        lock_resources=[cluster_management.Resources.CLUSTER],
        prio=True,
        cleanup=True,
        scriptsdir=small_committee_start_cluster,
    )
    leios.get_committee(cluster_obj=cluster_obj, required_fields=("poolId",))
    return cluster_obj


@pytest.fixture
def cluster_leios_lock(
    cluster_manager: cluster_management.ClusterManager,
) -> clusterlib.ClusterLib:
    """Lock the whole cluster instance and skip unless Leios EBs can be observed on it.

    The whole instance is locked because the test stops one of the pool nodes, which
    takes a part of the stake out of block production and out of the Leios voting.
    Require observable pool membership before any waits or node stops.
    """
    cluster_obj = cluster_manager.get(lock_resources=[cluster_management.Resources.CLUSTER])
    leios.get_committee(cluster_obj=cluster_obj, required_fields=("poolId",))
    leios.skip_if_no_ebs(cluster_obj=cluster_obj)
    return cluster_obj


def _get_missing_msgs_errors(*, found_per_pool: dict[pl.Path, set[str]]) -> list[str]:
    """Return error messages for the expected EB messages that are missing.

    Args:
        found_per_pool: The EB messages that were found in each pool log.

    Returns:
        An error message per missing EB message. Empty when all the expected messages
        were found.
    """
    errors = [
        f"No line matching `{r}` found in '{logfile}'."
        for logfile, found in found_per_pool.items()
        for r in leios.EB_MSGS_ALL_POOLS
        if r not in found
    ]

    found_any_pool = {m for found in found_per_pool.values() for m in found}
    errors.extend(
        f"No line matching `{r}` found in any of the pool logs."
        for r in leios.EB_MSGS_ANY_POOL
        if r not in found_any_pool
    )

    return errors


def _read_eb_log_events(*, lines: list[str]) -> dict[str, list[dict]]:
    """Group structured Leios events by kind, unwrapping received announcements."""
    events: dict[str, list[dict]] = defaultdict(list)
    for line in lines:
        if not re.search(EB_LOGS_STRUCTURED_RE, line):
            continue
        # Human-format stdout can prefix the JSON with a colored header.
        payload = line[line.index("{") :]
        event = json.loads(payload)["data"]
        if event["kind"] == "Recv":
            event = event["msg"]
        events[event["kind"]].append(event)
    return events


def _get_eb_logs_errors(
    *, lines_per_pool: dict[pl.Path, list[str]], trace_format: EbTraceFormat
) -> list[str]:
    """Check forging, peer acquisition, voting, storage, and certification traces."""
    if trace_format == "prototype":
        return _get_missing_msgs_errors(
            found_per_pool={
                path: {
                    regex
                    for regex in (*leios.EB_MSGS_ALL_POOLS, *leios.EB_MSGS_ANY_POOL)
                    if any(re.search(regex, line) for line in lines)
                }
                for path, lines in lines_per_pool.items()
            }
        )

    errors: list[str] = []
    kinds: set[str] = set()
    stored = False
    certified_and_announced = False
    forge_loop = trace_format == "forge-loop"
    pool_kinds = EB_LOGS_FORGE_LOOP_POOL_KINDS if forge_loop else EB_LOGS_PER_POOL_KINDS
    acquired_kind = "BlockAcquired" if forge_loop else "LeiosBlockAcquired"
    arrived_kind = "BlockArrived" if forge_loop else "LeiosFetchBodyArrival"
    slot_field = "slot" if forge_loop else "ebSlot"
    for pool_log, lines in lines_per_pool.items():
        events = _read_eb_log_events(lines=lines)
        kinds.update(events)
        errors.extend(f"No {kind} in '{pool_log}'." for kind in pool_kinds if not events.get(kind))
        received = {
            (msg["ebSlot"], msg["ebHash"])
            for msg in events.get("MsgLeiosBlockAnnouncement", [])
            if "ebHash" in msg
        }
        acquired = {(event[slot_field], event["ebHash"]) for event in events.get(acquired_kind, [])}
        fetched = {
            (event[slot_field], event["ebHash"])
            for event in events.get(arrived_kind, [])
            if event["goodBytes"] > 0
        }
        if not received:
            errors.append(f"No incoming Leios block announcement in '{pool_log}'.")
        elif not received & acquired & fetched:
            errors.append(
                f"No body fetched from a peer for an incoming announcement in '{pool_log}'."
            )

        stored |= any(
            event["job"].startswith("WriteEbBody ")
            for event in events.get("LeiosDbWriteJobDone", [])
        )
        if forge_loop:
            peer_votes = {
                (vote["rbHash"], vote["voterId"])
                for msg in events.get("MsgLeiosVotes", [])
                for vote in msg["votes"]
            }
            added_votes = {(e["rbHash"], e["seat"]) for e in events.get("VoteAdded", [])}
            local_votes = {(e["rbHash"], e["seat"]) for e in events.get("Voted", [])}
            if not (peer_votes & added_votes) - local_votes:
                errors.append(f"No accepted vote from a peer in '{pool_log}'.")

            # The forge trace names the RB that announces the new EB. The same RB
            # must actually contain the certificate, not merely prepare one.
            announcers = {e["rankingBlock"] for e in events.get("TraceForgedEndorserBlock", [])}
            certifiers = {
                e["block"]
                for e in events.get("TraceForgedBlock", [])
                if e.get("certifiedEndorserBlock")
            }
            certified_and_announced |= bool(announcers & certifiers)
        else:
            announced_slots = {e["ebSlot"] for e in events.get("LeiosBlockAnnounced", [])}
            certified_slots = {e["atSlot"] for e in events.get("LeiosBlockCertified", [])}
            certified_and_announced |= bool(announced_slots & certified_slots)

    forge_kinds = ("TraceForgedEndorserBlock",) if forge_loop else EB_LOGS_FORGE_KINDS
    errors.extend(f"No {kind} in any pool log." for kind in forge_kinds if kind not in kinds)
    if not stored:
        errors.append("No completed LeiosDB endorser block body write in any pool log.")
    if not certified_and_announced:
        errors.append("No ranking block both certified and announced an EB in any pool log.")
    return errors


def _collect_eb_msgs(
    *, cluster_obj: clusterlib.ClusterLib, pool_logs: list[pl.Path], trace_format: EbTraceFormat
) -> list[str]:
    """Wait for the expected EB activity and report missing traces and search errors."""
    searches = logfiles.init_searches(pool_logs)
    regex = EB_LOGS_TEXT_RE if trace_format == "prototype" else EB_LOGS_STRUCTURED_RE
    lines_per_pool: dict[pl.Path, list[str]] = {path: [] for path in pool_logs}
    stall_error = ""
    log_errors: dict[pl.Path, str] = {}
    errors: list[str] = []

    for __ in range(MAX_WAIT_BLOCKS // WAIT_BLOCKS_STEP):
        try:
            cluster_obj.wait_for_new_block(new_blocks=WAIT_BLOCKS_STEP)
        except clusterlib.CLIError as err:
            # The chain stalled. Search the logs one last time, so that the test can
            # report what was still missing and not just the stall itself.
            stall_error = f"The chain stalled while waiting for new blocks: {err}"

        _collect_lines(
            searches=searches,
            regex=regex,
            log_errors=log_errors,
            lines_per_log=lines_per_pool,
            join_rotated_lines=True,
        )
        errors = _get_eb_logs_errors(lines_per_pool=lines_per_pool, trace_format=trace_format)
        if stall_error or not errors:
            break

    if errors:
        errors.extend(log_errors.values())
        if stall_error:
            errors.append(stall_error)
    return errors


def _collect_pre_voting_msgs(
    *, pool_logs: list[pl.Path], deadline: float
) -> tuple[dict[pl.Path, set[str]], list[str]]:
    """Search the pool logs for voting activity while the voting committee is empty.

    The search stops as soon as every pool log holds a `NotOnCommittee` message, as that
    is the proof that the pool could not vote, or as soon as any voting message shows up,
    as that is what the caller reports. Each round searches only the part of a log that
    was appended since the previous round.

    Args:
        pool_logs: Log files of the block producing nodes.
        deadline: A `time.monotonic()` value the search must not go past, so that the
            searched part of the logs stays inside the epoch the search started in.

    Returns:
        The searched messages found in each pool log, and the problems that got in the
        way of the search - a log file that could not be searched. They explain a missing
        message, so they are reported only together with one.
    """
    searches = logfiles.init_searches(pool_logs)
    log_errors: dict[pl.Path, str] = {}

    while True:
        time.sleep(min(leios.SEARCH_STEP_SEC, max(0.0, deadline - time.monotonic())))

        logfiles.search_round(
            searches=searches,
            missing_msgs=lambda search: _PRE_VOTING_MSGS_SET - search.found,
            log_errors=log_errors,
        )

        # Voting activity is what the caller reports, no need to keep searching for it
        if any(s.found & _VOTING_MSGS_SET for s in searches.values()):
            break
        # Every pool reported that it is not a member of the voting committee
        if all(leios.NOT_ON_COMMITTEE_MSG in s.found for s in searches.values()):
            break
        if time.monotonic() >= deadline:
            break

    return {p: s.found for p, s in searches.items()}, list(log_errors.values())


def _get_voting_share_without(
    *, cluster_obj: clusterlib.ClusterLib, pool_id: str
) -> tuple[fractions.Fraction, int]:
    """Return the committee weight that is left when a pool stops voting.

    A seat is weighted by the pool's share of the stake the committee was selected
    from, which the stake snapshot query reports as `stakeSet`.

    Args:
        cluster_obj: An instance of `clusterlib.ClusterLib`.
        pool_id: A hex-encoded ID of the stake pool that stops voting.

    Returns:
        The summed weight of the committee seats of all the other pools, and the epoch
        of the committee.
    """
    # One query for the committee and for the stake it was selected from, so that an
    # epoch boundary cannot split the two
    snapshot = cluster_obj.g_query.get_stake_snapshot(all_stake_pools=True)
    epoch = cluster_obj.g_query.get_epoch()

    pools_stake = {p: int(s["stakeSet"]) for p, s in snapshot["pools"].items()}
    total_stake = sum(pools_stake.values())
    assert total_stake, f"The stake snapshot of epoch {epoch} reports no stake: {snapshot}"

    committee = leios.get_committee(
        cluster_obj=cluster_obj, snapshot=snapshot, required_fields=("poolId",)
    )
    seated_ids = {s["poolId"] for s in committee}
    assert pool_id in seated_ids, (
        f"The pool '{pool_id}' holds no seat on the Leios committee of epoch {epoch}, so "
        f"stopping it cannot take the committee below the quorum: {sorted(seated_ids)}"
    )

    left_stake = sum(pools_stake.get(p, 0) for p in seated_ids if p != pool_id)
    return fractions.Fraction(left_stake, total_stake), epoch


def _get_outage_errors(
    *,
    found_per_pool: dict[pl.Path, set[str]],
    missing_txs: list[str],
    outage_blocks: int,
    left_share: fractions.Fraction,
    quorum: fractions.Fraction,
) -> list[str]:
    """Judge what the running pools did while the stopped pool took the quorum with it.

    Args:
        found_per_pool: The searched messages found in the log of each running pool.
        missing_txs: IDs of the Txs submitted meanwhile whose outputs are not in the UTxO.
        outage_blocks: Number of blocks forged meanwhile.
        left_share: The committee weight of the running pools.
        quorum: The quorum the certificates need.

    Returns:
        The failures. Empty when the chain kept going without certifying any EB.
    """
    errors = [
        f"Found a line matching `{r}` in '{logfile}' while the pool "
        f"'{QUORUM_STOPPED_POOL}' was stopped and the committee held only "
        f"{float(left_share):.3f} of the stake, below the quorum {float(quorum):.3f}."
        for logfile, found in found_per_pool.items()
        for r in (leios.MSG_CERTIFIED, leios.MSG_BLOCK_CERTIFIED)
        if r in found
    ]
    if missing_txs:
        errors.append(
            f"Outputs of Txs submitted while the quorum was lost are not in the UTxO: {missing_txs}"
        )
    if outage_blocks < QUORUM_OUTAGE_MIN_BLOCKS:
        errors.append(
            f"Only {outage_blocks} blocks were forged while the pool '{QUORUM_STOPPED_POOL}' "
            f"was stopped, expected at least {QUORUM_OUTAGE_MIN_BLOCKS}."
        )
    return errors


class TestLeios:
    """Tests for Leios endorser blocks."""

    @allure.link(helpers.get_vcs_link())
    @pytest.mark.long
    @pytest.mark.xdist_split(markers.XdSplits.heavy)
    def test_eb_logs(
        self,
        cluster_leios_logs: tuple[clusterlib.ClusterLib, EbTraceFormat],
    ):
        """Check that the nodes report the expected endorser block activity.

        * Wait for the epoch in which the voting committee becomes active
        * Record the current end of each pool log file
        * Wait for new blocks to be created
        * Check that each pool reports EB announcements, body and transaction
          acquisition, votes, and certificates. On leios-main, match the announcement
          and body acquisition to a successful fetch from a peer
        * Check that at least one pool reports forging, announcing, storing and
          certifying an EB
        """
        cluster, trace_format = cluster_leios_logs
        # Waits for up to `leios.VOTING_START_EPOCH` epochs, and then up to
        # `MAX_WAIT_BLOCKS` blocks (an epoch on `leios_fast`)
        voting_epoch = (
            0
            if leios.is_committee_seated_in_genesis(cluster_obj=cluster)
            else leios.VOTING_START_EPOCH
        )
        common.skip_on_long_epochs(cluster_obj=cluster, epochs=voting_epoch + 1)
        common.get_test_id(cluster)

        # Votes and certificates cannot show up in the logs before the voting committee
        # is active, so searching for them earlier would always fail
        if voting_epoch:
            cluster.wait_for_epoch(epoch_no=voting_epoch, padding_seconds=5)

        state_dir = cluster_nodes.get_cluster_env().state_dir
        pool_logs = sorted(state_dir.glob("pool*.stdout"))
        assert pool_logs, f"No pool log files found in '{state_dir}'"

        errors = _collect_eb_msgs(
            cluster_obj=cluster, pool_logs=pool_logs, trace_format=trace_format
        )
        assert not errors, "\n".join(errors)

    @allure.link(helpers.get_vcs_link())
    # Scheduled near the start of the testrun, while the cluster instance is still
    # before `leios.VOTING_START_EPOCH`
    @pytest.mark.order(5)
    @pytest.mark.long
    def test_no_voting_before_committee_epoch(
        self,
        cluster_leios: clusterlib.ClusterLib,
    ):
        """Check that no EB is voted on before the voting committee becomes active.

        * Skip when the genesis seats the voting committee from epoch 0, as there is
          then no epoch in which a vote would be premature
        * Skip when no epoch before `leios.VOTING_START_EPOCH` has room left for the
          whole
          search window
        * Wait for a point in an epoch where the window fits before the next epoch
          boundary
        * Record the current end of each pool log file
        * Search the log content that gets appended, until every pool reports that it
          declined to vote because it is not a member of the voting committee
        * Check that no pool reported a vote, a vote from a peer or a certificate
        """
        cluster = cluster_leios
        common.get_test_id(cluster)

        if leios.is_committee_seated_in_genesis(cluster_obj=cluster):
            pytest.skip(
                "The pools are on the Leios voting committee from epoch 0, as their BLS keys "
                "come from the genesis, so there is no epoch in which a vote is premature"
            )

        state_dir = cluster_nodes.get_cluster_env().state_dir
        pool_logs = sorted(state_dir.glob("pool*.stdout"))
        assert pool_logs, f"No pool log files found in '{state_dir}'"

        # The searched log window must not cross an epoch boundary, otherwise a vote from
        # `leios.VOTING_START_EPOCH` could land in it. It fits into an epoch only when it starts
        # at least `epoch_tail_sec` before the end of that epoch.
        epoch_tail_sec = leios.MAX_SEARCH_SEC + leios.EPOCH_MARGIN_SEC
        if cluster.epoch_length_sec <= epoch_tail_sec:
            pytest.skip(
                f"An epoch takes only {cluster.epoch_length_sec:.0f} sec on the "
                f"'{configuration.TESTNET_VARIANT}' testnet variant, which is not enough for "
                f"the {epoch_tail_sec} sec search window"
            )

        # One tip for both values, so that the epoch cannot flip between them. Check
        # before waiting for the interval, as that wait can take a whole epoch.
        tip = cluster.g_query.get_tip()
        init_epoch = int(tip["epoch"])
        last_usable_epoch = leios.VOTING_START_EPOCH - 1
        if init_epoch > last_usable_epoch or (
            init_epoch == last_usable_epoch
            and cluster.time_from_epoch_start(tip=tip) > cluster.epoch_length_sec - epoch_tail_sec
        ):
            pytest.skip(
                f"The cluster instance is in epoch {init_epoch} and no epoch before "
                f"{leios.VOTING_START_EPOCH}, in which the Leios voting committee becomes active, "
                f"has {epoch_tail_sec} sec left for the search window"
            )

        clusterlib_utils.wait_for_epoch_interval(cluster_obj=cluster, start=0, stop=-epoch_tail_sec)

        # The wait can cross into the next epoch, so the epoch the search runs in is not
        # necessarily the one seen above
        search_epoch = cluster.g_query.get_epoch()
        if search_epoch >= leios.VOTING_START_EPOCH:
            pytest.skip(
                f"The cluster instance is already in epoch {search_epoch}, the Leios voting "
                f"committee is active since epoch {leios.VOTING_START_EPOCH}"
            )

        found_per_pool, search_problems = _collect_pre_voting_msgs(
            pool_logs=pool_logs, deadline=time.monotonic() + leios.MAX_SEARCH_SEC
        )

        # A vote is legitimate from `leios.VOTING_START_EPOCH` on, so the result means nothing
        # if the searched window reached that epoch after all
        end_epoch = cluster.g_query.get_epoch()
        if end_epoch >= leios.VOTING_START_EPOCH:
            pytest.skip(
                f"The search started in epoch {search_epoch} and ended in epoch {end_epoch}, "
                "in which the Leios voting committee is active, so the result is inconclusive"
            )

        errors = [
            f"Found a line matching `{r}` in '{logfile}' in epoch {search_epoch}."
            for logfile, found in found_per_pool.items()
            for r in leios.VOTING_MSGS
            if r in found
        ]
        if errors:
            errors.extend(search_problems)

        assert not errors, "\n".join(errors)

        # Without a pool declining to vote there was nothing to vote on, so the absence
        # of votes doesn't say anything about the voting committee
        no_evidence = sorted(
            str(logfile)
            for logfile, found in found_per_pool.items()
            if leios.NOT_ON_COMMITTEE_MSG not in found
        )
        if no_evidence:
            pytest.skip(
                "; ".join(
                    [
                        (
                            "No pool declined to vote with `NotOnCommittee` in "
                            f"{', '.join(no_evidence)}, so the absence of votes in epoch "
                            f"{search_epoch} is inconclusive"
                        ),
                        *search_problems,
                    ]
                )
            )


@dataclasses.dataclass(frozen=True)
class _CommitteeState:
    """A queried committee and the stake snapshot that selected its members."""

    epoch: int
    members: frozenset[str]
    seats: tuple[str, ...]
    snapshot: dict
    threshold: fractions.Fraction


def _read_committee_state(
    *, cluster_obj: clusterlib.ClusterLib, pool_ids: dict[str, str]
) -> _CommitteeState:
    """Read committee identities and snapshot stake without crossing an epoch boundary."""
    epoch = cluster_obj.g_query.get_epoch()
    snapshot = cluster_obj.g_query.get_stake_snapshot(all_stake_pools=True)
    committee = leios.get_committee(
        cluster_obj=cluster_obj, snapshot=snapshot, required_fields=("poolId", "voting")
    )
    assert cluster_obj.g_query.get_epoch() == epoch, "Committee query crossed an epoch boundary"
    members = frozenset(s["poolId"] for s in committee)
    assert len(members) == len(committee), committee
    assert members <= set(pool_ids.values()), committee
    assert all(s["voting"] for s in committee), committee
    pparams = cluster_obj.g_query.get_protocol_params()
    assert len(members) == pparams["leiosCommitteeSize"]
    return _CommitteeState(
        epoch=epoch,
        members=members,
        seats=tuple(s["poolId"] for s in committee),
        snapshot=snapshot,
        threshold=fractions.Fraction(str(pparams["leiosQuorumStakeThreshold"])),
    )


def _rank_snapshot(*, snapshot: dict, stake_field: str, size: int) -> frozenset[str]:
    """Return the highest-stake pools, breaking ties by ascending hex pool ID."""
    stakes = {pool: int(rec[stake_field]) for pool, rec in snapshot["pools"].items()}
    ranked = sorted(stakes, key=lambda pool: (-stakes[pool], pool))
    return frozenset(ranked[:size])


_VOTE_HANDLER_CONTINUATION = r"Consensus\.LeiosKernel\.(?:VoteScheduled|EbValidated|NotVoted)\]"
_CERTIFIED_RB_RE = re.compile(
    r"(?:Leios cert assembled for RB |Certified the announcement of )([0-9a-f]{64})\b"
)


def _certified_rb_hash(line: str) -> str:
    """Extract the announcing RB from a certificate trace."""
    if line.startswith("{"):
        data = json.loads(line)["data"]
        return data["rbHash"] if data["kind"] == "Certified" else ""
    match = _CERTIFIED_RB_RE.search(line)
    return match[1] if match else ""


def _read_vote_trace(line: str) -> tuple[str, str, dict | None]:
    """Return the thread, certificate RB hash, and any acquired vote record."""
    if not line.startswith("{"):
        match = re.search(r"\([^,]+,([^)]+)\)", line)
        assert match, line
        return match[1], _certified_rb_hash(line), None

    record = json.loads(line)
    thread, data = record["thread"], record["data"]
    if data["kind"] == "Certified":
        return thread, data["rbHash"], None
    if data["kind"] == "VoteAdded":
        data["vote"] = {"rbHash": data["rbHash"], "voterId": data["seat"]}
    else:
        assert data["kind"] == "LeiosVoteAcquired", record
    return thread, "", record


def _read_acquired_vote_traces(
    *,
    lines: list[str],
    settled_start: datetime.datetime,
    settled_end: datetime.datetime,
    window_end: datetime.datetime,
) -> dict[str, list[dict]]:
    """Pair each certificate with its preceding acquired vote on the same trace thread.

    Both formats emit a certificate synchronously after its triggering vote. A
    subsequent acquisition or local voting trace on that thread shows that the
    handler continued rather than being cancelled after logging the vote.
    Later acquisitions still delimit pairing, but only acquisitions through
    the cutoff are returned.
    Unmatched certificates at cursor edges are inconclusive.
    """
    acquired: dict[str, list[dict]] = {}
    last_per_thread: dict[str, dict] = {}
    for index, line in enumerate(lines):
        thread, rb_hash, record = _read_vote_trace(line)
        previous = last_per_thread.get(thread)

        if record is not None:
            record["certified"] = False
            record["handler_continued"] = False
            record["log_index"] = index
            if previous is not None:
                previous["handler_continued"] = True
            record["previous_vote_index"] = previous["log_index"] if previous is not None else -1
            last_per_thread[thread] = record
            if datetime.datetime.fromisoformat(record["at"]) <= window_end:
                acquired.setdefault(record["data"]["vote"]["rbHash"], []).append(record)
            continue

        if re.search(_VOTE_HANDLER_CONTINUATION, line):
            if previous is not None:
                previous["handler_continued"] = True
            continue

        assert rb_hash, line
        if previous is None or previous["data"]["vote"]["rbHash"] != rb_hash:
            assert not settled_start <= _acquired_line_time(line) <= settled_end, (
                f"Certificate without a matching same-thread acquired vote: {line}"
            )
            continue
        if datetime.datetime.fromisoformat(previous["at"]) > window_end:
            continue
        assert not previous["certified"], f"Duplicate certificate for acquired vote: {line}"
        previous["certified"] = True
    return acquired


def _is_singleton_tally(data: dict, tolerance: fractions.Fraction) -> bool:
    """Return whether the trace could represent the first vote in a cache entry."""
    tally = fractions.Fraction(str(data["tally"]))
    weight = fractions.Fraction(str(data["weight"]))
    return abs(tally - weight) <= tolerance


def _could_reinsert_vote_state(
    *,
    rb_hash: str,
    before: dict,
    cutoff_index: int,
    cutoff: datetime.datetime,
    insertions: dict[int, tuple[str, dict]],
    announced: dict[str, datetime.datetime],
    unavailable: frozenset[int],
    bound_for: tp.Callable[[int, int], dict],
) -> bool:
    """Check whether an earlier tally and a later singleton could span distinct entries."""
    lower_bound = before["previous_vote_index"]
    if lower_bound >= cutoff_index:
        return False
    announced_at = announced.get(rb_hash)
    candidates = {
        index: other_hash
        for index, (other_hash, event) in insertions.items()
        if index not in unavailable
        and other_hash != rb_hash
        and event["previous_vote_index"] < cutoff_index
        and announced.get(other_hash, cutoff) <= cutoff
        and (announced_at is None or announced_at <= datetime.datetime.fromisoformat(event["at"]))
    }
    required = 1 if announced_at is None else VOTE_STATE_RB_LIMIT
    if len(set(candidates.values())) < required:
        return False
    if announced_at is not None:
        candidates = {
            index: other_hash
            for index, other_hash in candidates.items()
            if announced_at <= datetime.datetime.fromisoformat(bound_for(index, index)["at"])
        }
    return len(set(candidates.values())) >= required and any(
        index > lower_bound and bound_for(index, lower_bound)["log_index"] > lower_bound
        for index in candidates
    )


def _vote_insertion_bounds(
    *,
    insertions: dict[int, tuple[str, dict]],
    fixed_bounds: dict[int, dict],
    acquired: dict[str, list[dict]],
    after: dict,
    announced: dict[str, datetime.datetime],
    tolerance: fractions.Fraction,
) -> dict[int, dict]:
    """Bound singleton commits without revising fixed cache-entry assignments."""
    earlier_tallies: dict[int, list[dict]] = {}
    for index, (rb_hash, opener) in insertions.items():
        latest = fixed_bounds.get(index, opener)
        opener_seat = opener["data"]["vote"]["voterId"]
        earlier_tallies[index] = [
            vote
            for vote in acquired.get(rb_hash, [])
            if opener["previous_vote_index"] < vote["log_index"] < latest["log_index"]
            and vote["data"]["vote"]["voterId"] != opener_seat
            and not _is_singleton_tally(vote["data"], tolerance)
        ]

    @functools.cache
    def _first_trace(
        index: int,
        needed_after: int,
        *,
        cutoff_index: int,
        cutoff: datetime.datetime,
        unavailable: frozenset[int],
    ) -> dict:
        rb_hash, opener = insertions[index]
        latest = fixed_bounds.get(index, opener)
        cutoff_index = min(cutoff_index, latest["log_index"])
        cutoff = min(cutoff, datetime.datetime.fromisoformat(latest["at"]))
        # Supporting insertions must precede this opener. Do not use this
        # opener or an ancestor to explain a supporting insertion's replay.
        unavailable = unavailable | {index}
        bound_for = functools.partial(
            _first_trace, cutoff_index=cutoff_index, cutoff=cutoff, unavailable=unavailable
        )
        for vote in earlier_tallies[index]:
            # A supporting query only needs to know whether the upper bound
            # can fall after its lower bound, so stop as soon as it can.
            if vote["log_index"] > needed_after or not _could_reinsert_vote_state(
                rb_hash=rb_hash,
                before=vote,
                cutoff_index=cutoff_index,
                cutoff=cutoff,
                insertions=insertions,
                announced=announced,
                unavailable=unavailable,
                bound_for=bound_for,
            ):
                return vote
        return latest

    cutoff = datetime.datetime.fromisoformat(after["at"])
    return {
        index: _first_trace(
            index, index, cutoff_index=after["log_index"], cutoff=cutoff, unavailable=frozenset()
        )
        for index in insertions
    }


def _can_evict_vote_state(
    *,
    rb_hash: str,
    before: dict,
    after: dict,
    acquired: dict[str, list[dict]],
    announced: dict[str, datetime.datetime],
    required: int,
    tolerance: fractions.Fraction,
    old_votes: tp.Iterable[dict] = (),
    churn: list[tuple[int, dict[int, str]]] | None = None,
) -> bool:
    """Require enough FIFO insertions since entry start and one after its last vote."""
    old_entry = (before, *old_votes)
    last_commit_bound = max(vote["previous_vote_index"] for vote in old_entry)
    if last_commit_bound >= after["log_index"]:
        return False

    if (
        required == 1
        and before["previous_vote_index"] >= 0
        and _is_singleton_tally(before["data"], tolerance)
    ):
        # This vote inserted a fresh entry within the captured history even if
        # its RB announcement was not captured.
        required = VOTE_STATE_RB_LIMIT

    # A missing opening trace can lower the eviction bound, but the replay
    # must still have a compatible insertion among the receiver's admitted votes.
    target_announced = announced.get(rb_hash)
    cutoff = datetime.datetime.fromisoformat(after["at"])
    insertions = {
        event["log_index"]: (other_hash, event)
        for other_hash, events in acquired.items()
        if other_hash != rb_hash
        for event in events
        if _is_singleton_tally(event["data"], tolerance)
    }
    first_old_trace = min(old_entry, key=lambda vote: vote["log_index"])
    # These insertions must have committed while this assignment still
    # requires the old entry to be resident. Allocating them to a later
    # eviction cannot postpone the FIFO eviction they already forced.
    insertions_during_residency = {
        other_hash
        for index, (other_hash, event) in insertions.items()
        if event["previous_vote_index"] >= first_old_trace["log_index"]
        and index <= last_commit_bound
    }
    if len(insertions_during_residency) >= VOTE_STATE_RB_LIMIT:
        return False

    # The old entry's opener can support another RB's replay, but it must
    # precede every acquisition already assigned to that entry.
    old_openers = {
        vote["log_index"]: (rb_hash, vote)
        for vote in old_entry
        if _is_singleton_tally(vote["data"], tolerance)
        and vote["previous_vote_index"] < first_old_trace["log_index"]
    }
    residency_bounds = _vote_insertion_bounds(
        insertions=insertions | old_openers,
        fixed_bounds=dict.fromkeys(old_openers, first_old_trace),
        acquired=acquired,
        after=after,
        announced=announced,
        tolerance=tolerance,
    )
    candidates: dict[int, str] = {}
    has_final_insertion = False
    for index, (other_hash, opener) in insertions.items():
        if (
            announced.get(other_hash, cutoff) > cutoff
            or opener["previous_vote_index"] >= after["log_index"]
        ):
            continue
        first_trace = residency_bounds[index]
        if before["previous_vote_index"] < first_trace["log_index"] and (
            target_announced is None
            or target_announced <= datetime.datetime.fromisoformat(first_trace["at"])
        ):
            candidates[index] = other_hash
            has_final_insertion |= first_trace["log_index"] > last_commit_bound
    # Earlier insertions can fill the FIFO, but the actual eviction must
    # follow every vote still assigned to the old entry.
    if not has_final_insertion or len(set(candidates.values())) < required:
        return False
    if churn is not None:
        churn.append((required, candidates))
    return True


type _EvictionSlot = int | tuple[int, str]


def _fill_eviction_slots(
    *, capacity: dict[_EvictionSlot, dict[_EvictionSlot, int]], count: int
) -> bool:
    """Find enough augmenting paths to fill the requested eviction slots."""
    source, sink = -1, -2
    for _ in range(count):
        parent: dict[_EvictionSlot, _EvictionSlot] = {source: source}
        queue: list[_EvictionSlot] = [source]
        for node in queue:
            if node == sink:
                break
            for neighbor, remaining in capacity[node].items():
                if remaining and neighbor not in parent:
                    parent[neighbor] = node
                    queue.append(neighbor)
        if sink not in parent:
            return False
        node = sink
        while node != source:
            previous = parent[node]
            capacity[previous][node] -= 1
            capacity[node][previous] += 1
            node = previous
    return True


def _has_fresh_eviction_churn(churn: list[tuple[int, dict[int, str]]]) -> bool:
    """Find disjoint insertion traces, with distinct RBs within each eviction."""
    count = sum(n for n, _ in churn)
    if len(set().union(*(candidates for _, candidates in churn))) < count:
        return False

    # Give each eviction a quota and each of its hashes one slot. An insertion
    # trace can fill only one slot across all evictions. Augmenting paths let
    # an ambiguous trace switch slots rather than committing to a greedy pick.
    source, sink = -1, -2
    capacity: dict[_EvictionSlot, dict[_EvictionSlot, int]] = {}

    def _connect(start: _EvictionSlot, end: _EvictionSlot, limit: int) -> None:
        capacity.setdefault(start, {})[end] = limit
        capacity.setdefault(end, {})[start] = 0

    for stage, (required, candidates) in enumerate(churn):
        quota = (stage, "")
        _connect(source, quota, required)
        for index, rb_hash in candidates.items():
            slot = (stage, rb_hash)
            _connect(quota, slot, 1)
            _connect(slot, index, 1)
            _connect(index, sink, 1)

    return _fill_eviction_slots(capacity=capacity, count=count)


def _eviction_churn_error(
    *,
    rb_hash: str,
    evictions: list[tuple[dict, int, dict[int, dict]]],
    acquired: dict[str, list[dict]],
    announced: dict[str, datetime.datetime],
    tolerance: fractions.Fraction,
) -> str | None:
    """Recheck successive eviction boundaries and require separate insertion evidence."""
    if len(evictions) < 2:
        return None
    churn: list[tuple[int, dict[int, str]]] = []
    opener = min(evictions[0][2].values(), key=lambda vote: vote["log_index"])
    for boundary, bound, votes in evictions:
        if not _can_evict_vote_state(
            rb_hash=rb_hash,
            before=opener,
            after=boundary,
            acquired=acquired,
            announced=announced,
            required=bound,
            tolerance=tolerance,
            old_votes=votes.values(),
            churn=churn,
        ):
            return f"Impossible eviction before {rb_hash}: {boundary}"
        opener = boundary
    if not _has_fresh_eviction_churn(churn):
        return f"Insufficient fresh insertions for replays of {rb_hash}"
    return None


def _could_replay_votes(
    *,
    rb_hash: str,
    records: list[dict],
    acquired: dict[str, list[dict]],
    announced: dict[str, datetime.datetime],
    settled_start: datetime.datetime,
    settled_end: datetime.datetime,
    subsets: list[tuple[frozenset[int], fractions.Fraction]],
    tolerance: fractions.Fraction,
) -> bool:
    """Check for FIFO replays and validate the resulting entry histories."""
    # A conflict in either the seat assignments or the tallies can require
    # trying a reordered interpretation.
    for infer_reordered_resets in (False, True):
        possible_replay, entries, error = _scan_vote_replays(
            rb_hash=rb_hash,
            records=records,
            acquired=acquired,
            announced=announced,
            settled_end=settled_end,
            subsets=subsets,
            tolerance=tolerance,
            infer_reordered_resets=infer_reordered_resets,
        )
        if not possible_replay:
            break
        if error is None:
            for index, votes in enumerate(entries):
                if not _entry_tallies_fit(
                    votes=votes,
                    subsets=subsets,
                    tolerance=tolerance,
                    settled_start=None if index or rb_hash in announced else settled_start,
                    settled_end=settled_end,
                ):
                    error = f"Impossible replay tally history for {rb_hash}: {votes}"
                    break
        if error is None:
            return True
    if error is not None and _could_replay_with_reordered_traces(
        rb_hash=rb_hash,
        records=records,
        acquired=acquired,
        announced=announced,
        settled_start=settled_start,
        settled_end=settled_end,
        subsets=subsets,
        tolerance=tolerance,
    ):
        return True
    assert error is None, error
    return False


def _scan_vote_replays(
    *,
    rb_hash: str,
    records: list[dict],
    acquired: dict[str, list[dict]],
    announced: dict[str, datetime.datetime],
    settled_end: datetime.datetime,
    subsets: list[tuple[frozenset[int], fractions.Fraction]],
    tolerance: fractions.Fraction,
    infer_reordered_resets: bool,
) -> tuple[bool, list[dict[int, dict]], str | None]:
    """Check whether a repeat or singleton tally could follow FIFO eviction.

    A same-thread acquisition after the vote under review cannot have evicted
    its RB. Other threads may emit traces out of commit order, so include them
    in the bound. A known fresh entry needs a full cache of newer hashes; an
    unanchored RB may already have been the oldest entry at the cursor. Each
    entry can contribute at most one singleton tally and one acquisition per seat.
    Return the reconstructed entries in eviction order, or the first conflict.
    """
    entry_start = records[0]
    seats_seen: dict[int, dict] = {}
    required = VOTE_STATE_RB_LIMIT if rb_hash in announced else 1
    # Each boundary retains the next entry's first vote and the evicted entry's
    # eviction bound and observed votes, even after another reset.
    evictions: list[tuple[dict, int, dict[int, dict]]] = []
    possible_replay = False
    for index, record in enumerate(records):
        data = record["data"]
        seat = data["vote"]["voterId"]
        previous = seats_seen.get(seat)
        singleton = _is_singleton_tally(data, tolerance)
        # One entry can emit only one singleton, regardless of which seat it
        # counted. A second singleton needs the same evidence as a seat repeat.
        if singleton and previous is None:
            previous = next(
                (
                    event
                    for event in seats_seen.values()
                    if _is_singleton_tally(event["data"], tolerance)
                ),
                None,
            )
        can_evict = (
            index > 0
            and (previous is not None or singleton)
            and _can_evict_vote_state(
                rb_hash=rb_hash,
                before=entry_start,
                after=record,
                acquired=acquired,
                announced=announced,
                required=required,
                tolerance=tolerance,
                old_votes=seats_seen.values(),
            )
        )
        # The previously logged acquisition may be from the new entry without
        # being its first vote. Try both newly inferred and known boundaries;
        # a delayed trace can belong to an entry older than the last eviction.
        reverse_eviction = None
        if not can_evict and previous is not None and previous["thread"] != record["thread"]:
            first_index = entry_start["log_index"] + (1 if evictions else 0)
            new_boundaries: tp.Iterator[tuple[dict, int, dict[int, dict]]] = (
                (candidate, required, {})
                for candidate in reversed(records[:index])
                if first_index <= candidate["log_index"] <= previous["log_index"]
            )
            reverse_eviction = next(
                (
                    (boundary, bound, old_votes)
                    for boundary, bound, old_votes in itertools.chain(
                        new_boundaries, reversed(evictions)
                    )
                    if boundary["thread"] != record["thread"]
                    and seat not in old_votes
                    and not (
                        singleton
                        and any(
                            _is_singleton_tally(event["data"], tolerance)
                            for event in old_votes.values()
                        )
                    )
                    and _is_singleton_tally(boundary["data"], tolerance)
                    and _can_evict_vote_state(
                        rb_hash=rb_hash,
                        before=record,
                        after=boundary,
                        acquired=acquired,
                        announced=announced,
                        required=bound,
                        tolerance=tolerance,
                        old_votes=old_votes.values(),
                    )
                ),
                None,
            )
        if previous is not None and not can_evict and reverse_eviction is None:
            # The earlier of two traces for this seat may belong to the
            # evicted entry. The eviction is already accounted for, so only
            # the insertion that evicted it must follow the delayed vote.
            old_votes = evictions[-1][2] if evictions else {}
            old_opener = next(
                (
                    vote
                    for vote in old_votes.values()
                    if _is_singleton_tally(vote["data"], tolerance)
                ),
                None,
            )
            retained_votes = [
                vote
                for vote in seats_seen.values()
                if vote is not entry_start and vote is not previous
            ]
            later_votes = records[index + 1 :]
            if (
                not singleton
                and evictions
                and seat not in old_votes
                and previous["log_index"] > entry_start["log_index"]
                and _is_singleton_tally(entry_start["data"], tolerance)
                and _can_evict_vote_state(
                    rb_hash=rb_hash,
                    before=previous,
                    after=entry_start,
                    acquired=acquired,
                    announced=announced,
                    required=1,
                    tolerance=tolerance,
                    old_votes=old_votes.values(),
                )
                and _reassigned_tallies_fit(
                    opener=entry_start,
                    retained_votes=[*retained_votes, record],
                    other_votes=later_votes,
                    settled_end=settled_end,
                    subsets=subsets,
                    tolerance=tolerance,
                )
                and (
                    _reassigned_tallies_fit(
                        opener=old_opener,
                        retained_votes=[previous],
                        other_votes=list(old_votes.values()),
                        settled_end=settled_end,
                        subsets=subsets,
                        tolerance=tolerance,
                    )
                    if old_opener is not None
                    else _entry_tallies_fit(
                        votes={**old_votes, seat: previous}, subsets=subsets, tolerance=tolerance
                    )
                )
            ):
                old_votes[seat] = previous
                seats_seen[seat] = record
                continue

            # The saved opener may itself be a delayed singleton from the old
            # entry. Move the boundary only if that entry can accept the vote
            # and the same eviction can explain the later singleton.
            old_seat = entry_start["data"]["vote"]["voterId"]
            if (
                not singleton
                or not evictions
                or previous is not entry_start
                or not _is_singleton_tally(entry_start["data"], tolerance)
                or old_seat in old_votes
                or old_opener is not None
                or any(
                    event["thread"] == entry_start["thread"]
                    and event["log_index"] < entry_start["log_index"]
                    for event in old_votes.values()
                )
                or any(event["thread"] == record["thread"] for event in retained_votes)
                or not _can_evict_vote_state(
                    rb_hash=rb_hash,
                    before=entry_start,
                    after=record,
                    acquired=acquired,
                    announced=announced,
                    required=evictions[-1][1],
                    tolerance=tolerance,
                    old_votes=old_votes.values(),
                )
                or not _reassigned_tallies_fit(
                    opener=record,
                    retained_votes=retained_votes,
                    other_votes=later_votes,
                    settled_end=settled_end,
                    subsets=subsets,
                    tolerance=tolerance,
                )
            ):
                return (
                    possible_replay,
                    [],
                    (f"Repeated seat acquisition or extra singleton tally for {rb_hash}: {record}"),
                )

            old_votes[old_seat] = entry_start
            del seats_seen[old_seat]
            evictions[-1] = (record, evictions[-1][1], old_votes)
            entry_start = record
            seats_seen[seat] = record
            continue
        if reverse_eviction is not None:
            boundary, _, old_votes = reverse_eviction
            if not evictions or boundary["log_index"] > entry_start["log_index"]:
                evictions.append(reverse_eviction)
                entry_start = boundary
                required = VOTE_STATE_RB_LIMIT
            old_votes[seat] = record
            possible_replay = True
            continue
        # A singleton from a new entry can be logged before a delayed trace
        # from the old one. In the first pass, treat this as possible replay
        # evidence without spending the eviction bound on it.
        reordered_reset = (
            not can_evict
            and singleton
            and any(
                earlier["thread"] != record["thread"]
                and _can_evict_vote_state(
                    rb_hash=rb_hash,
                    before=earlier,
                    after=record,
                    acquired=acquired,
                    announced=announced,
                    required=required,
                    tolerance=tolerance,
                    old_votes=seats_seen.values(),
                )
                for earlier in records[index + 1 :]
            )
        )
        if can_evict or (infer_reordered_resets and reordered_reset):
            # A reinserted entry needs a fresh full cache of newer hashes.
            evictions.append((record, required, seats_seen.copy()))
            entry_start = record
            required = VOTE_STATE_RB_LIMIT
            seats_seen.clear()
        possible_replay |= can_evict or reordered_reset
        seats_seen[seat] = record
    entries = [old_votes for _, _, old_votes in evictions]
    entries.append(seats_seen)
    error = _eviction_churn_error(
        rb_hash=rb_hash,
        evictions=evictions,
        acquired=acquired,
        announced=announced,
        tolerance=tolerance,
    )
    return possible_replay, entries, error


def _could_replay_with_reordered_traces(
    *,
    rb_hash: str,
    records: list[dict],
    acquired: dict[str, list[dict]],
    announced: dict[str, datetime.datetime],
    settled_start: datetime.datetime,
    settled_end: datetime.datetime,
    subsets: list[tuple[frozenset[int], fractions.Fraction]],
    tolerance: fractions.Fraction,
) -> bool:
    """Try a two-entry history with late traces from either entry."""
    by_seat: dict[int, list[dict]] = {}
    for vote in records:
        by_seat.setdefault(vote["data"]["vote"]["voterId"], []).append(vote)
    if len(by_seat) > MAX_OBSERVED_COMMITTEE_SIZE or any(
        len(votes) > 2 for votes in by_seat.values()
    ):
        return False

    # Each seat can appear at most once per entry. The committee-size limit
    # bounds the search to at most two assignments per seat.
    choices = [
        ((votes[0], None), (None, votes[0]))
        if len(votes) == 1
        else ((votes[0], votes[1]), (votes[1], votes[0]))
        for votes in by_seat.values()
    ]
    first_bound = VOTE_STATE_RB_LIMIT if rb_hash in announced else 1
    for assignment in itertools.product(*choices):
        old = {
            seat: pair[0]
            for seat, pair in zip(by_seat, assignment, strict=True)
            if pair[0] is not None
        }
        new = {
            seat: pair[1]
            for seat, pair in zip(by_seat, assignment, strict=True)
            if pair[1] is not None
        }
        opener_seat = next(
            (seat for seat, vote in new.items() if _is_singleton_tally(vote["data"], tolerance)),
            None,
        )
        if not old or opener_seat is None:
            continue
        opener = new[opener_seat]
        first_new_trace = min(new.values(), key=lambda vote: vote["log_index"])
        # The scanner already tried the ordinary order. This fallback needs
        # either a late opener or an old vote logged after the new entry opened.
        if first_new_trace is opener and all(
            vote["log_index"] < opener["log_index"] for vote in old.values()
        ):
            continue
        if not (
            _entry_tallies_fit(
                votes=old,
                subsets=subsets,
                tolerance=tolerance,
                settled_start=None if rb_hash in announced else settled_start,
                settled_end=settled_end,
            )
            and _entry_tallies_fit(
                votes=new, subsets=subsets, tolerance=tolerance, opener_seat=opener_seat
            )
        ):
            continue
        # Establish churn from the old entry's start and a possible final
        # insertion after its last acquisition bound, before any new trace.
        first_old = next(
            (vote for vote in old.values() if _is_singleton_tally(vote["data"], tolerance)),
            min(old.values(), key=lambda vote: vote["log_index"]),
        )
        if _can_evict_vote_state(
            rb_hash=rb_hash,
            before=first_old,
            after=first_new_trace,
            acquired=acquired,
            announced=announced,
            required=first_bound,
            tolerance=tolerance,
            old_votes=old.values(),
        ):
            return True
    return False


def _entry_tallies_fit(
    *,
    votes: dict[int, dict],
    subsets: list[tuple[frozenset[int], fractions.Fraction]],
    tolerance: fractions.Fraction,
    opener_seat: int | None = None,
    settled_start: datetime.datetime | None = None,
    settled_end: datetime.datetime | None = None,
    threshold: fractions.Fraction | None = None,
    certificates: dict[int, bool] | None = None,
) -> bool:
    """Check for a single ordered tally history and any supplied certificate decisions."""
    tallies = {seat: fractions.Fraction(str(vote["data"]["tally"])) for seat, vote in votes.items()}
    settled_seats = {
        seat
        for seat, vote in votes.items()
        if settled_end is not None
        and (vote_time := datetime.datetime.fromisoformat(vote["at"])) <= settled_end
        and (settled_start is None or settled_start <= vote_time)
    }
    # Subsets are ordered by size. Each possible prefix extends a smaller one
    # by the seat that voted last. Missing votes can precede the first settled
    # tally only for an unknown start, and cannot fall between settled tallies.
    prefixes = {frozenset[int]()}
    for seats, weight in subsets:
        if opener_seat is not None and (opener_seat not in seats or not seats <= votes.keys()):
            continue
        for seat in seats:
            earlier = seats - {seat}
            if earlier not in prefixes:
                continue
            if (
                seat not in votes
                and not settled_seats <= earlier
                and (settled_start is None or not settled_seats.isdisjoint(earlier))
            ):
                continue
            if seat in votes and (
                abs(weight - tallies[seat]) > tolerance
                or (
                    threshold is not None
                    and certificates is not None
                    and seat in certificates
                    and certificates[seat] != (weight >= threshold)
                )
                or any(
                    tallies[prior] > tallies[seat]
                    or votes[prior]["previous_vote_index"] >= votes[seat]["log_index"]
                    for prior in earlier
                    if prior in votes
                )
            ):
                continue
            if votes.keys() <= seats:
                return True
            prefixes.add(seats)
            break
    return False


def _reassigned_tallies_fit(
    *,
    opener: dict,
    retained_votes: list[dict],
    other_votes: list[dict],
    settled_end: datetime.datetime,
    subsets: list[tuple[frozenset[int], fractions.Fraction]],
    tolerance: fractions.Fraction,
) -> bool:
    """Check affected tallies against the seats that could have counted in their entry."""
    opener_seat = opener["data"]["vote"]["voterId"]
    for event in retained_votes:
        if datetime.datetime.fromisoformat(event["at"]) > settled_end:
            # The cursor may not have captured all contributing votes.
            continue
        if opener["previous_vote_index"] >= event["log_index"]:
            return False
        # A vote cannot commit until its handler has emitted the previous
        # trace, even when the tally being checked came from another thread.
        candidates = {
            vote["data"]["vote"]["voterId"]
            for vote in itertools.chain(retained_votes, other_votes)
            if vote["previous_vote_index"] < event["log_index"]
        }
        candidates.add(opener_seat)
        required = {opener_seat, event["data"]["vote"]["voterId"]}
        tally = fractions.Fraction(str(event["data"]["tally"]))
        if not any(
            required <= seats <= candidates and abs(tally - weight) <= tolerance
            for seats, weight in subsets
        ):
            return False
    return True


def _check_certificate_traces(
    *,
    records: list[dict],
    legacy: bool,
    threshold: fractions.Fraction,
    tolerance: fractions.Fraction,
    usable_start: datetime.datetime,
    settled_end: datetime.datetime,
) -> dict[int, bool]:
    """Return certificate evidence keyed by vote log index, allowing edge overlap."""
    outcomes = {}
    continued_at_quorum = False
    for record in records:
        data = record["data"]
        event_time = datetime.datetime.fromisoformat(record["at"])
        continued = record["handler_continued"] and usable_start <= event_time <= settled_end
        tally = fractions.Fraction(str(data["tally"]))
        if legacy:
            assert abs(fractions.Fraction(str(data["threshold"])) - threshold) <= tolerance, record
        # Current handlers race to store a single certificate. A vote past
        # quorum need not emit its own certificate if one already exists.
        if not legacy and continued and tally >= threshold + tolerance:
            continued_at_quorum = True
        if record["certified"] or (continued and (legacy or tally < threshold - tolerance)):
            outcomes[record["log_index"]] = record["certified"]

    if not legacy:
        count = sum(outcomes.values())
        assert count <= 1, f"Multiple certificates for the same RB: {records}"
        if continued_at_quorum:
            assert count, f"No certificate after reaching quorum: {records}"
    return outcomes


def _check_acquired_votes(
    *,
    lines: list[str],
    state: _CommitteeState,
    announced: dict[str, datetime.datetime],
    announced_epochs: dict[str, int],
    window_start: datetime.datetime,
    window_end: datetime.datetime,
    expect_acquisitions: bool = False,
    peer_certified_rbs: frozenset[str] = frozenset(),
) -> dict:
    """Check one receiver's seat weights, tally prefixes, and matching certificates.

    Allow one unit in the twelfth decimal place for trace rounding. Reconstruct
    the commit order using each acquisition's seat and tally, even when several
    traces share a value.
    The prototype deduplicates by RB hash and seat, independent of signature.
    For entries known to be fresh, reject repeated acquisitions when the
    receiver saw too few distinct RBs to evict that vote state.
    Reconstructed replay entries have their tallies checked separately.
    Replay histories do not count toward uninterrupted coverage.

    Check cumulative weights only for RBs whose announcement establishes
    that they were forged in the snapshot's epoch. Announcements before the
    retained vote history identify the epoch but do not prove a fresh entry.
    Reconstruction and replay detection use pre-roll votes and stop at the cutoff. Only
    in-window votes count toward coverage or satisfy the acquisition
    requirement for an identified peer-certified RB.
    Check observed certificates against each acquisition's exact weight. The
    prototype can emit another certificate with each vote at quorum. The current
    vote state emits one per election announcement. Only require a certificate
    after the votes reach quorum and a handler is known to have continued.
    Missing full-seat coverage is inconclusive, not an invalid tally; validate
    every observed current-epoch event before skipping for lack of a usable sample.
    """
    total = sum(int(p["stakeSet"]) for p in state.snapshot["pools"].values())
    weights = tuple(
        fractions.Fraction(int(state.snapshot["pools"][p]["stakeSet"]), total) for p in state.seats
    )
    assert all(w > 0 for w in weights), weights
    tolerance = fractions.Fraction(1, 10**12)
    seat_set = frozenset(range(len(weights)))
    subsets = [
        (frozenset(seats), sum((weights[s] for s in seats), fractions.Fraction()))
        for size in range(1, len(weights) + 1)
        for seats in itertools.combinations(range(len(weights)), size)
    ]
    margin = datetime.timedelta(seconds=QUORUM_VOTE_SETTLE_SEC)
    settled_start, settled_end = window_start + margin, window_end - margin
    retained_announcements = {
        rb_hash: time for rb_hash, time in announced.items() if time >= window_start - margin
    }
    acquired = _read_acquired_vote_traces(
        lines=lines, settled_start=settled_start, settled_end=settled_end, window_end=window_end
    )
    in_window = {
        rb_hash: [
            record
            for record in records
            if datetime.datetime.fromisoformat(record["at"]) >= window_start
        ]
        for rb_hash, records in acquired.items()
    }
    observed = {rb_hash: records for rb_hash, records in in_window.items() if records}

    assert observed or not expect_acquisitions, (
        "No machine-format acquired votes despite an own vote"
    )
    assert not peer_certified_rbs or not peer_certified_rbs.isdisjoint(observed), (
        f"No acquired votes for peer-certified RBs: expected one of {sorted(peer_certified_rbs)}, "
        f"observed {sorted(observed)}"
    )
    complete_certified = []
    below_threshold = 0
    settled: list[str] = []
    unknown_start: list[str] = []
    other_epoch: list[str] = []
    possible_replays = []
    for rb_hash, window_records in observed.items():
        assert re.fullmatch(r"[0-9a-f]{64}", rb_hash), rb_hash
        if announced_epochs.get(rb_hash) != state.epoch:
            (other_epoch if rb_hash in announced_epochs else unknown_start).append(rb_hash)
            continue
        anchored_in_window = announced[rb_hash] >= window_start
        usable_start = window_start if anchored_in_window else settled_start
        times = [datetime.datetime.fromisoformat(r["at"]) for r in window_records]
        is_settled = min(times) >= usable_start and max(times) <= settled_end
        observed_seats = {r["data"]["vote"]["voterId"] for r in window_records}
        observed_indices = {r["log_index"] for r in window_records}
        records = acquired[rb_hash]
        # The prototype could evict and reopen an entry after enough new RBs.
        # The current vote state deduplicates until the election's deadline.
        legacy = records[0]["data"]["kind"] == "LeiosVoteAcquired"
        possible_replay = legacy and _could_replay_votes(
            rb_hash=rb_hash,
            records=records,
            acquired=acquired,
            announced=retained_announcements,
            settled_start=settled_start,
            settled_end=settled_end,
            subsets=subsets,
            tolerance=tolerance,
        )
        certificate_traces = _check_certificate_traces(
            records=records,
            legacy=legacy,
            threshold=state.threshold,
            tolerance=tolerance,
            usable_start=usable_start,
            settled_end=settled_end,
        )
        votes: dict[int, dict] = {}
        certificates: dict[int, bool] = {}
        weights_by_tally: dict[fractions.Fraction, list[fractions.Fraction]] = {}
        for record in records:
            data = record["data"]
            seat = data["vote"]["voterId"]
            assert type(seat) is int and seat in seat_set, record
            assert abs(fractions.Fraction(str(data["weight"])) - weights[seat]) <= tolerance, (
                record,
                state.seats,
                weights,
            )
            tally = fractions.Fraction(str(data["tally"]))
            check_certificate = record["log_index"] in certificate_traces
            assert not possible_replay or any(
                seat in seats
                and abs(tally - weight) <= tolerance
                and (not check_certificate or record["certified"] == (weight >= state.threshold))
                for seats, weight in subsets
            ), f"Invalid acquired event in a possible replay: {record}"
            votes[seat] = record
            weights_by_tally.setdefault(tally, []).append(weights[seat])
            if check_certificate:
                certificates[seat] = record["certified"]

        if possible_replay:
            possible_replays.append(rb_hash)
            continue

        # Even in the most favorable order, the increase between the first
        # and last acquisitions at the same logged tally must fit in one Pico.
        assert all(
            sum(tied_weights) - max(tied_weights) <= tolerance
            for tied_weights in weights_by_tally.values()
        ), f"Unchanged tally across positive-weight acquisitions for {rb_hash}: {records}"
        assert len(votes) == len(records) and _entry_tallies_fit(
            votes=votes,
            subsets=subsets,
            tolerance=tolerance,
            settled_start=None if rb_hash in retained_announcements else usable_start,
            settled_end=settled_end,
            threshold=state.threshold,
            certificates=certificates,
        ), f"Impossible tally or certificate history for {rb_hash}: {records}"
        below_threshold += sum(
            not certified and votes[seat]["log_index"] in observed_indices
            for seat, certified in certificates.items()
        )

        if not is_settled:
            continue
        settled.append(rb_hash)
        if (
            anchored_in_window
            and observed_seats == seat_set
            and any(r["certified"] for r in window_records)
        ):
            complete_certified.append(rb_hash)

    if not complete_certified:
        pytest.skip(
            "No usable announcement-anchored certified RB with votes from every seat "
            f"({len(observed)} groups checked, {len(settled)} settled with known starts, "
            f"{len(unknown_start)} with unknown epochs, {len(other_epoch)} from other epochs, "
            f"{len(possible_replays)} possible cache replays)"
        )
    return {
        "complete_certified": complete_certified,
        "settled": settled,
        "unknown_start": unknown_start,
        "other_epoch": other_epoch,
        "possible_replays": possible_replays,
        "below_threshold_records": below_threshold,
        "acquired_groups": len(observed),
    }


def _acquired_line_time(line: str) -> datetime.datetime:
    """Return the timestamp of a JSON acquisition or a text certification trace."""
    if line.startswith("{"):
        return datetime.datetime.fromisoformat(json.loads(line)["at"])
    return _get_line_time(line)


def _init_vote_history_searches(
    logs: tp.Iterable[pl.Path], history_start: datetime.datetime
) -> dict[pl.Path, logfiles.LogCursor]:
    """Start at the retained files covering the pre-roll, including across rotation."""
    return {
        path: logfiles.LogCursor(seek_offset=0, inode=None, timestamp=history_start.timestamp())
        for path in logs
    }


def _peer_certified_rbs_by_receiver(
    *,
    lines: dict[pl.Path, list[str]],
    announcements: dict[str, dict],
    announced_epochs: dict[str, int],
    epoch: int,
) -> dict[pl.Path, frozenset[str]]:
    """Match receiver refusals to peer-certified RBs with unambiguous EB points."""
    certified_by_log = {
        path: {rb_hash for line in log_lines if (rb_hash := _certified_rb_hash(line))}
        for path, log_lines in lines.items()
    }
    certified = set().union(*certified_by_log.values())
    current_certified = {rb_hash for rb_hash in certified if announced_epochs.get(rb_hash) == epoch}
    assert current_certified, (
        f"No usable announcement for a certified RB in observation epoch {epoch}: "
        f"certified={sorted(certified)}, announcement_epochs={announced_epochs}"
    )

    points = {
        rb_hash: (record["data"]["ebSlot"], record["data"]["ebHash"])
        for rb_hash, record in announcements.items()
    }
    # A refusal names the EB point but not the RB. Include uncertified
    # announcements in the count so forks sharing the point stay ambiguous.
    point_counts = Counter(points.values())
    unambiguous_certified = {
        rb_hash for rb_hash in current_certified if point_counts[points[rb_hash]] == 1
    }
    declined_pattern = re.compile(
        r"(?:Leios not voted for|Did not vote for endorser block) "
        r"\(([0-9]+), ([0-9a-f]{64})\): NotOnCommittee\b"
    )
    expected: dict[pl.Path, frozenset[str]] = {}
    for path, log_lines in lines.items():
        declined = {
            (int(match[1]), match[2])
            for line in log_lines
            if (match := declined_pattern.search(line))
        }
        declined.update(
            (event["slot"], event["ebHash"])
            for event in _read_eb_log_events(lines=log_lines).get("NotVoted", [])
            if event["reason"] == "NotOnCommittee"
        )
        expected[path] = frozenset(
            rb_hash
            for other_path, hashes in certified_by_log.items()
            if other_path != path
            for rb_hash in hashes & unambiguous_certified
            if points[rb_hash] in declined
        )
    return expected


def _own_vote_weights(*, lines: list[str], seat: int) -> list[float]:
    """Find weights of local votes, using the RB and seat to join current traces."""
    events = _read_eb_log_events(lines=lines)
    weights = {(v["rbHash"], v["seat"]): v["weight"] for v in events.get("VoteAdded", [])}
    own_votes = events.get("Voted", [])
    for vote in own_votes:
        assert vote["seat"] == seat, f"Local vote names the wrong committee seat: {vote}"
    return [
        *(
            float(weight)
            for line in lines
            if re.search(leios.MSG_VOTED, line)
            for weight in re.findall(r"weight=([0-9.eE+-]+)", line)
        ),
        *(
            weights[point]
            for vote in own_votes
            if (point := (vote["rbHash"], vote["seat"])) in weights
        ),
    ]


def _read_announcements(
    *,
    lines: tp.Iterable[str],
    start: datetime.datetime,
    end: datetime.datetime,
) -> dict[str, dict]:
    """Read announcing RBs from structured forge traces in the search window."""
    announcements = {}
    for line in lines:
        record = json.loads(line)
        if not start <= datetime.datetime.fromisoformat(record["at"]) <= end:
            continue
        data = record["data"]
        if data["kind"] == "TraceForgedEndorserBlock":
            data.update(
                rbHash=data["rankingBlock"],
                ebSlot=data["slot"],
                ebHash=data["endorserBlock"]["hash"],
            )
        else:
            assert data["kind"] == "LeiosBlockAnnounced", record
        rb_hash, slot = data["rbHash"], data["ebSlot"]
        assert re.fullmatch(r"[0-9a-f]{64}", rb_hash), record
        assert type(slot) is int and slot >= 0, f"Invalid announcement slot: {record}"
        announcements[rb_hash] = record
    return announcements


def _observe_committee_votes(
    *,
    cluster_obj: clusterlib.ClusterLib,
    state: _CommitteeState,
    pool_ids: dict[str, str],
    name_template: str,
    subtests: pytest_subtests.SubTests,
    during_observation: tp.Callable[[], None] | None = None,
) -> None:
    """Check voting, exclusion, certification, and own/acquired weights in one epoch.

    The caller leaves a margin after the epoch boundary to drain old vote jobs and
    enough time before the next boundary for the complete observation window. The
    negative voting checks search the full window, not just until the first refusal.
    For committees within the acquired-vote limit, the cluster emits structured
    acquired votes and forge events. All checks reuse the full window; the
    acquired-vote check also reads a short pre-roll.
    An optional callback runs after the cursors start, allowing transactions that
    do not affect this epoch's committee to overlap the full observation window.
    """
    assert cluster_obj.g_query.get_epoch() == state.epoch
    expected = _rank_snapshot(
        snapshot=state.snapshot, stake_field="stakeSet", size=len(state.members)
    )
    assert state.members == expected, (state.members, expected, state.snapshot)
    state_dir = cluster_nodes.get_cluster_env().state_dir
    pool_logs = {name: state_dir / f"{name.replace('node-', '')}.stdout" for name in pool_ids}
    check_acquired = len(state.seats) <= MAX_OBSERVED_COMMITTEE_SIZE
    acquired_logs = pool_logs.values() if check_acquired else ()
    vote_searches = logfiles.init_searches(pool_logs.values())
    window_start = datetime.datetime.now(datetime.UTC)
    deadline = time.monotonic() + leios.MAX_SEARCH_SEC
    history_start = window_start - datetime.timedelta(seconds=QUORUM_VOTE_SETTLE_SEC)
    acquired_searches = _init_vote_history_searches(acquired_logs, history_start)
    # A full epoch of lookback includes its first forge even when the tip lags
    # or the observation begins late. Forge slots establish the actual epoch.
    announcement_start = window_start - datetime.timedelta(seconds=cluster_obj.epoch_length_sec)
    announcement_searches = _init_vote_history_searches(acquired_logs, announcement_start)
    if during_observation is not None:
        during_observation()
        assert time.monotonic() < deadline, "Transaction submission exceeded the voting window"
    time.sleep(max(0.0, deadline - time.monotonic()))
    vote_ends = logfiles.init_searches(pool_logs.values())
    window_end = datetime.datetime.now(datetime.UTC)
    assert cluster_obj.g_query.get_epoch() == state.epoch, "Voting search crossed an epoch boundary"

    # Own-vote flags and weights use the same lines, bounded by file position
    # instead of node timestamps, which may be skewed relative to the test clock.
    vote_errors: dict[pl.Path, str] = {}
    lines = logfiles.search_lines_round(
        searches=vote_searches,
        ends=vote_ends,
        regex="|".join(
            f"(?:{pattern})" for pattern in (*leios.VOTE_OUTCOME_MSGS, leios.MSG_VOTE_ACQUIRED)
        ),
        log_errors=vote_errors,
        join_rotated_lines=True,
    )
    assert not vote_errors, vote_errors
    found = {
        path: {
            pattern
            for pattern in leios.VOTE_OUTCOME_MSGS
            if any(re.search(pattern, line) for line in log_lines)
        }
        for path, log_lines in lines.items()
    }
    errors, skips = leios.get_voting_problems(
        found_per_pool={name: found[path] for name, path in pool_logs.items()},
        out_pool_names=frozenset(n for n, p in pool_ids.items() if p not in state.members),
        epoch=state.epoch,
    )
    assert not errors, "\n".join(errors)
    if skips:
        pytest.skip("; ".join(skips))

    log_errors: dict[str, dict[pl.Path, str]] = {
        "acquired_votes": {},
        "announcements": {},
    }
    acquired_lines = logfiles.search_lines_round(
        searches=acquired_searches,
        regex=(
            r'"kind"\s*:\s*"(?:LeiosVoteAcquired|VoteAdded)"'
            rf"|{leios.MSG_CERTIFIED}|{_VOTE_HANDLER_CONTINUATION}"
        ),
        log_errors=log_errors["acquired_votes"],
        join_rotated_lines=True,
    )
    announcement_lines = logfiles.search_lines_round(
        searches=announcement_searches,
        regex=r'"kind"\s*:\s*"(?:LeiosBlockAnnounced|TraceForgedEndorserBlock)"',
        log_errors=log_errors["announcements"],
        join_rotated_lines=True,
    )
    assert not any(log_errors.values()), log_errors
    acquired_lines = {
        path: [line for line in log_lines if _acquired_line_time(line) >= history_start]
        for path, log_lines in acquired_lines.items()
    }
    announcements = _read_announcements(
        lines=itertools.chain.from_iterable(announcement_lines.values()),
        start=announcement_start,
        end=window_end,
    )
    total = sum(int(p["stakeSet"]) for p in state.snapshot["pools"].values())
    assert total > 0, state.snapshot
    weights = {
        name: _own_vote_weights(lines=lines[path], seat=state.seats.index(pool_ids[name]))
        for name, path in pool_logs.items()
        if pool_ids[name] in state.members
    }
    helpers.write_json(
        out_file=pl.Path(f"{name_template}_votes.json"),
        content={
            "epoch": state.epoch,
            "members": sorted(state.members),
            "seats": state.seats,
            "threshold": str(state.threshold),
            "window_start": window_start.isoformat(),
            "window_end": window_end.isoformat(),
            "trace_history_start": history_start.isoformat(),
            "announcements": announcements,
            "pool_ids": pool_ids,
            "snapshot": state.snapshot,
            "observed_weights": weights,
            "acquired_vote_lines": {
                name: acquired_lines[path] for name, path in pool_logs.items() if check_acquired
            },
        },
    )
    for name, pool_id in pool_ids.items():
        if pool_id not in state.members:
            continue
        expected_weight = fractions.Fraction(
            int(state.snapshot["pools"][pool_id]["stakeSet"]), total
        )
        with subtests.test(check="vote_weight", phase=name_template, pool=name):
            assert weights[name], f"No numeric vote weight from {name}"
            assert all(
                w == pytest.approx(float(expected_weight), rel=1e-12) for w in weights[name]
            ), f"{name} weights {weights[name]}, expected {expected_weight}"

    announcement_times = {
        rb_hash: datetime.datetime.fromisoformat(record["at"])
        for rb_hash, record in announcements.items()
    }
    # The forge path stamps the EB and its announcing RB with the same slot.
    announced_epochs = {
        rb_hash: (record["data"]["ebSlot"] + cluster_obj.slots_offset) // cluster_obj.epoch_length
        for rb_hash, record in announcements.items()
    }
    peer_certified_by_receiver = (
        _peer_certified_rbs_by_receiver(
            lines=lines,
            announcements=announcements,
            announced_epochs=announced_epochs,
            epoch=state.epoch,
        )
        if check_acquired
        else {}
    )
    for name, path in pool_logs.items():
        with subtests.test(check="acquired_votes", phase=name_template, receiver=name):
            if not check_acquired:
                pytest.skip(
                    f"The acquired-vote oracle supports at most {MAX_OBSERVED_COMMITTEE_SIZE} seats"
                )
            summary = _check_acquired_votes(
                lines=acquired_lines[path],
                state=state,
                announced=announcement_times,
                announced_epochs=announced_epochs,
                window_start=window_start,
                window_end=window_end,
                expect_acquisitions=leios.MSG_VOTED in found[path],
                peer_certified_rbs=peer_certified_by_receiver[path],
            )
            helpers.write_json(
                out_file=pl.Path(f"{name_template}_{name}_acquired.json"), content=summary
            )


def _prepare_committee_change(
    *, cluster_obj: clusterlib.ClusterLib, cluster_manager: cluster_management.ClusterManager
) -> dict[str, str]:
    """Gate epoch waits and obtain cluster-pool identities for an isolated transition test."""
    seated = leios.is_committee_seated_in_genesis(cluster_obj=cluster_obj)
    # Three transition boundaries, initial interval alignment, and final observation.
    common.skip_on_long_epochs(
        cluster_obj=cluster_obj, epochs=5 + (0 if seated else leios.VOTING_START_EPOCH)
    )
    if not seated:
        cluster_obj.wait_for_epoch(epoch_no=leios.VOTING_START_EPOCH, padding_seconds=5)
    return {
        name: helpers.get_pool_id_hex(
            delegation.get_pool_id(
                cluster_obj=cluster_obj,
                addrs_data=cluster_manager.cache.addrs_data,
                pool_name=name,
            )
        )
        for name in cluster_management.Resources.ALL_POOLS
    }


class TestLeiosCommitteeRank:
    """Tests for static ranking and dynamic Leios committee membership and voting."""

    @allure.link(helpers.get_vcs_link())
    @pytest.mark.leios
    @pytest.mark.long
    @pytest.mark.dbsync
    @pytest.mark.order(5)
    @pytest.mark.xdist_split(markers.XdSplits.heavy)
    @pytest.mark.skipif(
        configuration.USE_EXTERNAL_CLUSTER or configuration.FORBID_RESPIN,
        reason="Committee transitions need a framework-managed disposable cluster",
    )
    @pytest.mark.skipif(
        "_fast" not in configuration.TESTNET_VARIANT,
        reason="Runs only on local cluster with HF shortcut.",
    )
    def test_committee_changes(
        self,
        cluster_small_committee: clusterlib.ClusterLib,
        cluster_manager: cluster_management.ClusterManager,
        subtests: pytest_subtests.SubTests,
    ):
        """Check ranking, delegation-driven replacement, and retirement on one cluster.

        * Establish the small committee's stake ranking and real voting, including
          NotOnCommittee without votes from registered pools excluded by rank
        * Submit delegation during the full baseline voting window in epoch N,
          since it cannot affect the current committee; check changed mark at N+1
        * In N+1 schedule the incoming pool's retirement for N+2
        * At N+2 require pool-state removal but exactly the delegation-driven seat
          swap: the retired incoming pool still votes from its snapshot-derived
          seat, the displaced pool does not vote, and certification continues
        * At N+3 require retirement-driven committee replacement, NotOnCommittee
          without fresh votes from the retired pool, and votes/certificates from
          its replacement committee

        Each observation also checks own/acquired vote weights against the set stake
        snapshot, acquired tallies by unique seat, and the quorum against matching
        receiver-local certificates. All scenarios share one locked disposable instance,
        which is respun afterwards. Retirement's effect runs last, but scheduling
        it earlier overlaps the epoch waits. A failed or skipped phase stops
        dependent phases rather than producing cascading failures.
        """
        cluster = cluster_small_committee
        template = common.get_test_id(cluster)
        pool_ids = _prepare_committee_change(cluster_obj=cluster, cluster_manager=cluster_manager)
        payment = addrs_common.get_payment_addr(
            name_template=f"{template}_retirement_payer",
            cluster_manager=cluster_manager,
            cluster_obj=cluster,
            amount=1_000_000_000,
            caching_key=helpers.get_current_line_str(),
        )

        # Prepare the delegator before the shared baseline observation.
        clusterlib_utils.wait_for_epoch_interval(
            cluster_obj=cluster, start=leios.EPOCH_MARGIN_SEC, stop=-EPOCH_TAIL_SEC
        )
        initial = _read_committee_state(cluster_obj=cluster, pool_ids=pool_ids)
        incoming_name = next(n for n, p in pool_ids.items() if p not in initial.members)
        incoming = pool_ids[incoming_name]
        stakes = {p: int(s["stakeSet"]) for p, s in initial.snapshot["pools"].items()}
        boost = max(stakes.values()) - stakes[incoming] + max(stakes.values()) // 5
        pool_user = addrs_common.get_pool_user(
            name_template=f"{template}_delegator",
            cluster_manager=cluster_manager,
            cluster_obj=cluster,
            amount=boost + 10_000_000,
            caching_key=helpers.get_current_line_str(),
        )

        delegated: delegation.DelegationOut | None = None

        def _delegate_during_baseline() -> None:
            """Submit while the baseline cursors observe the unchanged current committee."""
            nonlocal delegated
            epoch = cluster.g_query.get_epoch()
            result = delegation.delegate_stake_addr(
                cluster_obj=cluster,
                addrs_data=cluster_manager.cache.addrs_data,
                temp_template=f"{template}_delegate",
                pool_user=pool_user,
                cold_vkey=cluster_manager.cache.addrs_data[incoming_name][
                    "cold_key_pair"
                ].vkey_file,
            )
            assert cluster.g_query.get_epoch() == epoch, "Delegation crossed an epoch boundary"
            delegated = result

        before = None
        with subtests.test(scenario="static_ranking"):
            baseline = self._check_static_ranking(
                cluster_obj=cluster,
                pool_ids=pool_ids,
                name_template=f"{template}_baseline",
                subtests=subtests,
                during_observation=_delegate_during_baseline,
            )
            assert incoming not in baseline.members
            before = baseline
        if before is None:
            return
        assert delegated is not None, "Baseline completed without submitting delegation"

        # Capture failures as subtest results, but never reuse a failed transition.
        delegated_state = None
        with subtests.test(scenario="delegation_swaps_seat"):
            delegated_state = self._check_delegation_swaps_seat(
                cluster_obj=cluster,
                cluster_manager=cluster_manager,
                before=before,
                pool_ids=pool_ids,
                incoming_name=incoming_name,
                delegated=delegated,
                payment=payment,
                name_template=f"{template}_delegation",
                subtests=subtests,
            )
        if delegated_state is None:
            return

        with subtests.test(scenario="retired_pool_loses_seat"):
            self._check_retired_pool_loses_seat(
                cluster_obj=cluster,
                before=delegated_state,
                pool_ids=pool_ids,
                retired_name=incoming_name,
                name_template=f"{template}_retirement",
                subtests=subtests,
            )

    def _check_retired_pool_loses_seat(
        self,
        *,
        cluster_obj: clusterlib.ClusterLib,
        before: _CommitteeState,
        pool_ids: dict[str, str],
        retired_name: str,
        name_template: str,
        subtests: pytest_subtests.SubTests,
    ) -> None:
        """Check that the pool observed voting at retirement loses its seat one epoch later."""
        cluster = cluster_obj
        template = name_template
        retired_id = pool_ids[retired_name]
        assert retired_id in before.members
        retirement_epoch = before.epoch
        assert cluster.g_query.get_epoch() == retirement_epoch
        assert not cluster.g_query.get_pool_state(stake_pool_id=retired_id).pool_params

        # Pool reap changed mark at E, but the pool just voted from E's older set snapshot.
        expected = _rank_snapshot(
            snapshot=before.snapshot, stake_field="stakeMark", size=len(before.members)
        )
        assert retired_id not in expected, "Retired pool remains a mark-snapshot candidate"

        cluster.wait_for_epoch(
            epoch_no=retirement_epoch + 1, padding_seconds=leios.EPOCH_MARGIN_SEC
        )
        after = _read_committee_state(cluster_obj=cluster, pool_ids=pool_ids)
        assert after.epoch == retirement_epoch + 1
        assert after.members == expected, (after, expected)
        assert before.members - after.members == {retired_id}
        assert len(after.members - before.members) == 1
        _observe_committee_votes(
            cluster_obj=cluster,
            state=after,
            pool_ids=pool_ids,
            name_template=f"{template}_after",
            subtests=subtests,
        )

    def _check_delegation_swaps_seat(
        self,
        *,
        cluster_obj: clusterlib.ClusterLib,
        cluster_manager: cluster_management.ClusterManager,
        before: _CommitteeState,
        pool_ids: dict[str, str],
        incoming_name: str,
        delegated: delegation.DelegationOut,
        payment: clusterlib.AddressRecord,
        name_template: str,
        subtests: pytest_subtests.SubTests,
    ) -> _CommitteeState:
        """Check delegated stake activation and schedule retirement to overlap its final epoch."""
        cluster = cluster_obj
        template = name_template
        incoming = pool_ids[incoming_name]
        assert incoming not in before.members

        # Delegation was submitted in N while observing that epoch's baseline committee.
        delegation_epoch = before.epoch
        assert cluster.g_query.get_epoch() == delegation_epoch
        tx_record = dbsync_utils.check_tx(
            cluster_obj=cluster, tx_raw_output=delegated.tx_raw_output
        )
        delegation.db_check_delegation(
            pool_user=delegated.pool_user,
            db_record=tx_record,
            deleg_epoch=delegation_epoch,
            pool_id=delegated.pool_id,
        )

        cluster.wait_for_epoch(
            epoch_no=delegation_epoch + 1, padding_seconds=leios.EPOCH_MARGIN_SEC
        )
        marked = _read_committee_state(cluster_obj=cluster, pool_ids=pool_ids)
        assert marked.epoch == delegation_epoch + 1
        assert marked.members == before.members, "Delegation changed membership one epoch early"
        expected = _rank_snapshot(
            snapshot=marked.snapshot, stake_field="stakeMark", size=len(before.members)
        )
        assert expected - before.members == {incoming}, (expected, before)
        assert len(before.members - expected) == 1

        # The mark already seats the incoming pool for N+2. Retire it at N+2 so
        # pool-state removal and the still-valid set-snapshot seat can be checked together.
        retirement_epoch = delegation_epoch + 2
        cold_keys = cluster_manager.cache.addrs_data[incoming_name]["cold_key_pair"]
        cert = cluster.g_stake_pool.gen_pool_deregistration_cert(
            pool_name=f"{template}_retire",
            cold_vkey_file=cold_keys.vkey_file,
            epoch=retirement_epoch,
        )
        tx_output = cluster.g_transaction.send_tx(
            src_address=payment.address,
            tx_name=f"{template}_retire",
            tx_files=clusterlib.TxFiles(
                certificate_files=[cert],
                signing_key_files=[payment.skey_file, cold_keys.skey_file],
            ),
        )
        assert cluster.g_query.get_epoch() == retirement_epoch - 1, "Late retirement submission"
        assert cluster.g_query.get_pool_state(stake_pool_id=incoming).retiring == retirement_epoch
        dbsync_utils.check_tx(cluster_obj=cluster, tx_raw_output=tx_output)
        helpers.write_json(
            out_file=pl.Path(f"{template}_schedule.json"),
            content={
                "delegation_epoch": delegation_epoch,
                "retirement_epoch": retirement_epoch,
                "incoming_pool": incoming,
                "expected_members_at_activation": sorted(expected),
            },
        )

        cluster.wait_for_epoch(
            epoch_no=delegation_epoch + 2, padding_seconds=leios.EPOCH_MARGIN_SEC
        )
        after = _read_committee_state(cluster_obj=cluster, pool_ids=pool_ids)
        assert after.epoch == delegation_epoch + 2
        assert after.members == expected, (after, expected)
        assert not cluster.g_query.get_pool_state(stake_pool_id=incoming).pool_params
        _observe_committee_votes(
            cluster_obj=cluster,
            state=after,
            pool_ids=pool_ids,
            name_template=f"{template}_after",
            subtests=subtests,
        )
        return after

    def _check_static_ranking(
        self,
        *,
        cluster_obj: clusterlib.ClusterLib,
        pool_ids: dict[str, str],
        name_template: str,
        subtests: pytest_subtests.SubTests,
        during_observation: tp.Callable[[], None],
    ) -> _CommitteeState:
        """Check baseline ranking/voting while submitting a future-epoch delegation."""
        clusterlib_utils.wait_for_epoch_interval(
            cluster_obj=cluster_obj, start=leios.EPOCH_MARGIN_SEC, stop=-EPOCH_TAIL_SEC
        )
        state = _read_committee_state(cluster_obj=cluster_obj, pool_ids=pool_ids)
        assert len(state.members) == SMALL_COMMITTEE_SIZE
        assert state.members < set(pool_ids.values()), "No pool excluded by rank"
        assert set(pool_ids.values()) <= set(state.snapshot["pools"]), state.snapshot
        keyless = [
            name
            for name, pool_id in pool_ids.items()
            if pool_id not in state.members
            and not bls.get_registered_bls_key(cluster_obj=cluster_obj, pool_id=pool_id)
        ]
        assert not keyless, f"Pools excluded without a registered BLS key: {keyless}"
        _observe_committee_votes(
            cluster_obj=cluster_obj,
            state=state,
            pool_ids=pool_ids,
            name_template=name_template,
            subtests=subtests,
            during_observation=during_observation,
        )
        return state


@dataclasses.dataclass(frozen=True)
class _CertifiedEb:
    """An EB with test txs in it, that was certified by an RB the network adopted."""

    eb_slot: int
    eb_hash: str
    cert_slot: int
    cert_rb_hash: str
    # When the block producer adopted the certifying RB
    cert_rb_adopted_at: datetime.datetime
    tx_hashes: frozenset[str]


def _get_line_time(line: str) -> datetime.datetime:
    """Return the time a node log line was logged at."""
    m = re.match(r"\[(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d(?:\.\d+)?)Z\]", line)
    assert m, f"No timestamp found in the log line: {line}"
    return datetime.datetime.fromisoformat(m.group(1)).replace(tzinfo=datetime.UTC)


def _get_fork_switches_after(
    *, lines_per_log: dict[pl.Path, list[str]], eb: _CertifiedEb
) -> list[str]:
    """Return the fork switches that could have dropped the certifying RB of an EB.

    Those are the fork switches any of the nodes logged after the block producer adopted
    the RB. A switch whose new tip is the RB itself is left out - that is a node that had
    the rival of the RB from a slot battle, and switched to the RB.

    Args:
        lines_per_log: The EB life cycle lines found in each node log.
        eb: The certified EB.

    Returns:
        The log lines of the fork switches, prefixed with the log file name.
    """
    switches = []
    for logfile, lines in lines_per_log.items():
        for line in lines:
            if not re.search(leios.FORK_SWITCH_RE, line):
                continue
            if _get_line_time(line) <= eb.cert_rb_adopted_at:
                continue
            m = re.search(leios.NEW_TIP_RE, line)
            if m and m.group(1) == eb.cert_rb_hash:
                continue
            switches.append(f"{logfile.name}: {line}")
    return switches


def _get_eb_tx_refs(eb_txs: str) -> dict[str, int]:
    """Return the `(tx hash, tx size)` pairs listed in an `EB forged` message."""
    return {h: int(s) for h, s in re.findall(leios.EB_TX_REF_RE, eb_txs)}


@dataclasses.dataclass
class _PoolEbLines:
    """The EB life cycle as seen in the log of one pool."""

    # EB point -> test txs it holds, for the EBs the pool forged and announced
    test_ebs: dict[tuple[int, str], frozenset[str]] = dataclasses.field(default_factory=dict)
    # EB point -> (body size, transaction count), when the forge trace provides them
    forged_ebs: dict[tuple[int, str], tuple[int | None, int | None]] = dataclasses.field(
        default_factory=dict
    )
    # Slot -> hash of the RB the pool forged and adopted, and when it adopted it
    adopted: dict[int, tuple[str, datetime.datetime]] = dataclasses.field(default_factory=dict)
    # Hashes of the blocks that became the tip of the pool's chain
    tips: set[str] = dataclasses.field(default_factory=set)
    # (cert RB slot, EB slot, EB hash) of the certificates the pool put into an RB
    certs: list[tuple[int, int, str]] = dataclasses.field(default_factory=list)


def _parse_forge_loop_eb_lines(*, lines: list[str], parsed: _PoolEbLines) -> None:
    """Extract announced EB points and certificates included by the forge loop."""
    preparing_slot: int | None = None
    prepared_certs: dict[int, tuple[int, str]] = {}
    for line in lines:
        if m := re.search(leios.FORGE_LOOP_EB_RE, line):
            parsed.forged_ebs.setdefault((int(m.group(1)), m.group(2)), (None, None))
        elif m := re.search(leios.FORGE_LOOP_PREPARING_RE, line):
            preparing_slot = int(m.group(1))
            prepared_certs.pop(preparing_slot, None)
        elif (m := re.search(leios.FORGE_LOOP_CERTIFYING_RE, line)) and preparing_slot is not None:
            prepared_certs[preparing_slot] = (int(m.group(1)), m.group(2))
        elif m := re.search(leios.FORGE_LOOP_CERTIFIED_RE, line):
            slot, eb_hash = int(m.group(1)), m.group(2)
            # Preparation gives the EB point; only the resulting forge trace proves
            # an RB for this slot actually included that EB's certificate.
            point = prepared_certs.get(slot)
            if point and point[1] == eb_hash:
                parsed.certs.append((slot, *point))


def _parse_pool_eb_lines(
    *, logfile: pl.Path, lines: list[str], tx_refs: dict[str, int]
) -> tuple[_PoolEbLines, list[str]]:
    """Parse the EB life cycle lines of one pool log.

    Args:
        logfile: The pool log file the lines come from, for the reported problems.
        lines: The lines matching any of the EB life cycle regexes.
        tx_refs: The test txs, as EB tx hash -> block-format tx size.

    Returns:
        The parsed lines, and the test txs that an EB lists with a size other than the
        size of the block-format tx.
    """
    parsed = _PoolEbLines()
    problems: list[str] = []
    forged: dict[int, frozenset[str]] = {}
    announced: dict[int, str] = {}

    for line in lines:
        if m := re.search(leios.EB_FORGED_RE, line):
            eb_refs = _get_eb_tx_refs(m.group(2))
            in_eb = frozenset(eb_refs.keys() & tx_refs.keys())
            problems.extend(
                f"The test tx {h} is listed in the EB forged at slot {m.group(1)} in "
                f"'{logfile}' with size {eb_refs[h]}, expected {tx_refs[h]}."
                for h in sorted(in_eb)
                if eb_refs[h] != tx_refs[h]
            )
            if in_eb:
                forged[int(m.group(1))] = in_eb
        elif m := re.search(leios.EB_ANNOUNCED_RE, line):
            announced[int(m.group(1))] = m.group(2)
        elif m := re.search(leios.EB_CERTIFIED_RE, line):
            parsed.certs.append((int(m.group(1)), int(m.group(2)), m.group(3)))
        elif m := re.search(leios.BLOCK_ADOPTED_RE, line):
            parsed.adopted[int(m.group(1))] = (m.group(2), _get_line_time(line))
        elif m := re.search(leios.NEW_TIP_RE, line):
            parsed.tips.add(m.group(1))

    # The `EB forged` message has no EB hash, the `EB announced` message of the same slot
    # gives it
    parsed.test_ebs = {
        (slot, announced[slot]): t for slot, t in forged.items() if slot in announced
    }

    events = _read_eb_log_events(lines=lines)
    announced_points = {(e["ebSlot"], e["ebHash"]) for e in events.get("LeiosBlockAnnounced", [])}
    parsed.forged_ebs.update(
        {
            (e["slot"], e["hash"]): (e["ebSize"], e["numTxs"])
            for e in events.get("LeiosBlockForged", [])
            if (e["slot"], e["hash"]) in announced_points
        }
    )
    parsed.certs.extend(
        (e["atSlot"], e["ebSlot"], e["ebHash"]) for e in events.get("LeiosBlockCertified", [])
    )
    _parse_forge_loop_eb_lines(lines=lines, parsed=parsed)
    return parsed, problems


def _find_certified_ebs(
    *, lines_per_pool: dict[pl.Path, list[str]], tx_refs: dict[str, int]
) -> tuple[list[_CertifiedEb], list[str]]:
    """Find the certified EBs that hold any of the test txs.

    An EB counts only when every link from the tx to the chain is established:

    * a pool forged the EB with the tx in it, and announced the EB in the RB of the same
      slot. The references come from the prototype forge trace or the certifier's LeiosDB
    * a pool forged an RB with a certificate for that EB, and adopted the RB
    * another pool took that RB onto its chain, so the certificate is not just on the
      chain of the pool that forged it

    Args:
        lines_per_pool: The EB life cycle lines found in each pool log.
        tx_refs: The test txs, as EB tx hash -> block-format tx size.

    Returns:
        The certified EBs with test txs in them, and the problems found on the way - a test
        tx listed with a size other than the size of the block-format tx.
    """
    problems: list[str] = []
    parsed: dict[pl.Path, _PoolEbLines] = {}
    for logfile, lines in lines_per_pool.items():
        parsed[logfile], pool_problems = _parse_pool_eb_lines(
            logfile=logfile, lines=lines, tx_refs=tx_refs
        )
        problems.extend(pool_problems)

    test_ebs = {k: v for p in parsed.values() for k, v in p.test_ebs.items()}
    forged_ebs = {k: v for p in parsed.values() for k, v in p.forged_ebs.items()}

    certified: list[_CertifiedEb] = []
    for logfile, pool_lines in parsed.items():
        for cert_slot, eb_slot, eb_hash in pool_lines.certs:
            adopted = pool_lines.adopted.get(cert_slot)
            if not adopted:
                continue
            rb_hash, adopted_at = adopted
            if not any(rb_hash in p.tips for f, p in parsed.items() if f != logfile):
                continue
            point = (eb_slot, eb_hash)
            if point not in test_ebs and (summary := forged_ebs.get(point)):
                # The certifying pool had the EB body to forge this RB. A fork that
                # dropped the certificate may have let its volatile body be pruned.
                body_size, num_txs = summary
                eb_refs = leios.read_eb_refs(
                    db_dir=logfile.with_name(f"db-{logfile.stem}"),
                    slot=eb_slot,
                    eb_hash=eb_hash,
                    body_size=body_size,
                    num_txs=num_txs,
                )
                if eb_refs is not None:
                    matching_refs = frozenset(eb_refs.keys() & tx_refs.keys())
                    problems.extend(
                        f"The test tx {h} is listed in EB {point} read from '{logfile.stem}' "
                        f"with size {eb_refs[h]}, expected {tx_refs[h]}."
                        for h in sorted(matching_refs)
                        if eb_refs[h] != tx_refs[h]
                    )
                    test_ebs[point] = matching_refs
            in_eb = test_ebs.get(point)
            if not in_eb:
                continue
            certified.append(
                _CertifiedEb(
                    eb_slot=eb_slot,
                    eb_hash=eb_hash,
                    cert_slot=cert_slot,
                    cert_rb_hash=rb_hash,
                    cert_rb_adopted_at=adopted_at,
                    tx_hashes=in_eb,
                )
            )

    return certified, problems


def _collect_lines(
    *,
    searches: dict[pl.Path, logfiles.LogCursor],
    regex: str,
    log_errors: dict[pl.Path, str],
    lines_per_log: dict[pl.Path, list[str]],
    join_rotated_lines: bool = False,
) -> None:
    """Add the lines matching a regex that were appended since the previous search, in place.

    Args:
        searches: The search state per log file.
        regex: The regex to search for.
        log_errors: The log files that could not be searched.
        lines_per_log: The lines found so far in each log file.
        join_rotated_lines: Reassemble complete lines split by log rotation.
    """
    for logfile, lines in logfiles.search_lines_round(
        searches=searches, regex=regex, log_errors=log_errors, join_rotated_lines=join_rotated_lines
    ).items():
        lines_per_log[logfile].extend(lines)


def _get_big_metadata_file(*, name_template: str) -> pl.Path:
    """Write a tx metadata file that makes a tx almost as big as the max tx size.

    A metadata string can have at most 64 bytes, so the metadata is a list of them. 200
    strings of 64 bytes are ~13.3 kB of CBOR, which leaves room for the rest of a simple
    payment tx under the 16 kB max tx size.
    """
    metadata = {"674": {"msg": [f"{i:03d}{'x' * 61}" for i in range(200)]}}
    out_file = pl.Path(f"{name_template}_big_metadata.json")
    helpers.write_json(out_file=out_file, content=metadata)
    return out_file


class TestLeiosEbTxs:
    """Tests for the txs that get into the ledger through a certified EB."""

    # Number of txs submitted at once. With ~14 kB per tx, they need ~5 RBs of the 90 kB
    # max block body size on `leios_fast`. Each RB that cannot take the rest of them has
    # its block producer forge an EB with the rest, so there are several EBs for the
    # txs to be certified in - an EB is certified only when the next RB comes late
    # enough after the RB that announced it, which happens for about half of the EBs.
    NUM_TXS = 30
    # Max number of times to submit a new batch of txs, when none of the txs of the
    # previous batch got into a certified EB
    MAX_ROUNDS = 3
    # Max number of new blocks to wait for in one round
    ROUND_MAX_BLOCKS = 20
    # Amount of each UTxO a test tx spends
    TX_IN_AMOUNT = 5_000_000

    @allure.link(helpers.get_vcs_link())
    @pytest.mark.long
    def test_txs_in_certified_eb(
        self,
        cluster_manager: cluster_management.ClusterManager,
        cluster_leios_perf: clusterlib.ClusterLib,
    ):
        """Check that txs that don't fit into an RB reach the ledger through a certified EB.

        The test follows the EB through node traces and checks its exact transaction references.
        An EB lists its txs by the Blake2b-256 hash of the block-format tx, computed from the signed
        tx file by adding the trailing validity flag (`leios.get_eb_tx_ref`). On leios-main
        the forge traces identify the EB and its announcing RB, and the test checks the
        references in the certifying pool's LeiosDB. On the prototype the forge trace contains
        the references and the announcement gives the EB hash. A later certification trace
        identifies the RB that includes a certificate for that EB. A certifying RB carries
        no txs of its own; the ledger applies the txs of the certified EB in its place. The RB
        is checked to be adopted by its block producer and to become the tip of another pool's
        chain, so an RB that lost a slot battle cannot satisfy the check.

        Rejected oracles: the node-to-client chain sync that would serve the block
        contents has no client in the framework and no `cardano-cli` query; db-sync is
        not part of the Leios regression setup; and the statistical argument that more txs
        reached the ledger than the RBs can hold is weaker than following particular txs.

        The txs of an EB that is not certified stay in the mempool and get into a later RB
        or EB, so the test submits another batch when none of the txs of a batch was
        certified in an EB.

        * Wait for the epoch in which the voting committee becomes active, unless it is
          seated from the genesis
        * Create `NUM_TXS` UTxOs and build a tx with ~13 kB of metadata spending each one,
          so that the txs together are several times the max block body size
        * Submit all the txs at once
        * Wait until all the txs are in the ledger
        * Search the pool logs for an EB holding a test tx, that a pool certified in an RB
          that it adopted and that another pool took onto its chain
        * Repeat with a new batch of txs when no such EB was found
        * Check that the outputs of the txs in the certified EB are in the UTxO set, also
          after `securityParam` more blocks (at most `MAX_SETTLE_BLOCKS`)
        * Check that no node switched to a fork since the certifying RB was adopted, so that
          the RB is still on every chain - skip as inconclusive when one did, as the log
          doesn't say where the chains split
        """
        cluster = cluster_leios_perf
        temp_template = common.get_test_id(cluster)

        if not leios.is_committee_seated_in_genesis(cluster_obj=cluster):
            common.skip_on_long_epochs(cluster_obj=cluster, epochs=leios.VOTING_START_EPOCH)
            cluster.wait_for_epoch(epoch_no=leios.VOTING_START_EPOCH, padding_seconds=5)

        state_dir = cluster_nodes.get_cluster_env().state_dir
        pool_logs = sorted(state_dir.glob("pool*.stdout"))
        assert pool_logs, f"No pool log files found in '{state_dir}'"
        # The UTxO queries go to the node of `bft1`, so its chain matters for the fork
        # switch check too
        node_logs = [*pool_logs, state_dir / "bft1.stdout"]

        payment_rec = addrs_common.get_payment_addr(
            name_template=temp_template,
            cluster_manager=cluster_manager,
            cluster_obj=cluster,
            amount=(self.NUM_TXS * self.TX_IN_AMOUNT + 10_000_000) * self.MAX_ROUNDS,
        )
        dst_rec = clusterlib_utils.create_payment_addr_records(
            f"{temp_template}_dst", cluster_obj=cluster
        )[0]
        metadata_file = _get_big_metadata_file(name_template=temp_template)

        # A fixed fee that covers a tx of the max size, so that the fee doesn't have to be
        # calculated for each of the txs
        pparams = cluster.g_query.get_protocol_params()
        fee = pparams["txFeePerByte"] * pparams["maxTxSize"] + pparams["txFeeFixed"]

        certified: list[_CertifiedEb] = []
        txids: dict[str, str] = {}  # EB tx hash -> tx id
        # A test tx listed in an EB with a size other than its expected block-format size
        size_problems: list[str] = []
        # Log files that could not be searched. They explain a missing certified EB, so they
        # are reported only together with one.
        search_problems: list[str] = []
        for round_no in range(1, self.MAX_ROUNDS + 1):
            round_template = f"{temp_template}_r{round_no}"

            # Create the UTxOs for the txs to spend
            fanout_output = cluster.g_transaction.send_tx(
                src_address=payment_rec.address,
                tx_name=f"{round_template}_fanout",
                txouts=[clusterlib.TxOut(address=payment_rec.address, amount=self.TX_IN_AMOUNT)]
                * self.NUM_TXS,
                tx_files=clusterlib.TxFiles(signing_key_files=[payment_rec.skey_file]),
                # Keep the outputs to the same address apart, one for each tx
                join_txouts=False,
            )
            # The change output can have the same amount by chance, it doesn't matter
            # which of the outputs are used
            fanout_utxos = [
                u
                for u in cluster.g_query.get_utxo(tx_raw_output=fanout_output)
                if u.address == payment_rec.address and u.amount == self.TX_IN_AMOUNT
            ][: self.NUM_TXS]
            assert len(fanout_utxos) == self.NUM_TXS, (
                f"Expected {self.NUM_TXS} UTxOs from the fan-out tx, got {len(fanout_utxos)}"
            )

            # Build all the txs before submitting any of them, so that they are submitted
            # together and pile up in the mempool
            tx_refs: dict[str, int] = {}
            tx_files: list[pl.Path] = []
            for i, utxo in enumerate(fanout_utxos):
                tx_name = f"{round_template}_tx{i}"
                tx_raw = cluster.g_transaction.build_raw_tx(
                    src_address=payment_rec.address,
                    tx_name=tx_name,
                    txins=[utxo],
                    txouts=[clusterlib.TxOut(address=dst_rec.address, amount=utxo.amount - fee)],
                    tx_files=clusterlib.TxFiles(metadata_json_files=[metadata_file]),
                    fee=fee,
                )
                tx_file = cluster.g_transaction.sign_tx(
                    tx_body_file=tx_raw.out_file,
                    signing_key_files=[payment_rec.skey_file],
                    tx_name=tx_name,
                )
                tx_hash, tx_size = leios.get_eb_tx_ref(tx_file=tx_file)
                tx_refs[tx_hash] = tx_size
                txids[tx_hash] = cluster.g_transaction.get_txid(tx_file=tx_file)
                tx_files.append(tx_file)

            searches = logfiles.init_searches(node_logs)
            log_errors: dict[pl.Path, str] = {}
            lines_per_log: dict[pl.Path, list[str]] = {p: [] for p in node_logs}

            for tx_file in tx_files:
                cluster.g_transaction.submit_tx_bare(tx_file=tx_file)

            round_txins = [f"{txids[h]}#0" for h in tx_refs]
            for __ in range(self.ROUND_MAX_BLOCKS // WAIT_BLOCKS_STEP):
                cluster.wait_for_new_block(new_blocks=WAIT_BLOCKS_STEP)
                _collect_lines(
                    searches=searches,
                    regex=EB_LIFECYCLE_RE,
                    log_errors=log_errors,
                    lines_per_log=lines_per_log,
                    join_rotated_lines=True,
                )

                if len(cluster.g_query.get_utxo(txin=round_txins)) == len(round_txins):
                    break
            else:
                pytest.fail(
                    f"Not all of the {self.NUM_TXS} txs of round {round_no} got into the "
                    f"ledger within {self.ROUND_MAX_BLOCKS} blocks."
                )

            # The lines of the RB that brought the last txs can be logged after the search
            # above - by the pool that forged it, and later still by the pools that took it
            # onto their chain. One more block gives them time to show up.
            cluster.wait_for_new_block(new_blocks=1)
            _collect_lines(
                searches=searches,
                regex=EB_LIFECYCLE_RE,
                log_errors=log_errors,
                lines_per_log=lines_per_log,
                join_rotated_lines=True,
            )

            certified, round_problems = _find_certified_ebs(
                lines_per_pool={p: lines_per_log[p] for p in pool_logs}, tx_refs=tx_refs
            )
            size_problems.extend(round_problems)
            search_problems.extend(log_errors.values())
            if certified:
                break
            LOGGER.info(f"No tx of round {round_no} got into a certified EB, trying again.")

        assert certified, "\n".join(
            [
                f"None of the test txs got into a certified EB in {self.MAX_ROUNDS} rounds.",
                *size_problems,
                *search_problems,
            ]
        )
        LOGGER.info(f"Test txs in certified EBs: {certified}")

        # The EB must list the expected size of the submitted tx in block format,
        # including the trailing validity flag absent from the signed file
        assert not size_problems, "\n".join(size_problems)

        def _check_utxos() -> None:
            eb_txins = [f"{txids[h]}#0" for eb in certified for h in eb.tx_hashes]
            eb_utxos = cluster.g_query.get_utxo(txin=eb_txins)
            found_txins = {f"{u.utxo_hash}#{u.utxo_ix}" for u in eb_utxos}
            missing = sorted(set(eb_txins) - found_txins)
            assert not missing, f"Outputs of txs from certified EBs not in the UTxO: {missing}"
            wrong = [
                u
                for u in eb_utxos
                if u.address != dst_rec.address or u.amount != self.TX_IN_AMOUNT - fee
            ]
            assert not wrong, f"Unexpected outputs of txs from certified EBs: {wrong}"

        _check_utxos()

        # The certifying RB could still be rolled back until it is `securityParam` blocks
        # deep. The txs would then come back from the mempool in a later RB with the same
        # outputs, so the UTxO set alone cannot tell, but a node drops a block from its
        # chain only by switching to a fork. The wait is capped, so with a big
        # `securityParam` the RB is only unlikely to be rolled back, not immutable.
        cluster.wait_for_new_block(
            new_blocks=min(cluster.genesis["securityParam"] + 1, MAX_SETTLE_BLOCKS)
        )
        _check_utxos()
        _collect_lines(
            searches=searches,
            regex=EB_LIFECYCLE_RE,
            log_errors=log_errors,
            lines_per_log=lines_per_log,
            join_rotated_lines=True,
        )
        # A fork switch can be relevant to more than one of the EBs, list it once
        fork_switches = list(
            dict.fromkeys(
                s
                for eb in certified
                for s in _get_fork_switches_after(lines_per_log=lines_per_log, eb=eb)
            )
        )
        # A log that could not be searched may hide a fork switch
        if fork_switches or log_errors:
            pytest.skip(
                "; ".join(
                    [
                        (
                            "Cannot tell whether the certifying RB is still on every chain - "
                            "a node switched to a fork after the RB was adopted, and the log "
                            "doesn't say where the chains split, or a log could not be "
                            "searched - so the EB path of the txs is inconclusive"
                        ),
                        *fork_switches,
                        *log_errors.values(),
                    ]
                )
            )


class TestLeiosQuorum:
    """Tests for a Leios committee that loses and regains its quorum."""

    @allure.link(helpers.get_vcs_link())
    @pytest.mark.xdist_split(markers.XdSplits.heavy)
    @pytest.mark.long
    def test_quorum_loss_and_recovery(
        self,
        cluster_leios_lock: clusterlib.ClusterLib,
        cluster_manager: cluster_management.ClusterManager,
    ):
        """Check that the chain stays live without a quorum, and certifies again after.

        * Wait for the epoch in which the voting committee becomes active
        * Check that stopping one pool takes the committee below the quorum - the seats
          of the remaining pools weigh less than `leiosQuorumStakeThreshold`
        * Search the pool logs until a certificate is assembled, so that the cluster is
          known to certify EBs before the stop
        * Stop the pool node, and wait for the votes and certificates of the EBs that
          were announced before the stop to settle
        * Record the current end of the logs of the running pools
        * Submit payment Txs and check that their outputs are in the UTxO
        * Search the logs of the running pools for the rest of the window
        * Check that the running pools assembled no certificate and no block certified
          an EB, while they did see EBs to vote on - skip as inconclusive when they saw
          none, or when a log could not be searched
        * Check that the running pools kept forging blocks
        * Start the pool node again
        * Check that a certificate is assembled again within a bounded time
        """
        cluster = cluster_leios_lock
        # Waits for up to `leios.VOTING_START_EPOCH` epochs, and then for ~25 min of log
        # searches and block waits, which is up to 2 epochs on `leios_fast`
        common.skip_on_long_epochs(cluster_obj=cluster, epochs=leios.VOTING_START_EPOCH + 2)
        temp_template = common.get_test_id(cluster)

        state_dir = cluster_nodes.get_cluster_env().state_dir
        stopped_node = QUORUM_STOPPED_POOL.replace("node-", "")
        pool_logs = {
            pool_name: state_dir / f"{pool_name.replace('node-', '')}.stdout"
            for pool_name in cluster_management.Resources.ALL_POOLS
        }
        missing_logs = sorted(str(f) for f in pool_logs.values() if not f.exists())
        assert not missing_logs, f"Pool log files not found: {', '.join(missing_logs)}"
        running_logs = [f for n, f in pool_logs.items() if n != QUORUM_STOPPED_POOL]

        # A pool registered by a transaction is on no committee until this epoch. The
        # wait is a no-op when the pools come with their BLS key straight from the
        # genesis, which is the setup this test normally runs on.
        if not leios.is_committee_seated_in_genesis(cluster_obj=cluster):
            cluster.wait_for_epoch(epoch_no=leios.VOTING_START_EPOCH, padding_seconds=5)

        # The quorum is read from the current protocol parameters, and the seat weights
        # from the committee of the current epoch. Neither changes at an epoch boundary
        # unless the pools or their stake change, which the cluster lock rules out.
        quorum = helpers.get_rational_pparam(
            cluster.g_query.get_protocol_params()["leiosQuorumStakeThreshold"]
        )
        stopped_pool_id = helpers.get_pool_id_hex(
            delegation.get_pool_id(
                cluster_obj=cluster,
                addrs_data=cluster_manager.cache.addrs_data,
                pool_name=QUORUM_STOPPED_POOL,
            )
        )
        left_share, committee_epoch = _get_voting_share_without(
            cluster_obj=cluster, pool_id=stopped_pool_id
        )
        if left_share >= quorum:
            pytest.skip(
                f"Without '{QUORUM_STOPPED_POOL}', the Leios committee of epoch "
                f"{committee_epoch} still holds {float(left_share):.3f} of the stake, which "
                f"reaches the quorum {float(quorum):.3f}, so stopping it cannot lose the quorum"
            )

        # Make sure the cluster does certify EBs, otherwise the absence of certificates
        # while the pool is stopped would say nothing
        baseline_searches = logfiles.init_searches(pool_logs.values())
        baseline_problems = logfiles.search_logs_until(
            search_step_sec=leios.SEARCH_STEP_SEC,
            searches=baseline_searches,
            regexes=[leios.MSG_CERTIFIED],
            deadline=time.monotonic() + leios.MAX_SEARCH_SEC,
            stop_on=[leios.MSG_CERTIFIED],
        )
        if not any(leios.MSG_CERTIFIED in s.found for s in baseline_searches.values()):
            pytest.skip(
                "; ".join(
                    [
                        (
                            "No pool assembled a Leios certificate before the pool node was "
                            "stopped, so the absence of certificates without the quorum "
                            "would be inconclusive"
                        ),
                        *baseline_problems,
                    ]
                )
            )

        payment_addrs = addrs_common.get_payment_addrs(
            name_template=temp_template,
            cluster_manager=cluster_manager,
            cluster_obj=cluster,
            num=2,
            fund_idx=[0],
            caching_key=helpers.get_current_line_str(),
        )

        # Stopping a node drops the connections the other nodes have to it
        log_errors.add_ignore_rule(
            files_glob="*.stdout",
            regex="MuxBearerClosed",
            ignore_file_id=cluster_manager.worker_id,
        )

        node_stopped = False
        with cluster_manager.respin_on_failure():
            try:
                cluster_nodes.stop_nodes([stopped_node])
                node_stopped = True

                # A certificate for an EB announced before the stop can still be
                # assembled from votes cast before the stop, and it can be included in
                # the very next block, wherever that one falls. Only the EBs announced
                # after that block depend on the votes of the running pools alone.
                cluster.wait_for_new_block(new_blocks=2)
                time.sleep(QUORUM_VOTE_SETTLE_SEC)

                outage_searches = logfiles.init_searches(running_logs)
                outage_deadline = time.monotonic() + leios.MAX_SEARCH_SEC
                outage_start_block = cluster.g_query.get_block_no()

                # No EB can be certified without the quorum, so the Txs can make it to
                # the chain only in a ranking block
                dst_address = payment_addrs[1].address
                tx_outputs = [
                    cluster.g_transaction.send_tx(
                        src_address=payment_addrs[0].address,
                        tx_name=f"{temp_template}_outage_{i}",
                        txouts=[clusterlib.TxOut(address=dst_address, amount=2_000_000)],
                        tx_files=clusterlib.TxFiles(signing_key_files=[payment_addrs[0].skey_file]),
                    )
                    for i in range(QUORUM_OUTAGE_TXS)
                ]
                missing_txs = [
                    cluster.g_transaction.get_txid(tx_body_file=t.out_file)
                    for t in tx_outputs
                    if not clusterlib.filter_utxos(
                        utxos=cluster.g_query.get_utxo(tx_raw_output=t), address=dst_address
                    )
                ]

                outage_problems = logfiles.search_logs_until(
                    search_step_sec=leios.SEARCH_STEP_SEC,
                    searches=outage_searches,
                    regexes=[
                        leios.MSG_CERTIFIED,
                        leios.MSG_BLOCK_CERTIFIED,
                        leios.MSG_VOTED,
                        leios.MSG_ANNOUNCEMENT_ACCEPTED,
                    ],
                    deadline=outage_deadline,
                )
                outage_blocks = cluster.g_query.get_block_no() - outage_start_block
                outage_found = {p: s.found for p, s in outage_searches.items()}

                errors = _get_outage_errors(
                    found_per_pool=outage_found,
                    missing_txs=missing_txs,
                    outage_blocks=outage_blocks,
                    left_share=left_share,
                    quorum=quorum,
                )
                if errors:
                    errors.extend(outage_problems)
                assert not errors, "\n".join(errors)

                # Without an EB to vote on there is nothing to certify, and a log that
                # could not be searched may hide a certificate. Either way the absence of
                # certificates says nothing.
                eb_seen = any(
                    found & {leios.MSG_VOTED, leios.MSG_ANNOUNCEMENT_ACCEPTED}
                    for found in outage_found.values()
                )
                if not eb_seen or outage_problems:
                    # The skip makes `respin_on_failure` ask for a respin. The pool node
                    # gets started again, but nothing shows the committee certifies again.
                    pytest.skip(
                        "; ".join(
                            [
                                (
                                    "No running pool voted on or accepted an EB announcement "
                                    "while the quorum was lost, or a log could not be "
                                    "searched, so the absence of certificates is inconclusive"
                                ),
                                *outage_problems,
                            ]
                        )
                    )

                # Search from right before the start, so that a certificate assembled
                # as soon as the node is back is not missed
                recovery_searches = logfiles.init_searches(pool_logs.values())
                cluster_nodes.start_nodes([stopped_node])
                node_stopped = False

                recovery_problems = logfiles.search_logs_until(
                    search_step_sec=leios.SEARCH_STEP_SEC,
                    searches=recovery_searches,
                    regexes=[
                        leios.MSG_CERTIFIED,
                        leios.MSG_VOTED,
                        leios.MSG_ANNOUNCEMENT_ACCEPTED,
                    ],
                    deadline=time.monotonic() + QUORUM_RECOVERY_SEARCH_SEC,
                    stop_on=[leios.MSG_CERTIFIED],
                )
            finally:
                # Never hand the instance over with a stopped pool node
                if node_stopped:
                    cluster_nodes.start_nodes([stopped_node])

            # Still within the respin context - a committee that doesn't certify again
            # leaves the instance in a state the next test cannot rely on.
            recovery_found = {m for s in recovery_searches.values() for m in s.found}
            if leios.MSG_CERTIFIED in recovery_found:
                return

            if recovery_found & {leios.MSG_VOTED, leios.MSG_ANNOUNCEMENT_ACCEPTED}:
                error = (
                    "No pool assembled a Leios certificate within "
                    f"{QUORUM_RECOVERY_SEARCH_SEC} sec after the pool '{QUORUM_STOPPED_POOL}' "
                    "was started again, although the pools saw EBs to vote on."
                )
                raise AssertionError("\n".join([error, *recovery_problems]))

            pytest.skip(
                "; ".join(
                    [
                        (
                            "No pool voted on or accepted an EB announcement after the pool "
                            f"'{QUORUM_STOPPED_POOL}' was started again, so the absence of "
                            "certificates is inconclusive"
                        ),
                        *recovery_problems,
                    ]
                )
            )
