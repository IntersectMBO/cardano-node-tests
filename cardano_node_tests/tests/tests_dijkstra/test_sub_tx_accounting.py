"""Batch value conservation, minimum-ADA outputs, and atomic state transitions."""

import dataclasses
import functools
import json
import pathlib as pl
import typing as tp

import allure
import pytest
import pytest_subtests
from cardano_clusterlib import clusterlib

from cardano_node_tests.cluster_management import cluster_management
from cardano_node_tests.tests import addrs_common
from cardano_node_tests.tests import common
from cardano_node_tests.tests import markers
from cardano_node_tests.tests.tests_dijkstra import account_utils
from cardano_node_tests.tests.tests_dijkstra import sub_tx_utils
from cardano_node_tests.utils import clusterlib_utils
from cardano_node_tests.utils import dbsync_utils
from cardano_node_tests.utils import helpers
from cardano_node_tests.utils import node_consistency
from cardano_node_tests.utils.versions import VERSIONS

pytestmark = pytest.mark.skipif(
    VERSIONS.transaction_era < VERSIONS.DIJKSTRA_FIRST,
    reason="Sub-transactions are available only in Dijkstra+ eras",
)


@pytest.fixture
def payment_addrs(
    cluster_manager: cluster_management.ClusterManager,
    cluster: clusterlib.ClusterLib,
) -> list[clusterlib.AddressRecord]:
    """Cache two participants and a sponsor/issuer; fund only the sponsor."""
    if not clusterlib_utils.cli_has("dijkstra sub-transaction"):
        pytest.skip("The CLI does not support sub-transactions")
    return addrs_common.get_payment_addrs(
        name_template=common.get_test_id(cluster),
        cluster_manager=cluster_manager,
        cluster_obj=cluster,
        num=3,
        fund_idx=[2],
        amount=12_000_000,
        min_amount=10_000_000,
        caching_key=helpers.get_current_line_str(),
    )


@pytest.fixture
def cluster_treasury(
    cluster_manager: cluster_management.ClusterManager,
) -> clusterlib.ClusterLib:
    """Serialize treasury donations while exercising child state changes."""
    if not clusterlib_utils.cli_has("dijkstra sub-transaction"):
        pytest.skip("The CLI does not support sub-transactions")
    return cluster_manager.get(lock_resources=[cluster_management.Resources.TREASURY])


@pytest.fixture
def atomicity_addrs(
    cluster_manager: cluster_management.ClusterManager,
    cluster_treasury: clusterlib.ClusterLib,
) -> list[clusterlib.AddressRecord]:
    """Cache participants with enough funding for registration and subsequent batches."""
    return addrs_common.get_payment_addrs(
        name_template=common.get_test_id(cluster_treasury),
        cluster_manager=cluster_manager,
        cluster_obj=cluster_treasury,
        num=5,
        fund_idx=[0, 1, 2, 3],
        # The sponsor must cover a stake deposit, batch fees, and minimum-ADA change.
        amount=6_000_000,
        min_amount=5_000_000,
        caching_key=helpers.get_current_line_str(),
    )


@pytest.fixture
def stake_address(
    cluster_manager: cluster_management.ClusterManager,
    cluster_treasury: clusterlib.ClusterLib,
) -> clusterlib.AddressRecord:
    """Cache an independent stake credential used by the early child."""
    cache: cluster_management.FixtureCache[clusterlib.AddressRecord | None]
    with cluster_manager.cache_fixture() as cache:
        if cache.value is None:
            cache.value = cluster_treasury.g_stake_address.gen_stake_addr_and_keys(
                name=f"{common.get_test_id(cluster_treasury)}_stake"
            )
        return cache.value


@pytest.fixture
def registered_account(
    cluster_treasury: clusterlib.ClusterLib,
    atomicity_addrs: list[clusterlib.AddressRecord],
    stake_address: clusterlib.AddressRecord,
) -> tp.Generator[clusterlib.AddressRecord]:
    """Register a test-owned account, then drain it and refund its recorded deposit."""
    cluster = cluster_treasury
    sponsor = atomicity_addrs[2]
    name = f"{common.get_test_id(cluster)}_account"
    assert not cluster.g_query.get_stake_addr_info(stake_address.address)
    deposit_lovelace = cluster.g_query.get_address_deposit()
    register = cluster.g_stake_address.gen_stake_addr_registration_cert(
        addr_name=name,
        stake_vkey_file=stake_address.vkey_file,
        deposit_amt=deposit_lovelace,
    )
    cluster.g_transaction.send_tx(
        src_address=sponsor.address,
        tx_name=f"{name}_register",
        tx_files=clusterlib.TxFiles(
            certificate_files=[register],
            signing_key_files=[sponsor.skey_file, stake_address.skey_file],
        ),
        deposit=deposit_lovelace,
    )
    try:
        yield stake_address
    finally:
        account = cluster.g_query.get_stake_addr_info(stake_address.address)
        if account:
            deregister = cluster.g_stake_address.gen_stake_addr_deregistration_cert(
                addr_name=f"{name}_cleanup",
                stake_vkey_file=stake_address.vkey_file,
                deposit_amt=account.registration_deposit,
            )
            cluster.g_transaction.send_tx(
                src_address=sponsor.address,
                tx_name=f"{name}_cleanup",
                txins=cluster.g_query.get_utxo(address=sponsor.address),
                tx_files=clusterlib.TxFiles(
                    certificate_files=[deregister],
                    signing_key_files=[sponsor.skey_file, stake_address.skey_file],
                ),
                withdrawals=[
                    clusterlib.TxOut(
                        address=stake_address.address, amount=account.reward_account_balance
                    )
                ]
                if account.reward_account_balance
                else [],
                deposit=-account.registration_deposit,
            )
            assert not cluster.g_query.get_stake_addr_info(stake_address.address)


