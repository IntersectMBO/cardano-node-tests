"""Leios committee queries, trace messages, and endorser block storage helpers.

Tests search new trace messages for endorser block (EB) activity and read transaction
references from LeiosDB when the forge trace omits them. EB activity requires the
Dijkstra era and enough transaction load to fill the mempool.

Committee queries vary between feature branches. Keep their temporary compatibility
handling here, without adding the experimental query to clusterlib.
"""

import contextlib
import ctypes
import ctypes.util
import functools
import hashlib
import json
import pathlib as pl
import re
import shutil
import sqlite3
import time
import typing as tp

import cbor2
import pytest
from cardano_clusterlib import clusterlib

from cardano_node_tests.tests.tests_dijkstra import bls
from cardano_node_tests.utils import configuration
from cardano_node_tests.utils import helpers
from cardano_node_tests.utils import logfiles
from cardano_node_tests.utils.versions import VERSIONS

# Why the Leios tests cannot run, empty when they can. The Tx load generator is needed
# because an EB is forged from the mempool backlog that doesn't fit into a Praos block.
SKIP_REASON = ""
if VERSIONS.cluster_era < VERSIONS.DIJKSTRA_FIRST:
    SKIP_REASON = "Leios endorser blocks are available only in Dijkstra+ eras"
elif not (configuration.ENABLE_TX_FIREHOSE or configuration.ENABLE_TX_CENTRIFUGE):
    SKIP_REASON = (
        "needs a Tx load generator: neither `ENABLE_TX_FIREHOSE` nor `ENABLE_TX_CENTRIFUGE` is set"
    )

# EB messages that a node can report only once the Leios voting committee is active.
# They belong to more than one of the groups below, so they are named here.
# The current voter traces successful validation rather than announcement acceptance.
MSG_ANNOUNCEMENT_ACCEPTED = (
    r"(?:Leios\.Voting\.EbValidated\].*Validated endorser block |"
    r'"ns"\s*:\s*"Leios\.Voting\.EbValidated"|'
    r"Consensus\.LeiosKernel\.AnnouncementAccepted\].*EB announcement accepted from)"
)
MSG_VOTE_ACQUIRED = (
    r"(?:Leios\.VoteState\.VoteAdded\].*Added the vote of seat |"
    r'"ns"\s*:\s*"Leios\.VoteState\.VoteAdded"|'
    r"Consensus\.LeiosKernel\.VoteAcquired\].*Leios vote acquired)"
)
MSG_VOTED = (
    r"(?:Leios\.Voting\.Voted\].*Voted for endorser block |"
    r'"ns"\s*:\s*"Leios\.Voting\.Voted"|'
    r"Consensus\.LeiosKernel\.Voted\].*Leios voted, weight=)"
)
MSG_CERTIFIED = (
    r"(?:Leios\.VoteState\.Certified\].*Certified the announcement of |"
    r'"ns"\s*:\s*"Leios\.VoteState\.Certified"|'
    r"Consensus\.LeiosKernel\.Certified\].*Leios cert assembled for RB)"
)
MSG_BLOCK_CERTIFIED = (
    r"(?:Forge\.Loop\.ForgedBlock\].*Forged block in slot \d+ that certifies endorser block |"
    r'"ns"\s*:\s*"Forge\.Loop\.ForgedBlock".*"certifiedEndorserBlock"\s*:\s*"|'
    r"Consensus\.LeiosKernel\.BlockCertified\].*EB certified at slot)"
)
MSG_CERTIFIED_AND_ANNOUNCED = (
    r"Consensus\.LeiosKernel\.CertifiedAndAnnounced\].*RB certified an EB and announced a new one"
)


def _not_voted_msg(reason: str) -> str:
    """Match a particular vote refusal in either trace format."""
    return (
        rf"(?:Leios\.Voting\.NotVoted\].*Did not vote for endorser block .*: {reason}\b|"
        rf'"ns"\s*:\s*"Leios\.Voting\.NotVoted".*"reason"\s*:\s*"{reason}"|'
        rf"Consensus\.LeiosKernel\.NotVoted\].*Leios not voted for .*: {reason}\b)"
    )


