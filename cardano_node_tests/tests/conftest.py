import json
import logging
import os
import pathlib as pl
import shutil
import typing as tp

import pytest
from _pytest.config import Config
from _pytest.fixtures import FixtureRequest
from _pytest.fixtures import SubRequest
from _pytest.tmpdir import TempPathFactory
from cardano_clusterlib import clusterlib
from pytest_metadata.plugin import metadata_key
from xdist import workermanage

from cardano_node_tests.cluster_management import cluster_management
from cardano_node_tests.cluster_management import resources_management
from cardano_node_tests.tests import common
from cardano_node_tests.utils import artifacts
from cardano_node_tests.utils import cluster_nodes
from cardano_node_tests.utils import configuration
from cardano_node_tests.utils import dbsync_conn
from cardano_node_tests.utils import dbsync_queries
from cardano_node_tests.utils import ext_cluster_session
from cardano_node_tests.utils import governance_setup
from cardano_node_tests.utils import governance_utils
from cardano_node_tests.utils import helpers
from cardano_node_tests.utils import locking
from cardano_node_tests.utils import submit_utils
from cardano_node_tests.utils import temptools
from cardano_node_tests.utils import testnet_cleanup
from cardano_node_tests.utils.versions import VERSIONS

LOGGER = logging.getLogger(__name__)
INTERRUPTED_NAME = ".session_interrupted"

# Make sure there's enough time to stop all cluster instances at the end of session
workermanage.NodeManager.EXIT_TIMEOUT = 30  # pyright: ignore[reportAttributeAccessIssue]

# Use custom xdist scheduler
pytest_plugins = ("cardano_node_tests.pytest_plugins.xdist_scheduler",)


class LogsError(Exception):
    pass


def pytest_addoption(parser: tp.Any) -> None:
    parser.addoption(
        artifacts.CLI_COVERAGE_ARG,
        action="store",
        type=helpers.check_dir_arg,
        default="",
        help="Path to directory for storing coverage info",
    )
    parser.addoption(
        "--skipall",
        action="store_true",
        default=False,
        help="Skip all tests",
    )


def _set_metadata(config: tp.Any) -> None:
    """Record test run metadata for the HTML report."""
    metadata = config.stash[metadata_key]

    gha_server = os.environ.get("GITHUB_SERVER_URL")
    gha_repo = os.environ.get("GITHUB_REPOSITORY")
    gha_run_id = os.environ.get("GITHUB_RUN_ID")
    metadata["github actions url"] = (
        f"{gha_server}/{gha_repo}/actions/runs/{gha_run_id}"
        if gha_server and gha_repo and gha_run_id
        else ""
    )

    metadata["cardano-node"] = str(VERSIONS.node)
    metadata["cardano-node rev"] = VERSIONS.git_rev
    metadata["cardano-node ghc"] = VERSIONS.ghc
    metadata["cardano-cli"] = str(VERSIONS.cli)
    metadata["cardano-cli rev"] = VERSIONS.cli_git_rev
    metadata["cardano-cli ghc"] = VERSIONS.cli_ghc
    metadata["COMMAND_ERA"] = configuration.COMMAND_ERA
    metadata["TESTNET_VARIANT"] = configuration.TESTNET_VARIANT
    metadata["NUM_POOLS"] = str(configuration.NUM_POOLS)
    metadata["UTXO_BACKEND"] = configuration.UTXO_BACKEND
    metadata["MIXED_UTXO_BACKENDS"] = configuration.MIXED_UTXO_BACKENDS
    metadata["MAX_TESTS_PER_CLUSTER"] = configuration.MAX_TESTS_PER_CLUSTER
    # If not explicitly specified, the `CLUSTERS_COUNT` is calculated based on number of xdist
    # workers, which is not known yet by the time this fixture runs.
    if os.environ.get("CLUSTERS_COUNT") is not None:
        metadata["CLUSTERS_COUNT"] = configuration.CLUSTERS_COUNT
    if configuration.CONFIRM_BLOCKS_NUM:
        metadata["CONFIRM_BLOCKS_NUM"] = str(configuration.CONFIRM_BLOCKS_NUM)
    metadata["HAS_CC"] = str(configuration.HAS_CC)
    commit = helpers.get_current_commit()
    metadata["cardano-node-tests rev"] = commit
    metadata["cardano-node-tests url"] = f"{helpers.GITHUB_URL}/tree/{commit}"
    metadata["CARDANO_NODE_SOCKET_PATH"] = os.environ.get("CARDANO_NODE_SOCKET_PATH")
    metadata["cardano-cli exe"] = shutil.which("cardano-cli") or ""
    metadata["cardano-node exe"] = shutil.which("cardano-node") or ""
    metadata["cardano-submit-api exe"] = shutil.which("cardano-submit-api") or ""
    metadata["cardano-n2n-submit exe"] = shutil.which("cardano-n2n-submit") or ""
    metadata["create-script-context exe"] = shutil.which("create-script-context") or ""

    testrun_name = os.environ.get("TESTRUN_NAME")
    if testrun_name:
        metadata["TESTRUN_NAME"] = testrun_name
        metadata["CI_SKIP_PASSED"] = str(helpers.is_truthy_env_var("CI_SKIP_PASSED"))

    network_magic = configuration.NETWORK_MAGIC_LOCAL
    if configuration.BOOTSTRAP_DIR:
        with open(configuration.BOOTSTRAP_DIR / "genesis-shelley.json", encoding="utf-8") as in_fp:
            genesis = json.load(in_fp)
        network_magic = genesis["networkMagic"]
    metadata["network magic"] = network_magic

    metadata["HAS_DBSYNC"] = str(configuration.HAS_DBSYNC)
    if configuration.HAS_DBSYNC:
        metadata["db-sync"] = str(VERSIONS.dbsync)
        metadata["db-sync rev"] = VERSIONS.dbsync_git_rev
        metadata["db-sync ghc"] = VERSIONS.dbsync_ghc
        metadata["db-sync exe"] = shutil.which("cardano-db-sync") or ""

    metadata["HAS_SMASH"] = str(configuration.HAS_SMASH)
    if configuration.HAS_SMASH:
        metadata["smash"] = str(VERSIONS.smash)
        metadata["smash rev"] = VERSIONS.smash_git_rev
        metadata["smash ghc"] = VERSIONS.smash_ghc
        metadata["smash exe"] = shutil.which("cardano-smash-server") or ""


