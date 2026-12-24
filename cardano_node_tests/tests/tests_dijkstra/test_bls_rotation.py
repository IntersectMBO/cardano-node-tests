"""Tests for registration, rotation and expiration of stake pool BLS voting keys.

A pool registers its BLS key through the stake pool registration certificate. The
ledger stores the key with its registration epoch (``bksRegisteredIn``), and offers
the key to the Leios voting committee only while::

    currentEpoch < bksRegisteredIn + maxKeyAge

``maxKeyAge`` is not a protocol parameter. The ledger derives it from the KES setup in
the Shelley genesis, so that voting key rotation rides along with the KES rotation pools
already run::

    maxKeyAge = ceil(maxKESEvolutions * slotsPerKESPeriod / epochLength) + 2

Rotating is the same operation as registering - submit a fresh pool registration
certificate carrying the new key. The ledger treats a registration of an already
registered pool as an update, so it lands in the future pool parameters. Dijkstra
applies the update at the next epoch boundary after taking the *mark* snapshot
(cardano-ledger #6310). A changed key is stamped with the epoch it first enters
*mark*, at the second boundary. At the third boundary that snapshot becomes *set*
and seats the new key on the committee. Re-registering the same key preserves its
original registration epoch and does not extend its lifetime.

An aged-out key does not free the seat: the pool keeps its committee weight, cannot vote
with it, and the seat is not reallocated. That is what `query stake-snapshot` reports as
a seat with a ``key`` and ``"voting": false``. A pool that never registered a key holds
the same kind of seat, reported with a ``key`` of ``null`` - CIP-0164 keeps the
``bls_key`` field of the registration certificate optional for backwards compatibility.

CIP-0164 aligns voting-key activation with the VRF schedule so that an operator who
rotates both keys can do a single hot key swap. The tests check that the committee
keeps the original key until the snapshot containing the replacement reaches *set*.

CIP-0164 still lists the rotation mechanism as an open acceptance criterion (Appendix A
requirement 2), so what these tests pin down is the mechanism the ledger implements
today: re-registration through the pool certificate, with the key time-to-live derived
from the KES setup. The CIP requires rotation and a corresponding time-to-live, but
neither the certificate route nor the formula is settled there.

The two tests that rotate the key of a *cluster* pool need that pool to be
re-registrable, which a pool whose parameters come from the genesis is not - see
`bls.reregister_cluster_pool`. They xfail on such an instance, so today they run for real
only on a testnet variant that starts before Dijkstra and hard-forks into it.

See CIP-0164 and the Leios testnet guide for the operator side of this.
"""

import dataclasses
import json
import logging
import pathlib as pl
import shutil
import time

import allure
import pytest
import pytest_subtests
from _pytest.fixtures import FixtureRequest
from cardano_clusterlib import clusterlib

from cardano_node_tests.cluster_management import cluster_management
from cardano_node_tests.tests import addrs_common
from cardano_node_tests.tests import common
from cardano_node_tests.tests import delegation
from cardano_node_tests.tests import issues
from cardano_node_tests.tests import kes
from cardano_node_tests.tests import markers
from cardano_node_tests.tests.tests_dijkstra import bls
from cardano_node_tests.tests.tests_dijkstra import leios
from cardano_node_tests.utils import cluster_nodes
from cardano_node_tests.utils import clusterlib_utils
from cardano_node_tests.utils import configuration
from cardano_node_tests.utils import faucet
from cardano_node_tests.utils import helpers
from cardano_node_tests.utils import locking
from cardano_node_tests.utils import log_errors
from cardano_node_tests.utils import logfiles
from cardano_node_tests.utils import node_consistency
from cardano_node_tests.utils import temptools
from cardano_node_tests.utils.versions import VERSIONS

LOGGER = logging.getLogger(__name__)

pytestmark = [
    pytest.mark.leios,
    pytest.mark.skipif(
        min(VERSIONS.cluster_era, VERSIONS.transaction_era) < VERSIONS.DIJKSTRA_FIRST,
        reason="BLS keys and the Leios voting committee are available only in Dijkstra+ eras",
    ),
]

# Number of pool owner addresses created for a test pool
POOL_OWNERS_NUM = 2
# Funds for the pool owners, all of it given to the first address, which is the one that
# pays: the pool deposit, and the fees of the registration and of every rotation
POOL_OWNERS_FUNDS = 900_000_000 * POOL_OWNERS_NUM

# The KES setup of the `short_bls_keyage_start_cluster` fixture. The BLS key lifetime is
# derived from it, so shortening the KES lifetime to `KES_LIFETIME_EPOCHS` epochs brings
# `maxKeyAge` down to a number of epochs a test can actually wait through.
MAX_KES_EVOLUTIONS = 10
KES_LIFETIME_EPOCHS = 5
SHORT_MAX_KEY_AGE = KES_LIFETIME_EPOCHS + 2


@pytest.fixture(scope="module")
def short_bls_keyage_start_cluster() -> pl.Path:
    """Return startup scripts with a KES setup that gives BLS keys a short lifetime.

    The ledger derives the BLS key lifetime from ``maxKESEvolutions`` and
    ``slotsPerKESPeriod``, so `slotsPerKESPeriod` is picked to make the KES lifetime
    exactly `KES_LIFETIME_EPOCHS` epochs. That makes ``maxKeyAge``
    `SHORT_MAX_KEY_AGE` epochs on any testnet variant, regardless of its epoch length.

    Skip when the node cannot load BLS signing keys.
    """
    node_help = helpers.run_command("cardano-node run --help", merge_stderr=True).decode()
    if "--shelley-bls-key" not in node_help:
        pytest.skip("The node doesn't support --shelley-bls-key.")

    shared_tmp = temptools.get_pytest_shared_tmp()

    # Need to lock because this same fixture can run on several workers in parallel
    with locking.FileLockIfXdist(f"{shared_tmp}/startup_files_short_bls_keyage.lock"):
        destdir = shared_tmp / "startup_files_short_bls_keyage"
        destdir.mkdir(exist_ok=True)

        # Return the existing scripts dir if it was already generated by another worker
        destdir_ls = list(destdir.glob("start-cluster*"))
        if destdir_ls:
            return destdir_ls[0].parent

        startup_files = cluster_nodes.get_cluster_type().cluster_scripts.copy_scripts_files(
            destdir=destdir
        )
        with open(startup_files.genesis_spec, encoding="utf-8") as fp_in:
            genesis_spec = json.load(fp_in)

        # The KES lifetime is `maxKESEvolutions * slotsPerKESPeriod` slots. Integer
        # division can only make the lifetime shorter than the requested number of
        # epochs, never longer, so the `ceil` in the `maxKeyAge` formula still yields
        # `KES_LIFETIME_EPOCHS`.
        genesis_spec["maxKESEvolutions"] = MAX_KES_EVOLUTIONS
        genesis_spec["slotsPerKESPeriod"] = int(
            genesis_spec["epochLength"] * KES_LIFETIME_EPOCHS / MAX_KES_EVOLUTIONS
        )

        with open(startup_files.genesis_spec, "w", encoding="utf-8") as fp_out:
            json.dump(genesis_spec, fp_out)

        return startup_files.start_script.parent


@pytest.fixture
def cluster_short_bls_keyage(
    cluster_manager: cluster_management.ClusterManager,
    short_bls_keyage_start_cluster: pl.Path,
) -> clusterlib.ClusterLib:
    """Return a short-key-lifetime cluster with observable committee key state."""
    common.skip_unless_local_fast()
    cluster_obj = cluster_manager.get(
        lock_resources=[cluster_management.Resources.CLUSTER],
        prio=True,
        cleanup=True,
        scriptsdir=short_bls_keyage_start_cluster,
    )
    leios.get_committee(cluster_obj=cluster_obj, required_fields=("poolId", "key", "voting"))
    return cluster_obj