# EB messages that every block producing node takes part in. Every pool sees every EB
# announcement and every vote, and votes on and downloads the EBs forged by the other
# pools. The peer side messages need an EB forged by another pool, so they would be
# missing on a pool that forged every EB in the search window. A 40 block window holds
# ~17 EBs at the 0.42 EB per RB measured on `leios_fast`, so with 3 pools of equal stake
# the chance of that is 3 * (1/3)^17 = 2.3e-8.
EB_MSGS_ALL_POOLS = (
    r"Consensus\.LeiosPeer\.Announcement\].*EB announcement from peer",
    MSG_ANNOUNCEMENT_ACCEPTED,
    r"Consensus\.LeiosKernel\.BlockAcquired\].*EB body acquired:",
    r"Consensus\.LeiosKernel\.BlockTxsAcquired\].*EB txs acquired:",
    MSG_VOTE_ACQUIRED,
    MSG_VOTED,
    MSG_CERTIFIED,
)

# EB messages reported only by the pool that won the EB election, so they are expected
# in the log of at least one pool, not in the log of every pool.
EB_MSGS_ANY_POOL = (
    r"Consensus\.LeiosKernel\.BlockForged\].*EB forged at slot",
    r"Consensus\.LeiosKernel\.BlockAnnounced\].*EB announced:",
    r"Consensus\.LeiosKernel\.BlockStored\].*EB stored at slot",
    MSG_BLOCK_CERTIFIED,
    MSG_CERTIFIED_AND_ANNOUNCED,
)

# EB messages that prove the voting committee is active - a vote was cast, received or
# turned into a certificate.
VOTING_MSGS = (
    MSG_VOTE_ACQUIRED,
    MSG_VOTED,
    MSG_CERTIFIED,
    MSG_BLOCK_CERTIFIED,
    MSG_CERTIFIED_AND_ANNOUNCED,
)

# The pool is not a member of the voting committee for the EB.
NOT_ON_COMMITTEE_MSG = _not_voted_msg("NotOnCommittee")

# Reported by a pool that declined to vote because none of the BLS signing keys the node
# was started with matches a seat of the current committee. That is what a producer runs
# into when its registered key was rotated but the node still holds only the old one, or
# when it holds only a key that is not seated yet. The node has more than one way to say
# it, so either message counts as evidence.
NOT_VOTED_KEY_MSGS = (
    _not_voted_msg("SignerNotInCommittee"),
    _not_voted_msg("SignerHasNoKey"),
)

# Every reason a pool can report for being unable to vote on an EB announcement it
# received - the pool is off the committee, or the key its node holds matches no seat.
# They are not interchangeable: a pool the committee has no room for reports
# `NotOnCommittee`, and only a pool that does hold a seat gets one of the key messages.
# Grouped for a check that has to notice a pool declining without caring which of these
# it was, e.g. because any of them is wrong in the situation being checked.
NOT_VOTED_MSGS = (NOT_ON_COMMITTEE_MSG, *NOT_VOTED_KEY_MSGS)

# Regexes that capture the details of the EB life cycle, for tests that follow a particular
# EB rather than just look for activity. An EB is identified by its point - the slot of the
# RB that announced it, and the hash of the EB body.
#
# The EB forged by the block producer, with the slot of the announcing RB and the list of
# the endorsed txs as `(tx hash, tx size)` pairs. The tx hash is not the tx id, see
# `get_eb_tx_ref`.
EB_FORGED_RE = (
    r"Consensus\.LeiosKernel\.BlockForged\].*EB forged at slot SlotNo (\d+): "
    r"MkLeiosEb \{leiosEbTxs = \[(.*)\]\}"
)
# A single `(tx hash, tx size)` pair from the list of the endorsed txs
EB_TX_REF_RE = r"\(([0-9a-f]{64}),(\d+)\)"
# The point of the EB the block producer announced in the RB it forged
EB_ANNOUNCED_RE = (
    r"Consensus\.LeiosKernel\.BlockAnnounced\].*EB announced: \((\d+), ([0-9a-f]{64})\)"
)
# The slot of the RB being forged with a certificate for an EB, and the point of that EB
EB_CERTIFIED_RE = (
    r"Consensus\.LeiosKernel\.BlockCertified\].*EB certified at slot SlotNo (\d+): "
    r"\((\d+), ([0-9a-f]{64})\)"
)
# The forge-loop trace API identifies an EB by hash, with the references in LeiosDB.
FORGE_LOOP_EB_NAMESPACE = "Forge.Loop.ForgedEndorserBlock"
# The forge namespace also exists on builds that still use the Leios kernel tracers.
VOTE_STATE_CERTIFIED_NAMESPACE = "Leios.VoteState.Certified"
FORGE_LOOP_EB_RE = (
    r"Forge\.Loop\.ForgedEndorserBlock\].*Forged endorser block in slot (\d+): "
    r"([0-9a-f]{64}) on top of ([0-9a-f]{64})"
)
FORGE_LOOP_PREPARING_RE = r"Forge\.Loop\.StartPreparing\].*Preparing the block for slot (\d+) on "
FORGE_LOOP_CERTIFYING_RE = (
    r"Forge\.Loop\.(?:Certifying|EndorserBlockCutShort)\].*Certifying the endorser block "
    r"\((\d+), ([0-9a-f]{64})\)"
)
FORGE_LOOP_CERTIFIED_RE = (
    r"Forge\.Loop\.ForgedBlock\].*Forged block in slot (\d+) that certifies endorser block "
    r"([0-9a-f]{64})\b"
)
EB_BODY_ACQUIRED_RE = (
    r"(?:Consensus\.LeiosKernel\.BlockAcquired\].*EB body acquired: |"
    r"LeiosFetch\.Client\.BlockAcquired\].*Acquired endorser block )"
)
EB_TXS_ACQUIRED_RE = (
    r"(?:Consensus\.LeiosKernel\.BlockTxsAcquired\].*EB txs acquired: |"
    r"LeiosFetch\.Client\.BlockTxsAcquired\].*Acquired the transactions of endorser block )"
)
# A block forged by the node that the node also adopted, with its slot and hash
BLOCK_ADOPTED_RE = (
    r"Forge\.Loop\.AdoptedBlock\].*Adopted block forged in slot (\d+): ([0-9a-f]{64})"
)
# A switch of the node's chain to a fork. It is the only way for a block to leave the
# chain of a node, and the message names only the new tip, not where the chains split.
FORK_SWITCH_RE = r"ChainDB\.AddBlockEvent\.SwitchedToAFork\]"
# A new tip of the node's chain, with its hash and slot
NEW_TIP_RE = (
    r"ChainDB\.AddBlockEvent\.(?:AddedToCurrentChain|SwitchedToAFork)\].*"
    r"new tip: ([0-9a-f]{64}) at slot (\d+)"
)

