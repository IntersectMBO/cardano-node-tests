import contextlib
import logging
import math
import os
import pathlib as pl
import shutil
import string
import sysconfig
import time
import typing as tp

import pytest
from _pytest.fixtures import FixtureRequest
from cardano_clusterlib import clusterlib

from cardano_node_tests.cluster_management import cluster_management
from cardano_node_tests.tests import issues
from cardano_node_tests.utils import artifacts
from cardano_node_tests.utils import cluster_nodes
from cardano_node_tests.utils import clusterlib_utils
from cardano_node_tests.utils import configuration
from cardano_node_tests.utils import helpers
from cardano_node_tests.utils import pytest_utils

LOGGER = logging.getLogger(__name__)

DATA_DIR = pl.Path(__file__).parent / "data"

COST_PROPOSAL_FILE = DATA_DIR / "cost_models_list_332_350_v2_v3.json"
BUILTIN_COST_PROPOSAL_FILE = DATA_DIR / "cost_models_list_369_v3_v4.json"

# Layout of a stake pool registration certificate, which is a CBOR array. The Dijkstra
# certificate has one item more than the Conway one - the BLS key with its proof of possession.
POOL_REG_CERT_CONWAY_ITEMS = 10
POOL_REG_CERT_DIJKSTRA_ITEMS = 11
POOL_REG_CERT_BLS_IX = 3

MAX_INT64 = (2**63) - 1
MAX_UINT64 = (2**64) - 1

ADDR_ALPHABET = string.ascii_lowercase + string.digits

# Publicly-hosted metadata/anchor URLs, used by both db-sync and cardano-cli
# whenever a test needs a publicly accessible URL (for pool metadata, DRep
# metadata or governance action anchors) rather than a cluster-local one. Each
# URL below points to the equivalent file under ``data/`` served from the public
# repo. Keep the raw-content paths short: some consumers cap the URL at 128 bytes.

# db-sync's off-chain fetcher rejects URLs whose host is one of localhost,
# 127.0.0.1, ::1, 10.*, or 192.168.* (see ``parseOffChainUrl`` in
# ``cardano-db-sync/src/Cardano/DbSync/OffChain/Http.hs``), so the cluster-local
# ``http://localhost:...`` URLs always fail and this public equivalent is needed.
PUBLIC_POOL_METADATA_URL = (
    "https://raw.githubusercontent.com/IntersectMBO/cardano-node-tests/master"
    "/cardano_node_tests/tests/data/pool_metadata.json"
)
PUBLIC_DREP_METADATA_URL = (
    "https://raw.githubusercontent.com/IntersectMBO/cardano-node-tests/master"
    "/cardano_node_tests/tests/data/drep_metadata_url.json"
)
PUBLIC_DREP_METADATA_IPFS = (
    "https://peach-accused-sloth-87.mypinata.cloud/ipfs"
    "/bafkreigphrowsgabffhrhhlnf3fufoxiomzm56qyynlxtbgbbpq2xpqwxa"
)
PUBLIC_ACTION_ANCHOR_URL = (
    "https://raw.githubusercontent.com/IntersectMBO/cardano-node-tests/master"
    "/cardano_node_tests/tests/data/ga_anchor.json"
)
# Off-chain voting anchor test vectors (valid-but-non-CIP and invalid-JSON). Short file names
# keep the raw-content URL under the 128-byte on-chain anchor limit. Like the URLs above, these
# resolve only once the data files land on the master branch.
PUBLIC_ACTION_ANCHOR_NONCONFORMANT_URL = (
    "https://raw.githubusercontent.com/IntersectMBO/cardano-node-tests/master"
    "/cardano_node_tests/tests/data/ga_anchor_nonconf.json"
)
PUBLIC_ACTION_ANCHOR_INVALID_URL = (
    "https://raw.githubusercontent.com/IntersectMBO/cardano-node-tests/master"
    "/cardano_node_tests/tests/data/ga_anchor_invalid.json"
)


