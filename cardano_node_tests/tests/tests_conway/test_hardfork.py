"""Tests for Conway hard-fork."""

import json
import logging

import allure
import pytest
from cardano_clusterlib import clusterlib

from cardano_node_tests.cluster_management import cluster_management
from cardano_node_tests.tests import addrs_common
from cardano_node_tests.tests import common
from cardano_node_tests.tests import markers
from cardano_node_tests.tests import reqs_conway as reqc
from cardano_node_tests.tests.tests_conway import conway_common
from cardano_node_tests.utils import cluster_nodes
from cardano_node_tests.utils import clusterlib_utils
from cardano_node_tests.utils import governance_setup
from cardano_node_tests.utils import governance_utils
from cardano_node_tests.utils import helpers
from cardano_node_tests.utils import logfiles
from cardano_node_tests.utils import node_consistency
from cardano_node_tests.utils.versions import VERSIONS

LOGGER = logging.getLogger(__name__)

pytestmark = pytest.mark.skipif(
    VERSIONS.transaction_era < VERSIONS.CONWAY_FIRST,
    reason="runs only with Tx era >= Conway",
)


@pytest.fixture
def cluster_singleton_governance(
    cluster_manager: cluster_management.ClusterManager,
    cluster_singleton: clusterlib.ClusterLib,
) -> governance_utils.GovClusterT:
    """Lock the whole cluster instance and return it together with the default governance.

    Locking just the governance is not enough. Once the hard fork is enacted, the new protocol
    version affects all tests running on the cluster instance.
    """
    governance_data = governance_setup.get_default_governance(
        cluster_manager=cluster_manager, cluster_obj=cluster_singleton
    )
    governance_utils.wait_delayed_ratification(cluster_obj=cluster_singleton)
    return cluster_singleton, governance_data


@pytest.fixture
def pool_user_sg(
    cluster_manager: cluster_management.ClusterManager,
    cluster_singleton_governance: governance_utils.GovClusterT,
) -> clusterlib.PoolUser:
    """Create a pool user for "singleton governance"."""
    cluster, __ = cluster_singleton_governance
    key = helpers.get_current_line_str()
    name_template = common.get_test_id(cluster)
    return addrs_common.get_registered_pool_user(
        name_template=name_template,
        cluster_manager=cluster_manager,
        cluster_obj=cluster,
        caching_key=key,
    )