_NOT_VOTED_MSGS_SET = frozenset(NOT_VOTED_MSGS)
_NOT_VOTED_KEY_MSGS_SET = frozenset(NOT_VOTED_KEY_MSGS)
VOTE_OUTCOME_MSGS = frozenset(
    (
        MSG_VOTED,
        MSG_ANNOUNCEMENT_ACCEPTED,
        MSG_CERTIFIED,
        *NOT_VOTED_MSGS,
    )
)
# What makes the absence of votes of a pool mean something: either the pool said it
# declined to vote, or it accepted an EB announcement it then didn't answer with a vote.
_NO_VOTE_EVIDENCE_MSGS_SET = _NOT_VOTED_MSGS_SET | {MSG_ANNOUNCEMENT_ACCEPTED}

# The first epoch in which a pool registered by a transaction can be a member of the
# Leios voting committee. The committee is drawn from a stake distribution snapshot
# that is empty for the whole lifetime of a freshly started cluster instance until this
# epoch, so up to then every pool answers every EB announcement with `NotOnCommittee`
# and no EB can be voted on or certified. It doesn't apply to a testnet whose pools
# come with their BLS key straight from the genesis, see `is_committee_seated_in_genesis`.
VOTING_START_EPOCH = 3

# Some leios-committee responses use an all-zero pool ID for unidentified seats.
_UNKNOWN_SEAT_POOL_ID = "0" * 56

# Number of seconds between two searches of the logs while waiting for messages.
SEARCH_STEP_SEC = 30

# Max number of seconds to spend searching the logs for a group of messages. EBs come in
# bursts, with gaps of up to ~250 sec between them on `leios_fast`, so 360 sec is one
# full gap plus slack - long enough for at least one burst to normally land in the
# window.
MAX_SEARCH_SEC = 360

# Number of seconds to keep between the end of a searched log window and the end of the
# epoch it runs in, so that a message logged in the next epoch cannot land in the
# searched part of the log.
EPOCH_MARGIN_SEC = 60

# Shortest search window that can still be conclusive. A window that has to fit into the
# rest of an epoch can come out shorter than `MAX_SEARCH_SEC`, and below this it holds
# too few EB bursts for the absence of a message to mean anything.
MIN_SEARCH_SEC = 120

# Min interval between two blocks for the cluster to be usable for the Leios tests. An
# EB is forged from exactly the mempool backlog that doesn't fit into a Praos block, so
# no backlog means no EB, no announcement, no votes and no certificate. The block
# production rate is what drains the mempool, so it must be slow enough for a backlog to
# build up. The `leios_fast` testnet variant produces a block every 20 seconds
# (`activeSlotsCoeff` 0.05, `slotLength` 1) and gets EBs, while the 10x faster block
# rate of the `local_fast` variant (and its 4x shorter epoch) drains the mempool.
MIN_BLOCK_INTERVAL_SEC = 10


