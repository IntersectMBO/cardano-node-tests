"""Tests for node upgrade."""

import dataclasses
import json
import logging
import pathlib as pl
import shutil
import time

import allure
import pytest
from cardano_clusterlib import clusterlib
from packaging import version

from cardano_node_tests.cluster_management import cluster_management
from cardano_node_tests.tests import addrs_common
from cardano_node_tests.tests import common
from cardano_node_tests.tests import delegation
from cardano_node_tests.tests import markers
from cardano_node_tests.tests.tests_conway import conway_common
from cardano_node_tests.tests.tests_dijkstra import account_utils
from cardano_node_tests.tests.tests_dijkstra import bls
from cardano_node_tests.utils import cluster_nodes
from cardano_node_tests.utils import clusterlib_utils
from cardano_node_tests.utils import configuration
from cardano_node_tests.utils import faucet
from cardano_node_tests.utils import governance_setup
from cardano_node_tests.utils import governance_utils
from cardano_node_tests.utils import helpers
from cardano_node_tests.utils import log_errors
from cardano_node_tests.utils import temptools
from cardano_node_tests.utils.versions import VERSIONS
from cardano_node_tests.utils.versions import EraName

LOGGER = logging.getLogger(__name__)

UPGRADE_TESTS_STEP = helpers.get_env_int("UPGRADE_TESTS_STEP", 0)

pytestmark = [
    pytest.mark.skipif(not UPGRADE_TESTS_STEP, reason="not upgrade testing"),
]


def _cost_model_proposal(protocol_version: int) -> tuple[pl.Path, tuple[str, ...]]:
    """Select the proposal file and any language filter for the current upgrade step."""
    if protocol_version >= VERSIONS.DIJKSTRA_FIRST:
        return common.BUILTIN_COST_PROPOSAL_FILE, ()
    if UPGRADE_TESTS_STEP == 3:
        # Price batch7 to test that Conway rejects it even when its costs are configured.
        return common.BUILTIN_COST_PROPOSAL_FILE, ("PlutusV3",)
    return common.COST_PROPOSAL_FILE, ()


@dataclasses.dataclass(frozen=True)
class _MigratingAccounts:
    key_user: clusterlib.PoolUser
    script_address: str
    script_file: pl.Path
    script_signer: pl.Path


def _prepare_migrating_accounts(
    cluster: clusterlib.ClusterLib,
    addrs_data: dict,
    name: str,
) -> _MigratingAccounts:
    """Create key and script accounts in Conway and accrue rewards for the key account."""
    pool_id = delegation.get_pool_id(
        cluster_obj=cluster, addrs_data=addrs_data, pool_name=cluster_management.Resources.POOL1
    )
    delegated = delegation.delegate_stake_addr(
        cluster_obj=cluster, addrs_data=addrs_data, temp_template=f"{name}_key", pool_id=pool_id
    )
    key_user = delegated.pool_user
    script_file, script_signer = account_utils.native_account_script(cluster, f"{name}_native")
    script_address = account_utils.register_script_account(
        cluster,
        key_user.payment,
        name=f"{name}_script",
        script=script_file,
        signing_keys=(script_signer,),
    )
    _, balances = delegation.wait_for_first_rewards(
        cluster_obj=cluster,
        stake_addresses=[key_user.stake.address],
        deleg_epoch=cluster.g_query.get_epoch(),
    )
    assert balances[key_user.stake.address] > 0, "Conway account did not accrue staking rewards"
    return _MigratingAccounts(key_user, script_address, script_file, script_signer)


