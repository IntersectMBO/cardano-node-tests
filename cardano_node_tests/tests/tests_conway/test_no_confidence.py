"""Tests for Conway governance state of no confidence."""

import dataclasses
import logging
import pathlib as pl

import allure
import pytest
from cardano_clusterlib import clusterlib

from cardano_node_tests.cluster_management import cluster_management
from cardano_node_tests.tests import addrs_common
from cardano_node_tests.tests import common
from cardano_node_tests.tests import issues
from cardano_node_tests.tests import markers
from cardano_node_tests.tests import reqs_conway as reqc
from cardano_node_tests.tests.tests_conway import conway_common
from cardano_node_tests.utils import clusterlib_utils
from cardano_node_tests.utils import configuration
from cardano_node_tests.utils import governance_setup
from cardano_node_tests.utils import governance_utils
from cardano_node_tests.utils import helpers
from cardano_node_tests.utils import node_consistency
from cardano_node_tests.utils import web
from cardano_node_tests.utils.versions import VERSIONS

LOGGER = logging.getLogger(__name__)

pytestmark = pytest.mark.skipif(
    VERSIONS.transaction_era < VERSIONS.CONWAY_FIRST,
    reason="runs only with Tx era >= Conway",
)


@pytest.fixture
def pool_user_lg(
    cluster_manager: cluster_management.ClusterManager,
    cluster_lock_governance: governance_utils.GovClusterT,
) -> clusterlib.PoolUser:
    """Create a pool user for "lock governance"."""
    cluster, __ = cluster_lock_governance
    key = helpers.get_current_line_str()
    name_template = common.get_test_id(cluster)
    return addrs_common.get_registered_pool_user(
        name_template=name_template,
        cluster_manager=cluster_manager,
        cluster_obj=cluster,
        caching_key=key,
        amount=400_000_000,
        min_amount=350_000_000,
    )