# Intervals for `wait_for_epoch_interval` (negative values are counted from the end of an epoch)
if cluster_nodes.get_cluster_type().is_local:
    # Min time buffer at the end of an epoch, see `get_epoch_stop_sec_buffer`
    EPOCH_STOP_SEC_BUFFER_MIN = 40
    # Min length of the interval for getting ledger state info, see
    # `get_epoch_start_sec_ledger_state`
    EPOCH_LEDGER_STATE_WINDOW_SEC_MIN = 4
    # Time buffer at the end of an epoch after getting ledger state info
    EPOCH_STOP_SEC_LEDGER_STATE = -15
    # Maximal time a test is allowed to spend waiting for epochs
    MAX_EPOCHS_WAIT_SEC = 90 * 60
    # Slots between the tip and the end of the validity interval of a transaction
    TX_VALIDITY_SLOTS_OFFSET = 1_000
else:
    # We can be more generous on testnets
    EPOCH_STOP_SEC_BUFFER_MIN = 200
    EPOCH_LEDGER_STATE_WINDOW_SEC_MIN = 100
    EPOCH_STOP_SEC_LEDGER_STATE = -200
    MAX_EPOCHS_WAIT_SEC = 2 * 60 * 60
    # A public testnet can hold a transaction in the mempool for many minutes under load
    TX_VALIDITY_SLOTS_OFFSET = 3_000

# Number of mean block intervals in the time buffer at the end of an epoch. A tx can miss
# the next block (e.g. under Tx load), and there can be long gaps with no blocks.
EPOCH_STOP_BUFFER_BLOCKS = 12
# Number of mean block intervals in the interval for getting ledger state info, and in the
# margin after the point where the reward update must be completed
EPOCH_LEDGER_STATE_BLOCKS = 3


def require_test_app(tool: str) -> list[str]:
    """Return a runnable command for a test app or skip if it is unavailable."""
    if not (exe := shutil.which(tool)):
        pytest.skip(f"{tool} is not available on PATH")

    try:
        helpers.run_command([exe, "--help"])
    except RuntimeError as exc:
        # A manylinux wheel's loader may be missing on NixOS. PATH overrides
        # manage their own linkage, so only try the Nix loader for venv binaries.
        nix_bintools = os.environ.get("NIX_BINTOOLS")
        venv_exe = pl.Path(sysconfig.get_path("scripts")) / tool
        if not nix_bintools or pl.Path(exe).resolve() != venv_exe.resolve():
            pytest.skip(f"Cannot run {tool}: {exc}")

        loader_file = pl.Path(nix_bintools) / "nix-support" / "dynamic-linker"
        if not loader_file.is_file():
            pytest.skip(f"Cannot run {tool}: {exc}")

        try:
            loader = pl.Path(loader_file.read_text(encoding="utf-8").strip())
            command = [str(loader), "--library-path", str(loader.parent), exe]
            helpers.run_command([*command, "--help"])
        except (OSError, RuntimeError) as loader_exc:
            pytest.skip(f"Cannot run {tool}: {loader_exc}")
        return command

    return [exe]


def hypothesis_settings(max_examples: int = 100) -> tp.Any:
    import hypothesis  # noqa: PLC0415

    return hypothesis.settings(
        max_examples=max_examples,
        deadline=None,
        suppress_health_check=(
            hypothesis.HealthCheck.too_slow,
            hypothesis.HealthCheck.function_scoped_fixture,
            hypothesis.HealthCheck.filter_too_much,
        ),
    )


def unique_time_str() -> str:
    """Return unique string based on current timestamp.

    Useful for property-based tests as it isn't possible to use `random` module in hypothesis tests.
    """
    return str(time.time()).replace(".", "")[-8:]


def get_test_id(
    cluster_or_manager: clusterlib.ClusterLib | cluster_management.ClusterManager,
) -> str:
    """Return unique test ID - function name + assigned cluster instance + random string.

    Log the test ID into cluster manager log file.
    """
    if isinstance(cluster_or_manager, clusterlib.ClusterLib):
        cid_part = f"_ci{cluster_or_manager.cluster_id}"
        cm: cluster_management.ClusterManager = cluster_or_manager._cluster_manager  # type: ignore
    else:
        cid_part = ""
        cm = cluster_or_manager

    cinstance = str(cm._cluster_instance_num) if cm._cluster_instance_num != -1 else ""

    curr_test = pytest_utils.get_current_test()
    rand_str = clusterlib.get_rand_str(6)
    test_id = f"{curr_test.test_function}{curr_test.test_params}{cid_part}_{rand_str}"

    # Log test ID to cluster manager log file - getting test ID happens early
    # after the start of a test, so the log entry can be used for determining
    # time of the test start
    cm.log(f"c{cinstance}: got ID `{test_id}` for '{curr_test.full}'")

    return test_id