@pytest.fixture
def cluster_leios_singleton(
    cluster_manager: cluster_management.ClusterManager,
) -> clusterlib.ClusterLib:
    """Lock the whole cluster instance and skip unless Leios EBs can be observed on it.

    The whole instance is locked because the test re-registers one of the cluster pools
    and restarts its node several times. It is respun afterwards rather than handed back,
    as the pool ends up with a different BLS key than the one it was set up with - so
    everything that can rule the test out is checked before the instance is marked.
    """
    cluster_obj = cluster_manager.get(lock_resources=[cluster_management.Resources.CLUSTER])
    leios.get_committee(cluster_obj=cluster_obj, required_fields=("poolId", "key", "voting"))
    leios.skip_if_no_ebs(cluster_obj=cluster_obj)

    # A search window has to fit into a single epoch, so that a vote cast in the next
    # epoch cannot be mistaken for one cast in the searched epoch
    epoch_tail_sec = leios.MAX_SEARCH_SEC + leios.EPOCH_MARGIN_SEC
    if cluster_obj.epoch_length_sec <= epoch_tail_sec:
        pytest.skip(
            f"An epoch takes only {cluster_obj.epoch_length_sec:.0f} sec on the "
            f"'{configuration.TESTNET_VARIANT}' testnet variant, which is not enough for "
            f"the {epoch_tail_sec} sec search window"
        )

    # Allow for committee setup, activation of the rotated key, and the vote searches
    # and node restarts that follow. On leios_fast this can exceed the default limit.
    common.skip_on_long_epochs(
        cluster_obj=cluster_obj,
        epochs=leios.VOTING_START_EPOCH + bls.BLS_ACTIVATION_EPOCHS + 1.5,
        max_wait_sec=105 * 60,
    )

    cluster_manager.set_needs_respin()
    return cluster_obj


@pytest.fixture
def require_committee_details(cluster: clusterlib.ClusterLib) -> None:
    """Require pool membership and structured BLS state before registration or waits.

    Try both committee query schemas and the stake distribution workaround. Missing
    capabilities skip the test rather than being interpreted as an empty committee.
    """
    leios.get_committee(cluster_obj=cluster, required_fields=("poolId", "key", "voting"))


def get_future_bls_key(*, cluster_obj: clusterlib.ClusterLib, pool_id: str) -> dict:
    """Return the BLS key of a pool update that is waiting for the next epoch boundary.

    Args:
        cluster_obj: An instance of `clusterlib.ClusterLib`.
        pool_id: An ID of the stake pool (Bech32-encoded or hex-encoded).

    Returns:
        dict: The pending BLS key record, or an empty dict when there is no pending
            update, or it carries no BLS key.

    Note:
        ``futureStakePoolParams.blsKey`` contains the key directly, unlike the active
        key state, which wraps it in ``bksKey`` alongside its registration epoch.
        Also accept the wrapped ``futurePoolParams.spsBlsKey.bksKey`` query format.
    """
    future_params = cluster_obj.g_query.get_pool_state(stake_pool_id=pool_id).future_pool_params
    bls_key = helpers.get_pool_param("spsBlsKey", pool_params=future_params) or {}
    if "blsPubKey" in bls_key:
        return bls_key
    return bls_key.get("bksKey") or {}


def write_bls_key_bundle(*, key_files: list[pl.Path], out_file: pl.Path) -> pl.Path:
    """Write several BLS signing keys into one file, as a JSON array of key envelopes.

    `cardano-node run --shelley-bls-key` takes either a single text envelope or an array of
    them, and casts a vote for every committee seat any of the keys holds. A pair of the
    old and the new key is what keeps a pool voting across the epoch boundary where its
    registered key changes, as only the currently registered key matches a seat.

    The multi-key file is a convenience the node offers, not something CIP-0164 asks
    for - the CIP only says the operator has to have the newly active key on the block
    producing machine for the epoch it becomes effective in.

    Args:
        key_files: Paths to the BLS signing key files to bundle, in order.
        out_file: A path to write the bundle to.

    Returns:
        pl.Path: The path of the written bundle.
    """
    bundle = [clusterlib_utils.load_envelope(envelope_file=f) for f in key_files]
    with open(out_file, "w", encoding="utf-8") as out_fp:
        json.dump(bundle, out_fp, indent=4)
    return out_file


def install_node_bls_key(
    *,
    cluster_obj: clusterlib.ClusterLib,
    key_file: pl.Path,
    key_pair: clusterlib.KeyPair,
    vkey_file: pl.Path | None = None,
) -> None:
    """Put a BLS signing key file in place of a pool's own and restart the nodes.

    The node reads its BLS key only on startup, so a key swap needs a restart. All the
    nodes are restarted, so that the connections between them are established again, and
    the chain is given time to advance afterwards - a node that is still coming up logs
    no Leios activity, and a log search started too early would search that gap.

    Args:
        cluster_obj: An instance of `clusterlib.ClusterLib`.
        key_file: A path to the signing key file, or a key bundle, to put in place.
        key_pair: The BLS key pair of the pool, pointing into the cluster state dir.
        vkey_file: A path to the matching verification key file, when the swap is meant
            to be the pool's new key for good (optional).
    """
    shutil.copy(key_file, key_pair.skey_file)
    if vkey_file is not None:
        shutil.copy(vkey_file, key_pair.vkey_file)
    cluster_nodes.restart_all_nodes(delay=5)
    cluster_obj.wait_for_new_block(new_blocks=2)


def search_voting_activity(
    *,
    cluster_obj: clusterlib.ClusterLib,
    logfile: pl.Path,
    within_epoch: bool = True,
    full_window: bool = False,
    include_not_on_committee: bool = False,
) -> tuple[set[str], list[str]]:
    """Search a pool log for a cast vote, an EB announcement and a declined vote.

    The three outcomes together say whether the pool voted, whether there was anything
    to vote on in the first place, and whether the pool declined because none of the
    keys its node holds is seated.

    Args:
        cluster_obj: An instance of `clusterlib.ClusterLib`.
        logfile: A path to the log file of the block producing node.
        within_epoch: End the window before the current epoch does, so that a vote cast
            in the next epoch cannot land in the searched part of the log. Needed only
            while the committee still changes at the next boundary.
        full_window: Keep searching for the whole window even after a vote was found.
            Needed when the absence of votes is what is being checked, as the evidence
            that there was something to vote on can show up after the first message.
        include_not_on_committee: Also look for the trace emitted when the node
            has no key matching a seat, on versions that report `NotOnCommittee`.

    Returns:
        The messages that were found, and the problems that got in the way of the search.
    """
    window_sec = float(leios.MAX_SEARCH_SEC)
    if within_epoch:
        window_sec = min(window_sec, cluster_obj.time_to_epoch_end() - leios.EPOCH_MARGIN_SEC)
        # Without a floor, a window that the epoch has no room left for would search
        # nothing and be reported as "no EB to vote on", which hides the real reason
        if window_sec < leios.MIN_SEARCH_SEC:
            pytest.skip(
                f"Only {window_sec:.0f} sec are left in epoch "
                f"{cluster_obj.g_query.get_epoch()} for the log search, which needs at "
                f"least {leios.MIN_SEARCH_SEC} sec to be conclusive"
            )
    return logfiles.wait_for_msgs(
        search_step_sec=leios.SEARCH_STEP_SEC,
        logfile=logfile,
        regexes=[
            leios.MSG_VOTED,
            leios.MSG_ANNOUNCEMENT_ACCEPTED,
            *leios.NOT_VOTED_KEY_MSGS,
            *([leios.NOT_ON_COMMITTEE_MSG] if include_not_on_committee else []),
        ],
        deadline=time.monotonic() + window_sec,
        stop_on=() if full_window else (leios.MSG_VOTED,),
    )


def check_voted(
    *,
    found: set[str],
    problems: list[str],
    errors: list[str],
    skip_reasons: list[str],
    description: str,
) -> None:
    """Record whether a pool was seen voting, in place.

    A pool that didn't vote is a failure only when there was an EB to vote on. Without
    one, the absence of votes says nothing, so it is reported as a reason to skip
    instead of as an error.

    Args:
        found: The messages a `search_voting_activity` call found.
        problems: The problems the same call reported.
        errors: Collects the failures, appended to in place.
        skip_reasons: Collects the inconclusive outcomes, appended to in place.
        description: Names the checked situation, for the reported message.
    """
    if leios.MSG_VOTED in found:
        return

    if leios.MSG_ANNOUNCEMENT_ACCEPTED in found:
        errors.append(f"The pool didn't vote {description}.")
        errors.extend(problems)
        return

    skip_reasons.append(
        f"No EB announcement reached the pool {description}, so the absence of votes "
        "is inconclusive"
    )
    skip_reasons.extend(problems)