class TestSubTransactionConservation:
    """Enforce ADA and native-asset conservation over the complete batch."""

    @allure.link(helpers.get_vcs_link())
    @pytest.mark.testnets
    @pytest.mark.smoke
    @pytest.mark.dbsync
    @pytest.mark.usefixtures("require_direct_deposit")
    def test_withdrawal_funds_child_deposit_and_parent_donation(
        self,
        cluster_treasury: clusterlib.ClusterLib,
        atomicity_addrs: list[clusterlib.AddressRecord],
        registered_account: clusterlib.AddressRecord,
        subtests: pytest_subtests.SubTests,
    ):
        """Count a withdrawal, direct deposit and donation in the same batch balance.

        Use a confirmed account balance to fund a sibling's credit and the
        parent's donation. Reject one lovelace of extra or missing change,
        leaving the children and account unchanged. Confirm the exact balance
        and resulting account credit without changing the signed children.
        """
        cluster = cluster_treasury
        name = common.get_test_id(cluster)
        withdrawer, depositor, sponsor, _, _ = atomicity_addrs
        address = registered_account.address
        credit, donation = 200_000, 100_000
        withdrawal = credit + donation
        fee = 500_000
        account_utils.deposit_to_account(
            cluster, sponsor, name=f"{name}_fund", address=address, amount=withdrawal
        )
        assert account_utils.balance(cluster, address) == withdrawal

        # Leave each child's UTxO value unchanged. The withdrawal covers the other
        # child's deposit and the parent's donation; the sponsor pays the fee.
        withdraw_in, deposit_in, sponsor_in = [
            cluster.g_query.get_utxo_with_highest_amount(owner.address)
            for owner in (withdrawer, depositor, sponsor)
        ]
        withdraw_child = sub_tx_utils.build_child(
            cluster=cluster,
            name=f"{name}_withdraw",
            txins=[withdraw_in],
            txouts=[clusterlib.TxOut(address=withdrawer.address, amount=withdraw_in.amount)],
            withdrawals=[clusterlib.TxOut(address=address, amount=withdrawal)],
            signing_keys=[withdrawer.skey_file, registered_account.skey_file],
        )
        deposit_child = sub_tx_utils.build_child(
            cluster=cluster,
            name=f"{name}_deposit",
            txins=[deposit_in],
            txouts=[clusterlib.TxOut(address=depositor.address, amount=deposit_in.amount)],
            direct_deposits=[clusterlib.TxOut(address=address, amount=credit)],
            signing_keys=[depositor.skey_file],
        )
        children = (withdraw_child, deposit_child)
        clusterlib_utils.wait_for_epoch_interval(
            cluster_obj=cluster, start=5, stop=common.get_epoch_stop_sec_buffer(cluster_obj=cluster)
        )
        treasury = cluster.g_query.get_treasury()
        for label, delta in (("too_much", 1), ("too_little", -1), ("exact", 0)):
            parent = cluster.g_transaction.build_raw_tx(
                src_address=sponsor.address,
                tx_name=f"{name}_{label}",
                txins=[sponsor_in],
                txouts=[
                    clusterlib.TxOut(
                        address=sponsor.address, amount=sponsor_in.amount - fee + delta
                    )
                ],
                sub_transaction_files=[child.signed_file for child in children],
                current_treasury_value=treasury,
                treasury_donation=donation,
                fee=fee,
            )
            signed = cluster.g_transaction.sign_tx(
                tx_body_file=parent.out_file,
                tx_name=f"{name}_{label}_signed",
                signing_key_files=[sponsor.skey_file],
            )
            if delta:
                with subtests.test(change=label):
                    account_utils.reject_payment(
                        cluster,
                        parent,
                        signed,
                        errors=("ValueNotConservedUTxO",),
                        accounts=(address,),
                        children=children,
                    )
            else:
                account_utils.submit_payment(cluster, parent, signed, children=children)
                assert account_utils.balance(cluster, address) == credit
                node_consistency.check_tx_on_all_nodes(cluster_obj=cluster, tx_raw_output=parent)
                dbsync_utils.check_tx(cluster_obj=cluster, tx_raw_output=parent)

    @allure.link(helpers.get_vcs_link())
    @pytest.mark.testnets
    @pytest.mark.smoke
    @pytest.mark.dbsync
    def test_global_value_conservation(
        self,
        cluster: clusterlib.ClusterLib,
        payment_addrs: list[clusterlib.AddressRecord],
        subtests: pytest_subtests.SubTests,
    ):
        """Balance complementary children collectively, rejecting one-unit mismatches.

        Move ADA and a fresh native asset between individually unbalanced,
        independently signed children. Re-sign each one-lovelace or one-token
        mismatch to isolate conservation from authorization. Check unchanged
        owned state on rejection, then confirm the balanced batch and outputs.
        """
        temp_template = common.get_test_id(cluster)
        first, second, sponsor = payment_addrs
        fee_lovelace = 500_000

        # Mint only the five tokens needed by the offers and isolate pre-batch inputs.
        token = clusterlib_utils.new_tokens(
            clusterlib.get_rand_str(8).encode().hex(),
            cluster_obj=cluster,
            temp_template=f"{temp_template}_asset",
            token_mint_addr=sponsor,
            issuer_addr=sponsor,
            amount=5,
        )[0].token
        setup = cluster.g_transaction.send_tx(
            src_address=sponsor.address,
            tx_name=f"{temp_template}_setup",
            txouts=[
                clusterlib.TxOut(address=first.address, amount=3_000_000),
                clusterlib.TxOut(address=first.address, amount=5, coin=token),
                clusterlib.TxOut(address=second.address, amount=3_000_000),
            ],
            tx_files=clusterlib.TxFiles(signing_key_files=[sponsor.skey_file]),
        )
        setup_utxos = cluster.g_query.get_utxo(tx_raw_output=setup)
        first_inputs = clusterlib.filter_utxos(setup_utxos, address=first.address)
        second_inputs = clusterlib.filter_utxos(setup_utxos, address=second.address)
        sponsor_inputs = clusterlib.filter_utxos(setup_utxos, address=sponsor.address)
        sponsor_lovelace = clusterlib.calculate_utxos_balance(sponsor_inputs)
        before = cluster.g_query.get_utxo(address=[a.address for a in payment_addrs])
        first_child = sub_tx_utils.build_child(
            cluster=cluster,
            name=f"{temp_template}_first",
            txins=first_inputs,
            txouts=[clusterlib.TxOut(address=first.address, amount=2_000_000)],
            signing_keys=[first.skey_file],
        )

        # File-only parent assembly cannot repair a deliberately unbalanced child.
        for name, delta_lovelace, delta_token in (
            ("extra_lovelace", 1, 0),
            ("missing_lovelace", -1, 0),
            ("extra_token", 0, 1),
            ("missing_token", 0, -1),
            ("balanced", 0, 0),
        ):
            second_child = sub_tx_utils.build_child(
                cluster=cluster,
                name=f"{temp_template}_{name}_second",
                txins=second_inputs,
                txouts=[
                    clusterlib.TxOut(address=second.address, amount=4_000_000 + delta_lovelace),
                    clusterlib.TxOut(address=second.address, amount=5 + delta_token, coin=token),
                ],
                signing_keys=[second.skey_file],
            )
            output, signed = sub_tx_utils.build_parent(
                cluster=cluster,
                name=f"{temp_template}_{name}",
                sponsor=sponsor,
                txins=sponsor_inputs,
                txouts=[
                    clusterlib.TxOut(
                        address=sponsor.address, amount=sponsor_lovelace - fee_lovelace
                    )
                ],
                children=[first_child, second_child],
                fee_lovelace=fee_lovelace,
            )
            if name != "balanced":
                with subtests.test(mismatch=name):
                    with pytest.raises(clusterlib.CLIError) as excinfo:
                        cluster.g_transaction.submit_tx_bare(tx_file=signed)
                    exc_value = str(excinfo.value)
                    with common.allow_unstable_error_messages():
                        assert "ValueNotConservedUTxO" in exc_value, exc_value

                assert (
                    cluster.g_query.get_utxo(address=[a.address for a in payment_addrs]) == before
                )
                assert not cluster.g_query.get_utxo(tx_raw_output=output)
                assert not cluster.g_query.get_utxo(
                    txin=[f"{first_child.txid}#0", f"{second_child.txid}#0"]
                )
                continue

            # Each child is unbalanced alone, but their aggregate ADA/assets balance exactly.
            cluster.g_transaction.submit_tx(tx_file=signed, txins=sponsor_inputs)
            assert not cluster.g_query.get_utxo(
                utxo=[*first_inputs, *second_inputs, *sponsor_inputs]
            )
            for child in (first_child, second_child):
                sub_tx_utils.check_child_outputs(cluster=cluster, child=child)
            assert [
                (u.address, u.amount) for u in cluster.g_query.get_utxo(tx_raw_output=output)
            ] == [(sponsor.address, sponsor_lovelace - fee_lovelace)]
            node_consistency.check_tx_on_all_nodes(cluster_obj=cluster, tx_raw_output=output)
            dbsync_utils.check_tx(cluster_obj=cluster, tx_raw_output=output)

    @allure.link(helpers.get_vcs_link())
    @pytest.mark.testnets
    @pytest.mark.smoke
    @pytest.mark.dbsync
    def test_batch_mint_and_burn(
        self,
        cluster: clusterlib.ClusterLib,
        payment_addrs: list[clusterlib.AddressRecord],
        subtests: pytest_subtests.SubTests,
    ):
        """Net opposite mint and burn quantities across independently authorized children.

        Fund the burner with three pre-existing tokens. One child mints two
        and pays out one; the other burns two but pays out two. Neither child
        balances on its own. Reject burning one or three with the same outputs,
        checking that all inputs remain unspent and no outputs appear. Confirm
        the zero-net-mint batch and check the exact distribution.
        """
        temp_template = common.get_test_id(cluster)
        minter, burner, sponsor = payment_addrs
        payment_lovelace = 2_000_000
        fee_lovelace = 500_000

        # Either participant can authorize the policy with their own spending key.
        policy = cluster.g_transaction.build_multisig_script(
            script_name=temp_template,
            script_type_arg=clusterlib.MultiSigTypeArgs.ANY,
            payment_vkey_files=[minter.vkey_file, burner.vkey_file],
        )
        policy_id = cluster.g_transaction.get_policyid(script_file=policy)
        asset = f"{policy_id}.{clusterlib.get_rand_str(8).encode().hex()}"
        initial_tokens = clusterlib.TxOut(address=burner.address, amount=3, coin=asset)
        setup = cluster.g_transaction.send_tx(
            src_address=sponsor.address,
            tx_name=f"{temp_template}_setup",
            txouts=[
                clusterlib.TxOut(address=minter.address, amount=payment_lovelace),
                clusterlib.TxOut(address=burner.address, amount=payment_lovelace),
                initial_tokens,
            ],
            mint=[clusterlib.Mint(txouts=[initial_tokens], script_file=policy)],
            tx_files=clusterlib.TxFiles(signing_key_files=[sponsor.skey_file, burner.skey_file]),
        )
        setup_utxos = cluster.g_query.get_utxo(tx_raw_output=setup)
        minter_inputs = clusterlib.filter_utxos(setup_utxos, address=minter.address)
        burner_inputs = clusterlib.filter_utxos(setup_utxos, address=burner.address)
        sponsor_inputs = clusterlib.filter_utxos(setup_utxos, address=sponsor.address)
        assert clusterlib.calculate_utxos_balance(burner_inputs, coin=asset) == 3
        assert all(u.coin == clusterlib.DEFAULT_COIN for u in minter_inputs)
        sponsor_change_lovelace = clusterlib.calculate_utxos_balance(sponsor_inputs) - fee_lovelace
        addresses = [a.address for a in payment_addrs]
        before = cluster.g_query.get_utxo(address=addresses)

        # The mint child leaves one token for the burn child to account for in its output.
        minter_token = clusterlib.TxOut(address=minter.address, amount=1, coin=asset)
        mint_child = sub_tx_utils.build_child(
            cluster=cluster,
            name=f"{temp_template}_mint",
            txins=minter_inputs,
            txouts=[
                clusterlib.TxOut(address=minter.address, amount=payment_lovelace),
                minter_token,
            ],
            signing_keys=[minter.skey_file],
            mint=[
                clusterlib.Mint(
                    txouts=[dataclasses.replace(minter_token, amount=2)], script_file=policy
                )
            ],
        )
        burner_tokens = clusterlib.TxOut(address=burner.address, amount=2, coin=asset)
        for burn_count in (1, 3, 2):
            # Re-sign each burn amount with the same inputs and outputs.
            name = f"{temp_template}_burn_{burn_count}"
            burn_child = sub_tx_utils.build_child(
                cluster=cluster,
                name=f"{name}_child",
                txins=burner_inputs,
                txouts=[
                    clusterlib.TxOut(address=burner.address, amount=payment_lovelace),
                    burner_tokens,
                ],
                signing_keys=[burner.skey_file],
                mint=[
                    clusterlib.Mint(
                        txouts=[dataclasses.replace(burner_tokens, amount=-burn_count)],
                        script_file=policy,
                    )
                ],
            )
            children = [mint_child, burn_child]
            output, signed = sub_tx_utils.build_parent(
                cluster=cluster,
                name=f"{name}_parent",
                sponsor=sponsor,
                txins=sponsor_inputs,
                txouts=[clusterlib.TxOut(address=sponsor.address, amount=sponsor_change_lovelace)],
                children=children,
                fee_lovelace=fee_lovelace,
            )
            if burn_count != 2:
                with subtests.test(burn_count=burn_count):
                    with pytest.raises(clusterlib.CLIError) as excinfo:
                        cluster.g_transaction.submit_tx_bare(tx_file=signed)
                    exc_value = str(excinfo.value)
                    with common.allow_unstable_error_messages():
                        assert "ValueNotConservedUTxO" in exc_value, exc_value

                    assert cluster.g_query.get_utxo(address=addresses) == before
                    assert not cluster.g_query.get_utxo(tx_raw_output=output)
                    assert not cluster.g_query.get_utxo(txin=[f"{c.txid}#0" for c in children])
                continue

            # Opposite quantities net to zero and redistribute the three original tokens.
            cluster.g_transaction.submit_tx(tx_file=signed, txins=sponsor_inputs)
            assert not cluster.g_query.get_utxo(
                utxo=[*minter_inputs, *burner_inputs, *sponsor_inputs]
            )
            for child in children:
                sub_tx_utils.check_child_outputs(cluster=cluster, child=child)
            assert [
                (u.address, u.amount, u.coin)
                for u in cluster.g_query.get_utxo(tx_raw_output=output)
            ] == [(sponsor.address, sponsor_change_lovelace, clusterlib.DEFAULT_COIN)]
            node_consistency.check_tx_on_all_nodes(cluster_obj=cluster, tx_raw_output=output)
            dbsync_utils.check_tx(cluster_obj=cluster, tx_raw_output=output)