def skip_unsupported_committee(reason: str) -> tp.NoReturn:
    """Skip a committee check that the available query schemas cannot support.

    Feature branches report different committee schemas under the same version. The
    raw query's missing details are covered separately by the ledger issue 6245 test.

    Args:
        reason: The committee capability that the current CLI cannot report.
    """
    pytest.skip(reason)


@functools.cache
def _get_blst() -> ctypes.CDLL:
    """Load libblst for the temporary decoding of committee debug keys.

    Nix keeps the CLI's shared libraries outside the system library search path, so
    fall back to the libblst path reported by the CLI's dynamic linker dependencies.
    """
    library = ctypes.util.find_library("blst")
    if not library:
        cli_path = shutil.which("cardano-cli")
        assert cli_path, "Cannot locate cardano-cli to find its libblst dependency"
        dependencies = helpers.run_command(["ldd", cli_path], ignore_fail=True).decode("utf-8")
        match = re.search(r"(?m)^\s*libblst\.so\S*\s+=>\s+(/\S+)", dependencies)
        if match:
            library = match[1]
    if not library:
        skip_unsupported_committee(
            "Cannot find libblst to decode the leios-committee query's debug voting keys."
        )

    blst = ctypes.CDLL(library)
    blst.blst_p2_in_g2.argtypes = [ctypes.c_void_p]
    blst.blst_p2_in_g2.restype = ctypes.c_bool
    blst.blst_p2_compress.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    blst.blst_p2_compress.restype = None
    return blst


def _get_seat_vkey_hex(seat_vkey: str | None) -> str | None:
    """Return public key hex in the encoding used by the pool's key state.

    Queries can return 96-byte compressed hex, 192-byte uncompressed hex, or null.
    Older queries quote the native 288-byte blst_p2 structure. Validate its size and
    subgroup before compressing it to match the older pool key encoding.
    """
    if seat_vkey is None or seat_vkey == "Nothing":
        return None
    if re.fullmatch(r"(?:[0-9a-f]{192}|[0-9a-f]{384})", seat_vkey):
        return seat_vkey
    match = re.fullmatch(r'Just \(VerKeyBLS12381 "([0-9a-f]+)"\)', seat_vkey)
    assert match, f"Unexpected Leios seat voting key: {seat_vkey}"
    raw = bytes.fromhex(match[1])
    assert len(raw) == 288, f"Unexpected Leios seat voting key size: {len(raw)}"

    # Use an aligned buffer for blst's native 64-bit limbs.
    point = (ctypes.c_uint64 * 36).from_buffer_copy(raw)
    blst = _get_blst()
    assert blst.blst_p2_in_g2(point), f"Invalid Leios seat voting key: {seat_vkey}"
    compressed = ctypes.create_string_buffer(96)
    blst.blst_p2_compress(compressed, point)
    return compressed.raw.hex()


def _get_seat_weight_and_vkey(seat: dict) -> tuple[dict, str | None]:
    """Read the exact stake weight and voting key from either seat format."""
    if "vKey" in seat:
        return seat["weight"], _get_seat_vkey_hex(seat["vKey"])
    weight = seat["seatWeightRational"] if "seatWeightRational" in seat else seat["seatWeight"]
    return weight, _get_seat_vkey_hex(seat["seatVKey"])


def _resolve_committee_pools(
    *, cluster_obj: clusterlib.ClusterLib, committee: list[dict]
) -> list[dict]:
    """Resolve each seat against the set snapshot at the same position.

    Use the set snapshot that seated the current committee, not current pool state:
    after rotation a pool can already have a newer key than its committee seat.
    The list positions are ledger seat numbers, so any real pool ID must match the
    pool ranked at that position. A seat without a voting key keeps its pool's stored
    key state, if any.
    """
    ledger_state = cluster_obj.g_query.get_ledger_state()
    set_snapshot = ledger_state["stateBefore"]["esSnapshots"]["pstakeSet"]
    snapshot_committee = set_snapshot["leiosCommittee"]
    assert len(committee) == len(snapshot_committee), (
        "The current Leios committee changed between the committee and ledger-state queries"
    )
    pools = set_snapshot["snapShot"]["stakePoolsSnapShot"]
    # The ledger seats the highest-stake pools first, breaking ties by pool ID.
    ranked_pools = sorted(pools, key=lambda pool_id: (-pools[pool_id]["stake"], pool_id))
    assert len(committee) <= len(ranked_pools), "More Leios seats than pools in the set snapshot"

    resolved: list[dict] = []
    for seat, snapshot_seat, pool_id in zip(
        committee, snapshot_committee, ranked_pools[: len(committee)], strict=True
    ):
        reported_pool_id = seat.get("poolId")
        assert reported_pool_id in (None, _UNKNOWN_SEAT_POOL_ID, pool_id), (
            f"Leios seat reports pool {reported_pool_id}, expected {pool_id} at this position"
        )
        pool = pools[pool_id]
        weight, public_key = _get_seat_weight_and_vkey(seat)
        assert (weight, public_key) == _get_seat_weight_and_vkey(snapshot_seat), (
            f"Leios seat for pool {pool_id} differs between the committee and ledger-state queries"
        )
        assert weight == pool["stakeRatio"], (
            f"Leios seat weight {weight} does not match pool {pool_id}'s set snapshot "
            f"stake ratio {pool['stakeRatio']}"
        )

        key_state = pool.get("blsKey")
        voting = public_key is not None
        if voting:
            assert public_key == bls.get_bls_pub_key(bls_key_state=key_state), (
                f"Leios seat voting key does not match pool {pool_id}'s set snapshot key"
            )
        resolved.append({"key": key_state, "voting": voting, **seat, "poolId": pool_id})
    return resolved