def _warn_on_setup() -> None:
    """Warn about unusual or unsupported test run setup."""
    if "nix/store" not in (shutil.which("cardano-cli") or ""):
        LOGGER.warning(" WARNING: Using `cardano-cli` from custom path!")
    if "nix/store" not in (shutil.which("cardano-node") or ""):
        LOGGER.warning(" WARNING: Using `cardano-node` from custom path!")
    if VERSIONS.transaction_era_name != VERSIONS.cluster_era_name:
        LOGGER.warning(
            " WARNING: Using cluster era '%s' with different transaction era '%s' "
            "is not supported!",
            VERSIONS.cluster_era_name,
            VERSIONS.transaction_era_name,
        )


def pytest_configure(config: tp.Any) -> None:
    helpers.check_cardano_node_socket_path()

    # Don't bother collecting metadata if all tests are skipped
    if config.getvalue("skipall"):
        return

    _set_metadata(config=config)

    # Warn only on the xdist controller, so the warnings are not repeated by every worker
    if not hasattr(config, "workerinput"):
        _warn_on_setup()


def _skip_all_tests(config: tp.Any, items: list) -> None:
    """Skip all tests if specified on command line.

    Can be used for collecting all tests and having "skipped" result before running them for real.
    This is useful when a test run is interrupted (for any reason) and needs to be restarted with
    just tests that were not run yet.
    """
    if not config.getvalue("skipall"):
        return

    # A `skipif` marker, because pytest evaluates `skipif` markers before plain `skip` markers.
    # A plain `skip` marker would lose to a `skipif` marker the test already has (e.g.
    # `SKIPIF_BUILD_EST_1199`) and the test would be registered under that marker's reason
    # instead of "collected, not run". Prepended (`append=False`) so it also takes precedence
    # over the test's own `skipif` markers.
    marker = pytest.mark.skipif(True, reason="collected, not run")

    for item in items:
        item.add_marker(marker, append=False)


