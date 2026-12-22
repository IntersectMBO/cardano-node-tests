"""Governance actions and votes processed in nested transaction order."""

import pathlib as pl
import typing as tp

import allure
import pytest
from cardano_clusterlib import clusterlib

from cardano_node_tests.cluster_management import cluster_management
from cardano_node_tests.tests import addrs_common
from cardano_node_tests.tests import common
from cardano_node_tests.tests import markers
from cardano_node_tests.tests.tests_dijkstra import account_utils
from cardano_node_tests.tests.tests_dijkstra import sub_tx_utils
from cardano_node_tests.utils import clusterlib_utils
from cardano_node_tests.utils import dbsync_utils
from cardano_node_tests.utils import governance_utils
from cardano_node_tests.utils import helpers
from cardano_node_tests.utils import node_consistency
from cardano_node_tests.utils.versions import VERSIONS

pytestmark = [
    markers.SKIPIF_ON_TESTNET,
    pytest.mark.skipif(
        VERSIONS.transaction_era < VERSIONS.DIJKSTRA_FIRST,
        reason="Sub-transactions are available only in Dijkstra+ eras",
    ),
    pytest.mark.usefixtures("require_sub_cli"),
]


@pytest.fixture
def governance_payers(
    cluster_manager: cluster_management.ClusterManager, cluster: clusterlib.ClusterLib
) -> list[clusterlib.AddressRecord]:
    """Cache two privately funded proposers and two independent fee sponsors."""
    deposit = cluster.g_query.get_gov_action_deposit()
    return addrs_common.get_payment_addrs(
        name_template=common.get_test_id(cluster),
        cluster_manager=cluster_manager,
        cluster_obj=cluster,
        num=4,
        amount=deposit + 20_000_000,
        min_amount=deposit + 10_000_000,
        caching_key=helpers.get_current_line_str(),
    )


@pytest.fixture
def proposal_return_account(
    cluster_manager: cluster_management.ClusterManager,
    cluster: clusterlib.ClusterLib,
    governance_payers: list[clusterlib.AddressRecord],
) -> clusterlib.AddressRecord:
    """Keep the test-owned deposit return account registered until proposal expiry."""
    with cluster_manager.cache_fixture() as cache:
        if cache.value is None:
            cache.value = account_utils.register_key_account(
                cluster, governance_payers[2], f"{common.get_test_id(cluster)}_return_account"
            )
        return cache.value


@pytest.fixture
def registered_drep(
    cluster: clusterlib.ClusterLib,
    governance_payers: list[clusterlib.AddressRecord],
) -> tp.Iterator[governance_utils.DRepRegistration]:
    """Register a private DRep and refund its deposit after the test."""
    name = common.get_test_id(cluster)
    payer = governance_payers[2]
    drep = governance_utils.get_drep_reg_record(cluster_obj=cluster, name_template=f"{name}_drep")
    keys = [payer.skey_file, drep.key_pair.skey_file]
    retirement = cluster.g_governance.drep.gen_retirement_cert(
        cert_name=f"{name}_retire", deposit_amt=drep.deposit, drep_vkey_file=drep.key_pair.vkey_file
    )
    cluster.g_transaction.send_tx(
        src_address=payer.address,
        tx_name=f"{name}_register",
        tx_files=clusterlib.TxFiles(
            certificate_files=[drep.registration_cert], signing_key_files=keys
        ),
        deposit=drep.deposit,
    )
    yield drep
    cluster.g_transaction.send_tx(
        src_address=payer.address,
        tx_name=f"{name}_cleanup",
        tx_files=clusterlib.TxFiles(certificate_files=[retirement], signing_key_files=keys),
        deposit=-drep.deposit,
    )