def get_committee(
    *,
    cluster_obj: clusterlib.ClusterLib,
    snapshot: dict | None = None,
    required_fields: tuple[str, ...] = (),
) -> list[dict]:
    """Read the current Leios committee, resolving seats when needed.

    Prefer the old stake-snapshot schema when present. Otherwise inspect query help
    before using the experimental leios-committee command. Resolve its seats against
    the set stake distribution when pool identities or required key and voting
    details are missing, decoding debug keys when necessary.

    Missing capabilities skip the affected check. The raw query's missing details are
    covered separately by the ledger issue 6245 test, without using this workaround.
    An advertised command failing, or malformed JSON, is always a failure.

    Args:
        cluster_obj: An instance of `clusterlib.ClusterLib`.
        snapshot: An already queried stake snapshot, to keep legacy committee and stake
            data in one query. Query all pools when omitted.
        required_fields: Seat fields needed by the caller, e.g. `poolId`, `key`, `voting`.
            An empty legacy committee retains its known schema. An empty experimental
            committee cannot establish support for these fields.

    Returns:
        The current committee seats, retaining the original fields and adding resolved
        `poolId`, `key` and `voting` fields when the temporary workaround is needed.
    """
    if snapshot is None:
        snapshot = cluster_obj.g_query.get_stake_snapshot(all_stake_pools=True)
    legacy = "leiosCommittee" in snapshot
    committee: list[dict]
    if legacy:
        committee = snapshot["leiosCommittee"]
    else:
        query_help = cluster_obj.cli(["query", "--help"]).stdout.decode("utf-8")
        if not re.search(r"(?m)^\s+leios-committee\s", query_help):
            skip_unsupported_committee(
                "Neither stake-snapshot nor an available leios-committee query reports "
                "the Leios committee."
            )
        result = json.loads(cluster_obj.g_query.query_cli(["leios-committee"]))
        committee = result["currentLeiosCommittee"]

    assert isinstance(committee, list) and all(isinstance(s, dict) for s in committee), (
        f"Unexpected Leios committee format: {committee}"
    )
    if not legacy and any(
        seat.get("poolId") in (None, _UNKNOWN_SEAT_POOL_ID)
        or ("vKey" in seat and any(field not in seat for field in required_fields))
        for seat in committee
    ):
        committee = _resolve_committee_pools(cluster_obj=cluster_obj, committee=committee)

    missing = sorted({field for field in required_fields for s in committee if field not in s})
    if required_fields and not committee and not legacy:
        skip_unsupported_committee(
            "An empty experimental Leios committee cannot establish support for seat fields "
            f"{required_fields}."
        )
    if missing:
        skip_unsupported_committee(
            f"The Leios committee query does not expose seat fields {missing}."
        )
    if "key" in required_fields and any(
        s["key"] is not None and not isinstance(s["key"], dict) for s in committee
    ):
        skip_unsupported_committee(
            "The Leios committee query does not expose structured key state."
        )
    if "voting" in required_fields and any(not isinstance(s["voting"], bool) for s in committee):
        skip_unsupported_committee(
            "The Leios committee query does not expose boolean voting state."
        )
    return committee