class TestSubTransactionAtomicity:
    """Reject a complete batch without committing earlier component effects."""

    @allure.link(helpers.get_vcs_link())
    @pytest.mark.testnets
    @pytest.mark.smoke
    @pytest.mark.dbsync
    def test_phase_one_atomic_rejection(
        self,
        cluster_treasury: clusterlib.ClusterLib,
        atomicity_addrs: list[clusterlib.AddressRecord],
        stake_address: clusterlib.AddressRecord,
        subtests: pytest_subtests.SubTests,
    ):
        """Discard a child payment, registration and donation on phase-one failure.

        Omit a required key witness in either child position or the parent.
        Separately, put a fully authorized output one lovelace below its
        minimum in either child position or the parent while preserving batch balance.
        Check owned inputs (including separate collateral), absent outputs and
        an unregistered stake credential after each rejection. Then confirm the
        fully authorized batch with exact-minimum outputs and refund the deposit.
        """
        cluster = cluster_treasury
        temp_template = common.get_test_id(cluster)
        first, second, sponsor, collateral, recipient = atomicity_addrs
        inputs = [cluster.g_query.get_utxo(address=a.address) for a in atomicity_addrs[:4]]
        balances_lovelace = [clusterlib.calculate_utxos_balance(ins) for ins in inputs]
        deposit_lovelace = cluster.g_query.get_address_deposit()
        donation_lovelace = 100_000
        fee_lovelace = 500_000
        assert not cluster.g_query.get_stake_addr_info(stake_address.address)
        cert = cluster.g_stake_address.gen_stake_addr_registration_cert(
            addr_name=f"{temp_template}_register",
            stake_vkey_file=stake_address.vkey_file,
            deposit_amt=deposit_lovelace,
        )
        before = cluster.g_query.get_utxo(address=[a.address for a in atomicity_addrs])

        # A valid early child requests several effects, not just a UTxO transfer.
        state_child = sub_tx_utils.build_child(
            cluster=cluster,
            name=f"{temp_template}_state_child",
            txins=inputs[0],
            txouts=[
                clusterlib.TxOut(
                    address=recipient.address,
                    amount=balances_lovelace[0] - deposit_lovelace - donation_lovelace,
                )
            ],
            signing_keys=[first.skey_file, stake_address.skey_file],
            tx_files=clusterlib.TxFiles(certificate_files=[cert]),
            treasury_donation=donation_lovelace,
        )
        # Move the missing lovelace to change so only the minimum-output rule is violated.
        recipient_output = clusterlib.TxOut(address=recipient.address, amount=2_000_000)
        minimum_lovelace = cluster.g_transaction.calculate_min_req_utxo(
            txouts=[recipient_output]
        ).value
        children_by_fault = {}
        for fault, amount_lovelace, keys in (
            ("valid", minimum_lovelace, [second.skey_file]),
            ("missing_witness", minimum_lovelace, []),
            ("small_output", minimum_lovelace - 1, [second.skey_file]),
        ):
            children_by_fault[fault] = sub_tx_utils.build_child(
                cluster=cluster,
                name=f"{temp_template}_{fault}_child",
                txins=inputs[1],
                txouts=[
                    dataclasses.replace(recipient_output, amount=amount_lovelace),
                    clusterlib.TxOut(
                        address=second.address, amount=balances_lovelace[1] - amount_lovelace
                    ),
                ],
                signing_keys=keys,
            )

        valid_child = children_by_fault["valid"]
        missing_child = children_by_fault["missing_witness"]
        small_child = children_by_fault["small_output"]
        for name, children in (
            ("first_child_witness", [missing_child, state_child]),
            ("last_child_witness", [state_child, missing_child]),
            ("parent_witness", [state_child, valid_child]),
            ("first_child_output", [small_child, state_child]),
            ("last_child_output", [state_child, small_child]),
            ("parent_output", [state_child, valid_child]),
            ("authorized", [state_child, valid_child]),
        ):
            amount_lovelace = minimum_lovelace - int(name == "parent_output")
            parent_outputs = [
                dataclasses.replace(recipient_output, amount=amount_lovelace),
                clusterlib.TxOut(
                    address=sponsor.address,
                    amount=balances_lovelace[2] - fee_lovelace - amount_lovelace,
                ),
            ]

            # Separate collateral proves a phase-one failure cannot charge it either.
            output, signed = sub_tx_utils.build_parent(
                cluster=cluster,
                name=f"{temp_template}_{name}",
                sponsor=sponsor,
                txins=inputs[2],
                txouts=parent_outputs,
                children=children,
                collateral_inputs=inputs[3],
                fee_lovelace=fee_lovelace,
                signing_keys=[collateral.skey_file]
                if name == "parent_witness"
                else [sponsor.skey_file, collateral.skey_file],
            )
            if name != "authorized":
                expected_error = (
                    "OutputTooSmallUTxO"
                    if name.endswith("_output")
                    else "MissingVKeyWitnessesUTXOW"
                )
                with subtests.test(failure=name):
                    with pytest.raises(clusterlib.CLIError) as excinfo:
                        cluster.g_transaction.submit_tx_bare(tx_file=signed)
                    exc_value = str(excinfo.value)
                    with common.allow_unstable_error_messages():
                        assert expected_error in exc_value, exc_value

                assert (
                    cluster.g_query.get_utxo(address=[a.address for a in atomicity_addrs]) == before
                )
                assert not cluster.g_query.get_stake_addr_info(stake_address.address)
                assert not cluster.g_query.get_utxo(tx_raw_output=output)
                assert not cluster.g_query.get_utxo(
                    txin=[f"{c.txid}#{ix}" for c in children for ix in range(c.output.txouts_count)]
                )
                continue

            # Successful control establishes that deposit and donation are correctly funded.
            cluster.g_transaction.submit_tx(tx_file=signed, txins=inputs[2])
            try:
                registered = cluster.g_query.get_stake_addr_info(stake_address.address)
                assert registered.registration_deposit == deposit_lovelace
                for child in children:
                    sub_tx_utils.check_child_outputs(cluster=cluster, child=child)
                assert not cluster.g_query.get_utxo(utxo=[*inputs[0], *inputs[1], *inputs[2]])
                assert cluster.g_query.get_utxo(utxo=inputs[3]) == inputs[3]
                assert sorted(
                    (u.address, u.amount) for u in cluster.g_query.get_utxo(tx_raw_output=output)
                ) == sorted((t.address, t.amount) for t in parent_outputs)
                node_consistency.check_tx_on_all_nodes(cluster_obj=cluster, tx_raw_output=output)
                dbsync_utils.check_tx(cluster_obj=cluster, tx_raw_output=output)
            finally:
                # Refund the recorded deposit rather than assume the current parameter value.
                registered = cluster.g_query.get_stake_addr_info(stake_address.address)
                if registered:
                    dereg = cluster.g_stake_address.gen_stake_addr_deregistration_cert(
                        addr_name=f"{temp_template}_cleanup",
                        stake_vkey_file=stake_address.vkey_file,
                        deposit_amt=registered.registration_deposit,
                    )
                    cluster.g_transaction.send_tx(
                        src_address=sponsor.address,
                        tx_name=f"{temp_template}_cleanup",
                        tx_files=clusterlib.TxFiles(
                            certificate_files=[dereg],
                            signing_key_files=[sponsor.skey_file, stake_address.skey_file],
                        ),
                        deposit=-registered.registration_deposit,
                    )
                    assert not cluster.g_query.get_stake_addr_info(stake_address.address)