def create_test_pool(
    *,
    cluster_obj: clusterlib.ClusterLib,
    cluster_manager: cluster_management.ClusterManager,
    temp_template: str,
    request: FixtureRequest,
) -> clusterlib.PoolCreationOutput:
    """Register a new stake pool with a BLS key and schedule its deregistration.

    The pool is not backed by a running node, so it never forges or votes. It is a
    member of the Leios committee all the same, because the committee is seated from the
    registered pools and the local testnet committee size is far above the number of
    pools.

    Args:
        cluster_obj: An instance of `clusterlib.ClusterLib`.
        cluster_manager: An instance of `cluster_management.ClusterManager`.
        temp_template: A test identifier used for naming the created files.
        request: A pytest fixture request, used to register the deregistration.

    Returns:
        clusterlib.PoolCreationOutput: The pool creation output.
    """
    pool_owners = addrs_common.get_pool_users(
        name_template=temp_template,
        cluster_manager=cluster_manager,
        cluster_obj=cluster_obj,
        num=POOL_OWNERS_NUM,
        fund_idx=[0],
        amount=POOL_OWNERS_FUNDS,
    )

    # A pool name is limited to 50 characters, which a test ID can eat on its own, so the
    # pool is named after a random string instead
    pool_data = clusterlib.PoolData(
        pool_name=f"pool_{clusterlib.get_rand_str(4)}",
        pool_pledge=1_000,
        pool_cost=cluster_obj.g_query.get_protocol_params().get("minPoolCost", 0),
        pool_margin=0.01,
    )

    pool_creation_out = cluster_obj.g_stake_pool.create_stake_pool(
        pool_data=pool_data,
        pool_owners=pool_owners,
        tx_name=f"{temp_template}_reg",
    )
    node_consistency.check_tx_on_all_nodes(
        cluster_obj=cluster_obj, tx_raw_output=pool_creation_out.tx_raw_output
    )

    # The finalizer runs after the test, when the working dir is no longer the one the
    # test ran in, so the dir is captured here for the deregistration artifacts
    temp_dir = pl.Path.cwd()

    def _deregister() -> None:
        with helpers.change_cwd(temp_dir):
            cluster_obj.g_stake_pool.deregister_stake_pool(
                pool_owners=pool_owners,
                cold_key_pair=pool_creation_out.cold_key_pair,
                epoch=cluster_obj.g_query.get_epoch() + 2,
                pool_name=pool_data.pool_name,
                tx_name=f"{temp_template}_dereg",
            )

    request.addfinalizer(_deregister)

    return pool_creation_out


def get_pool_bls_key_pair(
    *, pool_creation_out: clusterlib.PoolCreationOutput
) -> clusterlib.KeyPair:
    """Return the BLS key pair a created pool was registered with.

    Args:
        pool_creation_out: The output of a pool registration.

    Returns:
        clusterlib.KeyPair: The BLS key pair of the pool.
    """
    assert pool_creation_out.bls_key_pair is not None, "The pool was created without a BLS key pair"
    return pool_creation_out.bls_key_pair


def register_pool_with_bls_key(
    *,
    cluster_obj: clusterlib.ClusterLib,
    cluster_manager: cluster_management.ClusterManager,
    temp_template: str,
    request: FixtureRequest,
) -> tuple[clusterlib.PoolCreationOutput, int, str]:
    """Register a new stake pool with a BLS key and delegate stake in a single epoch.

    The registration and the checks that read back the epoch it was stamped with must
    not be split by an epoch boundary, so the registration is started early enough in
    the epoch for the whole transaction to fit into it.

    Register and delegate the funded owner's stake address so that the pool has active
    stake when its registration epoch's snapshot reaches the Leios committee.

    Args:
        cluster_obj: An instance of `clusterlib.ClusterLib`.
        cluster_manager: An instance of `cluster_management.ClusterManager`.
        temp_template: A test identifier used for naming the created files.
        request: A pytest fixture request, used to register the deregistration.

    Returns:
        The pool creation output, the epoch the registration landed in, and the hex
        encoded BLS verification key the pool registered.
    """
    clusterlib_utils.wait_for_epoch_interval(
        cluster_obj=cluster_obj,
        start=5,
        stop=common.get_epoch_stop_sec_buffer(cluster_obj=cluster_obj),
    )
    reg_epoch = cluster_obj.g_query.get_epoch()

    pool_creation_out = create_test_pool(
        cluster_obj=cluster_obj,
        cluster_manager=cluster_manager,
        temp_template=temp_template,
        request=request,
    )

    delegation.delegate_stake_addr(
        cluster_obj=cluster_obj,
        addrs_data=cluster_manager.cache.addrs_data,
        temp_template=temp_template,
        pool_user=pool_creation_out.pool_owners[0],
        pool_id=pool_creation_out.stake_pool_id,
    )

    assert cluster_obj.g_query.get_epoch() == reg_epoch, (
        "The pool registration and delegation took longer than expected "
        "and would affect other checks"
    )

    bls_key_pair = get_pool_bls_key_pair(pool_creation_out=pool_creation_out)

    return pool_creation_out, reg_epoch, bls.get_vkey_hex(vkey_file=bls_key_pair.vkey_file)


def check_seat_voting(
    *,
    cluster_obj: clusterlib.ClusterLib,
    pool_name: str,
    pool_id: str,
    epoch: int,
    errors: list[str],
    expected_vkey: str | None = None,
    context: str = "",
) -> None:
    """Record whether a pool holds a committee seat it can vote with, in place.

    Args:
        cluster_obj: An instance of `clusterlib.ClusterLib`.
        pool_name: A name of the stake pool, for the reported message.
        pool_id: An ID of the stake pool (Bech32-encoded or hex-encoded).
        epoch: The epoch the seat is checked in, for the reported message.
        errors: Collects the failures, appended to in place.
        expected_vkey: The hex encoded BLS key the seat is expected to hold (optional).
        context: Added to the reported message, to say why the pool should be voting.
    """
    seat = leios.get_committee_seat(cluster_obj=cluster_obj, pool_id=pool_id)

    if not seat:
        errors.append(
            f"The pool '{pool_name}' holds no Leios committee seat in epoch {epoch}{context}"
        )
        return

    seat_vkey = bls.get_bls_pub_key(bls_key_state=seat.get("key"))
    if expected_vkey is not None and seat_vkey != expected_vkey:
        errors.append(
            f"The Leios committee of epoch {epoch} doesn't hold the expected BLS key of "
            f"'{pool_name}': {seat}"
        )

    if seat.get("voting") is not True:
        errors.append(f"The pool '{pool_name}' is not voting in epoch {epoch}{context}: {seat}")


def check_seat_keyless(
    *,
    cluster_obj: clusterlib.ClusterLib,
    pool_name: str,
    pool_id: str,
    epoch: int,
    errors: list[str],
) -> None:
    """Record whether a pool kept its seat with an aged-out key, in place.

    An expired key doesn't free the seat, and the key is still reported - what is gone is
    the ability to vote with the weight the seat carries.

    Args:
        cluster_obj: An instance of `clusterlib.ClusterLib`.
        pool_name: A name of the stake pool, for the reported message.
        pool_id: An ID of the stake pool (Bech32-encoded or hex-encoded).
        epoch: The epoch the seat is checked in, for the reported message.
        errors: Collects the failures, appended to in place.
    """
    seat = leios.get_committee_seat(cluster_obj=cluster_obj, pool_id=pool_id)

    if not seat:
        errors.append(
            f"The pool '{pool_name}' lost its Leios committee seat in epoch {epoch}, instead "
            "of keeping it without a usable key"
        )
        return

    if not seat.get("key"):
        errors.append(
            f"The seat of the pool '{pool_name}' reports no BLS key in epoch {epoch}: {seat}"
        )

    if seat.get("voting") is not False:
        errors.append(
            f"The pool '{pool_name}' is still voting in epoch {epoch}, although its BLS key "
            f"expired: {seat}"
        )


def _check_raw_nonvoting_seat(
    *,
    cluster: clusterlib.ClusterLib,
    pool_id: str,
    registered_vkey: str | None,
    subtests: pytest_subtests.SubTests,
) -> None:
    """Check how the raw query distinguishes an expired key from no registration."""
    pool_id_hex = helpers.get_pool_id_hex(pool_id)
    if not clusterlib_utils.cli_has(f"{cluster.command_era} query leios-committee"):
        with subtests.test(pool_id=pool_id_hex):
            pytest.skip("The CLI does not support query leios-committee")
        return

    committees = json.loads(cluster.g_query.query_cli(["leios-committee"]))
    for committee_name in ("currentLeiosCommittee", "futureLeiosCommittee"):
        with subtests.test(committee=committee_name, pool_id=pool_id_hex):
            committee = committees[committee_name]
            if committee is None and committee_name == "futureLeiosCommittee":
                pytest.skip("The future Leios committee is not available yet")
            if any(s.get("poolId") in (None, "", "0" * 56) for s in committee):
                issues.ledger_6245.finish_test()
            seat = next((s for s in committee if s["poolId"] == pool_id_hex), None)
            assert seat is not None, f"Pool {pool_id_hex} has no seat in {committee_name}"

            if "vKey" in seat:
                assert seat["vKey"] is None, f"Non-voting pool has a usable key: {seat}"
            if "voting" in seat or "vKey" not in seat:
                assert seat.get("voting") is False, f"Pool is not reported as non-voting: {seat}"

            key_state = seat.get("key")
            if registered_vkey is None:
                assert "key" in seat or "vKey" in seat, f"No key state reported: {seat}"
                assert key_state is None, f"Unregistered pool reports a BLS key: {seat}"
            else:
                if key_state is None:
                    issues.local_leios_committee_key_state.finish_test()
                assert isinstance(key_state, dict), f"Invalid BLS key state: {seat}"
                assert bls.get_bls_pub_key(bls_key_state=key_state) == registered_vkey, (
                    f"Expired seat does not report its registered BLS key: {seat}"
                )