def get_committee_seat(*, cluster_obj: clusterlib.ClusterLib, pool_id: str) -> dict:
    """Return the Leios committee seat of a pool in the current epoch.

    Use either committee query schema, requiring pool identities and structured key
    state. Skip when neither schema nor the stake distribution workaround supports the check.

    Args:
        cluster_obj: An instance of `clusterlib.ClusterLib`.
        pool_id: An ID of the stake pool (Bech32-encoded or hex-encoded).

    Returns:
        dict: The seat of the pool, or an empty dict when the pool holds no seat.
    """
    pool_id_dec = helpers.get_pool_id_hex(pool_id)
    snapshot = cluster_obj.g_query.get_stake_snapshot(stake_pool_ids=[pool_id_dec])
    committee = get_committee(
        cluster_obj=cluster_obj, snapshot=snapshot, required_fields=("poolId", "key", "voting")
    )
    return next((s for s in committee if s["poolId"] == pool_id_dec), {})


def is_committee_seated_in_genesis(*, cluster_obj: clusterlib.ClusterLib) -> bool:
    """Check whether the Leios voting committee is seated from epoch 0.

    A pool can vote once its BLS key is in a stake distribution snapshot the committee
    is drawn from. A pool registered by a transaction on a freshly started cluster
    instance gets there only in `VOTING_START_EPOCH`, while a pool whose parameters,
    BLS key included, are already in the genesis is in the initial ledger state and so
    on the committee from the first slot.

    The genesis always lists the pools created by `genesis create-staked --gen-pools`,
    but their entries carry a BLS key only when the cluster start script wrote the real
    pool parameters into them instead of submitting a registration transaction. The key
    is therefore what tells the two setups apart, not the presence of the pools. The
    entries live under `extraConfig` since cardano-cli 11.2 and under `staking` before
    that.

    Args:
        cluster_obj: An instance of `clusterlib.ClusterLib`.

    Returns:
        `True` when a pool is on the voting committee from epoch 0.
    """
    # `ClusterLib.genesis` doesn't have the pool entries
    genesis = cluster_obj.load_full_genesis()
    pools: dict = (genesis.get("extraConfig") or {}).get("stakePools", {}).get(
        "data"
    ) or genesis.get("staking", {}).get("pools", {})
    return any(p.get("blsKey") for p in pools.values())


def trace_namespaces(*, tmp_path: pl.Path) -> set[str]:
    """List the trace namespaces built into the node, independent of runtime config."""
    config_file = tmp_path / "trace-probe.json"
    helpers.write_json(out_file=config_file, content={"TraceOptions": {}})
    namespaces_file = tmp_path / "trace-namespaces.txt"
    helpers.run_command(
        [
            "cardano-node",
            "trace-documentation",
            "--config",
            config_file,
            "--output-file",
            "/dev/null",
            "--output-namespace-list",
            namespaces_file,
        ]
    )
    return set(namespaces_file.read_text().splitlines())


def get_eb_tx_ref(*, tx_file: pl.Path) -> tuple[str, int]:
    """Return the EB reference to a known-valid top-level Dijkstra transaction.

    An EB doesn't list its txs by tx id (the hash of the tx body), but by the Blake2b-256
    hash and size of the block-format tx (`serializeTxForLeios` in ouroboros-consensus
    `LeiosDemoTypes.hs`). The signed file holds the three-element mempool format
    `[body, witnesses, auxiliary_data]`. Block inclusion adds a trailing `is_valid` flag,
    which is `true` for payments and successful Plutus spends. The same encoding applies
    to script witnesses and reference-script spends (`toCBORForBlockInclusion` in the
    Dijkstra ledger). Only the outer array header is replaced and the flag appended,
    preserving the original bytes of every component. Do not use this helper for
    phase-2-invalid transactions: the mempool bytes do not encode the producer's flag.

    Args:
        tx_file: A path to a signed, known-valid Dijkstra tx (a text envelope).

    Returns:
        The block-format tx hash as a hex string, and its size in bytes.

    Raises:
        AssertionError: If the file doesn't hold a three-element mempool transaction.
    """
    with open(tx_file, encoding="utf-8") as fp_in:
        tx_cbor = bytes.fromhex(json.load(fp_in)["cborHex"])
    assert tx_cbor[:1] == b"\x83", (
        f"Expected a three-element Dijkstra mempool transaction in '{tx_file}', "
        f"got CBOR header {tx_cbor[:1].hex()}"
    )
    block_cbor = b"\x84" + tx_cbor[1:] + b"\xf5"
    return hashlib.blake2b(block_cbor, digest_size=32).hexdigest(), len(block_cbor)