class TestSubTransactionCertificates:
    """Thread registration state and deposit refunds through ordered components."""

    @allure.link(helpers.get_vcs_link())
    @pytest.mark.testnets
    @pytest.mark.smoke
    @pytest.mark.dbsync
    @pytest.mark.parametrize("refund_level", ("sibling", "parent"))
    def test_ordered_registration_refund(
        self,
        cluster_treasury: clusterlib.ClusterLib,
        atomicity_addrs: list[clusterlib.AddressRecord],
        stake_address: clusterlib.AddressRecord,
        refund_level: str,
        subtests: pytest_subtests.SubTests,
    ):
        """Register before deregistering across children or child-to-parent processing.

        Reject reversed siblings and a duplicate deregistration without effects.
        Then register in one child and refund the exact same declared deposit
        in a later sibling or parent. Check exact outputs, no lasting stake
        registration, and preservation of unused inputs and collateral.
        """
        cluster = cluster_treasury
        temp_template = common.get_test_id(cluster)
        first, second, sponsor, _, _ = atomicity_addrs
        inputs = [cluster.g_query.get_utxo(address=a.address) for a in atomicity_addrs[:4]]
        balances_lovelace = [clusterlib.calculate_utxos_balance(ins) for ins in inputs]
        deposit_lovelace = cluster.g_query.get_address_deposit()
        assert not cluster.g_query.get_stake_addr_info(stake_address.address)

        # Both certificates commit to the same deposit, paid only once in this batch.
        register = cluster.g_stake_address.gen_stake_addr_registration_cert(
            addr_name=f"{temp_template}_register",
            stake_vkey_file=stake_address.vkey_file,
            deposit_amt=deposit_lovelace,
        )
        deregister = cluster.g_stake_address.gen_stake_addr_deregistration_cert(
            addr_name=f"{temp_template}_deregister",
            stake_vkey_file=stake_address.vkey_file,
            deposit_amt=deposit_lovelace,
        )
        registering_child = sub_tx_utils.build_child(
            cluster=cluster,
            name=f"{temp_template}_registering",
            txins=inputs[0],
            txouts=[
                clusterlib.TxOut(
                    address=first.address, amount=balances_lovelace[0] - deposit_lovelace
                )
            ],
            tx_files=clusterlib.TxFiles(certificate_files=[register]),
            signing_keys=[first.skey_file, stake_address.skey_file],
        )
        refunding_child = sub_tx_utils.build_child(
            cluster=cluster,
            name=f"{temp_template}_refunding",
            txins=inputs[1],
            txouts=[
                clusterlib.TxOut(
                    address=second.address, amount=balances_lovelace[1] + deposit_lovelace
                )
            ],
            tx_files=clusterlib.TxFiles(certificate_files=[deregister]),
            signing_keys=[second.skey_file, stake_address.skey_file],
        )
        before = cluster.g_query.get_utxo(address=[a.address for a in atomicity_addrs])

        for scenario in ("reversed", "double_deregistration", "authorized"):
            children = [registering_child, refunding_child]
            if scenario == "reversed":
                children.reverse()
            parent_refund = scenario == "double_deregistration" or (
                scenario == "authorized" and refund_level == "parent"
            )
            if scenario == "authorized" and refund_level == "parent":
                children = [registering_child]
            parent_lovelace = balances_lovelace[2] - 500_000
            if parent_refund:
                parent_lovelace += deposit_lovelace
            output, signed = sub_tx_utils.build_parent(
                cluster=cluster,
                name=f"{temp_template}_{scenario}",
                sponsor=sponsor,
                txins=inputs[2],
                txouts=[clusterlib.TxOut(address=sponsor.address, amount=parent_lovelace)],
                tx_files=clusterlib.TxFiles(
                    certificate_files=[deregister] if parent_refund else []
                ),
                signing_keys=[sponsor.skey_file, stake_address.skey_file],
                children=children,
            )
            if scenario != "authorized":
                with subtests.test(scenario=scenario):
                    with pytest.raises(clusterlib.CLIError) as excinfo:
                        cluster.g_transaction.submit_tx_bare(tx_file=signed)
                    exc_value = str(excinfo.value)
                    with common.allow_unstable_error_messages():
                        assert "StakeKeyNotRegisteredDELEG" in exc_value, exc_value

                assert (
                    cluster.g_query.get_utxo(address=[a.address for a in atomicity_addrs]) == before
                )
                assert not cluster.g_query.get_stake_addr_info(stake_address.address)
                assert not cluster.g_query.get_utxo(tx_raw_output=output)
                assert not cluster.g_query.get_utxo(txin=[f"{c.txid}#0" for c in children])
                continue

            # Children run in order and before the parent, including deposit/refund accounting.
            cluster.g_transaction.submit_tx(tx_file=signed, txins=inputs[2])
            assert not cluster.g_query.get_stake_addr_info(stake_address.address)
            assert not cluster.g_query.get_utxo(utxo=[*inputs[0], *inputs[2]])
            if refund_level == "sibling":
                assert not cluster.g_query.get_utxo(utxo=inputs[1])
            else:
                assert cluster.g_query.get_utxo(utxo=inputs[1]) == inputs[1]
            assert cluster.g_query.get_utxo(utxo=inputs[3]) == inputs[3]
            for child in children:
                sub_tx_utils.check_child_outputs(cluster=cluster, child=child)
            assert [
                (u.address, u.amount) for u in cluster.g_query.get_utxo(tx_raw_output=output)
            ] == [(sponsor.address, parent_lovelace)]
            node_consistency.check_tx_on_all_nodes(cluster_obj=cluster, tx_raw_output=output)
            dbsync_utils.check_tx(cluster_obj=cluster, tx_raw_output=output)