def get_fixture_cluster_obj(
    *, request: FixtureRequest, command_era: str = ""
) -> clusterlib.ClusterLib:
    """Create a `ClusterLib` instance for a test fixture and save its CLI coverage.

    Intended for test code only - it must be called from a pytest fixture, as it uses the
    fixture request for registering the teardown that saves the CLI coverage. Don't use it
    in framework code outside of fixtures.

    Use when a test needs its own `ClusterLib` instance, e.g. an instance that uses
    a different command era than the one provided by the `cluster` fixture. CLI coverage of
    instances created by `ClusterManager` is saved by the manager itself.

    Args:
        request: A pytest fixture request, used for registering the teardown and for
            accessing the pytest config.
        command_era: An era name to be used for CLI commands.

    Returns:
        A new `ClusterLib` instance.
    """
    cluster_obj = cluster_nodes.get_cluster_type().get_cluster_obj(command_era=command_era)
    request.addfinalizer(
        lambda: artifacts.save_cli_coverage(cluster_obj=cluster_obj, pytest_config=request.config)
    )
    return cluster_obj


def run_with_query_mismatch_check[T](func: tp.Callable[[], T]) -> T:
    """Run a callable, handling the known CLI certificate query mismatch.

    Return the callable's result on success. Fail or xfail for CLI issue 268,
    and re-raise any other CLI error.
    """
    try:
        ret = func()
    except clusterlib.CLIError as exc:
        str_exc = str(exc)

        if (
            " transaction build " in str_exc
            and "fromConsensusQueryResult: internal query mismatch" in str_exc
            and "--certificate-file" in str_exc
        ):
            issues.cli_268.finish_test()
        raise

    return ret


def is_fee_in_interval(fee: float, expected_fee: float, frac: float = 0.1) -> bool:
    """Check that the fee is within the expected range on local testnet.

    The fee is considered to be within the expected range if it is within the expected_fee +/- frac
    range.
    """
    # We have the fees calibrated only for local testnet
    if cluster_nodes.get_cluster_type().is_testnet:
        return True
    return helpers.is_in_interval(fee, expected_fee, frac=frac)


def skip_unless_local_fast() -> None:
    """Skip the test unless running on the `local_fast` testnet variant.

    Use in cluster fixtures that start a cluster instance from custom startup scripts
    (custom `scriptsdir`). The custom genesis is derived from the testnet variant scripts,
    and the tests are designed for the `local_fast` epoch and slot lengths.
    """
    if configuration.TESTNET_VARIANT != "local_fast":
        pytest.skip(
            "Runs only on the 'local_fast' testnet variant, "
            f"not on '{configuration.TESTNET_VARIANT}'"
        )