@pytest.hookimpl(tryfirst=True)
def pytest_collection_modifyitems(config: tp.Any, items: list) -> None:
    # This hook must also run on xdist worker nodes - with xdist, only the workers collect
    # tests, and MARKEXPR filtering relies on the markers added here.
    skip_dbsync_marker = pytest.mark.skip(reason="db-sync not available")

    def _mark_needs_dbsync(item: tp.Any) -> None:
        """Mark 'needs_dbsync' test with additional markers."""
        if "needs_dbsync" not in item.keywords:
            return

        # All tests marked with 'needs_dbsync' are db-sync tests, and should be marked
        # with the 'dbsync' marker as well
        if "dbsync" not in item.keywords:
            item.add_marker(pytest.mark.dbsync)

        # Skip all tests that require db-sync when db-sync is not available
        if not configuration.HAS_DBSYNC:
            item.add_marker(skip_dbsync_marker)

    def _skip_disabled(item: tp.Any) -> None:
        """Skip disabled test."""
        if "disabled" not in item.keywords:
            return

        disabled_marker = list(item.iter_markers(name="disabled"))
        if not disabled_marker:
            return

        disabled_reason = disabled_marker[0].kwargs.get("reason") or "disabled test"
        item.add_marker(pytest.mark.skip(reason=f"DISABLED: {disabled_reason}"))

    for item in items:
        _mark_needs_dbsync(item)
        _skip_disabled(item)

    # This hook must never return before the dynamic markers above are added: MARKEXPR
    # filtering runs in a later `pytest_collection_modifyitems` implementation and may rely
    # on dynamically added markers such as `dbsync`, so the `--skipall` pass has to add them
    # too in order to collect exactly the same set of tests as the real run.
    _skip_all_tests(config=config, items=items)


@pytest.hookimpl(tryfirst=True)
def pytest_keyboard_interrupt() -> None:
    """Create a status file indicating that the test run was interrupted."""
    session_basetemp = temptools.get_basetemp()
    (session_basetemp / INTERRUPTED_NAME).touch()


@pytest.fixture(scope="session")
def init_pytest_temp_dirs(tmp_path_factory: TempPathFactory) -> None:
    """Init `PytestTempDirs`."""
    temptools.PytestTempDirs.init(tmp_path_factory=tmp_path_factory)


@pytest.fixture(scope="session")
def change_dir() -> None:
    """Change CWD to temp directory before running tests."""
    tmp_path = temptools.get_pytest_worker_tmp()
    os.chdir(tmp_path)
    LOGGER.info(f"Changed CWD to '{tmp_path}'.")


@pytest.fixture(scope="session")
def close_dbconn() -> tp.Generator[None]:
    """Close connection to db-sync database at the end of session."""
    yield
    dbsync_conn.close_all()


def _save_all_cluster_instances_artifacts(
    cluster_manager_obj: cluster_management.ClusterManager,
) -> None:
    """Save artifacts of all cluster instances after all tests are finished."""
    cluster_manager_obj.log("running `_save_all_cluster_instances_artifacts`")

    # Stop all cluster instances
    with helpers.ignore_interrupt():
        cluster_manager_obj.save_all_clusters_artifacts()


def _stop_all_cluster_instances(cluster_manager_obj: cluster_management.ClusterManager) -> None:
    """Stop all cluster instances after all tests are finished."""
    cluster_manager_obj.log("running `_stop_all_cluster_instances`")

    # Stop all cluster instances
    with helpers.ignore_interrupt():
        cluster_manager_obj.stop_all_clusters()


def _testnet_cleanup(pytest_root_tmp: pl.Path, pytest_config: Config) -> None:
    """Perform testnet cleanup at the end of session."""
    if not cluster_nodes.get_cluster_type().is_testnet:
        return

    # There's only one cluster instance for testnets, so we don't need to use cluster manager
    cluster_obj = cluster_nodes.get_cluster_type().get_cluster_obj()

    destdir = pytest_root_tmp.parent / f"cleanup-{pytest_root_tmp.stem}-{helpers.get_rand_str(8)}"
    destdir.mkdir(parents=True, exist_ok=True)

    try:
        with helpers.change_cwd(dir_path=destdir):
            testnet_cleanup.cleanup(cluster_obj=cluster_obj, location=pytest_root_tmp)
    finally:
        # Save CLI coverage collected by this `cluster_obj` instance
        artifacts.save_cli_coverage(cluster_obj=cluster_obj, pytest_config=pytest_config)