class TestSubTransactionAccounts:
    """Account operations must respect original reward balances across the batch."""

    @allure.link(helpers.get_vcs_link())
    @markers.SKIPIF_ON_TESTNET
    @pytest.mark.usefixtures("require_sub_cli")
    @pytest.mark.smoke
    @pytest.mark.dbsync
    @pytest.mark.parametrize(
        "delegate_first", (True, False), ids=("delegate_first", "withdraw_first")
    )
    def test_delegation_and_withdrawal_order(
        self,
        cluster_use_pool: tuple[clusterlib.ClusterLib, str],
        cluster_manager: cluster_management.ClusterManager,
        request: pytest.FixtureRequest,
        delegate_first: bool,
    ):
        """Check that the original account balance bounds withdrawal in both orders.

        Fund an undelegated account with a direct deposit, delegate it in one
        child and withdraw in another. Reject an excess withdrawal and preserve
        the undelegated state. Confirm exact withdrawal and delegation in
        either order under the normal Dijkstra rules.
        """
        cluster, pool = cluster_use_pool
        name = common.get_test_id(cluster)
        account_utils.require_cli_flag("--direct-deposit")
        delegator, withdrawer, sponsor = addrs_common.get_payment_addrs(
            name_template=name,
            cluster_manager=cluster_manager,
            cluster_obj=cluster,
            num=3,
            amount=8_000_000,
            min_amount=5_000_000,
            caching_key=helpers.get_current_line_str(),
        )
        account = account_utils.register_key_account(cluster, sponsor, f"{name}_account")
        deposit = cluster.g_query.get_stake_addr_info(account.address).registration_deposit
        request.addfinalizer(
            functools.partial(
                clusterlib_utils.deregister_stake_address,
                cluster_obj=cluster,
                pool_user=clusterlib.PoolUser(payment=sponsor, stake=account),
                name_template=f"{name}_cleanup",
                deposit_amt=deposit,
            )
        )
        balance = 300_000
        account_utils.deposit_to_account(
            cluster, sponsor, name=f"{name}_seed_balance", address=account.address, amount=balance
        )
        before = cluster.g_query.get_stake_addr_info(account.address)
        assert before.reward_account_balance == balance and not before.delegation
        cold = cluster_manager.cache.addrs_data[pool]["cold_key_pair"]
        pool_id = cluster.g_stake_pool.get_stake_pool_id(cold_vkey_file=cold.vkey_file)
        certificate = cluster.g_stake_address.gen_stake_addr_delegation_cert(
            addr_name=f"{name}_delegate",
            stake_vkey_file=account.vkey_file,
            cold_vkey_file=cold.vkey_file,
        )
        delegate_in, withdraw_in, sponsor_in = [
            cluster.g_query.get_utxo_with_highest_amount(a.address)
            for a in (delegator, withdrawer, sponsor)
        ]
        delegation = account_utils.build_child_payment(
            cluster,
            name=f"{name}_delegation",
            payer=delegator,
            txin=delegate_in,
            certificates=(certificate,),
            signing_keys=(account.skey_file,),
        )
        for variant, amount in (("excess", balance + 1), ("exact", balance)):
            withdrawal = account_utils.build_child_payment(
                cluster,
                name=f"{name}_{variant}_withdrawal",
                payer=withdrawer,
                txin=withdraw_in,
                withdrawals={account.address: amount},
                signing_keys=(account.skey_file,),
            )
            children = (delegation, withdrawal) if delegate_first else (withdrawal, delegation)
            parent, signed = account_utils.build_payment(
                cluster, name=f"{name}_{variant}", payer=sponsor, txin=sponsor_in, children=children
            )
            if variant == "excess":
                account_utils.reject_payment(
                    cluster,
                    parent,
                    signed,
                    errors=("WithdrawalAmountsExceedingOriginalBalance",),
                    accounts=(account.address,),
                    children=children,
                )
            else:
                account_utils.submit_payment(cluster, parent, signed, children=children)
                after = cluster.g_query.get_stake_addr_info(account.address)
                assert after.delegation == pool_id
                assert after.reward_account_balance == 0
                assert after.registration_deposit == deposit
                node_consistency.check_tx_on_all_nodes(cluster_obj=cluster, tx_raw_output=parent)
                dbsync_utils.check_tx(cluster_obj=cluster, tx_raw_output=parent)

    @allure.link(helpers.get_vcs_link())
    @pytest.mark.testnets
    @pytest.mark.smoke
    @pytest.mark.dbsync
    @pytest.mark.usefixtures("require_direct_deposit")
    def test_original_balance_withdrawals(
        self,
        cluster_treasury: clusterlib.ClusterLib,
        atomicity_addrs: list[clusterlib.AddressRecord],
        registered_account: clusterlib.AddressRecord,
        subtests: pytest_subtests.SubTests,
    ):
        """Bound aggregate withdrawals by the original balance, not earlier deposits.

        Fund a registered, nondelegated account through a confirmed direct
        deposit. Reject individual and aggregate over-withdrawals, including a
        withdrawal covered only by an earlier same-batch deposit. Split an exact
        original-balance withdrawal across two children while depositing again;
        verify exact outputs, the residual account balance, and no failed effects.
        """
        cluster = cluster_treasury
        temp_template = common.get_test_id(cluster)
        first, second, sponsor, _, _ = atomicity_addrs
        account_address = registered_account.address
        assert cluster.g_query.get_stake_addr_info(account_address).reward_account_balance == 0

        # Establish a real pre-batch reward balance without waiting for pool rewards.
        first_inputs = cluster.g_query.get_utxo(address=first.address)
        sponsor_inputs = cluster.g_query.get_utxo(address=sponsor.address)
        funded_child = sub_tx_utils.build_child(
            cluster=cluster,
            name=f"{temp_template}_initial_deposit",
            txins=first_inputs,
            txouts=[
                clusterlib.TxOut(
                    address=first.address,
                    amount=clusterlib.calculate_utxos_balance(first_inputs) - 1_000_000,
                )
            ],
            direct_deposits=[clusterlib.TxOut(address=account_address, amount=1_000_000)],
            signing_keys=[first.skey_file],
        )
        setup, setup_signed = sub_tx_utils.build_parent(
            cluster=cluster,
            name=f"{temp_template}_fund_account",
            sponsor=sponsor,
            txins=sponsor_inputs,
            txouts=[
                clusterlib.TxOut(
                    address=sponsor.address,
                    amount=clusterlib.calculate_utxos_balance(sponsor_inputs) - 500_000,
                )
            ],
            children=[funded_child],
        )
        cluster.g_transaction.submit_tx(tx_file=setup_signed, txins=sponsor_inputs)
        sub_tx_utils.check_child_outputs(cluster=cluster, child=funded_child)
        assert (
            cluster.g_query.get_stake_addr_info(account_address).reward_account_balance == 1_000_000
        )
        dbsync_utils.check_tx(cluster_obj=cluster, tx_raw_output=setup)
        inputs = [cluster.g_query.get_utxo(address=a.address) for a in atomicity_addrs[:3]]
        balances_lovelace = [clusterlib.calculate_utxos_balance(ins) for ins in inputs]
        before = cluster.g_query.get_utxo(address=[a.address for a in atomicity_addrs])

        for name, first_withdrawal_lovelace, second_withdrawal_lovelace, deposit_lovelace in (
            ("individual_excess", 0, 1_000_001, 0),
            ("aggregate_excess", 500_001, 500_001, 0),
            ("earlier_deposit", 0, 1_500_000, 1_000_000),
            ("split_exact", 200_000, 800_000, 500_000),
        ):
            children = []
            for ix, (owner, withdrawal_lovelace) in enumerate(
                ((first, first_withdrawal_lovelace), (second, second_withdrawal_lovelace))
            ):
                child_deposit_lovelace = deposit_lovelace if ix == 0 else 0
                child = sub_tx_utils.build_child(
                    cluster=cluster,
                    name=f"{temp_template}_{name}_child_{ix}",
                    txins=inputs[ix],
                    txouts=[
                        clusterlib.TxOut(
                            address=owner.address,
                            amount=balances_lovelace[ix]
                            + withdrawal_lovelace
                            - child_deposit_lovelace,
                        )
                    ],
                    withdrawals=[
                        clusterlib.TxOut(address=account_address, amount=withdrawal_lovelace)
                    ]
                    if withdrawal_lovelace
                    else [],
                    direct_deposits=[
                        clusterlib.TxOut(address=account_address, amount=child_deposit_lovelace)
                    ]
                    if child_deposit_lovelace
                    else [],
                    signing_keys=[owner.skey_file, registered_account.skey_file],
                )
                children.append(child)
            output, signed = sub_tx_utils.build_parent(
                cluster=cluster,
                name=f"{temp_template}_{name}_parent",
                sponsor=sponsor,
                txins=inputs[2],
                txouts=[
                    clusterlib.TxOut(address=sponsor.address, amount=balances_lovelace[2] - 500_000)
                ],
                children=children,
            )
            if name != "split_exact":
                with subtests.test(withdrawals=name):
                    with pytest.raises(clusterlib.CLIError) as excinfo:
                        cluster.g_transaction.submit_tx_bare(tx_file=signed)
                    exc_value = str(excinfo.value)
                    with common.allow_unstable_error_messages():
                        assert "WithdrawalAmountsExceedingOriginalBalance" in exc_value, exc_value

                assert (
                    cluster.g_query.get_utxo(address=[a.address for a in atomicity_addrs]) == before
                )
                assert (
                    cluster.g_query.get_stake_addr_info(account_address).reward_account_balance
                    == 1_000_000
                )
                assert not cluster.g_query.get_utxo(tx_raw_output=output)
                assert not cluster.g_query.get_utxo(txin=[f"{c.txid}#0" for c in children])
                continue

            # Both partial child withdrawals add up to exactly the original one-ADA balance.
            cluster.g_transaction.submit_tx(tx_file=signed, txins=inputs[2])
            assert (
                cluster.g_query.get_stake_addr_info(account_address).reward_account_balance
                == 500_000
            )
            assert not cluster.g_query.get_utxo(utxo=[u for group in inputs for u in group])
            for child in children:
                sub_tx_utils.check_child_outputs(cluster=cluster, child=child)
            assert [u.amount for u in cluster.g_query.get_utxo(tx_raw_output=output)] == [
                balances_lovelace[2] - 500_000
            ]
            node_consistency.check_tx_on_all_nodes(cluster_obj=cluster, tx_raw_output=output)
            dbsync_utils.check_tx(cluster_obj=cluster, tx_raw_output=output)