def get_epoch_stop_sec_buffer(*, cluster_obj: clusterlib.ClusterLib) -> int:
    """Return the time buffer at the end of an epoch, for the `stop` of `wait_for_epoch_interval`.

    The buffer is enough to do something that takes several transactions. It is derived from
    the mean block interval (`slotLength / activeSlotsCoeff`), so it scales with testnets
    that produce blocks slowly, but it is never shorter than `EPOCH_STOP_SEC_BUFFER_MIN`.
    It is capped at half of the epoch, so the interval in the epoch is never empty.

    Args:
        cluster_obj: An instance of `clusterlib.ClusterLib`.

    Returns:
        int: The buffer in seconds, as a negative number (counted from the end of an epoch).
    """
    block_interval_sec = clusterlib_utils.get_block_interval_sec(cluster_obj=cluster_obj)
    buffer_sec = max(
        EPOCH_STOP_SEC_BUFFER_MIN, math.ceil(EPOCH_STOP_BUFFER_BLOCKS * block_interval_sec)
    )
    return -min(buffer_sec, int(cluster_obj.epoch_length_sec // 2))


def get_epoch_start_sec_ledger_state(*, cluster_obj: clusterlib.ClusterLib) -> int:
    """Return the time when all ledger state info is available for the current epoch.

    Use as the `start` of `wait_for_epoch_interval`, with `EPOCH_STOP_SEC_LEDGER_STATE` as
    the `stop`. The interval is as late in the epoch as possible, and it is at least
    `EPOCH_LEDGER_STATE_BLOCKS` mean block intervals long (and at least
    `EPOCH_LEDGER_STATE_WINDOW_SEC_MIN`). The wait for the interval starts with a wait for
    a new block, and on testnets that produce blocks slowly the block can arrive only
    after a too narrow interval has already passed.

    The interval never starts before the reward update of the epoch is complete. The ledger
    forces the completion in the first block after `2 * 4k/f` slots of the epoch (`slotForce`
    in `rupdTransition`, cardano-ledger `Cardano/Ledger/Shelley/Rules/Rupd.hs`), so the
    interval starts at least `EPOCH_LEDGER_STATE_BLOCKS` mean block intervals
    after that point. The interval is shortened if needed.

    Args:
        cluster_obj: An instance of `clusterlib.ClusterLib`.

    Returns:
        int: The start of the interval in seconds, as a negative number (counted from the
            end of an epoch).
    """
    epoch_length_sec = float(cluster_obj.epoch_length_sec)
    block_interval_sec = clusterlib_utils.get_block_interval_sec(cluster_obj=cluster_obj)
    window_sec = max(
        EPOCH_LEDGER_STATE_WINDOW_SEC_MIN, EPOCH_LEDGER_STATE_BLOCKS * block_interval_sec
    )
    stop_sec = epoch_length_sec + EPOCH_STOP_SEC_LEDGER_STATE

    rupd_force_sec = (
        2
        * clusterlib_utils.get_randomness_stabilisation_window(cluster_obj=cluster_obj)
        * float(cluster_obj.slot_length)
    )
    rupd_done_sec = rupd_force_sec + EPOCH_LEDGER_STATE_BLOCKS * block_interval_sec

    start_sec = min(max(stop_sec - window_sec, rupd_done_sec), stop_sec)
    return math.ceil(start_sec - epoch_length_sec)


def is_epochs_wait_ok(
    cluster_obj: clusterlib.ClusterLib, epochs: float, max_wait_sec: float | None = None
) -> bool:
    """Check if waiting for `epochs` epochs fits into the maximal allowed wait time.

    Args:
        cluster_obj: An instance of `clusterlib.ClusterLib`.
        epochs: Worst-case number of epochs to wait for (including waits for epoch intervals).
        max_wait_sec: Maximal allowed wait time in seconds (optional, default:
            `MAX_EPOCHS_WAIT_SEC`).

    Returns:
        bool: True if the wait is acceptable, False otherwise.
    """
    max_wait_sec = MAX_EPOCHS_WAIT_SEC if max_wait_sec is None else max_wait_sec
    return bool(cluster_obj.epoch_length_sec * epochs <= max_wait_sec)


def skip_on_long_epochs(
    cluster_obj: clusterlib.ClusterLib, epochs: float, max_wait_sec: float | None = None
) -> None:
    """Skip the test if waiting for `epochs` epochs would take too long.

    Some testnets (e.g. the "leios_fast" local testnet variant, or public testnets) have epochs
    too long for tests that need to cross several epoch boundaries. The test is skipped when
    `epochs` times the epoch length exceeds `max_wait_sec`. The default `MAX_EPOCHS_WAIT_SEC`
    differs between local testnets and real testnets.

    Args:
        cluster_obj: An instance of `clusterlib.ClusterLib`.
        epochs: Worst-case number of epochs the test needs to wait for (including waits for
            epoch intervals).
        max_wait_sec: Maximal allowed wait time in seconds (optional, default:
            `MAX_EPOCHS_WAIT_SEC`). Use for selected tests where long runtime is tolerated.
    """
    max_wait_sec = MAX_EPOCHS_WAIT_SEC if max_wait_sec is None else max_wait_sec
    if is_epochs_wait_ok(cluster_obj=cluster_obj, epochs=epochs, max_wait_sec=max_wait_sec):
        return

    max_epoch_length_sec = max_wait_sec / epochs
    pytest.skip(
        f"Epoch is too long for waiting {epochs:.3g} epochs "
        f"(epoch length: {cluster_obj.epoch_length_sec / 60:.1f} min, "
        f"max allowed: {max_epoch_length_sec / 60:.1f} min)"
    )


@contextlib.contextmanager
def allow_unstable_error_messages() -> tp.Iterator[None]:
    """Catch AssertionError and either log it or raise it.

    Used in tests where error messages can vary between node/CLI versions.
    """
    if not configuration.ALLOW_UNSTABLE_ERROR_MESSAGES:
        yield
        return

    try:
        yield
    except AssertionError:
        LOGGER.exception("AssertionError suppressed")