def _check_migrated_accounts(
    cluster: clusterlib.ClusterLib,
    accounts: _MigratingAccounts,
    before: dict[str, clusterlib.StakeAddrInfo],
    key_enactment_reward: int,
    name: str,
) -> None:
    """Verify translated account state and use direct deposits and partial withdrawals."""
    payer = accounts.key_user.payment
    key = accounts.key_user.stake
    deposit_amount = 100_000
    withdrawal_amount = 40_000
    # Keep before/after payment queries in the same epoch for the delegated account.
    clusterlib_utils.wait_for_epoch_interval(
        cluster_obj=cluster,
        start=1,
        stop=common.get_epoch_stop_sec_buffer(cluster_obj=cluster),
        force_epoch=True,
    )
    for label, address in (("key", key.address), ("script", accounts.script_address)):
        state = cluster.g_query.get_stake_addr_info(address)
        assert state
        assert state.registration_deposit == before[address].registration_deposit
        assert state.delegation == before[address].delegation
        assert state.vote_delegation == before[address].vote_delegation
        is_key = label == "key"
        expected_balance = before[address].reward_account_balance
        if is_key:
            expected_balance += key_enactment_reward
        assert state.reward_account_balance == expected_balance

        account_utils.deposit_to_account(
            cluster, payer, name=f"{name}_{label}_credit", address=address, amount=deposit_amount
        )
        assert (
            account_utils.balance(cluster, address) == state.reward_account_balance + deposit_amount
        )
        script_withdrawal = clusterlib.ScriptWithdrawal(
            txout=clusterlib.TxOut(address=address, amount=withdrawal_amount),
            script_file=accounts.script_file,
        )
        output, signed = account_utils.build_payment(
            cluster,
            name=f"{name}_{label}_withdraw",
            payer=payer,
            txin=cluster.g_query.get_utxo_with_highest_amount(payer.address),
            withdrawals={address: withdrawal_amount} if is_key else None,
            script_withdrawal=None if is_key else script_withdrawal,
            signing_keys=(key.skey_file if is_key else accounts.script_signer,),
        )
        account_utils.submit_payment(cluster, output, signed)
        assert account_utils.balance(cluster, address) == (
            state.reward_account_balance + deposit_amount - withdrawal_amount
        )

    # The ordinary reward-withdrawal command must still be able to drain the migrated account.
    remaining = account_utils.balance(cluster, key.address)
    assert remaining > 0
    full_withdrawal = cluster.g_stake_address.withdraw_reward(
        stake_addr_record=key, dst_addr_record=payer, tx_name=f"{name}_full_withdrawal"
    )
    assert list(full_withdrawal.withdrawals) == [
        clusterlib.TxOut(address=key.address, amount=remaining)
    ]
    assert account_utils.balance(cluster, key.address) == 0


def _reject_pre_fork_direct_deposit(
    cluster: clusterlib.ClusterLib, accounts: _MigratingAccounts, name: str
) -> None:
    """Prove that a Dijkstra direct deposit cannot enter the Conway mempool."""
    dijkstra = cluster_nodes.get_cluster_type().get_cluster_obj(command_era=EraName.DIJKSTRA)
    payer = accounts.key_user.payment
    before = cluster.g_query.get_stake_addr_info(accounts.script_address)
    output, signed = account_utils.build_payment(
        dijkstra,
        name=f"{name}_pre_fork_deposit",
        payer=payer,
        txin=cluster.g_query.get_utxo_with_highest_amount(payer.address),
        deposits={accounts.script_address: 100_000},
    )
    with pytest.raises(clusterlib.CLIError) as excinfo:
        dijkstra.g_transaction.submit_tx_bare(tx_file=signed)
    error = str(excinfo.value)
    with common.allow_unstable_error_messages():
        assert "The era of the node and the tx do not match" in error or "EraMismatch" in error, (
            error
        )

    txid = dijkstra.g_transaction.get_txid(tx_file=signed)
    assert not cluster.g_query.get_utxo(txin=f"{txid}#0")
    assert cluster.g_query.get_utxo(utxo=output.txins) == output.txins
    assert cluster.g_query.get_stake_addr_info(accounts.script_address) == before


@pytest.fixture
def payment_addr_locked(
    cluster_manager: cluster_management.ClusterManager,
    cluster_singleton: clusterlib.ClusterLib,
) -> clusterlib.AddressRecord:
    """Create new payment addresses."""
    cluster = cluster_singleton
    addr = addrs_common.get_payment_addr(
        name_template=common.get_test_id(cluster),
        cluster_manager=cluster_manager,
        cluster_obj=cluster,
    )
    return addr


@pytest.fixture
def payment_addrs_disposable(
    cluster_manager: cluster_management.ClusterManager,
    cluster: clusterlib.ClusterLib,
) -> list[clusterlib.AddressRecord]:
    """Create new disposable payment addresses."""
    addrs = addrs_common.get_payment_addrs(
        name_template=f"{common.get_test_id(cluster)}_disposable",
        cluster_manager=cluster_manager,
        cluster_obj=cluster,
        num=2,
        fund_idx=[0],
    )
    return addrs