@pytest.mark.usefixtures("require_sub_cli")
class TestSubTransactionTreasury:
    """Check treasury declarations against original state despite batch donations."""

    @allure.link(helpers.get_vcs_link())
    @pytest.mark.testnets
    @pytest.mark.smoke
    @pytest.mark.dbsync
    def test_treasury_declarations(
        self,
        cluster_treasury: clusterlib.ClusterLib,
        atomicity_addrs: list[clusterlib.AddressRecord],
        subtests: pytest_subtests.SubTests,
    ):
        """Validate original treasury declarations in children and parent.

        Give the early child and parent small donations. Reject incorrect
        declarations in either child or parent, including later declarations
        increased by an earlier child's donation. Preserve test-owned inputs
        and outputs on rejection. Confirm correct original-value declarations
        with exact UTxO donation/fee deductions. No donation accumulator or
        phase-2-invalid effects are inferred from these checks.
        """
        cluster = cluster_treasury
        temp_template = common.get_test_id(cluster)
        first, second, sponsor, _, _ = atomicity_addrs
        inputs = [cluster.g_query.get_utxo(address=a.address) for a in (first, second, sponsor)]
        balances_lovelace = [clusterlib.calculate_utxos_balance(ins) for ins in inputs]
        donation_lovelace = 1_000

        # Avoid an epoch boundary changing the treasury between declaration and submission.
        clusterlib_utils.wait_for_epoch_interval(
            cluster_obj=cluster,
            start=5,
            stop=common.get_epoch_stop_sec_buffer(cluster_obj=cluster),
        )
        treasury_lovelace = cluster.g_query.get_treasury()
        before = cluster.g_query.get_utxo(address=[a.address for a in atomicity_addrs])
        for scenario in (
            "wrong_first",
            "wrong_second",
            "wrong_parent",
            "second_counts_donation",
            "parent_counts_donation",
            "original_value",
        ):
            name = f"{temp_template}_{scenario}"
            child_ids = []
            child_files = []
            child_outputs = []
            for ix, owner in enumerate((first, second)):
                declared_lovelace = treasury_lovelace
                if scenario == ("wrong_first" if ix == 0 else "wrong_second"):
                    declared_lovelace += 1
                if ix == 1 and scenario == "second_counts_donation":
                    declared_lovelace += donation_lovelace
                child_output = cluster.g_sub_transaction.build_raw_tx_bare(
                    out_file=f"{name}_child_{ix}.body",
                    txins=inputs[ix],
                    txouts=[
                        clusterlib.TxOut(
                            address=owner.address,
                            amount=balances_lovelace[ix] - (donation_lovelace if ix == 0 else 0),
                        )
                    ],
                    current_treasury_value=declared_lovelace,
                    treasury_donation=donation_lovelace if ix == 0 else None,
                )
                signed_child = cluster.g_sub_transaction.sign_tx(
                    sub_tx_file=child_output.out_file,
                    tx_name=f"{name}_child_{ix}",
                    signing_key_files=[owner.skey_file],
                )
                child_ids.append(
                    cluster.g_sub_transaction.get_txid(signed_sub_tx_file=signed_child)
                )
                child_files.append(signed_child)
                child_outputs.append(child_output)

            declared_lovelace = treasury_lovelace
            if scenario == "wrong_parent":
                declared_lovelace += 1
            if scenario == "parent_counts_donation":
                declared_lovelace += donation_lovelace
            output = cluster.g_transaction.build_raw_tx(
                src_address=sponsor.address,
                tx_name=f"{name}_parent",
                txins=inputs[2],
                txouts=[
                    clusterlib.TxOut(
                        address=sponsor.address,
                        amount=balances_lovelace[2] - 500_000 - donation_lovelace,
                    )
                ],
                current_treasury_value=declared_lovelace,
                treasury_donation=donation_lovelace,
                sub_transaction_files=child_files,
                fee=500_000,
            )
            signed = cluster.g_transaction.sign_tx(
                tx_body_file=output.out_file,
                tx_name=f"{name}_parent",
                signing_key_files=[sponsor.skey_file],
            )
            parent_cbor = json.loads(signed.read_text())["cborHex"]
            assert all(
                json.loads(child.read_text())["cborHex"] in parent_cbor for child in child_files
            )
            if scenario != "original_value":
                with subtests.test(scenario=scenario):
                    with pytest.raises(clusterlib.CLIError) as excinfo:
                        cluster.g_transaction.submit_tx_bare(tx_file=signed)
                    exc_value = str(excinfo.value)
                    with common.allow_unstable_error_messages():
                        assert "TreasuryValueMismatch" in exc_value, exc_value

                assert (
                    cluster.g_query.get_utxo(address=[a.address for a in atomicity_addrs]) == before
                )
                assert not cluster.g_query.get_utxo(tx_raw_output=output)
                assert not cluster.g_query.get_utxo(txin=[f"{txid}#0" for txid in child_ids])
                continue

            # Donations are deducted once from the encoded payment balance at each level.
            cluster.g_transaction.submit_tx(tx_file=signed, txins=inputs[2])
            assert not cluster.g_query.get_utxo(utxo=[u for group in inputs for u in group])
            for txid, child_output in zip(child_ids, child_outputs, strict=True):
                assert [
                    (u.address, u.amount) for u in cluster.g_query.get_utxo(txin=f"{txid}#0")
                ] == [(t.address, t.amount) for t in child_output.txouts]
            assert [u.amount for u in cluster.g_query.get_utxo(tx_raw_output=output)] == [
                balances_lovelace[2] - output.fee - donation_lovelace
            ]
            node_consistency.check_tx_on_all_nodes(cluster_obj=cluster, tx_raw_output=output)
            dbsync_utils.check_tx(cluster_obj=cluster, tx_raw_output=output)