class TestHardfork:
    """Tests for hard-fork."""

    @allure.link(helpers.get_vcs_link())
    @pytest.mark.xdist_split(markers.XdSplits.governance, markers.XdSplits.heavy)
    @pytest.mark.long
    def test_hardfork(
        self,
        cluster_manager: cluster_management.ClusterManager,
        cluster_singleton_governance: governance_utils.GovClusterT,
        pool_user_sg: clusterlib.PoolUser,
    ):
        """Test hardfork action.

        * Create a "hardfork" action
        * Vote to disapprove the action
        * Vote to approve the action
        * Check that the action is ratified
        * Try to disapprove the ratified action, this shouldn't have any effect
        * Check in the target era that the action is enacted and the deposit is returned
        * Check that it's not possible to vote on the enacted action in the target era
        """
        cluster, governance_data = cluster_singleton_governance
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
        if not is_experimental_enabled:
            skip_reason = "Experimental hard-forks are not enabled on the cluster."
            LOGGER.warning(skip_reason)
            pytest.skip(skip_reason)
        common.skip_on_long_epochs(cluster_obj=cluster, epochs=2)

        init_return_account_balance = cluster.g_query.get_stake_addr_info(
            pool_user_sg.stake.address
        ).reward_account_balance

        # Create an action
        deposit_amt = cluster.g_query.get_gov_action_deposit()
        anchor_data = governance_utils.get_default_anchor_data()
        prev_action_rec = governance_utils.get_prev_action(
            action_type=governance_utils.PrevGovActionIds.HARDFORK,
            gov_state=cluster.g_query.get_gov_state(),
        )

        _url = helpers.get_vcs_link()
        [
            r.start(url=_url)
            for r in (reqc.cli019, reqc.cip031a_07, reqc.cip031d, reqc.cip038_07, reqc.cip054_07)
        ]

        hardfork_action = cluster.g_governance.action.create_hardfork(
            action_name=temp_template,
            deposit_amt=deposit_amt,
            anchor_url=anchor_data.url,
            anchor_data_hash=anchor_data.hash,
            protocol_major_version=prot_ver_target,
            protocol_minor_version=0,
            prev_action_txid=prev_action_rec.txid,
            prev_action_ix=prev_action_rec.ix,
            deposit_return_stake_vkey_file=pool_user_sg.stake.vkey_file,
        )
        [r.success() for r in (reqc.cip031a_07, reqc.cip031d, reqc.cip054_07)]

        tx_files_action = clusterlib.TxFiles(
            proposal_files=[hardfork_action.action_file],
            signing_key_files=[
                pool_user_sg.payment.skey_file,
            ],
        )

        # Make sure we have enough time to submit the proposal and the votes in one epoch
        clusterlib_utils.wait_for_epoch_interval(
            cluster_obj=cluster,
            start=1,
            stop=common.get_epoch_stop_sec_buffer(cluster_obj=cluster) - 30,
        )
        init_epoch = cluster.g_query.get_epoch()

        tx_output_action = clusterlib_utils.build_and_submit_tx(
            cluster_obj=cluster,
            name_template=f"{temp_template}_action",
            src_address=pool_user_sg.payment.address,
            build_method=clusterlib_utils.BuildMethods.BUILD,
            tx_files=tx_files_action,
        )
        node_consistency.check_tx_on_all_nodes(cluster_obj=cluster, tx_raw_output=tx_output_action)

        out_utxos_action = cluster.g_query.get_utxo(tx_raw_output=tx_output_action)
        assert (
            clusterlib.filter_utxos(utxos=out_utxos_action, address=pool_user_sg.payment.address)[
                0
            ].amount
            == clusterlib.calculate_utxos_balance(tx_output_action.txins)
            - tx_output_action.fee
            - deposit_amt
        ), f"Incorrect balance for source address `{pool_user_sg.payment.address}`"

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

        # Check that DReps cannot vote
        if prot_ver_init == 9:
            reqc.cip026_04.start(url=helpers.get_vcs_link())
            with pytest.raises(clusterlib.CLIError) as excinfo:
                conway_common.cast_vote(
                    cluster_obj=cluster,
                    governance_data=governance_data,
                    name_template=f"{temp_template}_no",
                    payment_addr=pool_user_sg.payment,
                    action_txid=action_txid,
                    action_ix=action_ix,
                    approve_cc=False,
                    approve_drep=False,
                    approve_spo=False,
                )
            exc_value = str(excinfo.value)
            with common.allow_unstable_error_messages():
                assert "DisallowedVotesDuringBootstrap ((DRepVoter" in exc_value, exc_value
            reqc.cip026_04.success()

        # Vote & disapprove the action
        reqc.cip043_01.start(url=helpers.get_vcs_link())
        conway_common.cast_vote(
            cluster_obj=cluster,
            governance_data=governance_data,
            name_template=f"{temp_template}_no",
            payment_addr=pool_user_sg.payment,
            action_txid=action_txid,
            action_ix=action_ix,
            approve_cc=False,
            approve_drep=False if prot_ver_init > 9 else None,
            approve_spo=False,
        )
        reqc.cli019.success()

        # Testnet will be using an unexpected protocol version, respin is needed. Request the
        # respin before voting, so it is requested even when the vote's checks fail after the
        # votes were already submitted.
        cluster_manager.set_needs_respin()

        # Vote & approve the action
        voted_votes = conway_common.cast_vote(
            cluster_obj=cluster,
            governance_data=governance_data,
            name_template=f"{temp_template}_yes",
            payment_addr=pool_user_sg.payment,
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
        reqc.cip043_01.success()

        # Disapprove ratified action, the voting shouldn't have any effect
        conway_common.cast_vote(
            cluster_obj=cluster,
            governance_data=governance_data,
            name_template=f"{temp_template}_after_ratification",
            payment_addr=pool_user_sg.payment,
            action_txid=action_txid,
            action_ix=action_ix,
            approve_cc=False,
            approve_drep=False if prot_ver_init > 9 else None,
            approve_spo=False,
        )

        assert rat_gov_state["nextRatifyState"]["ratificationDelayed"], "Ratification not delayed"
        reqc.cip038_07.success()

        assert rat_gov_state["currentPParams"]["protocolVersion"]["major"] == prot_ver_init, (
            "Incorrect major version"
        )

        # Check enactment
        expected_msgs = [("pool1.stdout", rf"ProtVer \{{pvMajor = Version {prot_ver_target}")]
        state_dir = cluster_nodes.get_cluster_env().state_dir
        with logfiles.expect_messages(expected_msgs, state_dir=state_dir):
            enact_epoch = cluster.wait_for_epoch(epoch_no=init_epoch + 2, padding_seconds=15)

        # Live queries and transactions must use the ledger era after the fork.
        target_cluster = cluster_nodes.get_cluster_type().get_cluster_obj(command_era=target_era)
        enact_gov_state = target_cluster.g_query.get_gov_state()
        conway_common.save_gov_state(
            gov_state=enact_gov_state, name_template=f"{temp_template}_enact_{enact_epoch}"
        )
        assert enact_gov_state["currentPParams"]["protocolVersion"]["major"] == prot_ver_target, (
            "Incorrect major version"
        )

        enact_prev_action_rec = governance_utils.get_prev_action(
            action_type=governance_utils.PrevGovActionIds.HARDFORK,
            gov_state=enact_gov_state,
        )
        assert enact_prev_action_rec.txid == action_txid, "Incorrect previous action Txid"
        assert enact_prev_action_rec.ix == action_ix, "Incorrect previous action index"

        enact_deposit_returned = target_cluster.g_query.get_stake_addr_info(
            pool_user_sg.stake.address
        ).reward_account_balance

        assert enact_deposit_returned == init_return_account_balance + deposit_amt, (
            "Incorrect return account balance"
        )

        # Try to vote on enacted action
        with pytest.raises(clusterlib.CLIError) as excinfo:
            conway_common.cast_vote(
                cluster_obj=target_cluster,
                governance_data=governance_data,
                name_template=f"{temp_template}_enacted",
                payment_addr=pool_user_sg.payment,
                action_txid=action_txid,
                action_ix=action_ix,
                approve_cc=False,
                approve_drep=False if prot_ver_init > 9 else None,
                approve_spo=False,
            )
        exc_value = str(excinfo.value)
        with common.allow_unstable_error_messages():
            assert "GovActionsDoNotExist" in exc_value, exc_value

        # Check action view
        governance_utils.check_action_view(cluster_obj=cluster, action_data=hardfork_action)

        # Check vote view
        if voted_votes.cc:
            governance_utils.check_vote_view(cluster_obj=cluster, vote_data=voted_votes.cc[0])
        governance_utils.check_vote_view(cluster_obj=cluster, vote_data=voted_votes.spo[0])