class TestNoConfidence:
    """Tests for state of no confidence."""

    @allure.link(helpers.get_vcs_link())
    @pytest.mark.skipif(not configuration.HAS_CC, reason="Runs only on setup with CC")
    @pytest.mark.xdist_split(markers.XdSplits.governance, markers.XdSplits.heavy)
    @pytest.mark.long
    def test_no_confidence_action(
        self,
        cluster_manager: cluster_management.ClusterManager,
        cluster_lock_governance: governance_utils.GovClusterT,
        pool_user_lg: clusterlib.PoolUser,
    ):
        """Test enactment of no confidence action.

        * Create a "no confidence" action
        * Vote to disapprove the action
        * Vote to approve the action
        * Check that CC members votes have no effect
        * Check that the action is ratified
        * Try to disapprove the ratified action, this shouldn't have any effect
        * Check that the action is enacted
        * Check that it's not possible to vote on enacted action
        """
        cluster, governance_data = cluster_lock_governance
        temp_template = common.get_test_id(cluster)

        if conway_common.is_in_bootstrap(cluster_obj=cluster):
            pytest.skip("We can't create a needed 'update committee' previous action in bootstrap.")
        # Optional initial reinstating of CC, no confidence action, final reinstating of CC
        common.skip_on_long_epochs(cluster_obj=cluster, epochs=6)

        # Reinstate CC members first, if needed, so we have a previous action
        prev_action_rec = governance_utils.get_prev_action(
            action_type=governance_utils.PrevGovActionIds.COMMITTEE,
            gov_state=cluster.g_query.get_gov_state(),
        )
        if not prev_action_rec.txid:
            governance_setup.reinstate_committee(
                cluster_obj=cluster,
                governance_data=governance_data,
                name_template=f"{temp_template}_reinstate1",
                pool_user=pool_user_lg,
            )
            prev_action_rec = governance_utils.get_prev_action(
                action_type=governance_utils.PrevGovActionIds.COMMITTEE,
                gov_state=cluster.g_query.get_gov_state(),
            )
        assert prev_action_rec.txid, "No previous action found, it is needed for 'no confidence'"

        init_return_account_balance = cluster.g_query.get_stake_addr_info(
            pool_user_lg.stake.address
        ).reward_account_balance

        # Create an action
        deposit_amt = cluster.g_query.get_gov_action_deposit()
        anchor_data = governance_utils.get_default_anchor_data()

        _url = helpers.get_vcs_link()
        [
            r.start(url=_url)
            for r in (
                reqc.cli018,
                reqc.cip013,
                reqc.cip029,
                reqc.cip030en,
                reqc.cip031a_04,
                reqc.cip054_04,
            )
        ]
        no_confidence_action = cluster.g_governance.action.create_no_confidence(
            action_name=temp_template,
            deposit_amt=deposit_amt,
            anchor_url=anchor_data.url,
            anchor_data_hash=anchor_data.hash,
            prev_action_txid=prev_action_rec.txid,
            prev_action_ix=prev_action_rec.ix,
            deposit_return_stake_vkey_file=pool_user_lg.stake.vkey_file,
        )
        [r.success() for r in (reqc.cli018, reqc.cip031a_04, reqc.cip054_04)]

        tx_files_action = clusterlib.TxFiles(
            proposal_files=[no_confidence_action.action_file],
            signing_key_files=[
                pool_user_lg.payment.skey_file,
            ],
        )

        # Leave time for the proposal and votes before cast_vote's submission window closes.
        clusterlib_utils.wait_for_epoch_interval(
            cluster_obj=cluster,
            start=1,
            stop=common.get_epoch_stop_sec_buffer(cluster_obj=cluster) - 30,
        )
        init_epoch = cluster.g_query.get_epoch()

        tx_output_action = clusterlib_utils.build_and_submit_tx(
            cluster_obj=cluster,
            name_template=f"{temp_template}_action",
            src_address=pool_user_lg.payment.address,
            build_method=clusterlib_utils.BuildMethods.BUILD,
            tx_files=tx_files_action,
        )
        node_consistency.check_tx_on_all_nodes(cluster_obj=cluster, tx_raw_output=tx_output_action)

        out_utxos_action = cluster.g_query.get_utxo(tx_raw_output=tx_output_action)
        assert (
            clusterlib.filter_utxos(utxos=out_utxos_action, address=pool_user_lg.payment.address)[
                0
            ].amount
            == clusterlib.calculate_utxos_balance(tx_output_action.txins)
            - tx_output_action.fee
            - deposit_amt
        ), f"Incorrect balance for source address `{pool_user_lg.payment.address}`"

        action_txid = cluster.g_transaction.get_txid(tx_body_file=tx_output_action.out_file)
        action_gov_state = cluster.g_query.get_gov_state()
        conway_common.save_gov_state(
            gov_state=action_gov_state, name_template=f"{temp_template}_action_{init_epoch}"
        )
        prop_action = governance_utils.lookup_proposal(
            gov_state=action_gov_state, action_txid=action_txid
        )
        assert prop_action, "No confidence action not found"
        assert (
            prop_action["proposalProcedure"]["govAction"]["tag"]
            == governance_utils.ActionTags.NO_CONFIDENCE.value
        ), "Incorrect action tag"

        reqc.cip029.success()

        action_ix = prop_action["actionId"]["govActionIx"]

        reqc.cip069en.start(url=helpers.get_vcs_link())

        # Vote & disapprove the action
        conway_common.cast_vote(
            cluster_obj=cluster,
            governance_data=governance_data,
            name_template=f"{temp_template}_no",
            payment_addr=pool_user_lg.payment,
            action_txid=action_txid,
            action_ix=action_ix,
            approve_drep=False,
            approve_spo=False,
        )

        # Testnet will be in state of no confidence, respin is needed. The guard covers
        # also the approving vote, as the action can be enacted even when the vote's checks
        # fail after the votes were submitted.
        with cluster_manager.respin_on_failure():
            # Vote & approve the action
            reqc.cip039.start(url=helpers.get_vcs_link())
            voted_votes = conway_common.cast_vote(
                cluster_obj=cluster,
                governance_data=governance_data,
                name_template=f"{temp_template}_yes",
                payment_addr=pool_user_lg.payment,
                action_txid=action_txid,
                action_ix=action_ix,
                approve_drep=True,
                approve_spo=True,
            )

            assert cluster.g_query.get_epoch() == init_epoch, (
                "Epoch changed and it would affect other checks"
            )

            # Check that CC cannot vote on "no confidence" action
            with pytest.raises(clusterlib.CLIError) as excinfo:
                conway_common.cast_vote(
                    cluster_obj=cluster,
                    governance_data=governance_data,
                    name_template=f"{temp_template}_with_ccs",
                    payment_addr=pool_user_lg.payment,
                    action_txid=action_txid,
                    action_ix=action_ix,
                    approve_cc=False,
                    approve_drep=True,
                    approve_spo=True,
                )
            exc_value = str(excinfo.value)
            with common.allow_unstable_error_messages():
                assert "CommitteeVoter" in exc_value, exc_value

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

            # Disapprove ratified action, the voting shouldn't have any effect
            conway_common.cast_vote(
                cluster_obj=cluster,
                governance_data=governance_data,
                name_template=f"{temp_template}_after_ratification",
                payment_addr=pool_user_lg.payment,
                action_txid=action_txid,
                action_ix=action_ix,
                approve_drep=False,
                approve_spo=False,
            )

            reqc.cip038_03.start(url=helpers.get_vcs_link())
            assert rat_gov_state["nextRatifyState"]["ratificationDelayed"], (
                "Ratification not delayed"
            )
            reqc.cip038_03.success()

            # Check enactment
            _url = helpers.get_vcs_link()
            [r.start(url=_url) for r in (reqc.cip032en, reqc.cip057)]
            enact_epoch = cluster.wait_for_epoch(epoch_no=init_epoch + 2, padding_seconds=5)
            enact_gov_state = cluster.g_query.get_gov_state()
            conway_common.save_gov_state(
                gov_state=enact_gov_state, name_template=f"{temp_template}_enact_{enact_epoch}"
            )
            assert not conway_common.get_committee_val(data=enact_gov_state), (
                "Committee is not empty"
            )
            [r.success() for r in (reqc.cip013, reqc.cip039, reqc.cip057)]

            enact_prev_action_rec = governance_utils.get_prev_action(
                action_type=governance_utils.PrevGovActionIds.COMMITTEE,
                gov_state=enact_gov_state,
            )
            assert enact_prev_action_rec.txid == action_txid, "Incorrect previous action Txid"
            assert enact_prev_action_rec.ix == action_ix, "Incorrect previous action index"
            [r.success() for r in (reqc.cip032en, reqc.cip069en)]

            # Check that deposit was returned immediately after enactment
            enact_deposit_returned = cluster.g_query.get_stake_addr_info(
                pool_user_lg.stake.address
            ).reward_account_balance

            assert enact_deposit_returned == init_return_account_balance + deposit_amt, (
                "Incorrect return account balance"
            )
            reqc.cip030en.success()

            # Try to vote on enacted action
            with pytest.raises(clusterlib.CLIError) as excinfo:
                conway_common.cast_vote(
                    cluster_obj=cluster,
                    governance_data=governance_data,
                    name_template=f"{temp_template}_enacted",
                    payment_addr=pool_user_lg.payment,
                    action_txid=action_txid,
                    action_ix=action_ix,
                    approve_drep=False,
                    approve_spo=False,
                )
            exc_value = str(excinfo.value)
            with common.allow_unstable_error_messages():
                assert "GovActionsDoNotExist" in exc_value, exc_value

            reqc.cip041.start(url=helpers.get_vcs_link())
            governance_setup.reinstate_committee(
                cluster_obj=cluster,
                governance_data=governance_data,
                name_template=f"{temp_template}_reinstate2",
                pool_user=pool_user_lg,
            )
            reqc.cip041.success()

        # Check action view
        governance_utils.check_action_view(cluster_obj=cluster, action_data=no_confidence_action)

        # Check vote view
        if voted_votes.cc:
            governance_utils.check_vote_view(cluster_obj=cluster, vote_data=voted_votes.cc[0])
        governance_utils.check_vote_view(cluster_obj=cluster, vote_data=voted_votes.drep[0])
        governance_utils.check_vote_view(cluster_obj=cluster, vote_data=voted_votes.spo[0])

    @allure.link(helpers.get_vcs_link())
    @pytest.mark.skipif(not configuration.HAS_CC, reason="Runs only on setup with CC")
    @pytest.mark.xdist_split(markers.XdSplits.governance, markers.XdSplits.heavy)
    @pytest.mark.long
    def test_committee_min_size(
        self,
        cluster_manager: cluster_management.ClusterManager,
        cluster_lock_governance: governance_utils.GovClusterT,
        pool_user_lg: clusterlib.PoolUser,
    ):
        """Test that actions cannot be ratified when the number of CC members < committeeMinSize.

        Only update-committee and no-confidence governance actions can be ratified.

        * Resign all CC Members but one
        * Try to ratify a "create constitution" action
        * Check that the action is not ratified
        * Reinstate the original CC members
        """
        cluster, governance_data = cluster_lock_governance
        temp_template = common.get_test_id(cluster)

        if conway_common.is_in_bootstrap(cluster_obj=cluster):
            pytest.skip("We can't have this many CC members resign during bootstrap.")
        # Wait for action expiry, then reinstating of CC (ratification + enactment)
        common.skip_on_long_epochs(
            cluster_obj=cluster, epochs=cluster.conway_genesis["govActionLifetime"] + 3
        )

        # Resign all CC Members but one

        reqc.cip014.start(url=helpers.get_vcs_link())

        # Testnet will be in (sort of) state of no confidence, respin is needed in case of
        # failure. The guard covers also the resignation, as the CC members can be resigned
        # even when the resignation checks fail after the tx was submitted.
        with cluster_manager.respin_on_failure():
            cc_members_to_resign = governance_data.cc_key_members[1:]
            resign_epoch = cluster.g_query.get_epoch()
            conway_common.resign_ccs(
                cluster_obj=cluster,
                name_template=f"{temp_template}_{resign_epoch}",
                ccs_to_resign=[r.cc_member for r in cc_members_to_resign],
                payment_addr=pool_user_lg.payment,
            )
            new_governance_data = dataclasses.replace(
                governance_data, cc_key_members=governance_data.cc_key_members[:1]
            )

            # Try to ratify a "create constitution" action
            anchor_data = governance_utils.get_default_anchor_data()
            constitution_file = pl.Path(f"{temp_template}_constitution.txt")
            constitution_file.write_text(data="Constitution is here", encoding="utf-8")
            constitution_url = web.publish(file_path=constitution_file)
            (
                __,
                const_action_txid,
                const_action_ix,
            ) = conway_common.propose_change_constitution(
                cluster_obj=cluster,
                name_template=f"{temp_template}_constitution",
                anchor_url=anchor_data.url,
                anchor_data_hash=anchor_data.hash,
                constitution_url=constitution_url,
                constitution_hash=cluster.g_governance.get_anchor_data_hash(
                    file_text=constitution_file
                ),
                pool_user=pool_user_lg,
            )

            # Try to vote with the resigned CC members
            with pytest.raises(clusterlib.CLIError) as excinfo:
                conway_common.cast_vote(
                    cluster_obj=cluster,
                    governance_data=governance_data,
                    name_template=f"{temp_template}_resigned_voters",
                    payment_addr=pool_user_lg.payment,
                    action_txid=const_action_txid,
                    action_ix=const_action_ix,
                    approve_cc=True,
                    approve_drep=True,
                )
            exc_value = str(excinfo.value)
            with common.allow_unstable_error_messages():
                assert "VotersDoNotExist" in exc_value, exc_value

            # Make sure we have enough time to submit the votes in one epoch
            clusterlib_utils.wait_for_epoch_interval(
                cluster_obj=cluster,
                start=5,
                stop=common.get_epoch_stop_sec_buffer(cluster_obj=cluster),
            )

            conway_common.cast_vote(
                cluster_obj=cluster,
                governance_data=new_governance_data,
                name_template=f"{temp_template}_constitution",
                payment_addr=pool_user_lg.payment,
                action_txid=const_action_txid,
                action_ix=const_action_ix,
                approve_cc=True,
                approve_drep=True,
            )
            vote_epoch = cluster.g_query.get_epoch()

            approved_epoch = cluster.wait_for_epoch(epoch_no=vote_epoch + 1, padding_seconds=5)
            approved_gov_state = cluster.g_query.get_gov_state()
            conway_common.save_gov_state(
                gov_state=approved_gov_state,
                name_template=f"{temp_template}_approved_{approved_epoch}",
            )
            prop_const_action = governance_utils.lookup_proposal(
                gov_state=approved_gov_state,
                action_txid=const_action_txid,
                action_ix=const_action_ix,
            )

            # Check that the action is not ratified
            rat_const_action = governance_utils.lookup_ratified_actions(
                state=approved_gov_state,
                action_txid=const_action_txid,
                action_ix=const_action_ix,
            )
            if rat_const_action:
                issues.ledger_4204.finish_test()
            assert not rat_const_action, "Action found in ratified actions"

            # Check that the action expired
            expire_epoch = cluster.wait_for_epoch(
                epoch_no=prop_const_action["expiresAfter"] + 1, padding_seconds=5
            )
            expire_gov_state = cluster.g_query.get_gov_state()
            conway_common.save_gov_state(
                gov_state=expire_gov_state, name_template=f"{temp_template}_expire_{expire_epoch}"
            )
            exp_const_action = governance_utils.lookup_expired_actions(
                gov_state=expire_gov_state, action_txid=const_action_txid, action_ix=const_action_ix
            )
            assert exp_const_action, "Action NOT found in expired actions"

            reqc.cip014.success()

            # Reinstate the original CC members
            governance_data = governance_setup.refresh_cc_keys(
                cluster_obj=cluster,
                cc_members=cc_members_to_resign,
                governance_data=governance_data,
            )
            governance_setup.reinstate_committee(
                cluster_obj=cluster,
                governance_data=governance_data,
                name_template=f"{temp_template}_reinstate",
                pool_user=pool_user_lg,
            )