def read_eb_refs(
    *,
    db_dir: pl.Path,
    slot: int,
    eb_hash: str,
    body_size: int | None = None,
    num_txs: int | None = None,
) -> dict[str, int] | None:
    """Verify a stored EB's wire body and return its transaction references."""
    digest = bytes.fromhex(eb_hash)
    # Check volatile first so promotion between the two reads can still find the body.
    for db_file in ("leios.vol.db", "leios.imm.db"):
        db_uri = (db_dir / db_file).as_uri()
        with contextlib.closing(sqlite3.connect(f"{db_uri}?mode=ro", uri=True)) as conn:
            row = conn.execute(
                "SELECT body FROM ebs WHERE ebSlot = ? AND ebHashBytes = ? AND length(body) > 0",
                (slot, digest),
            ).fetchone()
        if row is None:
            continue
        body = row[0]
        point = (slot, eb_hash)
        assert hashlib.blake2b(body, digest_size=32).digest() == digest, (db_dir, point)
        if body_size is not None:
            assert len(body) == body_size, (db_dir, point, len(body), body_size)
        refs = cbor2.loads(body)
        if num_txs is not None:
            assert len(refs) == num_txs, (db_dir, point, len(refs), num_txs)
        return {tx_hash.hex(): size for tx_hash, size in refs.items()}
    return None


def skip_if_no_ebs_in_genesis(*, genesis: dict) -> None:
    """Skip the test when the genesis settings don't allow an EB to be forged.

    Takes the genesis instead of a cluster instance, so that a test which starts a
    cluster of its own can be ruled out before paying for the startup.

    Args:
        genesis: The Shelley genesis of the cluster instance, or the genesis spec the
            instance is started from.
    """
    slot_length = float(genesis["slotLength"])
    block_interval = slot_length / float(genesis["activeSlotsCoeff"])
    if block_interval >= MIN_BLOCK_INTERVAL_SEC:
        return

    epoch_length_sec = float(genesis["epochLength"]) * slot_length
    pytest.skip(
        f"Cannot observe EBs on the '{configuration.TESTNET_VARIANT}' testnet variant: "
        f"a block is produced every {block_interval} sec (epoch is "
        f"{epoch_length_sec:.0f} sec), which is too fast for a mempool backlog to "
        f"build up for an EB; needs at least {MIN_BLOCK_INTERVAL_SEC} sec per block"
    )


def skip_if_no_ebs(*, cluster_obj: clusterlib.ClusterLib) -> None:
    """Skip the test when the cluster settings don't allow an EB to be forged.

    The settings are known only once a cluster instance is assigned to the test, so this
    cannot be a `skipif` marker.

    Args:
        cluster_obj: An instance of `clusterlib.ClusterLib`.
    """
    skip_if_no_ebs_in_genesis(genesis=cluster_obj.genesis)


def collect_vote_outcome_msgs(
    *,
    pool_logs: list[pl.Path],
    deadline: float,
    searches: dict[pl.Path, logfiles.LogCursor] | None = None,
) -> tuple[dict[pl.Path, set[str]], list[str]]:
    """Search the pool logs for votes, EB announcements and declined votes.

    The three outcomes together say whether a pool voted, whether there was anything for
    it to vote on, and whether it reported why it didn't vote. The whole window is
    searched, with no early exit: a pool that is expected not to vote can report the
    reason first and vote afterwards, and a search that stopped at the first message
    would not see that.

    Args:
        pool_logs: Log files of the block producing nodes.
        deadline: A `time.monotonic()` value the search must not go past, so that the
            searched part of the logs stays inside the epoch the search started in.
        searches: Optional caller-started cursors, recorded before an operation whose
            log messages must be included. Otherwise start at each log's current end.

    Returns:
        The searched messages found in each pool log, and the problems that got in the
        way of the search - a log file that could not be searched. They explain a missing
        message, so they are reported only together with one.
    """
    if searches is None:
        searches = logfiles.init_searches(pool_logs)
    log_errors: dict[pl.Path, str] = {}

    while True:
        time.sleep(min(SEARCH_STEP_SEC, max(0.0, deadline - time.monotonic())))

        logfiles.search_round(
            searches=searches,
            missing_msgs=lambda search: VOTE_OUTCOME_MSGS - search.found,
            log_errors=log_errors,
        )

        if time.monotonic() >= deadline:
            break

    return {p: s.found for p, s in searches.items()}, list(log_errors.values())