class TestSetup:
    """Tests for setting up cardano network before and during upgrade testing.

    Special tests that run outside of normal test run.
    """

    @pytest.fixture
    def pool_user_singleton(
        self,
        cluster_manager: cluster_management.ClusterManager,
        cluster_singleton: clusterlib.ClusterLib,
    ) -> clusterlib.PoolUser:
        """Create a pool user for singleton."""
        name_template = common.get_test_id(cluster_singleton)
        return addrs_common.get_registered_pool_user(
            name_template=name_template,
            cluster_manager=cluster_manager,
            cluster_obj=cluster_singleton,
        )

    @allure.link(helpers.get_vcs_link())
    @pytest.mark.skipif(UPGRADE_TESTS_STEP < 2, reason="runs only on step >= 2 of upgrade testing")
    def test_ignore_log_errors(
        self,
        cluster_singleton: clusterlib.ClusterLib,
        worker_id: str,
    ):
        """Ignore selected errors in log right after node upgrade.

        This prevents false test failures from expected upgrade-related log messages.
        """
        common.get_test_id(cluster_singleton)

        # The error should be present only when upgrading pre UTxO-HD release.
        # The UTxO-HD was added in 10.4.1, so when we are upgrading from 10.4.1+ release to
        # 10.5.0+ release, the error should not be there.
        # Here we are comparing the version of "upgraded" release, not the version we are upgrading
        # from.
        if VERSIONS.node < version.parse("10.5.0"):
            log_errors.add_ignore_rule(
                files_glob="*.stdout",
                regex="ChainDB:Warning:.* Invalid snapshot DiskSnapshot .*MetadataFileDoesNotExist",
                ignore_file_id=worker_id,
            )
        # The error should be present only when upgrading pre LSM release.
        # The LSM was added in 10.7.0, so when we are upgrading from 10.7.0+ release to
        # 10.8.0+ release, the error should not be there.
        # Here we are comparing the version of "upgraded" release, not the version we are upgrading
        # from.
        if VERSIONS.node < version.parse("10.8.0"):
            log_errors.add_ignore_rule(
                files_glob="*.stdout",
                regex="tablesCodecVersion",
                ignore_file_id=worker_id,
            )

    @allure.link(helpers.get_vcs_link())
    @pytest.mark.skipif(
        UPGRADE_TESTS_STEP not in (2, 3), reason="runs only on upgrade steps 2 and 3"
    )
    def test_update_cost_models(
        self,
        cluster_manager: cluster_management.ClusterManager,
        cluster_singleton: clusterlib.ClusterLib,
    ):
        """Install cost models for the active protocol when newer parameters are needed.

        Use the Conway V1-V3 models during the mixed-version step. In step 3, price
        batch7 for V3 on Conway or V3 and V4 on Dijkstra. Propose only missing or
        shorter models, then verify ratification and enactment.
        """
        cluster = cluster_singleton
        temp_template = common.get_test_id(cluster)
        pparams = cluster.g_query.get_protocol_params()
        protocol_version = pparams["protocolVersion"]["major"]
        if protocol_version < 10:
            pytest.skip(
                f"Cost model update requires DRep voting at PV10+, got PV{protocol_version}"
            )

        proposal_file, languages = _cost_model_proposal(protocol_version)
        cost_proposal_file = conway_common.prepare_cost_model_update(
            current_models=pparams["costModels"],
            proposal_file=proposal_file,
            name_template=f"{temp_template}_pv{protocol_version}_cost_models",
            languages=languages,
        )
        if cost_proposal_file is None:
            pytest.skip(f"Cost models already have enough parameters at PV{protocol_version}")

        common.skip_on_long_epochs(cluster_obj=cluster, epochs=5)

        pool_user = addrs_common.get_registered_pool_user(
            name_template=temp_template, cluster_manager=cluster_manager, cluster_obj=cluster
        )
        governance_data = governance_setup.get_default_governance(
            cluster_manager=cluster_manager, cluster_obj=cluster
        )
        conway_common.update_cost_model(
            cluster_obj=cluster,
            name_template=temp_template,
            governance_data=governance_data,
            cost_proposal_file=cost_proposal_file,
            pool_user=pool_user,
        )

    @allure.link(helpers.get_vcs_link())
    @pytest.mark.skipif(
        UPGRADE_TESTS_STEP not in (2, 3), reason="runs only on upgrade steps 2 and 3"
    )
    def test_verify_cost_models(self, cluster_singleton: clusterlib.ClusterLib):
        """Require the active cost models to meet the upgrade step's parameter lengths."""
        pparams = cluster_singleton.g_query.get_protocol_params()
        protocol_version = pparams["protocolVersion"]["major"]
        current_models = pparams["costModels"]
        proposal_file, languages = _cost_model_proposal(protocol_version)
        missing_models = conway_common.get_cost_model_updates(
            current_models=current_models, proposal_file=proposal_file, languages=languages
        )
        short_models = {
            lang: f"{len(current_models.get(lang, ()))} of {len(model)}"
            for lang, model in missing_models.items()
        }
        assert not short_models, (
            f"Insufficient cost model parameters at PV{protocol_version}: {short_models}"
        )

    @allure.link(helpers.get_vcs_link())
    @pytest.mark.skipif(UPGRADE_TESTS_STEP != 3, reason="runs only on step 3 of upgrade testing")
    def test_hardfork(
        self,
        cluster_manager: cluster_management.ClusterManager,
        cluster_singleton: clusterlib.ClusterLib,
        pool_user_singleton: clusterlib.PoolUser,
    ):
        """Test hard fork.

        Test protocol version hard fork using governance action after node upgrade. Runs only
        on step 3 of upgrade testing sequence.

        * Get current protocol version and calculate target version (current + 1)
        * Skip if already at last supported protocol version
        * Skip if the node version is below the target protocol version and
          ExperimentalHardForksEnabled is off, unless TARGET_DISABLE_EXPERIMENTAL is truthy
        * Get default governance data (DReps, committee members, pools)
        * Wait for any delayed ratification to complete
        * Create hardfork governance action with target protocol version
        * Submit hardfork action transaction
        * Vote on hardfork action (Constitutional Committee, DReps, SPOs)
        * Wait for ratification
        * Wait for enactment epoch
        * Query governance state in the target era and verify the protocol version
        * For Conway to Dijkstra, verify that existing key and script accounts migrate
        """
        cluster = cluster_singleton
        temp_template = common.get_test_id(cluster)

        prot_ver_init = clusterlib_utils.get_protocol_version(cluster_obj=cluster)
        prot_ver_target = prot_ver_init + 1
        target_era = VERSIONS.MAP.get(prot_ver_target)

        if target_era is None:
            pytest.skip(
                "The target protocol version needs to be known. "
                f"Current protocol version: {prot_ver_init}, "
                f"target protocol version: {prot_ver_target}."
            )

        with open(
            cluster_nodes.get_cluster_env().state_dir / "config-pool1.json", encoding="utf-8"
        ) as in_json:
            is_experimental_enabled = bool(json.load(in_json).get("ExperimentalHardForksEnabled"))
        # A build may support the target protocol without experimental flags even if its
        # reported version is lower. Honor the same override as the upgrade runner.
        if (
            not helpers.is_truthy_env_var("TARGET_DISABLE_EXPERIMENTAL")
            and not is_experimental_enabled
            and VERSIONS.node < version.parse(f"{prot_ver_target}.0.0")
        ):
            pytest.skip(
                "Enabled experimental hard-forks are needed for this node version "
                f"and target protocol version {prot_ver_target}."
            )

        migrating_accounts = None
        pre_fork_accounts = {}
        key_enactment_reward = 0
        if target_era == EraName.DIJKSTRA and prot_ver_init < VERSIONS.DIJKSTRA_FIRST:
            max_reward_epochs = (
                delegation.FIRST_REWARD_OFFSET + delegation.FIRST_REWARD_RETRY_EPOCHS
            )
            if not clusterlib_utils.cli_has("dijkstra transaction build-raw --direct-deposit"):
                LOGGER.info("Account migration checks require a CLI with direct deposits")
            elif not common.is_epochs_wait_ok(cluster_obj=cluster, epochs=max_reward_epochs + 2):
                LOGGER.info("Account migration checks exceed the configured epoch wait")
            else:
                migrating_accounts = _prepare_migrating_accounts(
                    cluster, cluster_manager.cache.addrs_data, temp_template
                )
                _reject_pre_fork_direct_deposit(cluster, migrating_accounts, temp_template)

        governance_data = governance_setup.get_default_governance(
            cluster_manager=cluster_manager, cluster_obj=cluster
        )
        governance_utils.wait_delayed_ratification(cluster_obj=cluster)

        # Create an action
        deposit_amt = cluster.g_query.get_gov_action_deposit()
        anchor_data = governance_utils.get_default_anchor_data()
        prev_action_rec = governance_utils.get_prev_action(
            action_type=governance_utils.PrevGovActionIds.HARDFORK,
            gov_state=cluster.g_query.get_gov_state(),
        )

        hardfork_action = cluster.g_governance.action.create_hardfork(
            action_name=temp_template,
            deposit_amt=deposit_amt,
            anchor_url=anchor_data.url,
            anchor_data_hash=anchor_data.hash,
            protocol_major_version=prot_ver_target,
            protocol_minor_version=0,
            prev_action_txid=prev_action_rec.txid,
            prev_action_ix=prev_action_rec.ix,
            deposit_return_stake_vkey_file=pool_user_singleton.stake.vkey_file,
        )

        tx_files_action = clusterlib.TxFiles(
            proposal_files=[hardfork_action.action_file],
            signing_key_files=[
                pool_user_singleton.payment.skey_file,
            ],
        )

        # Make sure we have enough time to submit the proposal and the votes in one epoch
        clusterlib_utils.wait_for_epoch_interval(
            cluster_obj=cluster,
            start=1,
            stop=common.get_epoch_stop_sec_buffer(cluster_obj=cluster) - 20,
        )
        init_epoch = cluster.g_query.get_epoch()

        tx_output_action = clusterlib_utils.build_and_submit_tx(
            cluster_obj=cluster,
            name_template=f"{temp_template}_action",
            src_address=pool_user_singleton.payment.address,
            build_method=clusterlib_utils.BuildMethods.BUILD,
            tx_files=tx_files_action,
        )

        action_txid = cluster.g_transaction.get_txid(tx_body_file=tx_output_action.out_file)
        action_gov_state = cluster.g_query.get_gov_state()
        action_epoch = cluster.g_query.get_epoch()
        conway_common.save_gov_state(
            gov_state=action_gov_state, name_template=f"{temp_template}_action_{action_epoch}"
        )
        prop_action = governance_utils.lookup_proposal(
            gov_state=action_gov_state, action_txid=action_txid
        )
        assert prop_action, "Hardfork action not found"
        assert (
            prop_action["proposalProcedure"]["govAction"]["tag"]
            == governance_utils.ActionTags.HARDFORK_INIT.value
        ), "Incorrect action tag"

        action_ix = prop_action["actionId"]["govActionIx"]

        # Vote & approve the action
        conway_common.cast_vote(
            cluster_obj=cluster,
            governance_data=governance_data,
            name_template=f"{temp_template}_yes",
            payment_addr=pool_user_singleton.payment,
            action_txid=action_txid,
            action_ix=action_ix,
            approve_cc=True,
            approve_drep=True if prot_ver_init > 9 else None,
            approve_spo=True,
        )

        assert cluster.g_query.get_epoch() == init_epoch, (
            "Epoch changed and it would affect other checks"
        )

        # Check ratification
        rat_epoch = cluster.wait_for_epoch(epoch_no=init_epoch + 1, padding_seconds=5)
        rat_gov_state = cluster.g_query.get_gov_state()
        conway_common.save_gov_state(
            gov_state=rat_gov_state, name_template=f"{temp_template}_rat_{rat_epoch}"
        )
        rat_action = governance_utils.lookup_ratified_actions(
            state=rat_gov_state, action_txid=action_txid
        )
        assert rat_action, "Action not found in ratified actions"

        assert rat_gov_state["currentPParams"]["protocolVersion"]["major"] == prot_ver_init, (
            "Incorrect major version"
        )
        if migrating_accounts:
            # Capture the completed Conway reward update in the epoch before enactment.
            clusterlib_utils.wait_for_epoch_interval(
                cluster_obj=cluster,
                start=common.get_epoch_start_sec_ledger_state(cluster_obj=cluster),
                stop=common.EPOCH_STOP_SEC_LEDGER_STATE,
                force_epoch=True,
                check_slot=True,
            )
            key = migrating_accounts.key_user.stake
            reward_update = clusterlib_utils.get_ledger_state(cluster_obj=cluster)[
                "possibleRewardUpdate"
            ]
            assert reward_update is not None, "Missing the Conway reward update before enactment"
            key_hash = cluster.g_stake_address.get_stake_vkey_hash(stake_vkey_file=key.vkey_file)
            key_rewards = reward_update["rs"].get(f"keyHash-{key_hash}", [])
            key_enactment_reward = sum(reward["rewardAmount"] for reward in key_rewards)
            pre_fork_accounts = {
                address: cluster.g_query.get_stake_addr_info(address)
                for address in (key.address, migrating_accounts.script_address)
            }
            assert cluster.g_query.get_epoch() == rat_epoch

        # Check enactment
        enact_epoch = cluster.wait_for_epoch(
            epoch_no=init_epoch + 2, padding_seconds=5, future_is_ok=False
        )
        # Governance queries must use the ledger era after the fork.
        target_cluster = cluster_nodes.get_cluster_type().get_cluster_obj(command_era=target_era)
        enact_gov_state = target_cluster.g_query.get_gov_state()
        conway_common.save_gov_state(
            gov_state=enact_gov_state, name_template=f"{temp_template}_enact_{enact_epoch}"
        )
        assert enact_gov_state["currentPParams"]["protocolVersion"]["major"] == prot_ver_target, (
            "Incorrect major version"
        )
        if migrating_accounts:
            _check_migrated_accounts(
                target_cluster,
                migrating_accounts,
                pre_fork_accounts,
                key_enactment_reward,
                temp_template,
            )

    @allure.link(helpers.get_vcs_link())
    @pytest.mark.skipif(UPGRADE_TESTS_STEP != 3, reason="runs only on step 3 of upgrade testing")
    @pytest.mark.skipif(
        VERSIONS.cluster_era_name != EraName.DIJKSTRA,
        reason="runs only in Dijkstra era",
    )
    def test_register_pools_bls_keys(
        self,
        cluster_manager: cluster_management.ClusterManager,
        cluster_singleton: clusterlib.ClusterLib,
        worker_id: str,
    ):
        """Register BLS keys of the cluster pools after the hard fork to Dijkstra.

        The cluster pools were registered before Dijkstra, so they have no BLS keys. Runs
        only on step 3 of upgrade testing sequence, after the hard fork to Dijkstra.

        * Skip if the node doesn't support BLS keys
        * Skip if the pools already have BLS keys registered, i.e. the cluster was already
          running in Dijkstra before the upgrade
        * Check that the pool start scripts pick up a BLS key when there is one
        * Generate a BLS key pair for every cluster pool
        * Fund the pool owners, who pay for the re-registration transactions
        * Re-register every pool with its BLS key, keeping the other pool parameters
        * Put the BLS keys where the pool start scripts pick them up and restart the nodes
        * Wait for the next epoch and check that every pool has its BLS key registered
        """
        cluster = cluster_singleton
        temp_template = common.get_test_id(cluster)
        state_dir = cluster_nodes.get_cluster_env().state_dir
        pool_names = cluster_management.Resources.ALL_POOLS
        addrs_data = cluster_manager.cache.addrs_data

        node_help = helpers.run_command(
            "cardano-node run --help", ignore_fail=True, merge_stderr=True
        ).decode()
        if "--shelley-bls-key" not in node_help:
            pytest.skip("The node doesn't support BLS keys.")

        pool_ids = {
            p: delegation.get_pool_id(cluster_obj=cluster, addrs_data=addrs_data, pool_name=p)
            for p in pool_names
        }

        # When the cluster was already running in Dijkstra before the upgrade, the pools
        # already have their BLS keys registered
        if all(
            bls.get_registered_bls_key(cluster_obj=cluster, pool_id=pool_id)
            for pool_id in pool_ids.values()
        ):
            pytest.skip("The pools already have BLS keys registered.")

        # The start scripts check for the BLS key file on every node start, so a script
        # generated before the key existed passes the key once it is in place.
        for pool_name in pool_names:
            start_script = state_dir / f"cardano-node-{pool_name.replace('node-', '')}"
            assert "--shelley-bls-key" in start_script.read_text(), (
                f"The start script '{start_script}' doesn't pick up a BLS key"
            )

        bls_key_pairs = {
            p: cluster.g_node.gen_bls_key_pair(node_name=f"{temp_template}_{p}") for p in pool_names
        }

        # The pool owners pay for the re-registration transactions
        faucet.fund_from_faucet(
            *[addrs_data[p]["payment"] for p in pool_names],
            cluster_obj=cluster,
            all_faucets=addrs_data,
            amount=100_000_000,
            tx_name=f"{temp_template}_fund_owners",
            force=True,
        )

        # The hard fork to Dijkstra records the VRF key hashes of the pools, so the known
        # ledger issue with pools from the genesis doesn't apply here and must not be xfailed
        for pool_name in pool_names:
            bls.reregister_cluster_pool(
                cluster_obj=cluster,
                pool_rec=addrs_data[pool_name],
                pool_name=pool_name,
                pool_id=pool_ids[pool_name],
                bls_skey_file=bls_key_pairs[pool_name].skey_file,
                tx_name=f"{temp_template}_{pool_name}_rereg",
                allow_xfail=False,
            )

        # The node reads its BLS key only on startup, so the nodes need a restart
        for pool_name, key_pair in bls_key_pairs.items():
            pool_data_dir = state_dir / "nodes" / pool_name
            shutil.copy(key_pair.skey_file, pool_data_dir / "bls.skey")
            shutil.copy(key_pair.vkey_file, pool_data_dir / "bls.vkey")

        # Restarting the nodes drops the connections between them
        log_errors.add_ignore_rule(
            files_glob="*.stdout",
            regex="MuxBearerClosed",
            ignore_file_id=worker_id,
        )
        cluster_nodes.restart_all_nodes(delay=5)
        relay_ready_at = time.monotonic() + configuration.TX_SUBMISSION_DELAY
        cluster.wait_for_new_block(new_blocks=2)

        # The pool update takes effect on the next epoch boundary
        cluster.wait_for_new_epoch(padding_seconds=5)

        # Allow transaction relay to start before later upgrade tests submit transactions.
        time.sleep(max(0.0, relay_ready_at - time.monotonic()))

        errors = []
        for pool_name, key_pair in bls_key_pairs.items():
            registered_key = bls.get_bls_pub_key(
                bls_key_state=bls.get_registered_bls_key(
                    cluster_obj=cluster, pool_id=pool_ids[pool_name]
                )
            )
            if registered_key != bls.get_vkey_hex(vkey_file=key_pair.vkey_file):
                errors.append(f"The pool '{pool_name}' has unexpected BLS key: {registered_key}")
        assert not errors, "\n".join(errors)