def rotate_bls_key(
    *,
    cluster_obj: clusterlib.ClusterLib,
    pool_creation_out: clusterlib.PoolCreationOutput,
    bls_skey_file: pl.Path | None,
    tx_name: str,
    cert_suffix: str,
) -> None:
    """Re-register a pool with the supplied BLS signing key, leaving everything else as is.

    Args:
        cluster_obj: An instance of `clusterlib.ClusterLib`.
        pool_creation_out: The output of the original pool registration.
        bls_skey_file: A path to the BLS signing key file to register, or `None` to
            submit a certificate that carries no BLS key at all.
        tx_name: A name of the transaction.
        cert_suffix: A short name of this rotation, added to the pool name. The
            certificate file is named after the pool, so a rotation needs a name of its
            own to avoid overwriting the certificate of the original registration. It is
            kept short because a pool name is limited to 50 characters.
    """
    pool_data = dataclasses.replace(
        pool_creation_out.pool_data,
        pool_name=f"{pool_creation_out.pool_data.pool_name}_{cert_suffix}",
    )

    __, tx_raw_reg = cluster_obj.g_stake_pool.register_stake_pool(
        pool_data=pool_data,
        pool_owners=pool_creation_out.pool_owners,
        vrf_vkey_file=pool_creation_out.vrf_key_pair.vkey_file,
        cold_key_pair=pool_creation_out.cold_key_pair,
        tx_name=tx_name,
        bls_skey_file=bls_skey_file,
        deposit=0,  # no additional deposit, the pool is already registered
    )
    node_consistency.check_tx_on_all_nodes(cluster_obj=cluster_obj, tx_raw_output=tx_raw_reg)


def report_subtest(
    *,
    subtests: pytest_subtests.SubTests,
    name: str,
    errors: list[str],
    skip_reasons: list[str],
) -> None:
    """Report one phase of a test as a subtest, so that the others still report.

    Args:
        subtests: The `pytest-subtests` fixture.
        name: Names the phase in the subtest report.
        errors: The failures the phase collected, empty when it passed.
        skip_reasons: Why the phase was inconclusive, empty when it was not.
    """
    with subtests.test(node_key=name):
        assert not errors, "\n".join(errors)
        if skip_reasons:
            pytest.skip("; ".join(skip_reasons))