def _save_env_for_allure(pytest_config: Config) -> None:
    """Save environment info in a format for Allure."""
    alluredir = pytest_config.getoption("--alluredir")

    if not alluredir:
        return

    alluredir = configuration.LAUNCH_PATH / alluredir
    metadata = tp.cast(dict[str, tp.Any], pytest_config.stash[metadata_key])
    with open(alluredir / "environment.properties", "w+", encoding="utf-8") as infile:
        for k, v in metadata.items():
            if isinstance(v, dict):
                continue
            name = k.replace(" ", ".")
            infile.write(f"{name}={v}\n")


@pytest.fixture(scope="session")
def testenv_setup_teardown(worker_id: str, request: FixtureRequest) -> tp.Generator[None]:
    """Setup and teardown test environment."""
    pytest_root_tmp = temptools.get_pytest_root_tmp()
    session_basetemp = temptools.get_basetemp()
    running_session_glob = ".running_session"

    # Make sure the external cluster is not used by multiple pytest invocations at the same time
    if configuration.USE_EXTERNAL_CLUSTER:
        ext_cluster_session.claim_session()

    with locking.FileLockIfXdist(f"{pytest_root_tmp}/{cluster_management.CLUSTER_LOCK}"):
        # Save environment info for Allure
        if not list(pytest_root_tmp.glob(f"{running_session_glob}_*")):
            _save_env_for_allure(request.config)

        # Remove dangling files from previous interrupted test run
        (session_basetemp / INTERRUPTED_NAME).unlink(missing_ok=True)

        # Create file indicating that testing session on this worker is running
        (pytest_root_tmp / f"{running_session_glob}_{worker_id}").touch()

    yield

    with locking.FileLockIfXdist(f"{pytest_root_tmp}/{cluster_management.CLUSTER_LOCK}"):
        try:
            # Remove file indicating that testing session on this worker is running
            (pytest_root_tmp / f"{running_session_glob}_{worker_id}").unlink()

            # Save CLI coverage to dir specified by `--cli-coverage-dir`
            cluster_manager_obj = cluster_management.ClusterManager(
                worker_id=worker_id, pytest_config=request.config
            )
            cluster_manager_obj.save_worker_cli_coverage()

            last_worker = not list(pytest_root_tmp.glob(f"{running_session_glob}_*"))

            # Don't do any testnet / artifacts cleanup on keyboard interrupt (the external
            # cluster session is still released in the `finally` block)
            if (session_basetemp / INTERRUPTED_NAME).exists():
                return None

            # Perform cleanup if this is the last running pytest worker
            if last_worker:
                # Perform testnet cleanup
                _testnet_cleanup(pytest_root_tmp=pytest_root_tmp, pytest_config=request.config)

                if configuration.USE_EXTERNAL_CLUSTER:
                    # Save cluster artifacts only when requested - it is not desirable to
                    # save them on every pytest invocation on a dev cluster
                    if configuration.FORCE_SAVE_CLUSTER_ARTIFACTS:
                        state_dir = cluster_nodes.get_cluster_env().state_dir
                        artifacts.save_cluster_artifacts(
                            save_dir=pytest_root_tmp, state_dir=state_dir
                        )
                    else:
                        LOGGER.info("Not saving cluster artifacts of the external cluster.")
                elif configuration.KEEP_CLUSTERS_RUNNING:
                    # Keep cluster instances running. Stopping them would need to be
                    # handled manually.
                    _save_all_cluster_instances_artifacts(cluster_manager_obj=cluster_manager_obj)
                else:
                    _save_all_cluster_instances_artifacts(cluster_manager_obj=cluster_manager_obj)
                    _stop_all_cluster_instances(cluster_manager_obj=cluster_manager_obj)
        finally:
            # Release the external cluster only after all cleanup is done (this pytest invocation
            # is still using the cluster while saving its artifacts). Runs also on graceful
            # interrupt (the `return` above) and when the teardown fails. If the process dies
            # without reaching teardown, `ext_cluster_session.claim_session` checks for
            # a stale PID and unblocks the cluster. Recheck whether this is the last worker
            # here, since the `try` block may have failed before computing it.
            if configuration.USE_EXTERNAL_CLUSTER and not list(
                pytest_root_tmp.glob(f"{running_session_glob}_*")
            ):
                ext_cluster_session.release_session()


@pytest.fixture(scope="session", autouse=True)
def session_autouse(
    init_pytest_temp_dirs: None,
    change_dir: None,
    close_dbconn: tp.Any,
    testenv_setup_teardown: tp.Any,
) -> None:
    """Autouse session fixtures that are required for session setup and teardown."""