class TestUpgrade:
    """Tests for node upgrade testing."""

    @allure.link(helpers.get_vcs_link())
    @pytest.mark.skipif(UPGRADE_TESTS_STEP > 2, reason="doesn't run on step > 2 of upgrade testing")
    @pytest.mark.order(-1)
    @pytest.mark.upgrade_step1
    @pytest.mark.upgrade_step2
    @pytest.mark.upgrade_step3
    @markers.PARAM_BUILD_METHOD_NO_EST
    @pytest.mark.parametrize(
        "for_step",
        (
            pytest.param(
                2,
                marks=pytest.mark.skipif(
                    UPGRADE_TESTS_STEP == 2, reason="doesn't run on step 2 of upgrade testing"
                ),
            ),
            pytest.param(
                3,
                marks=pytest.mark.skipif(
                    UPGRADE_TESTS_STEP == 3, reason="doesn't run on step 3 of upgrade testing"
                ),
            ),
        ),
    )
    @pytest.mark.parametrize("file_type", ("tx", "tx_body"))
    def test_prepare_tx(
        self,
        cluster_manager: cluster_management.ClusterManager,
        cluster: clusterlib.ClusterLib,
        payment_addrs_disposable: list[clusterlib.AddressRecord],
        build_method: str,
        for_step: int,
        file_type: str,
    ):
        """Prepare transactions that will be submitted in next steps of upgrade testing.

        For testing that transaction created by previous node version and/or in previous era can
        be submitted in next node version and/or next era. Runs on steps 1-2, creates
        transactions for steps 2-3.

        * Create simple transaction sending 2 ADA from source to destination address
        * Build transaction using parametrized method (build or build-raw)
        * For build method: use fee buffer of 1000000 lovelace
        * For build-raw method: calculate fee first, then build transaction
        * Sign transaction with source address signing key
        * Save either signed tx file or unsigned tx body file based on parametrization
        * Save to state directory for use in later upgrade testing steps
        * Verify saved file exists and has non-zero size
        """
        temp_template = common.get_test_id(cluster)
        build_str = build_method

        src_address = payment_addrs_disposable[0].address
        dst_address = payment_addrs_disposable[1].address

        txouts = [clusterlib.TxOut(address=dst_address, amount=2_000_000)]
        tx_files = clusterlib.TxFiles(signing_key_files=[payment_addrs_disposable[0].skey_file])

        if build_method == clusterlib_utils.BuildMethods.BUILD:
            tx_raw_output = cluster.g_transaction.build_tx(
                src_address=src_address,
                tx_name=temp_template,
                tx_files=tx_files,
                txouts=txouts,
                fee_buffer=1_000_000,
            )
        elif build_method == clusterlib_utils.BuildMethods.BUILD_RAW:
            fee = cluster.g_transaction.calculate_tx_fee(
                src_address=src_address,
                tx_name=temp_template,
                txouts=txouts,
                tx_files=tx_files,
            )
            tx_raw_output = cluster.g_transaction.build_raw_tx(
                src_address=src_address,
                tx_name=temp_template,
                txouts=txouts,
                tx_files=tx_files,
                fee=fee,
            )
        elif build_method == clusterlib_utils.BuildMethods.BUILD_EST:
            tx_raw_output = cluster.g_transaction.build_estimate_tx(
                src_address=src_address,
                tx_name=temp_template,
                txouts=txouts,
                tx_files=tx_files,
                fee_buffer=1_000_000,
            )
        else:
            msg = f"Unsupported build method: {build_method}"
            raise ValueError(msg)

        out_file_signed = cluster.g_transaction.sign_tx(
            tx_body_file=tx_raw_output.out_file,
            signing_key_files=tx_files.signing_key_files,
            tx_name=f"{temp_template}_{build_method}_signed",
        )

        copy_files = [
            payment_addrs_disposable[0].skey_file,
            tx_raw_output.out_file,
            out_file_signed,
        ]

        tx_dir = (
            temptools.get_basetemp()
            / cluster_manager.cache.last_checksum
            / f"{UPGRADE_TESTS_STEP}for{for_step}"
            / file_type
            / build_str
        ).resolve()

        if tx_dir.exists():
            shutil.rmtree(tx_dir)
        tx_dir.mkdir(parents=True)

        for f in copy_files:
            shutil.copy(f, tx_dir)

    @allure.link(helpers.get_vcs_link())
    @pytest.mark.skipif(UPGRADE_TESTS_STEP < 2, reason="runs only on step >= 2 of upgrade testing")
    @pytest.mark.order(5)
    @pytest.mark.upgrade_step1
    @pytest.mark.upgrade_step2
    @pytest.mark.upgrade_step3
    @markers.PARAM_BUILD_METHOD_NO_EST
    @pytest.mark.parametrize(
        "for_step",
        (
            pytest.param(
                2,
                marks=pytest.mark.skipif(
                    UPGRADE_TESTS_STEP != 2, reason="runs only on step 2 of upgrade testing"
                ),
            ),
            pytest.param(
                3,
                marks=pytest.mark.skipif(
                    UPGRADE_TESTS_STEP != 3, reason="runs only on step 3 of upgrade testing"
                ),
            ),
        ),
    )
    @pytest.mark.parametrize(
        "from_step",
        (
            1,
            pytest.param(
                2,
                marks=pytest.mark.skipif(
                    UPGRADE_TESTS_STEP == 2, reason="doesn't run on step 2 of upgrade testing"
                ),
            ),
        ),
    )
    @pytest.mark.parametrize("file_type", ("tx", "tx_body"))
    def test_submit_tx(
        self,
        cluster_manager: cluster_management.ClusterManager,
        cluster: clusterlib.ClusterLib,
        build_method: str,
        for_step: int,
        from_step: int,
        file_type: str,
    ):
        """Submit transaction that was created by previous node version and/or in previous era.

        Test cross-version/cross-era transaction compatibility by submitting transactions
        created in earlier upgrade steps. Runs on steps 2-3.

        * Locate transaction file created in previous step (from state directory)
        * Load signed tx file or unsigned tx body file based on parametrization
        * If loading tx body: sign the transaction body with appropriate signing keys
        * Submit the transaction to the upgraded node
        * Wait for transaction to be included in a block
        * Verify transaction was successfully submitted and processed
        * Verify transaction inputs were spent
        * Demonstrates backward compatibility of transaction format across versions/eras
        """
        temp_template = common.get_test_id(cluster)
        build_str = build_method

        tx_dir = (
            temptools.get_basetemp()
            / cluster_manager.cache.last_checksum
            / f"{from_step}for{for_step}"
            / file_type
            / build_str
        ).resolve()

        if not tx_dir.exists():
            pytest.skip("No tx files found")

        tx_file = next(iter(tx_dir.glob("*.signed")))
        tx_body_file = next(iter(tx_dir.glob("*.body")))
        skey_file = next(iter(tx_dir.glob("*.skey")))

        if file_type == "tx_body":
            tx_file = cluster.g_transaction.sign_tx(
                tx_body_file=tx_body_file,
                tx_name=temp_template,
                signing_key_files=[skey_file],
            )

        cluster.g_transaction.submit_tx_bare(tx_file=tx_file)

        txins = cluster.g_transaction.view_tx_dict(tx_file=tx_file).get("inputs") or []
        assert txins, "No inputs found in the transaction"
        clusterlib_utils.check_txins_spent(cluster_obj=cluster, txins=txins)