class TestBlsKeyRotation:
    """Tests for rotating the BLS key of a registered stake pool."""

    @allure.link(helpers.get_vcs_link())
    @pytest.mark.long
    def test_rotate_bls_key(
        self,
        cluster: clusterlib.ClusterLib,
        cluster_manager: cluster_management.ClusterManager,
        request: FixtureRequest,
        subtests: pytest_subtests.SubTests,
    ):
        """Rotate the BLS key of a stake pool by re-registering the pool.

        * Register a new stake pool with a BLS key, delegate owner stake to it, and check
          that the ledger stamped the key with the epoch the registration landed in
        * Check the pool-state epoch separately in a later epoch, before rotating
        * Re-register the pool in the next epoch with a freshly generated BLS key
        * Check that the new key is pending and that the active key state in the
          ledger has not changed
        * Check that after the epoch boundary the ledger holds the new key, stamped
          with the epoch it will first enter mark
        * Check that the committee holds the old key for the first two boundaries
        * Check that at the third boundary the committee seats the new key and it votes
        * Check that the rotation didn't change any other pool parameter
        """
        cluster_obj = cluster
        # Waits for the epoch after the registration, and then the
        # `bls.BLS_ACTIVATION_EPOCHS` epochs the rotation needs to get seated
        common.skip_on_long_epochs(cluster_obj=cluster_obj, epochs=1 + bls.BLS_ACTIVATION_EPOCHS)
        temp_template = common.get_test_id(cluster_obj)

        pool_creation_out, reg_epoch, orig_vkey = register_pool_with_bls_key(
            cluster_obj=cluster_obj,
            cluster_manager=cluster_manager,
            temp_template=temp_template,
            request=request,
        )
        pool_id = pool_creation_out.stake_pool_id

        # A later epoch makes the CLI's placeholder distinguishable from the stored stamp
        # and lets the pool enter a snapshot before its update takes effect.
        cluster_obj.wait_for_epoch(epoch_no=reg_epoch + 1, padding_seconds=5)
        clusterlib_utils.wait_for_epoch_interval(
            cluster_obj=cluster_obj,
            start=5,
            stop=common.get_epoch_stop_sec_buffer(cluster_obj=cluster_obj),
        )
        rotate_epoch = cluster_obj.g_query.get_epoch()

        pool_id_hex = helpers.get_pool_id_hex(pool_id)
        pools_before = cluster_obj.g_query.get_registered_stake_pools_ledger_state()
        ledger_bls_key_before = pools_before[pool_id_hex]["spsBlsKey"]
        assert bls.get_bls_pub_key(bls_key_state=ledger_bls_key_before) == orig_vkey, (
            f"Unexpected registered BLS key: {ledger_bls_key_before}"
        )
        stored_epoch = ledger_bls_key_before["bksRegisteredIn"]
        assert stored_epoch == reg_epoch, (
            f"The ledger stored BLS registration epoch {stored_epoch}, expected {reg_epoch}"
        )

        # Test CLI #1493 independently of the rotation and committee capabilities.
        with subtests.test(node_key="pool-state BLS registration epoch"):
            pool_params = cluster_obj.g_query.get_pool_state(stake_pool_id=pool_id).pool_params
            bls_key = bls.get_pool_state_bls_key(pool_params=pool_params)
            assert cluster_obj.g_query.get_epoch() == rotate_epoch, (
                "Pool-state query crossed an epoch boundary"
            )
            if "spsBlsKey" in pool_params and bls_key is None:
                pytest.skip("Legacy pool-state does not expose the active BLS key on this ledger")
            assert bls_key is not None, "Pool-state does not expose the active BLS key"
            assert bls.get_bls_pub_key(bls_key_state=bls_key) == orig_vkey, (
                f"Unexpected BLS key in pool-state: {bls_key}"
            )
            reported_epoch = bls_key["bksRegisteredIn"]
            if "spsBlsKey" in pool_params and reported_epoch == rotate_epoch:
                issues.cli_1493.finish_test()
            assert reported_epoch == stored_epoch, (
                f"Pool-state reported BLS registration epoch {reported_epoch}, "
                f"expected {stored_epoch}"
            )

        new_bls_key_pair = cluster_obj.g_node.gen_bls_key_pair(node_name=f"{temp_template}_new")
        new_vkey = bls.get_vkey_hex(vkey_file=new_bls_key_pair.vkey_file)
        assert new_vkey != orig_vkey, "The newly generated BLS key is the same as the original one"

        rotate_bls_key(
            cluster_obj=cluster_obj,
            pool_creation_out=pool_creation_out,
            bls_skey_file=new_bls_key_pair.skey_file,
            tx_name=f"{temp_template}_rotate",
            cert_suffix="rotate",
        )

        assert cluster_obj.g_query.get_epoch() == rotate_epoch, (
            "The rotation took longer than expected and would affect other checks"
        )

        # The re-registration is an update, so it waits for the next epoch boundary.
        ledger_state = cluster_obj.g_query.get_ledger_state()["stateBefore"]
        pool_state = ledger_state["esLState"]["delegationState"]["pstate"]
        assert cluster_obj.g_query.get_epoch() == rotate_epoch, (
            "Ledger-state query crossed an epoch boundary"
        )
        pending_pool = pool_state["futureStakePoolParams"].get(pool_id_hex, {})
        pending_key = pending_pool.get("blsKey") or {}
        assert pending_key.get("blsPubKey") == new_vkey, (
            f"The new BLS key is not pending in the ledger: {pending_pool}"
        )
        ledger_bls_key_after = pool_state["stakePools"][pool_id_hex]["spsBlsKey"]
        assert ledger_bls_key_after == ledger_bls_key_before, (
            "The active BLS key state in the ledger changed on submission: "
            f"{ledger_bls_key_before} -> {ledger_bls_key_after}"
        )

        # The update takes effect on the first boundary.
        update_epoch = cluster_obj.wait_for_epoch(
            epoch_no=rotate_epoch + 1, padding_seconds=5, future_is_ok=False
        )
        mark_epoch = rotate_epoch + bls.BLS_UPDATE_MARK_EPOCHS
        ledger_state = cluster_obj.g_query.get_ledger_state()["stateBefore"]
        pool_state = ledger_state["esLState"]["delegationState"]["pstate"]
        ledger_bls_key = pool_state["stakePools"][pool_id_hex]["spsBlsKey"]
        assert bls.get_bls_pub_key(bls_key_state=ledger_bls_key) == new_vkey, (
            f"The ledger does not hold the rotated BLS key: {ledger_bls_key}"
        )
        assert cluster_obj.g_query.get_epoch() == update_epoch, (
            "Ledger-state query crossed an epoch boundary after activation"
        )
        ledger_key_epoch = ledger_bls_key["bksRegisteredIn"]
        if ledger_key_epoch == update_epoch and isinstance(ledger_bls_key["bksKey"], dict):
            # On the older ledger that stored the key with its proof, confirm the
            # pre-#6310 order independently of the stamp: the new key is already in mark.
            mark_snapshot = ledger_state["esSnapshots"]["pstakeMark"]["snapShot"]
            mark_pool = mark_snapshot["stakePoolsSnapShot"].get(pool_id_hex, {})
            if bls.get_bls_pub_key(bls_key_state=mark_pool.get("blsKey")) == new_vkey:
                pytest.skip("This ledger applies pool updates before the mark snapshot (#6310)")
        assert ledger_key_epoch == mark_epoch, (
            f"The ledger stamped the rotated BLS key with epoch {ledger_key_epoch}, "
            f"expected {mark_epoch}"
        )

        # The update reaches mark at the second boundary, but neither committee
        # is seated from that snapshot yet.
        for epoch in range(update_epoch, mark_epoch + 1):
            cluster_obj.wait_for_epoch(epoch_no=epoch, padding_seconds=5, future_is_ok=False)
            seat = leios.get_committee_seat(cluster_obj=cluster_obj, pool_id=pool_id)
            assert seat, f"The pool holds no Leios committee seat in epoch {epoch}"
            assert bls.get_bls_pub_key(bls_key_state=seat.get("key")) == orig_vkey, (
                f"The Leios committee of epoch {epoch} doesn't hold the original BLS key: {seat}"
            )
            assert seat.get("voting") is True, (
                f"The pool is not voting with the original BLS key in epoch {epoch}: {seat}"
            )

        # The snapshot containing the new key reaches set at the third boundary.
        this_epoch = cluster_obj.wait_for_epoch(
            epoch_no=rotate_epoch + bls.BLS_ACTIVATION_EPOCHS,
            padding_seconds=5,
            future_is_ok=False,
        )
        seat = leios.get_committee_seat(cluster_obj=cluster_obj, pool_id=pool_id)
        assert seat, f"The pool holds no Leios committee seat in epoch {this_epoch}"
        assert bls.get_bls_pub_key(bls_key_state=seat.get("key")) == new_vkey, (
            f"The Leios committee of epoch {this_epoch} doesn't hold the rotated BLS key: {seat}"
        )
        assert (seat.get("key") or {}).get("bksRegisteredIn") == mark_epoch, (
            f"The committee seat holds an unexpected registration epoch: {seat}"
        )
        assert seat.get("voting") is True, (
            f"The pool is not voting with the rotated BLS key in epoch {this_epoch}: {seat}"
        )

        # The rotation resubmits every pool parameter, so mistakes show up as changes here.
        pool_params = cluster_obj.g_query.get_pool_state(stake_pool_id=pool_id).pool_params
        assert not clusterlib_utils.check_pool_data(
            pool_params=pool_params, pool_creation_data=pool_creation_out.pool_data
        )

    @allure.link(helpers.get_vcs_link())
    @pytest.mark.long
    def test_reregister_same_bls_key(
        self,
        cluster: clusterlib.ClusterLib,
        cluster_manager: cluster_management.ClusterManager,
        request: FixtureRequest,
    ):
        """Check that re-registering the same BLS key preserves its registration epoch.

        Re-registering a key the pool already holds does not restart its lifetime
        clock. Only a changed key is stamped with the epoch the update takes effect in.

        * Register a new stake pool with a BLS key and delegate owner stake to it
        * Re-register the pool in the next epoch with the same BLS key
        * Check that after the epoch boundary both the registered key and its original
          registration epoch are unchanged
        """
        cluster_obj = cluster
        common.skip_on_long_epochs(cluster_obj=cluster_obj, epochs=2)
        temp_template = common.get_test_id(cluster_obj)

        pool_creation_out, reg_epoch, orig_vkey = register_pool_with_bls_key(
            cluster_obj=cluster_obj,
            cluster_manager=cluster_manager,
            temp_template=temp_template,
            request=request,
        )
        pool_id = pool_creation_out.stake_pool_id

        bls_key = bls.get_registered_bls_key(cluster_obj=cluster_obj, pool_id=pool_id)
        assert bls_key, "The newly registered pool has no BLS key"
        assert bls_key["bksRegisteredIn"] == reg_epoch, (
            f"The BLS key was registered in epoch {bls_key['bksRegisteredIn']} instead of "
            f"{reg_epoch}"
        )

        # Re-register in a later epoch, so an incorrect timestamp reset is observable
        cluster_obj.wait_for_epoch(epoch_no=reg_epoch + 1, padding_seconds=5)
        clusterlib_utils.wait_for_epoch_interval(
            cluster_obj=cluster_obj,
            start=5,
            stop=common.get_epoch_stop_sec_buffer(cluster_obj=cluster_obj),
        )
        rereg_epoch = cluster_obj.g_query.get_epoch()

        rotate_bls_key(
            cluster_obj=cluster_obj,
            pool_creation_out=pool_creation_out,
            bls_skey_file=get_pool_bls_key_pair(pool_creation_out=pool_creation_out).skey_file,
            tx_name=f"{temp_template}_rereg",
            cert_suffix="rereg",
        )

        assert cluster_obj.g_query.get_epoch() == rereg_epoch, (
            "The re-registration took longer than expected and would affect other checks"
        )

        cluster_obj.wait_for_epoch(epoch_no=rereg_epoch + 1, padding_seconds=5)
        bls_key = bls.get_registered_bls_key(cluster_obj=cluster_obj, pool_id=pool_id)
        assert bls.get_bls_pub_key(bls_key_state=bls_key) == orig_vkey, (
            f"The registered BLS key changed: {bls_key}"
        )
        assert bls_key["bksRegisteredIn"] == reg_epoch, (
            f"Re-registering the same BLS key changed its registration epoch from "
            f"{reg_epoch} to {bls_key['bksRegisteredIn']}"
        )

    @allure.link(helpers.get_vcs_link())
    @pytest.mark.long
    @pytest.mark.usefixtures("require_committee_details")
    def test_drop_and_restore_bls_key(
        self,
        cluster: clusterlib.ClusterLib,
        cluster_conway_cmd: clusterlib.ClusterLib,
        cluster_manager: cluster_management.ClusterManager,
        request: FixtureRequest,
        subtests: pytest_subtests.SubTests,
    ):
        """Drop the BLS key of a pool with a Conway-era certificate, then rotate one back in.

        A Conway-era pool registration certificate carries no BLS key, and the Dijkstra
        ledger accepts it as a pool update - it just leaves the pool without a voting
        key. The pool keeps its committee seat, so this is the "seated but keyless" case
        an operator ends up in, reached on purpose. Rotating a key back in is the way out
        of it.

        `test_pools.TestCompatibility.test_pool_registration_conway_cert` covers the
        same certificate as a *first* registration, where the pool simply never had a
        key. What is checked here is the update path that takes a key away, and what the
        committee makes of the pool afterwards.

        * Register a new stake pool with a BLS key and delegate owner stake to it
        * Re-register the pool in the same epoch with a Conway-era certificate, which
          carries no BLS key
        * Check that after the epoch boundary the pool has no registered BLS key
        * Check that once the update reaches the committee, the pool still holds a seat
          with no key and cannot vote, including in the raw committee query
        * Re-register the pool with a freshly generated BLS key
        * Check that after the epoch boundary the pool holds the new key again
        """
        cluster_obj = cluster
        common.skip_on_long_epochs(cluster_obj=cluster_obj, epochs=bls.BLS_ACTIVATION_EPOCHS + 1)
        temp_template = common.get_test_id(cluster_obj)

        # The registration and the certificate that drops the key have to land in the
        # same epoch, so that the drop is applied on the very next boundary
        pool_creation_out, reg_epoch, __ = register_pool_with_bls_key(
            cluster_obj=cluster_obj,
            cluster_manager=cluster_manager,
            temp_template=temp_template,
            request=request,
        )
        pool_id = pool_creation_out.stake_pool_id

        assert bls.get_registered_bls_key(cluster_obj=cluster_obj, pool_id=pool_id), (
            "The newly registered pool has no BLS key"
        )

        # A Conway-era certificate has no `--bls-signing-key-file` argument at all, so
        # the cert is generated with the `conway` command era and submitted as usual
        pool_reg_cert_file = cluster_conway_cmd.g_stake_pool.gen_pool_registration_cert(
            pool_data=dataclasses.replace(
                pool_creation_out.pool_data,
                pool_name=f"{pool_creation_out.pool_data.pool_name}_nobls",
            ),
            vrf_vkey_file=pool_creation_out.vrf_key_pair.vkey_file,
            cold_vkey_file=pool_creation_out.cold_key_pair.vkey_file,
            owner_stake_vkey_files=[p.stake.vkey_file for p in pool_creation_out.pool_owners],
        )
        cert_cbor = clusterlib_utils.load_envelope_cbor(envelope_file=pool_reg_cert_file)
        assert len(cert_cbor) == common.POOL_REG_CERT_CONWAY_ITEMS, (
            f"Unexpected pool registration certificate: {cert_cbor}"
        )

        tx_files = clusterlib.TxFiles(
            certificate_files=[pool_reg_cert_file],
            signing_key_files=[
                *[p.payment.skey_file for p in pool_creation_out.pool_owners],
                *[p.stake.skey_file for p in pool_creation_out.pool_owners],
                pool_creation_out.cold_key_pair.skey_file,
            ],
        )
        tx_raw_drop_bls = cluster_obj.g_transaction.send_tx(
            src_address=pool_creation_out.pool_owners[0].payment.address,
            tx_name=f"{temp_template}_drop_bls",
            tx_files=tx_files,
            deposit=0,  # no additional deposit, the pool is already registered
        )

        node_consistency.check_tx_on_all_nodes(
            cluster_obj=cluster_obj, tx_raw_output=tx_raw_drop_bls
        )
        assert cluster_obj.g_query.get_epoch() == reg_epoch, (
            "The pool setup took longer than expected and would affect other checks"
        )

        # The update takes effect on the epoch boundary
        drop_epoch = cluster_obj.wait_for_epoch(epoch_no=reg_epoch + 1, padding_seconds=5)
        assert not bls.get_registered_bls_key(cluster_obj=cluster_obj, pool_id=pool_id), (
            "The pool still has a registered BLS key"
        )

        # A pool with no key is still seated. Report this check separately so restoration
        # still runs if the available queries cannot identify the seat.
        this_epoch = cluster_obj.wait_for_epoch(
            epoch_no=reg_epoch + bls.BLS_ACTIVATION_EPOCHS,
            padding_seconds=5,
            future_is_ok=False,
        )
        with subtests.test(node_key="keyless committee seat"):
            seat = leios.get_committee_seat(cluster_obj=cluster_obj, pool_id=pool_id)
            assert seat, f"The pool holds no Leios committee seat in epoch {this_epoch}"
            assert seat.get("key") is None, (
                f"The keyless pool got a key on the Leios committee of epoch {this_epoch}: {seat}"
            )
            assert seat.get("voting") is False, (
                f"The keyless pool is voting in epoch {this_epoch}: {seat}"
            )

        _check_raw_nonvoting_seat(
            cluster=cluster_obj, pool_id=pool_id, registered_vkey=None, subtests=subtests
        )

        # Rotating a key in is the way back out of the keyless state
        clusterlib_utils.wait_for_epoch_interval(
            cluster_obj=cluster_obj,
            start=5,
            stop=common.get_epoch_stop_sec_buffer(cluster_obj=cluster_obj),
        )
        restore_epoch = cluster_obj.g_query.get_epoch()
        assert restore_epoch > drop_epoch, "The check of the keyless pool took longer than expected"

        new_bls_key_pair = cluster_obj.g_node.gen_bls_key_pair(node_name=f"{temp_template}_new")
        new_vkey = bls.get_vkey_hex(vkey_file=new_bls_key_pair.vkey_file)

        rotate_bls_key(
            cluster_obj=cluster_obj,
            pool_creation_out=pool_creation_out,
            bls_skey_file=new_bls_key_pair.skey_file,
            tx_name=f"{temp_template}_restore",
            cert_suffix="restore",
        )

        assert cluster_obj.g_query.get_epoch() == restore_epoch, (
            "The restore took longer than expected and would affect other checks"
        )

        cluster_obj.wait_for_epoch(epoch_no=restore_epoch + 1, padding_seconds=5)
        bls_key = bls.get_registered_bls_key(cluster_obj=cluster_obj, pool_id=pool_id)
        assert bls.get_bls_pub_key(bls_key_state=bls_key) == new_vkey, (
            f"The BLS key was not restored: {bls_key}"
        )
        mark_epoch = restore_epoch + bls.BLS_UPDATE_MARK_EPOCHS
        assert bls_key["bksRegisteredIn"] == mark_epoch, (
            f"The restored BLS key is stamped with epoch {bls_key['bksRegisteredIn']} instead of "
            f"{mark_epoch}"
        )