def get_certificate_problems(
    *, found_per_pool: dict[str, set[str]], epoch: int
) -> tuple[list[str], list[str]]:
    """Judge whether the votes of one epoch added up to a certificate.

    Meant for a committee that is expected to certify, e.g. one that lost seats while the
    quorum was lowered to match. Without an EB to vote on there is nothing to certify,
    and then the absence of certificates says nothing.

    Args:
        found_per_pool: The searched messages found in the log of each pool.
        epoch: The epoch the logs were searched in, for the reported messages.

    Returns:
        The failures, and the reasons the outcome is inconclusive. Both empty when a
        certificate was assembled.
    """
    if any(MSG_CERTIFIED in f for f in found_per_pool.values()):
        return [], []

    if any(MSG_ANNOUNCEMENT_ACCEPTED in f for f in found_per_pool.values()):
        error = (
            f"No pool assembled a Leios certificate in epoch {epoch}, so the votes cast "
            "don't add up to the quorum."
        )
        return [error], []

    skip_reason = (
        f"No EB announcement reached any pool in epoch {epoch}, so the absence of "
        "certificates is inconclusive"
    )
    return [], [skip_reason]


def get_voting_problems(
    *, found_per_pool: dict[str, set[str]], out_pool_names: frozenset[str], epoch: int
) -> tuple[list[str], list[str]]:
    """Judge what each pool was seen doing about the EBs of one epoch.

    A pool that holds no committee seat must have answered every EB announcement with
    `NotOnCommittee` and cast no vote, the seated pools must have voted and must not have
    declined for any of the searched reasons, and their votes must have added up to a
    certificate - meant for a committee that lost seats while the quorum was lowered to
    match, so a certificate is what says the seats that are left still reach it. A pool
    that didn't vote *and said nothing about it* is a failure only when there was an EB
    to vote on; without one the absence of votes says nothing, so it is reported as a
    reason to skip instead of as an error.

    Args:
        found_per_pool: The searched messages found in the log of each pool.
        out_pool_names: Names of the pools that the committee left out.
        epoch: The epoch the logs were searched in, for the reported messages.

    Returns:
        The failures, and the reasons the outcome is inconclusive. Both empty when every
        pool did what it was supposed to.
    """
    errors, skip_reasons = get_certificate_problems(found_per_pool=found_per_pool, epoch=epoch)

    for pool_name, found in found_per_pool.items():
        voted = MSG_VOTED in found
        if pool_name in out_pool_names:
            if voted:
                errors.append(
                    f"The pool '{pool_name}' voted in epoch {epoch}, although the Leios "
                    "committee of that epoch holds no seat for it."
                )
            # A key reason is reported only by a pool that does hold a seat, so it says
            # the ledger and the node disagree about the committee. Checked before the
            # `NotOnCommittee` branch, which otherwise passes a pool that reported both
            elif found & _NOT_VOTED_KEY_MSGS_SET:
                errors.append(
                    f"The pool '{pool_name}' declined to vote in epoch {epoch} for a reason "
                    "only a pool that holds a Leios committee seat can report, although the "
                    "committee of that epoch holds no seat for it: "
                    f"{sorted(found & _NOT_VOTED_KEY_MSGS_SET)}"
                )
            elif NOT_ON_COMMITTEE_MSG in found:
                pass  # the pool answered every EB announcement the way it should have
            # Without the pool declining to vote, or at least accepting an EB
            # announcement, there may have been nothing to vote on
            elif not found & _NO_VOTE_EVIDENCE_MSGS_SET:
                skip_reasons.append(
                    f"The pool '{pool_name}' neither declined to vote nor accepted an EB "
                    f"announcement in epoch {epoch}, so the absence of votes is inconclusive"
                )
            else:
                # It saw EBs and cast no vote, but didn't name the committee as the
                # reason - which is the reason, and the only one the ledger gives it
                errors.append(
                    f"The pool '{pool_name}' didn't answer the EB announcements of epoch "
                    f"{epoch} with `NotOnCommittee`, although the Leios committee of that "
                    f"epoch holds no seat for it: {sorted(found)}"
                )
            continue

        # None of the searched reasons can apply to a pool that holds a seat its own key
        # matches, so this says the seat and the node disagree. Checked even when the pool
        # did vote, as one vote doesn't make a decline on another EB of the epoch right
        declined = sorted(found & _NOT_VOTED_MSGS_SET)
        if declined:
            errors.append(
                f"The pool '{pool_name}' declined to vote in epoch {epoch}, although it "
                f"holds a Leios committee seat: {declined}"
            )
        elif voted:
            continue
        elif MSG_ANNOUNCEMENT_ACCEPTED in found:
            errors.append(
                f"The pool '{pool_name}' didn't vote in epoch {epoch}, although it holds a "
                "Leios committee seat."
            )
        else:
            skip_reasons.append(
                f"No EB announcement reached the pool '{pool_name}' in epoch {epoch}, so "
                "the absence of votes is inconclusive"
            )

    return errors, skip_reasons