class TestSubTransactionMinUtxo:
    """Sponsor minimum-ADA outputs without relaxing per-output requirements."""

    @pytest.fixture
    def min_utxo_addrs(
        self,
        cluster_manager: cluster_management.ClusterManager,
        cluster: clusterlib.ClusterLib,
    ) -> list[clusterlib.AddressRecord]:
        """Cache user, sponsor, recipient and issuer; fund the latter three as needed."""
        return addrs_common.get_payment_addrs(
            name_template=common.get_test_id(cluster),
            cluster_manager=cluster_manager,
            cluster_obj=cluster,
            num=4,
            fund_idx=[1, 2, 3],
            caching_key=helpers.get_current_line_str(),
            amount=20_000_000,
            min_amount=18_000_000,
        )

    @allure.link(helpers.get_vcs_link())
    @pytest.mark.testnets
    @pytest.mark.smoke
    @pytest.mark.dbsync
    @pytest.mark.parametrize("output_kind", ("assets", "inline_datum", "reference_script"))
    def test_min_utxo_sponsorship(
        self,
        cluster: clusterlib.ClusterLib,
        min_utxo_addrs: list[clusterlib.AddressRecord],
        output_kind: str,
    ):
        """Sponsor child outputs at their minimum ADA without changing signed terms.

        * Prepare one token-bearing input and two asset-bearing child outputs,
          optionally carrying a large inline datum or native reference script.
        * Calculate each output's minimum ADA using current protocol parameters.
          The child cannot fund both outputs; the sponsor covers the deficit and fee.
        * Build a valid baseline, then reduce one child output by one lovelace and
          add that lovelace to parent change, preserving complete-batch balance.
        * Check node rejection leaves all inputs unspent and creates no outputs,
          despite sufficient ADA elsewhere in the batch.
        * Submit the original signed child and verify exact-minimum outputs,
          attached data/scripts, and the sponsor's exact contribution.
        """
        temp_template = common.get_test_id(cluster)
        user, sponsor, recipient, issuer = min_utxo_addrs
        fee = 500_000

        # Mint two tokens, one for each independently checked child output.
        token = clusterlib_utils.new_tokens(
            clusterlib.get_rand_str(8).encode().hex(),
            cluster_obj=cluster,
            temp_template=f"{temp_template}_asset",
            token_mint_addr=issuer,
            issuer_addr=issuer,
            amount=2,
        )[0].token

        # Size the actual output contents, not an estimate based only on asset count.
        output_template = clusterlib.TxOut(address=user.address, amount=2_000_000)
        datum = {"bytes": "ab" * 512}
        script = {
            "type": "all",
            "scripts": [
                {
                    "type": "sig",
                    "keyHash": cluster.g_address.get_payment_vkey_hash(
                        payment_vkey_file=issuer.vkey_file
                    ),
                }
            ]
            * 32,
        }
        if output_kind == "inline_datum":
            datum_file = pl.Path(f"{temp_template}_datum.json")
            datum_file.write_text(json.dumps(datum), encoding="utf-8")
            output_template = dataclasses.replace(output_template, inline_datum_file=datum_file)
        elif output_kind == "reference_script":
            script_file = pl.Path(f"{temp_template}_reference.script")
            script_file.write_text(json.dumps(script), encoding="utf-8")
            output_template = dataclasses.replace(
                output_template, reference_script_file=script_file
            )

        child_txouts = []
        for addr in (user, recipient):
            lovelace_output = dataclasses.replace(output_template, address=addr.address)
            # Matching attributes join the ADA and token records into one UTxO.
            asset_output = dataclasses.replace(lovelace_output, amount=1, coin=token)
            minimum = cluster.g_transaction.calculate_min_req_utxo(
                txouts=[lovelace_output, asset_output]
            ).value
            lovelace_output = dataclasses.replace(lovelace_output, amount=minimum)
            assert (
                cluster.g_transaction.calculate_min_req_utxo(
                    txouts=[lovelace_output, asset_output]
                ).value
                == minimum
            ), "Minimum ADA changed after setting the output amount"
            child_txouts.extend([lovelace_output, asset_output])

        # The input funds only one plain asset-bearing UTxO, not both child outputs.
        source_txouts = [
            clusterlib.TxOut(address=user.address, amount=2_000_000),
            clusterlib.TxOut(address=user.address, amount=2, coin=token),
        ]
        source_minimum = cluster.g_transaction.calculate_min_req_utxo(txouts=source_txouts).value
        source_txouts[0] = dataclasses.replace(source_txouts[0], amount=source_minimum)
        setup_output = cluster.g_transaction.send_tx(
            src_address=issuer.address,
            tx_name=f"{temp_template}_setup",
            txouts=source_txouts,
            tx_files=clusterlib.TxFiles(signing_key_files=[issuer.skey_file]),
        )
        user_inputs = clusterlib.filter_utxos(
            utxos=cluster.g_query.get_utxo(tx_raw_output=setup_output), address=user.address
        )
        sponsor_utxos = cluster.g_query.get_utxo(address=sponsor.address)
        asset_refs = {
            (u.utxo_hash, u.utxo_ix) for u in sponsor_utxos if u.coin != clusterlib.DEFAULT_COIN
        }
        sponsor_inputs = [u for u in sponsor_utxos if (u.utxo_hash, u.utxo_ix) not in asset_refs]
        child_lovelace = sum(t.amount for t in child_txouts if t.coin == clusterlib.DEFAULT_COIN)
        deficit = child_lovelace - clusterlib.calculate_utxos_balance(user_inputs)
        assert deficit > 0, "The child does not need ADA sponsorship"
        sponsor_change = clusterlib.calculate_utxos_balance(sponsor_inputs) - deficit - fee
        assert sponsor_change >= 2_000_000, "Not enough surplus ADA for the negative control"
        inputs_before = cluster.g_query.get_utxo(utxo=[*user_inputs, *sponsor_inputs])

        def _build_batch(
            name: str, txouts: list[clusterlib.TxOut], change: int
        ) -> tuple[clusterlib.SubTxRawOutput, pl.Path, clusterlib.TxRawOutput, pl.Path]:
            """Sign fixed child outputs and wrap them without automatic balancing."""
            name_template = f"{temp_template}_{name}"
            child_output = cluster.g_sub_transaction.build_raw_tx_bare(
                out_file=f"{name_template}_child.body", txins=user_inputs, txouts=txouts
            )
            child_signed = cluster.g_sub_transaction.sign_tx(
                sub_tx_file=child_output.out_file,
                tx_name=name_template,
                signing_key_files=[user.skey_file],
            )
            parent_output = cluster.g_transaction.build_raw_tx(
                src_address=sponsor.address,
                tx_name=name_template,
                txins=sponsor_inputs,
                txouts=[clusterlib.TxOut(address=sponsor.address, amount=change)],
                tx_files=clusterlib.TxFiles(signing_key_files=[sponsor.skey_file]),
                fee=fee,
                sub_transaction_files=[child_signed],
            )
            parent_signed = cluster.g_transaction.sign_tx(
                tx_body_file=parent_output.out_file,
                signing_key_files=[sponsor.skey_file],
                tx_name=name_template,
            )
            child_cbor = json.loads(child_signed.read_text(encoding="utf-8"))["cborHex"]
            parent_cbor = json.loads(parent_signed.read_text(encoding="utf-8"))["cborHex"]
            assert child_cbor in parent_cbor, "The sponsor changed the signed child"
            assert clusterlib.calculate_utxos_balance([*user_inputs, *sponsor_inputs]) == (
                sum(t.amount for t in child_output.txouts if t.coin == clusterlib.DEFAULT_COIN)
                + change
                + fee
            ), "The batch is not balanced in ADA"
            return child_output, child_signed, parent_output, parent_signed

        # A balanced parent cannot repair an individual child's undersized output.
        child_output, child_signed, parent_output, parent_signed = _build_batch(
            "minimum", child_txouts, sponsor_change
        )
        child_bytes = child_signed.read_bytes()
        invalid_txouts = list(child_txouts)
        invalid_txouts[0] = dataclasses.replace(
            invalid_txouts[0], amount=invalid_txouts[0].amount - 1
        )
        invalid_child, invalid_signed_child, invalid_parent, invalid_signed = _build_batch(
            "below_minimum", invalid_txouts, sponsor_change + 1
        )
        with pytest.raises(clusterlib.CLIError) as excinfo:
            cluster.g_transaction.submit_tx_bare(tx_file=invalid_signed)
        exc_value = str(excinfo.value)
        with common.allow_unstable_error_messages():
            assert "OutputTooSmallUTxO" in exc_value, exc_value

        invalid_child_id = cluster.g_sub_transaction.get_txid(
            signed_sub_tx_file=invalid_signed_child
        )
        assert cluster.g_query.get_utxo(utxo=[*user_inputs, *sponsor_inputs]) == inputs_before
        assert not cluster.g_query.get_utxo(tx_raw_output=invalid_parent)
        assert not cluster.g_query.get_utxo(
            txin=[f"{invalid_child_id}#{ix}" for ix in range(invalid_child.txouts_count)]
        )

        # The unchanged valid baseline must settle with both outputs exactly at minimum ADA.
        cluster.g_transaction.submit_tx(tx_file=parent_signed, txins=sponsor_inputs)
        assert not cluster.g_query.get_utxo(utxo=[*user_inputs, *sponsor_inputs])
        child_id = cluster.g_sub_transaction.get_txid(signed_sub_tx_file=child_signed)
        child_utxos = cluster.g_query.get_utxo(
            txin=[f"{child_id}#{ix}" for ix in range(child_output.txouts_count)]
        )
        assert child_output.txouts_count == 2
        assert sorted((u.address, u.amount, u.coin) for u in child_utxos) == sorted(
            (t.address, t.amount, t.coin) for t in child_output.txouts
        ), "Confirmed child outputs differ from the signed minimum-ADA outputs"
        for utxo in child_utxos:
            if utxo.coin != clusterlib.DEFAULT_COIN:
                continue
            if output_kind == "inline_datum":
                assert utxo.inline_datum == datum, "The child's inline datum changed"
            elif output_kind == "reference_script":
                assert utxo.reference_script, "The child's reference script is missing"
                # Node queries return a CBOR envelope, not the original native-script JSON.
                clusterlib_utils.check_reference_script_policyid(
                    name_template=f"{temp_template}_check_{utxo.utxo_ix}",
                    cluster_obj=cluster,
                    script_file=output_template.reference_script_file,
                    script_data=utxo.reference_script["script"],
                )

        parent_utxos = cluster.g_query.get_utxo(tx_raw_output=parent_output)
        assert [(u.address, u.amount, u.coin) for u in parent_utxos] == [
            (sponsor.address, sponsor_change, clusterlib.DEFAULT_COIN)
        ], "The sponsor did not pay exactly the child's deficit and parent fee"
        assert child_signed.read_bytes() == child_bytes

        node_consistency.check_tx_on_all_nodes(cluster_obj=cluster, tx_raw_output=parent_output)
        # Child outputs are checked through the node; only the parent has a db-sync helper.
        dbsync_utils.check_tx(cluster_obj=cluster, tx_raw_output=parent_output)