class TestBlsKeyExpiration:
    """Tests for the expiration of a registered BLS key."""

    @allure.link(helpers.get_vcs_link())
    @pytest.mark.order(5)
    @pytest.mark.xdist_split(markers.XdSplits.heavy)
    @pytest.mark.long
    def test_expired_bls_key(
        self,
        cluster_short_bls_keyage: clusterlib.ClusterLib,
        cluster_manager: cluster_management.ClusterManager,
        subtests: pytest_subtests.SubTests,
    ):
        """Test that a BLS key expires, and that rotating it in time prevents that.

        * Start a local cluster instance whose KES setup gives the BLS keys a lifetime of
          only `SHORT_MAX_KEY_AGE` epochs, so the keys the cluster pools registered on
          startup expire during the test
        * Refresh the operational certificates of all pools before the rotation, while
          the startup KES keys are still valid
        * Rotate the BLS key of one pool, early enough for the rotated key to be seated
          before the original keys expire
        * Refresh the operational certificates again after rotation so the pools can
          keep forging through the BLS expiration checks
        * Check that in the last epoch before the expiration every pool is voting, and
          that the rotated pool is voting with its new key
        * Check that in the expiration epoch the pools that didn't rotate are still
          seated, with their key reported and not voting, while the rotated pool keeps
          voting. Check whether the raw query retains a known expired key.
        """
        cluster = cluster_short_bls_keyage
        temp_template = common.get_test_id(cluster)

        max_key_age = bls.get_max_key_age(cluster_obj=cluster)
        assert max_key_age == SHORT_MAX_KEY_AGE, (
            f"The cluster instance gives BLS keys a lifetime of {max_key_age} epochs, "
            f"expected {SHORT_MAX_KEY_AGE}"
        )

        rotated_pool_name = cluster_management.Resources.POOL1
        rotated_pool_rec = cluster_manager.cache.addrs_data[rotated_pool_name]
        rotated_pool_id = delegation.get_pool_id(
            cluster_obj=cluster,
            addrs_data=cluster_manager.cache.addrs_data,
            pool_name=rotated_pool_name,
        )
        expired_pool_ids = {
            p: delegation.get_pool_id(
                cluster_obj=cluster,
                addrs_data=cluster_manager.cache.addrs_data,
                pool_name=p,
            )
            for p in cluster_management.Resources.ALL_POOLS
            if p != rotated_pool_name
        }
        if not expired_pool_ids:
            pytest.skip("The BLS expiry test needs a second pool whose key can expire")

        # The keys the pools registered on cluster startup all expire at the same epoch.
        # The test puts every pool on that one schedule, which holds only while they
        # really do share a registration epoch: the check that every pool still votes in
        # `expire_epoch - 1` and the check that none of them does in `expire_epoch` are
        # contradictory as soon as the stamps differ, so it is asserted and not assumed.
        reg_epochs: dict[str, int] = {}
        registered_vkeys: dict[str, str] = {}
        for pool_name, pool_id in (
            (rotated_pool_name, rotated_pool_id),
            *expired_pool_ids.items(),
        ):
            pool_bls_key = bls.get_registered_bls_key(cluster_obj=cluster, pool_id=pool_id)
            assert pool_bls_key, f"The pool '{pool_name}' has no registered BLS key"
            reg_epochs[pool_name] = pool_bls_key["bksRegisteredIn"]
            vkey = bls.get_bls_pub_key(bls_key_state=pool_bls_key)
            assert vkey, f"The pool '{pool_name}' has no registered verification key"
            registered_vkeys[pool_name] = vkey

        assert len(set(reg_epochs.values())) == 1, (
            "The pools registered their BLS keys in different epochs, so their keys don't "
            f"all expire in the same one: {reg_epochs}"
        )
        expire_epoch = reg_epochs[rotated_pool_name] + max_key_age

        # The rotated key has to be seated before `expire_epoch`, and the rotation needs
        # `bls.BLS_ACTIVATION_EPOCHS` epoch boundaries to get there
        rotate_epoch = expire_epoch - bls.BLS_ACTIVATION_EPOCHS - 1
        # The operational certificates are refreshed before the rotation, while the KES
        # keys of the pools are still valid
        refresh_epoch = rotate_epoch - 1

        # Both waits below are no-ops once the instance is past their epoch, and the
        # test would then burn an opcert refresh and an epoch wait before noticing
        this_epoch = cluster.g_query.get_epoch()
        if this_epoch > refresh_epoch:
            pytest.skip(
                f"The cluster instance is already in epoch {this_epoch}, past the epoch "
                f"{refresh_epoch} in which the operational certificates have to be refreshed "
                f"for the BLS keys to expire on schedule in epoch {expire_epoch}"
            )

        # The node restart drops the connections to the other nodes
        log_errors.add_ignore_rule(
            files_glob="*.stdout",
            regex="MuxBearerClosed",
            ignore_file_id=cluster_manager.worker_id,
        )

        node_names = [p.replace("node-", "") for p in cluster_management.Resources.ALL_POOLS]
        cluster.wait_for_epoch(epoch_no=refresh_epoch, padding_seconds=5)
        kes.refresh_opcerts(
            cluster_obj=cluster,
            cluster_manager=cluster_manager,
            node_names=node_names,
            name_template=f"{temp_template}_pre_rotation",
        )
        # The restarted nodes are queried right after, so give them a chance to come up
        cluster.wait_for_new_block(new_blocks=2)

        # Rotate the BLS key of one pool, so that its seat outlives the expiration of
        # the keys the other pools registered on startup
        cluster.wait_for_epoch(epoch_no=rotate_epoch, padding_seconds=5)
        clusterlib_utils.wait_for_epoch_interval(
            cluster_obj=cluster, start=5, stop=common.get_epoch_stop_sec_buffer(cluster_obj=cluster)
        )
        assert cluster.g_query.get_epoch() == rotate_epoch, (
            f"Missed the window for rotating the BLS key in epoch {rotate_epoch}"
        )

        new_bls_key_pair = cluster.g_node.gen_bls_key_pair(node_name=f"{temp_template}_new")
        new_vkey = bls.get_vkey_hex(vkey_file=new_bls_key_pair.vkey_file)

        pool_owner = clusterlib.PoolUser(
            payment=rotated_pool_rec["payment"], stake=rotated_pool_rec["stake"]
        )
        # The pool owner pays for the rotation transaction
        faucet.fund_from_faucet(
            pool_owner.payment,
            cluster_obj=cluster,
            all_faucets=cluster_manager.cache.addrs_data,
            amount=900_000_000,
            tx_name=f"{temp_template}_fund_owner",
            force=True,
        )

        bls.reregister_cluster_pool(
            cluster_obj=cluster,
            pool_rec=rotated_pool_rec,
            pool_name=rotated_pool_name,
            pool_id=rotated_pool_id,
            bls_skey_file=new_bls_key_pair.skey_file,
            tx_name=f"{temp_template}_rotate",
        )

        assert cluster.g_query.get_epoch() == rotate_epoch, (
            "The rotation took longer than expected and would affect other checks"
        )

        # A pre-rotation opcert can expire at the BLS expiration boundary. Refresh
        # again while the pools can still forge, without changing their BLS keys.
        cluster.wait_for_epoch(epoch_no=rotate_epoch + 1, padding_seconds=5)
        kes.refresh_opcerts(
            cluster_obj=cluster,
            cluster_manager=cluster_manager,
            node_names=node_names,
            name_template=f"{temp_template}_post_rotation",
            reuse_unadopted=True,
        )
        cluster.wait_for_new_block(new_blocks=2)

        # The last epoch in which the keys registered on startup are still honoured
        # Overshooting lands in the expiration epoch, where the pools that didn't rotate
        # are guaranteed not to be voting
        this_epoch = cluster.wait_for_epoch(
            epoch_no=expire_epoch - 1, padding_seconds=5, future_is_ok=False
        )
        errors: list[str] = []

        check_seat_voting(
            cluster_obj=cluster,
            pool_name=rotated_pool_name,
            pool_id=rotated_pool_id,
            epoch=this_epoch,
            errors=errors,
            expected_vkey=new_vkey,
        )
        for pool_name, pool_id in expired_pool_ids.items():
            check_seat_voting(
                cluster_obj=cluster,
                pool_name=pool_name,
                pool_id=pool_id,
                epoch=this_epoch,
                errors=errors,
                context=f", which is before its BLS key expires in epoch {expire_epoch}",
            )

        assert not errors, "\n".join(errors)

        # The keys registered on startup are past their lifetime in this epoch
        this_epoch = cluster.wait_for_epoch(epoch_no=expire_epoch, padding_seconds=5)

        check_seat_voting(
            cluster_obj=cluster,
            pool_name=rotated_pool_name,
            pool_id=rotated_pool_id,
            epoch=this_epoch,
            errors=errors,
            expected_vkey=new_vkey,
            context=f", although its BLS key was rotated in epoch {rotate_epoch}",
        )
        for pool_name, pool_id in expired_pool_ids.items():
            check_seat_keyless(
                cluster_obj=cluster,
                pool_name=pool_name,
                pool_id=pool_id,
                epoch=this_epoch,
                errors=errors,
            )

        assert not errors, "\n".join(errors)

        expired_pool = next(iter(expired_pool_ids))
        _check_raw_nonvoting_seat(
            cluster=cluster,
            pool_id=expired_pool_ids[expired_pool],
            registered_vkey=registered_vkeys[expired_pool],
            subtests=subtests,
        )