class TestSubTransactionGovernance:
    """Apply governance changes in child order and then process the parent."""

    @allure.link(helpers.get_vcs_link())
    @pytest.mark.dbsync
    @pytest.mark.parametrize("update_in_parent", (False, True), ids=("child", "parent"))
    def test_pool_update_does_not_repeat_deposit(
        self,
        cluster: clusterlib.ClusterLib,
        cluster_manager: cluster_management.ClusterManager,
        governance_payers: list[clusterlib.AddressRecord],
        proposal_return_account: clusterlib.AddressRecord,
        request: pytest.FixtureRequest,
        update_in_parent: bool,
    ):
        """Charge a new pool's deposit once when it is updated later in the batch.

        Fund registration in a child and put a changed cost in a sibling or
        the parent. Underpay or overpay the deposit and require rejection.
        Confirm the exact single deposit and both pool parameter sets, then
        schedule retirement of the test-owned pool.
        """
        name = common.get_test_id(cluster)
        params = cluster.g_query.get_protocol_params()
        deposit = params["stakePoolDeposit"]
        initial_cost = params["minPoolCost"] + 1
        payer = addrs_common.get_payment_addr(
            name_template=f"{name}_registration_payer",
            cluster_manager=cluster_manager,
            cluster_obj=cluster,
            amount=deposit + 20_000_000,
            min_amount=deposit + 10_000_000,
            caching_key=helpers.get_current_line_str(),
        )
        updater, _, sponsor, _ = governance_payers
        pool_owner = proposal_return_account
        cold = cluster.g_node.gen_cold_key_pair_and_counter(node_name=name)
        vrf = cluster.g_node.gen_vrf_key_pair(node_name=name)
        bls = clusterlib_utils.gen_bls_skey_file(cluster_obj=cluster, node_name=name)
        pool_id = cluster.g_stake_pool.get_stake_pool_id(cold_vkey_file=cold.vkey_file)
        register, update = [
            cluster.g_stake_pool.gen_pool_registration_cert(
                pool_data=clusterlib.PoolData(
                    pool_name=f"{name}_{label}", pool_pledge=0, pool_cost=cost, pool_margin=0.01
                ),
                vrf_vkey_file=vrf.vkey_file,
                cold_vkey_file=cold.vkey_file,
                owner_stake_vkey_files=[pool_owner.vkey_file],
                reward_account_vkey_file=pool_owner.vkey_file,
                bls_skey_file=bls,
            )
            for label, cost in (("register", initial_cost), ("update", initial_cost + 1))
        ]
        pool_signers = [cold.skey_file, pool_owner.skey_file]

        def _retire() -> None:
            if not cluster.g_query.get_pool_state(pool_id).pool_params:
                return
            cert = cluster.g_stake_pool.gen_pool_deregistration_cert(
                pool_name=name, cold_vkey_file=cold.vkey_file, epoch=cluster.g_query.get_epoch() + 1
            )
            cluster.g_transaction.send_tx(
                src_address=sponsor.address,
                tx_name=f"{name}_cleanup",
                tx_files=clusterlib.TxFiles(
                    certificate_files=[cert], signing_key_files=[sponsor.skey_file, cold.skey_file]
                ),
            )

        request.addfinalizer(_retire)
        payer_in, updater_in, sponsor_in = [
            cluster.g_query.get_utxo_with_highest_amount(a.address)
            for a in (payer, updater, sponsor)
        ]
        fee = 650_000
        clusterlib_utils.wait_for_epoch_interval(
            cluster_obj=cluster, start=5, stop=common.get_epoch_stop_sec_buffer(cluster_obj=cluster)
        )
        for variant, charge in (
            ("underpaid", deposit - 1),
            ("overpaid", deposit + 1),
            ("once", deposit),
        ):
            registration = sub_tx_utils.build_child(
                cluster=cluster,
                name=f"{name}_{variant}_registration",
                txins=[payer_in],
                txouts=[clusterlib.TxOut(address=payer.address, amount=payer_in.amount - charge)],
                signing_keys=[payer.skey_file, *pool_signers],
                tx_files=clusterlib.TxFiles(certificate_files=[register]),
            )
            children = [registration]
            if not update_in_parent:
                children.append(
                    sub_tx_utils.build_child(
                        cluster=cluster,
                        name=f"{name}_{variant}_update",
                        txins=[updater_in],
                        txouts=[
                            clusterlib.TxOut(address=updater.address, amount=updater_in.amount)
                        ],
                        signing_keys=[updater.skey_file, *pool_signers],
                        tx_files=clusterlib.TxFiles(certificate_files=[update]),
                    )
                )
            parent, signed = sub_tx_utils.build_parent(
                cluster=cluster,
                name=f"{name}_{variant}_parent",
                sponsor=sponsor,
                txins=[sponsor_in],
                txouts=[clusterlib.TxOut(address=sponsor.address, amount=sponsor_in.amount - fee)],
                children=children,
                signing_keys=[sponsor.skey_file, *pool_signers] if update_in_parent else None,
                tx_files=clusterlib.TxFiles(certificate_files=[update])
                if update_in_parent
                else None,
                fee_lovelace=fee,
            )
            if variant != "once":
                account_utils.reject_payment(
                    cluster,
                    parent,
                    signed,
                    errors=("ValueNotConservedUTxO",),
                    accounts=(),
                    children=tuple(children),
                )
                assert not cluster.g_query.get_pool_state(pool_id).pool_params
            else:
                account_utils.submit_payment(cluster, parent, signed, children=tuple(children))
                state = cluster.g_query.get_pool_state(pool_id)
                assert state.pool_params["cost"] == initial_cost
                assert state.future_pool_params["cost"] == initial_cost + 1
                node_consistency.check_tx_on_all_nodes(cluster_obj=cluster, tx_raw_output=parent)
                dbsync_utils.check_tx(cluster_obj=cluster, tx_raw_output=parent)

    @allure.link(helpers.get_vcs_link())
    @pytest.mark.dbsync
    def test_vote_follows_child_drep_registration(
        self,
        cluster: clusterlib.ClusterLib,
        governance_payers: list[clusterlib.AddressRecord],
        proposal_return_account: clusterlib.AddressRecord,
        request: pytest.FixtureRequest,
    ):
        """Register a DRep before its first vote in a sibling transaction.

        Confirm the proposal separately, then submit the same registration
        and vote in both orders. The reversed batch cannot vote or register.
        Confirm the ordered batch and its deposit, then retire the DRep and
        verify that its vote is removed and its recorded deposit refunded.
        """
        name = common.get_test_id(cluster)
        registrar, voter, sponsor, _ = governance_payers
        anchor = governance_utils.get_default_anchor_data()
        action_deposit = cluster.g_query.get_gov_action_deposit()
        action = cluster.g_governance.action.create_info(
            action_name=name,
            deposit_amt=action_deposit,
            anchor_url=anchor.url,
            anchor_data_hash=anchor.hash,
            deposit_return_stake_vkey_file=proposal_return_account.vkey_file,
        )
        proposal = cluster.g_transaction.send_tx(
            src_address=registrar.address,
            tx_name=f"{name}_propose",
            tx_files=clusterlib.TxFiles(
                proposal_files=[action.action_file], signing_key_files=[registrar.skey_file]
            ),
            deposit=action_deposit,
        )
        proposal_id = cluster.g_transaction.get_txid(tx_body_file=proposal.out_file)
        drep = governance_utils.get_drep_reg_record(
            cluster_obj=cluster, name_template=f"{name}_drep"
        )
        credential = f"keyHash-{drep.drep_id}"
        retirement = cluster.g_governance.drep.gen_retirement_cert(
            cert_name=f"{name}_retire",
            deposit_amt=drep.deposit,
            drep_vkey_file=drep.key_pair.vkey_file,
        )

        def _drep_state() -> list:
            return cluster.g_query.get_drep_state(drep_vkey_file=drep.key_pair.vkey_file)

        def _retire() -> None:
            if not _drep_state():
                return
            tx = cluster.g_transaction.send_tx(
                src_address=sponsor.address,
                tx_name=f"{name}_cleanup",
                tx_files=clusterlib.TxFiles(
                    certificate_files=[retirement],
                    signing_key_files=[sponsor.skey_file, drep.key_pair.skey_file],
                ),
                deposit=-drep.deposit,
            )
            change = clusterlib.calculate_utxos_balance(cluster.g_query.get_utxo(tx_raw_output=tx))
            assert change == clusterlib.calculate_utxos_balance(tx.txins) + drep.deposit - tx.fee

        request.addfinalizer(_retire)
        vote = cluster.g_governance.vote.create_drep(
            vote_name=f"{name}_vote",
            action_txid=proposal_id,
            action_ix=0,
            vote=clusterlib.Votes.YES,
            drep_vkey_file=drep.key_pair.vkey_file,
        )
        registrar_input, voter_input, sponsor_input = [
            cluster.g_query.get_utxo_with_highest_amount(a.address)
            for a in (registrar, voter, sponsor)
        ]
        registration = sub_tx_utils.build_child(
            cluster=cluster,
            name=f"{name}_registration",
            txins=[registrar_input],
            txouts=[
                clusterlib.TxOut(
                    address=registrar.address, amount=registrar_input.amount - drep.deposit
                )
            ],
            signing_keys=[registrar.skey_file, drep.key_pair.skey_file],
            tx_files=clusterlib.TxFiles(certificate_files=[drep.registration_cert]),
        )
        voting = sub_tx_utils.build_child(
            cluster=cluster,
            name=f"{name}_voting",
            txins=[voter_input],
            txouts=[clusterlib.TxOut(address=voter.address, amount=voter_input.amount)],
            signing_keys=[voter.skey_file, drep.key_pair.skey_file],
            tx_files=clusterlib.TxFiles(vote_files=[vote.vote_file]),
        )

        def _votes() -> dict[str, str]:
            record = governance_utils.lookup_proposal(
                gov_state=cluster.g_query.get_gov_state(), action_txid=proposal_id, action_ix=0
            )
            assert record, f"Missing proposal {proposal_id}#0"
            return tp.cast("dict[str, str]", record["dRepVotes"])

        assert not _drep_state()
        before_votes = _votes()
        for variant, order in (
            ("vote_before_registration", [voting, registration]),
            ("registration_before_vote", [registration, voting]),
        ):
            parent, signed = sub_tx_utils.build_parent(
                cluster=cluster,
                name=f"{name}_{variant}",
                sponsor=sponsor,
                txins=[sponsor_input],
                txouts=[
                    clusterlib.TxOut(address=sponsor.address, amount=sponsor_input.amount - 500_000)
                ],
                children=order,
            )
            if order[0] == voting:
                account_utils.reject_payment(
                    cluster,
                    parent,
                    signed,
                    errors=("VotersDoNotExist",),
                    accounts=(),
                    children=tuple(order),
                )
                assert not _drep_state()
                assert _votes() == before_votes
            else:
                account_utils.submit_payment(cluster, parent, signed, children=tuple(order))
                (record,) = _drep_state()
                assert record[1]["deposit"] == drep.deposit
                assert _votes() == {**before_votes, credential: "VoteYes"}
                node_consistency.check_tx_on_all_nodes(cluster_obj=cluster, tx_raw_output=parent)
                dbsync_utils.check_tx(cluster_obj=cluster, tx_raw_output=parent)

        _retire()
        assert not _drep_state()
        assert _votes() == before_votes

    @allure.link(helpers.get_vcs_link())
    @pytest.mark.dbsync
    @pytest.mark.parametrize("replace_vote", (False, True), ids=("child_vote", "parent_replaces"))
    def test_ordered_proposals_and_votes(
        self,
        cluster: clusterlib.ClusterLib,
        governance_payers: list[clusterlib.AddressRecord],
        proposal_return_account: clusterlib.AddressRecord,
        registered_drep: governance_utils.DRepRegistration,
        replace_vote: bool,
    ):
        """Resolve child proposal IDs and apply votes in order, exactly once.

        Create one information action in each of two signed children. The
        second child votes on the first action, and the parent votes on the
        second. Reject the reverse child order. Confirm that proposal IDs use
        the originating child and index zero, optionally replacing the first
        vote in the parent. A new wrapper cannot replay those proposals or votes.
        """
        name = common.get_test_id(cluster)
        first, second, sponsor, other_sponsor = governance_payers
        first_in, second_in, sponsor_in, other_in = [
            cluster.g_query.get_utxo_with_highest_amount(owner.address)
            for owner in governance_payers
        ]
        deposit = cluster.g_query.get_gov_action_deposit()
        anchor = governance_utils.get_default_anchor_data()
        proposals = [
            cluster.g_governance.action.create_info(
                action_name=f"{name}_{ix}",
                deposit_amt=deposit,
                anchor_url=anchor.url,
                anchor_data_hash=anchor.hash,
                deposit_return_stake_vkey_file=proposal_return_account.vkey_file,
            )
            for ix in range(2)
        ]
        first_child = sub_tx_utils.build_child(
            cluster=cluster,
            name=f"{name}_first",
            txins=[first_in],
            txouts=[clusterlib.TxOut(address=first.address, amount=first_in.amount - deposit)],
            signing_keys=[first.skey_file],
            tx_files=clusterlib.TxFiles(proposal_files=[proposals[0].action_file]),
        )
        drep = registered_drep.key_pair
        child_vote = cluster.g_governance.vote.create_drep(
            vote_name=f"{name}_child",
            action_txid=first_child.txid,
            action_ix=0,
            vote=clusterlib.Votes.YES,
            drep_vkey_file=drep.vkey_file,
        )
        second_child = sub_tx_utils.build_child(
            cluster=cluster,
            name=f"{name}_second",
            txins=[second_in],
            txouts=[clusterlib.TxOut(address=second.address, amount=second_in.amount - deposit)],
            signing_keys=[second.skey_file, drep.skey_file],
            tx_files=clusterlib.TxFiles(
                proposal_files=[proposals[1].action_file], vote_files=[child_vote.vote_file]
            ),
        )
        parent_votes = [
            cluster.g_governance.vote.create_drep(
                vote_name=f"{name}_parent_second",
                action_txid=second_child.txid,
                action_ix=0,
                vote=clusterlib.Votes.YES,
                drep_vkey_file=drep.vkey_file,
            ).vote_file
        ]
        if replace_vote:
            parent_votes.append(
                cluster.g_governance.vote.create_drep(
                    vote_name=f"{name}_parent_first",
                    action_txid=first_child.txid,
                    action_ix=0,
                    vote=clusterlib.Votes.NO,
                    drep_vkey_file=drep.vkey_file,
                ).vote_file
            )

        def _parent(
            variant: str,
            payer: clusterlib.AddressRecord,
            txin: clusterlib.UTXOData,
            children: list[sub_tx_utils.SignedChild],
        ) -> tuple[clusterlib.TxRawOutput, pl.Path]:
            return sub_tx_utils.build_parent(
                cluster=cluster,
                name=f"{name}_{variant}",
                sponsor=payer,
                txins=[txin],
                txouts=[clusterlib.TxOut(address=payer.address, amount=txin.amount - 500_000)],
                children=children,
                signing_keys=[payer.skey_file, drep.skey_file],
                tx_files=clusterlib.TxFiles(vote_files=parent_votes),
            )

        children = [first_child, second_child]
        proposal_ids = [child.txid for child in children]

        def _proposal_state() -> list[dict[str, tp.Any]]:
            # `query proposals` can omit proposals not yet eligible for ratification.
            state = cluster.g_query.get_gov_state()
            return [
                governance_utils.lookup_proposal(gov_state=state, action_txid=p, action_ix=0)
                for p in proposal_ids
            ]

        assert not any(_proposal_state())
        reverse, reverse_signed = _parent("reverse", sponsor, sponsor_in, children[::-1])
        account_utils.reject_payment(
            cluster,
            reverse,
            reverse_signed,
            errors=("GovActionsDoNotExist",),
            accounts=(),
            children=tuple(children),
        )
        assert not any(_proposal_state())

        valid, valid_signed = _parent("valid", sponsor, sponsor_in, children)
        account_utils.submit_payment(cluster, valid, valid_signed, children=tuple(children))
        observed = _proposal_state()
        votes = ["VoteNo" if replace_vote else "VoteYes", "VoteYes"]
        for txid, record, vote in zip(proposal_ids, observed, votes, strict=True):
            assert record, f"Missing proposal {txid}#0"
            assert record["actionId"] == {"txId": txid, "govActionIx": 0}
            assert record["proposalProcedure"]["deposit"] == deposit
            assert record["dRepVotes"] == {f"keyHash-{registered_drep.drep_id}": vote}

        # A new sponsor's input is still unspent, but the children cannot be replayed.
        replay, replay_signed = _parent("replay", other_sponsor, other_in, children)
        account_utils.reject_payment(
            cluster,
            replay,
            replay_signed,
            errors=("BadInputsUTxO",),
            accounts=(),
        )
        for child in children:
            sub_tx_utils.check_child_outputs(cluster=cluster, child=child)
        assert cluster.g_query.get_utxo(utxo=[other_in]) == [other_in]
        assert _proposal_state() == observed
        node_consistency.check_tx_on_all_nodes(cluster_obj=cluster, tx_raw_output=valid)
        dbsync_utils.check_tx(cluster_obj=cluster, tx_raw_output=valid)