@pytest.fixture(scope="module")
def testfile_temp_dir() -> pl.Path:
    """Return a temporary dir for storing test artifacts.

    The dir is specific to a single test file.
    """
    # Get a dir path based on the test file running
    dir_path = (
        (os.environ.get("PYTEST_CURRENT_TEST") or "unknown")
        .split("::")[0]
        .split("/")[-1]
        .replace(".", "_")
    )

    p = temptools.get_pytest_worker_tmp().joinpath(dir_path).resolve()

    p.mkdir(exist_ok=True, parents=True)

    return p


def _raise_logs_error(errors: str) -> None:
    """Report errors found in cluster log files by raising `LogsError` with errors details."""
    if not errors:
        return
    msg = f"Errors found in cluster log files:\n{errors}"
    raise LogsError(msg) from None


@pytest.fixture
def cluster_manager(
    worker_id: str,
    request: FixtureRequest,
) -> tp.Generator[cluster_management.ClusterManager]:
    """Return instance of `cluster_management.ClusterManager`."""
    # Hide from traceback to make logs errors more readable
    __tracebackhide__ = True

    cluster_manager_obj = cluster_management.ClusterManager(
        worker_id=worker_id, pytest_config=request.config
    )

    yield cluster_manager_obj

    # The test status records must be removed even when the log files check fails, otherwise
    # the resources locked by the test would stay locked for the rest of the testrun
    try:
        errors = cluster_manager_obj.get_logfiles_errors()
    finally:
        cluster_manager_obj.on_test_stop()
    _raise_logs_error(errors)


@pytest.fixture
def cd_testfile_temp_dir(testfile_temp_dir: pl.Path) -> tp.Generator[pl.Path]:
    """Change to a temporary dir specific to a test file."""
    with helpers.change_cwd(testfile_temp_dir):
        yield testfile_temp_dir


@pytest.fixture
def respin_on_large_db(
    cluster_manager: cluster_management.ClusterManager,
) -> tp.Generator[None]:
    """Respin a cluster instance running on CI when db-sync database size is over 256 MB."""
    yield
    if (
        os.environ.get("GITHUB_ACTIONS")
        and configuration.HAS_DBSYNC
        and cluster_nodes.get_cluster_type().is_local
        and cluster_manager._cluster_instance_num != -1
    ):
        db_size = dbsync_queries.query_db_size()
        cluster_manager.log(f"c{cluster_manager._cluster_instance_num}: db size {db_size} MB")
        if db_size > 256:
            cluster_manager.set_needs_respin()


@pytest.fixture(autouse=True)
def function_autouse(
    cd_testfile_temp_dir: tp.Generator[pl.Path],
    respin_on_large_db: tp.Generator[None],
) -> None:
    """Autouse function fixtures that are required for each test setup and teardown."""


@pytest.fixture
def cluster(
    cluster_manager: cluster_management.ClusterManager,
) -> clusterlib.ClusterLib:
    """Return instance of `clusterlib.ClusterLib`."""
    return cluster_manager.get()


def _get_cluster_for_cmd_era(
    cluster_obj: clusterlib.ClusterLib, command_era: str, request: FixtureRequest
) -> clusterlib.ClusterLib:
    """Return a `ClusterLib` instance that uses the given command era."""
    if cluster_obj.command_era == command_era:
        return cluster_obj
    return common.get_fixture_cluster_obj(request=request, command_era=command_era)


@pytest.fixture
def cluster_conway_cmd(
    cluster: clusterlib.ClusterLib, request: FixtureRequest
) -> clusterlib.ClusterLib:
    """Return instance of `clusterlib.ClusterLib` that uses the `conway` command era."""
    return _get_cluster_for_cmd_era(
        cluster_obj=cluster, command_era=clusterlib.CommandEras.CONWAY, request=request
    )


@pytest.fixture
def cluster_singleton(
    cluster_manager: cluster_management.ClusterManager,
) -> clusterlib.ClusterLib:
    """Lock whole cluster instance and return instance of `clusterlib.ClusterLib`."""
    return cluster_manager.get(lock_resources=[cluster_management.Resources.CLUSTER])