class TestBlsKeyRotationVoting:
    """End to end test of the BLS key rotation procedure on a block producing pool."""

    @allure.link(helpers.get_vcs_link())
    @pytest.mark.skipif(bool(leios.SKIP_REASON), reason=leios.SKIP_REASON)
    @markers.SKIPIF_ON_TESTNET
    # Scheduled at the end of the testrun, after `test_leios_blocks`, so that the
    # cluster instance is already past `leios.VOTING_START_EPOCH` and so that the epochs
    # in which this test keeps a pool from voting come last
    @pytest.mark.order(-9)
    @pytest.mark.xdist_split(markers.XdSplits.heavy)
    @pytest.mark.long
    def test_rotation_pair_keeps_voting(
        self,
        cluster_leios_singleton: clusterlib.ClusterLib,
        cluster_manager: cluster_management.ClusterManager,
        subtests: pytest_subtests.SubTests,
    ):
        """Rotate the BLS key of a block producing pool and check that it keeps voting.

        The ledger swaps the seated key on an epoch boundary, while the node votes with
        whatever `--shelley-bls-key` it was started with. Handing the node both keys as a
        JSON array - the rotation pair - is what bridges that boundary: the node casts a
        vote for every seat any of its keys holds, so it votes with the old key in the
        epoch that still has the old key seated, and with the new one from the next epoch
        on.

        * Wait for the epoch in which the voting committee becomes active
        * Rotate the BLS key of the pool by re-registering it, and restart the node with
          both the old and the new key in one file
        * Check that in the last epoch before activation the committee still holds the old
          key, and that the pool votes
        * Check that in the epoch after that the committee holds the new key, and that
          the pool still votes
        * Restart the node with the old key alone and check that it declines to vote,
          because the key it holds no longer matches its committee seat
        * Restart the node with the new key alone - the cut over an operator does once
          the rotation is seated - and check that the pool votes again
        """
        cluster = cluster_leios_singleton
        temp_template = common.get_test_id(cluster)

        pool_name = cluster_management.Resources.POOL_FOR_OFFLINE
        node_name = pool_name.replace("node-", "")
        pool_rec = cluster_manager.cache.addrs_data[pool_name]
        pool_id = delegation.get_pool_id(
            cluster_obj=cluster,
            addrs_data=cluster_manager.cache.addrs_data,
            pool_name=pool_name,
        )

        node_bls_key_pair = pool_rec.get("bls_key_pair")
        assert node_bls_key_pair is not None, (
            f"The pool '{pool_name}' was set up without a BLS key pair"
        )

        pool_log = cluster_nodes.get_cluster_env().state_dir / f"{node_name}.stdout"
        assert pool_log.exists(), f"The pool log file '{pool_log}' doesn't exist"

        # The key the node currently runs with. Keep a copy - it goes into the rotation
        # pair, and the node is started with it alone later on.
        orig_skey_file = pl.Path(
            shutil.copy(node_bls_key_pair.skey_file, f"{temp_template}_orig_bls.skey")
        )
        orig_vkey = bls.get_vkey_hex(vkey_file=node_bls_key_pair.vkey_file)
        assert (
            bls.get_bls_pub_key(
                bls_key_state=bls.get_registered_bls_key(cluster_obj=cluster, pool_id=pool_id)
            )
            == orig_vkey
        ), f"The key registered by the pool '{pool_name}' is not the one its node runs with"

        # No pool can vote before the committee is seated for the first time
        cluster.wait_for_epoch(epoch_no=leios.VOTING_START_EPOCH, padding_seconds=5)

        # Restarting the nodes drops the connections between them
        log_errors.add_ignore_rule(
            files_glob="*.stdout",
            regex="MuxBearerClosed",
            ignore_file_id=cluster_manager.worker_id,
        )

        # No `respin_on_failure` here: the cluster fixture already marked the instance
        # for respin, because the pool ends up rotated either way.

        # The rotation and the check that it is still pending must not be split by an
        # epoch boundary
        clusterlib_utils.wait_for_epoch_interval(
            cluster_obj=cluster, start=5, stop=common.get_epoch_stop_sec_buffer(cluster_obj=cluster)
        )
        rotate_epoch = cluster.g_query.get_epoch()

        new_bls_key_pair = cluster.g_node.gen_bls_key_pair(node_name=f"{temp_template}_new")
        new_vkey = bls.get_vkey_hex(vkey_file=new_bls_key_pair.vkey_file)
        assert new_vkey != orig_vkey, "The generated BLS key is the same as the original one"

        pool_owner = clusterlib.PoolUser(payment=pool_rec["payment"], stake=pool_rec["stake"])
        # The pool owner pays for the rotation transaction
        faucet.fund_from_faucet(
            pool_owner.payment,
            cluster_obj=cluster,
            all_faucets=cluster_manager.cache.addrs_data,
            amount=900_000_000,
            tx_name=f"{temp_template}_fund_owner",
            force=True,
        )

        bls.reregister_cluster_pool(
            cluster_obj=cluster,
            pool_rec=pool_rec,
            pool_name=pool_name,
            pool_id=pool_id,
            bls_skey_file=new_bls_key_pair.skey_file,
            tx_name=f"{temp_template}_rotate",
        )

        assert cluster.g_query.get_epoch() == rotate_epoch, (
            "The rotation took longer than expected and would affect other checks"
        )
        assert (
            get_future_bls_key(cluster_obj=cluster, pool_id=pool_id).get("blsPubKey") == new_vkey
        ), "The new BLS key is not pending in `futurePoolParams`"

        # Hand the node both keys, so it can vote with whichever one the committee
        # holds. A single key would leave the pool unable to vote on one side of activation.
        bundle_file = write_bls_key_bundle(
            key_files=[orig_skey_file, new_bls_key_pair.skey_file],
            out_file=pl.Path(f"{temp_template}_bls_pair.skey"),
        )
        install_node_bls_key(cluster_obj=cluster, key_file=bundle_file, key_pair=node_bls_key_pair)

        pair_errors: list[str] = []
        pair_skip_reasons: list[str] = []

        # At the last boundary before activation, the new key is in mark and the
        # original key still votes. Check the two epochs adjacent to the cutover.
        activation_epoch = rotate_epoch + bls.BLS_ACTIVATION_EPOCHS
        this_epoch = cluster.wait_for_epoch(
            epoch_no=activation_epoch - 1, padding_seconds=5, future_is_ok=False
        )
        seat = leios.get_committee_seat(cluster_obj=cluster, pool_id=pool_id)
        assert bls.get_bls_pub_key(bls_key_state=seat.get("key")) == orig_vkey, (
            f"The Leios committee of epoch {this_epoch} doesn't hold the original BLS key "
            f"of '{pool_name}': {seat}"
        )
        found, problems = search_voting_activity(cluster_obj=cluster, logfile=pool_log)
        check_voted(
            found=found,
            problems=problems,
            errors=pair_errors,
            skip_reasons=pair_skip_reasons,
            description=f"with the original key of the rotation pair in epoch {this_epoch}",
        )

        # The next boundary seats the rotated key.
        this_epoch = cluster.wait_for_epoch(
            epoch_no=activation_epoch, padding_seconds=5, future_is_ok=False
        )
        seat = leios.get_committee_seat(cluster_obj=cluster, pool_id=pool_id)
        assert bls.get_bls_pub_key(bls_key_state=seat.get("key")) == new_vkey, (
            f"The Leios committee of epoch {this_epoch} doesn't hold the rotated BLS key "
            f"of '{pool_name}': {seat}"
        )
        found, problems = search_voting_activity(cluster_obj=cluster, logfile=pool_log)
        check_voted(
            found=found,
            problems=problems,
            errors=pair_errors,
            skip_reasons=pair_skip_reasons,
            description=f"with the rotated key of the rotation pair in epoch {this_epoch}",
        )

        # The rotated key stays the seated one from here on, so the two checks below
        # don't depend on an epoch boundary. Both node restarts are done before any
        # of their results is asserted on, so that a failed check cannot leave the
        # node running with a key that is not the registered one.
        install_node_bls_key(
            cluster_obj=cluster, key_file=orig_skey_file, key_pair=node_bls_key_pair
        )
        stale_found, stale_problems = search_voting_activity(
            cluster_obj=cluster,
            logfile=pool_log,
            within_epoch=False,
            full_window=True,
            include_not_on_committee=True,
        )

        # The cut over an operator does once the rotation is seated: drop the old key
        install_node_bls_key(
            cluster_obj=cluster,
            key_file=new_bls_key_pair.skey_file,
            key_pair=node_bls_key_pair,
            vkey_file=new_bls_key_pair.vkey_file,
        )
        cutover_found, cutover_problems = search_voting_activity(
            cluster_obj=cluster, logfile=pool_log, within_epoch=False
        )

        # Every phase collected its evidence above, so each one reports on its own -
        # an inconclusive rotation pair must not hide the outcome of the two cut overs
        report_subtest(
            subtests=subtests,
            name="rotation pair",
            errors=pair_errors,
            skip_reasons=pair_skip_reasons,
        )

        stale_errors: list[str] = []
        stale_skip_reasons: list[str] = []
        if leios.MSG_VOTED in stale_found:
            stale_errors.append(
                f"The pool '{pool_name}' voted while its node held only the old BLS key, "
                "which no longer matches its committee seat."
            )
        # The ledger seat was checked above. Some node revisions report
        # NotOnCommittee when none of the node's keys matches that seat.
        elif not stale_found & frozenset(leios.NOT_VOTED_MSGS):
            # Without the pool declining to vote there may have been nothing to vote on,
            # and then the absence of votes says nothing
            stale_skip_reasons.append(
                f"The pool '{pool_name}' didn't report declining to vote with a key that "
                "holds no committee seat, so the absence of votes is inconclusive"
            )
            stale_skip_reasons.extend(stale_problems)
        report_subtest(
            subtests=subtests,
            name="old key alone",
            errors=stale_errors,
            skip_reasons=stale_skip_reasons,
        )

        cutover_errors: list[str] = []
        cutover_skip_reasons: list[str] = []
        check_voted(
            found=cutover_found,
            problems=cutover_problems,
            errors=cutover_errors,
            skip_reasons=cutover_skip_reasons,
            description="after the cut over to the rotated key alone",
        )
        report_subtest(
            subtests=subtests,
            name="new key alone",
            errors=cutover_errors,
            skip_reasons=cutover_skip_reasons,
        )