@pytest.fixture
def cluster_lock_pool(
    cluster_manager: cluster_management.ClusterManager,
) -> tuple[clusterlib.ClusterLib, str]:
    """Lock any pool and return instance of `clusterlib.ClusterLib`."""
    cluster_obj = cluster_manager.get(
        lock_resources=[
            resources_management.OneOf(resources=cluster_management.Resources.ALL_POOLS),
        ]
    )
    pool_name = cluster_manager.get_locked_resources(
        from_set=cluster_management.Resources.ALL_POOLS
    )[0]
    return cluster_obj, pool_name


@pytest.fixture
def cluster_use_pool(
    cluster_manager: cluster_management.ClusterManager,
) -> tuple[clusterlib.ClusterLib, str]:
    """Mark any pool as "in use" and return instance of `clusterlib.ClusterLib`."""
    cluster_obj = cluster_manager.get(
        use_resources=[
            resources_management.OneOf(resources=cluster_management.Resources.ALL_POOLS),
        ]
    )
    pool_name = cluster_manager.get_used_resources(from_set=cluster_management.Resources.ALL_POOLS)[
        0
    ]
    return cluster_obj, pool_name


@pytest.fixture
def cluster_use_committee(
    cluster_manager: cluster_management.ClusterManager,
) -> governance_utils.GovClusterT:
    """Mark governance committee as "in use"."""
    cluster_obj = cluster_manager.get(
        use_resources=[
            cluster_management.Resources.COMMITTEE,
        ]
    )
    governance_data = governance_setup.get_default_governance(
        cluster_manager=cluster_manager, cluster_obj=cluster_obj
    )
    return cluster_obj, governance_data


@pytest.fixture
def cluster_use_dreps(
    cluster_manager: cluster_management.ClusterManager,
) -> governance_utils.GovClusterT:
    """Mark governance DReps as "in use"."""
    cluster_obj = cluster_manager.get(
        use_resources=[
            cluster_management.Resources.DREPS,
        ]
    )
    governance_data = governance_setup.get_default_governance(
        cluster_manager=cluster_manager, cluster_obj=cluster_obj
    )
    return cluster_obj, governance_data


@pytest.fixture
def cluster_use_governance(
    cluster_manager: cluster_management.ClusterManager,
) -> governance_utils.GovClusterT:
    """Mark whole governance as "in use"."""
    cluster_obj = cluster_manager.get(
        use_resources=[
            cluster_management.Resources.COMMITTEE,
            cluster_management.Resources.DREPS,
            *cluster_management.Resources.ALL_POOLS,
        ]
    )
    governance_data = governance_setup.get_default_governance(
        cluster_manager=cluster_manager, cluster_obj=cluster_obj
    )
    governance_utils.wait_delayed_ratification(cluster_obj=cluster_obj)
    return cluster_obj, governance_data


@pytest.fixture
def cluster_lock_governance(
    cluster_manager: cluster_management.ClusterManager,
) -> governance_utils.GovClusterT:
    """Mark whole governance as "locked"."""
    cluster_obj = cluster_manager.get(
        use_resources=cluster_management.Resources.ALL_POOLS,
        lock_resources=[cluster_management.Resources.COMMITTEE, cluster_management.Resources.DREPS],
    )
    governance_data = governance_setup.get_default_governance(
        cluster_manager=cluster_manager, cluster_obj=cluster_obj
    )
    governance_utils.wait_delayed_ratification(cluster_obj=cluster_obj)
    return cluster_obj, governance_data


@pytest.fixture
def cluster_lock_governance_plutus(
    cluster_manager: cluster_management.ClusterManager,
) -> governance_utils.GovClusterT:
    """Mark whole governance and Plutus as "locked"."""
    cluster_obj = cluster_manager.get(
        use_resources=cluster_management.Resources.ALL_POOLS,
        lock_resources=[
            cluster_management.Resources.COMMITTEE,
            cluster_management.Resources.DREPS,
            cluster_management.Resources.PLUTUS,
        ],
    )
    governance_data = governance_setup.get_default_governance(
        cluster_manager=cluster_manager, cluster_obj=cluster_obj
    )
    governance_utils.wait_delayed_ratification(cluster_obj=cluster_obj)
    return cluster_obj, governance_data


@pytest.fixture
def submit_method(request: SubRequest) -> str:
    """Return the submit method."""
    param = request.param
    if param == submit_utils.SubmitMethods.API and not submit_utils.is_submit_api_available():
        pytest.skip("The cardano-submit-api REST service is not running.")
    return str(param)
