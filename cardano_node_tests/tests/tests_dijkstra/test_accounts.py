"""End-to-end tests for Dijkstra account addresses."""

import dataclasses
import json
import pathlib as pl

import allure
import cbor2
import pytest
import pytest_subtests
from cardano_clusterlib import clusterlib

from cardano_node_tests.cluster_management import cluster_management
from cardano_node_tests.tests import addrs_common
from cardano_node_tests.tests import common
from cardano_node_tests.tests.tests_dijkstra import account_utils
from cardano_node_tests.tests.tests_dijkstra import sub_tx_utils
from cardano_node_tests.utils import dbsync_utils
from cardano_node_tests.utils import helpers
from cardano_node_tests.utils.versions import VERSIONS

pytestmark = pytest.mark.skipif(
    VERSIONS.transaction_era < VERSIONS.DIJKSTRA_FIRST,
    reason="Account payments require Dijkstra or later",
)

ACCOUNT_BALANCE = 1_000_000


@pytest.fixture
def payer(
    cluster_manager: cluster_management.ClusterManager, cluster: clusterlib.ClusterLib
) -> clusterlib.AddressRecord:
    """Fund a payment-only address that is independent of the receiving account."""
    return addrs_common.get_payment_addr(
        name_template=common.get_test_id(cluster),
        cluster_manager=cluster_manager,
        cluster_obj=cluster,
        amount=30_000_000,
        min_amount=15_000_000,
        caching_key=helpers.get_current_line_str(),
    )


@pytest.fixture
def funded_account(
    cluster: clusterlib.ClusterLib, payer: clusterlib.AddressRecord
) -> clusterlib.AddressRecord:
    """Register a fresh key account and seed it with a confirmed direct deposit."""
    account_utils.require_cli_flag("--direct-deposit")
    temp_template = common.get_test_id(cluster)
    account = account_utils.register_key_account(cluster, payer, f"{temp_template}_receiver")
    account_utils.deposit_to_account(
        cluster,
        payer,
        name=f"{temp_template}_seed",
        address=account.address,
        amount=ACCOUNT_BALANCE,
    )
    assert account_utils.balance(cluster, account.address) == ACCOUNT_BALANCE
    return account


@pytest.fixture
def child_payers(
    cluster_manager: cluster_management.ClusterManager, cluster: clusterlib.ClusterLib
) -> list[clusterlib.AddressRecord]:
    """Fund independent inputs for the first and second child."""
    return addrs_common.get_payment_addrs(
        name_template=f"{common.get_test_id(cluster)}_children",
        cluster_manager=cluster_manager,
        cluster_obj=cluster,
        num=2,
        amount=8_000_000,
        min_amount=5_000_000,
        caching_key=helpers.get_current_line_str(),
    )


class TestAccountDeposits:
    """Verify direct credits to registered Dijkstra accounts."""

    @allure.link(helpers.get_vcs_link())
    @pytest.mark.testnets
    @pytest.mark.smoke
    @pytest.mark.parametrize("placement", ("same_parent", "same_child", "next_child", "parent"))
    def test_registration_before_direct_deposit(
        self,
        cluster: clusterlib.ClusterLib,
        payer: clusterlib.AddressRecord,
        child_payers: list[clusterlib.AddressRecord],
        placement: str,
    ):
        """Check registration before a credit at the same or a later batch level."""
        account_utils.require_cli_flag("--direct-deposit")
        if placement != "same_parent":
            account_utils.require_cli_flag("--direct-deposit", child=True)
        name = common.get_test_id(cluster)
        account = cluster.g_stake_address.gen_stake_addr_and_keys(name=f"{name}_receiver")
        cost = cluster.g_query.get_address_deposit()
        cert = cluster.g_stake_address.gen_stake_addr_registration_cert(
            addr_name=name, stake_vkey_file=account.vkey_file, deposit_amt=cost
        )
        amount = 100_000
        deposits = {account.address: amount}
        parent_input = cluster.g_query.get_utxo_with_highest_amount(payer.address)
        child_inputs = [
            cluster.g_query.get_utxo_with_highest_amount(p.address) for p in child_payers
        ]
        orders = (True, False) if placement in ("next_child", "parent") else (False,)

        for reversed_order in orders:
            label = f"{name}_{'reverse' if reversed_order else 'forward'}"
            parent_registers = placement == "same_parent" or (
                placement == "parent" and reversed_order
            )
            parent_credits = placement == "same_parent" or (
                placement == "parent" and not reversed_order
            )
            children = []
            if not parent_registers:
                children.append(
                    account_utils.build_child_payment(
                        cluster,
                        name=f"{label}_register",
                        payer=child_payers[0],
                        txin=child_inputs[0],
                        signing_keys=(account.skey_file,),
                        certificates=(cert,),
                        protocol_deposit=cost,
                        deposits=deposits if placement == "same_child" else None,
                    )
                )
            if not parent_credits and placement != "same_child":
                children.append(
                    account_utils.build_child_payment(
                        cluster,
                        name=f"{label}_credit",
                        payer=child_payers[1],
                        txin=child_inputs[1],
                        deposits=deposits,
                    )
                )
            if reversed_order:
                children.reverse()

            output, signed = account_utils.build_payment(
                cluster,
                name=f"{label}_parent",
                payer=payer,
                txin=parent_input,
                certificates=(cert,) if parent_registers else (),
                protocol_deposit=cost if parent_registers else 0,
                signing_keys=(account.skey_file,) if parent_registers else (),
                deposits=deposits if parent_credits else None,
                children=tuple(children),
            )
            if reversed_order:
                account_utils.reject_payment(
                    cluster,
                    output,
                    signed,
                    errors=("DirectDepositAccountsMissing", "MissingAccountsInDirectDeposits"),
                    accounts=(account.address,),
                    children=tuple(children),
                )
            else:
                account_utils.submit_payment(cluster, output, signed, children=tuple(children))
                info = cluster.g_query.get_stake_addr_info(account.address)
                assert info.registration_deposit == cost
                assert info.reward_account_balance == amount

    @allure.link(helpers.get_vcs_link())
    @pytest.mark.testnets
    @pytest.mark.smoke
    @pytest.mark.dbsync
    def test_multiple_deposits_conserve_value(
        self, cluster: clusterlib.ClusterLib, payer: clusterlib.AddressRecord
    ):
        """Credit distinct amounts to two accounts and reject the same map without funding."""
        account_utils.require_cli_flag("--direct-deposit")
        temp_template = common.get_test_id(cluster)
        first = account_utils.register_key_account(cluster, payer, f"{temp_template}_first")
        second = account_utils.register_key_account(cluster, payer, f"{temp_template}_second")
        deposits = {first.address: 100_000, second.address: 200_000}
        txin = cluster.g_query.get_utxo_with_highest_amount(payer.address)
        seed, _ = account_utils.build_payment(
            cluster, name=f"{temp_template}_seed", payer=payer, txin=txin
        )

        # Add the deposit map without subtracting it from change.
        bad_body = sub_tx_utils.append_body_field(
            tx_file=seed.out_file,
            out_file=pl.Path(f"{temp_template}_unfunded.body"),
            key=25,
            value={bytes.fromhex(helpers.decode_bech32(a)): n for a, n in deposits.items()},
        )
        bad_signed = cluster.g_transaction.sign_tx(
            tx_body_file=bad_body,
            tx_name=f"{temp_template}_unfunded",
            signing_key_files=[payer.skey_file],
        )
        account_utils.reject_payment(
            cluster,
            dataclasses.replace(seed, out_file=bad_body),
            bad_signed,
            errors=("ValueNotConservedUTxO",),
            accounts=(first.address, second.address),
        )

        output, signed = account_utils.build_payment(
            cluster, name=f"{temp_template}_funded", payer=payer, txin=txin, deposits=deposits
        )
        account_utils.submit_payment(cluster, output, signed)
        for address, amount in deposits.items():
            assert account_utils.balance(cluster, address) == amount
        dbsync_utils.check_tx(cluster_obj=cluster, tx_raw_output=output)

    @allure.link(helpers.get_vcs_link())
    @pytest.mark.testnets
    @pytest.mark.smoke
    @pytest.mark.dbsync
    def test_direct_deposit_micropayments(
        self, cluster: clusterlib.ClusterLib, payer: clusterlib.AddressRecord
    ):
        """Credit one lovelace and then 100,000 using payment witnesses only.

        Check that both credits accumulate in the registered account, while
        the only UTxO output is the payer's change.
        """
        account_utils.require_cli_flag("--direct-deposit")
        temp_template = common.get_test_id(cluster)
        account = account_utils.register_key_account(cluster, payer, f"{temp_template}_receiver")

        # A regular UTxO payment of one lovelace still violates minimum ADA.
        recipient = cluster.g_address.gen_payment_addr_and_keys(name=f"{temp_template}_payment")
        txin = cluster.g_query.get_utxo_with_highest_amount(payer.address)
        fee = 500_000
        tx_files = clusterlib.TxFiles(signing_key_files=[payer.skey_file])
        output = cluster.g_transaction.build_raw_tx_bare(
            out_file=f"{temp_template}_tiny_utxo.body",
            txouts=[
                clusterlib.TxOut(address=payer.address, amount=txin.amount - fee - 1),
                clusterlib.TxOut(address=recipient.address, amount=1),
            ],
            tx_files=tx_files,
            txins=[txin],
            fee=fee,
        )
        signed = cluster.g_transaction.sign_tx(
            tx_body_file=output.out_file,
            signing_key_files=tx_files.signing_key_files,
            tx_name=f"{temp_template}_tiny_utxo",
        )
        account_utils.reject_payment(
            cluster, output, signed, errors=("OutputTooSmallUTxO",), accounts=(account.address,)
        )

        expected_balance = 0
        for amount in (1, 100_000):
            output, signed = account_utils.build_payment(
                cluster,
                name=f"{temp_template}_deposit_{amount}",
                payer=payer,
                txin=cluster.g_query.get_utxo_with_highest_amount(payer.address),
                deposits={account.address: amount},
            )
            account_utils.submit_payment(cluster, output, signed)

            expected_balance += amount
            assert account_utils.balance(cluster, account.address) == expected_balance
            dbsync_utils.check_tx(cluster_obj=cluster, tx_raw_output=output)

    @allure.link(helpers.get_vcs_link())
    @pytest.mark.testnets
    @pytest.mark.smoke
    @pytest.mark.parametrize("child", (False, True), ids=("parent", "child"))
    @pytest.mark.parametrize("wrong_network", (False, True), ids=("missing", "wrong_network"))
    def test_direct_deposit_invalid_recipient(
        self,
        cluster_manager: cluster_management.ClusterManager,
        cluster: clusterlib.ClusterLib,
        payer: clusterlib.AddressRecord,
        child: bool,
        wrong_network: bool,
    ):
        """Reject an unregistered recipient or a registered one with the wrong network tag.

        Fund the same amount to a registered local account as a valid control
        at the same transaction level.
        """
        account_utils.require_cli_flag("--direct-deposit", child=child)
        temp_template = common.get_test_id(cluster)
        registered = account_utils.register_key_account(cluster, payer, f"{temp_template}_receiver")
        unregistered = cluster.g_stake_address.gen_stake_addr_and_keys(
            name=f"{temp_template}_unregistered"
        )
        recipient = (
            account_utils.other_network(registered.address)
            if wrong_network
            else unregistered.address
        )
        participant = (
            addrs_common.get_payment_addr(
                name_template=f"{temp_template}_child",
                cluster_manager=cluster_manager,
                cluster_obj=cluster,
                amount=8_000_000,
                min_amount=5_000_000,
                caching_key=helpers.get_current_line_str(),
            )
            if child
            else payer
        )
        amount = 100_000
        parent_input = cluster.g_query.get_utxo_with_highest_amount(payer.address)
        deposit_input = cluster.g_query.get_utxo_with_highest_amount(participant.address)

        for label, address in (("bad", recipient), ("good", registered.address)):
            children: tuple[sub_tx_utils.SignedChild, ...] = ()
            deposits = {address: amount}
            if child:
                children = (
                    sub_tx_utils.build_child(
                        cluster=cluster,
                        name=f"{temp_template}_{label}_child",
                        txins=[deposit_input],
                        txouts=[
                            clusterlib.TxOut(
                                address=participant.address, amount=deposit_input.amount - amount
                            )
                        ],
                        signing_keys=[participant.skey_file],
                        direct_deposits=[clusterlib.TxOut(address=address, amount=amount)],
                    ),
                )
            output, signed = account_utils.build_payment(
                cluster,
                name=f"{temp_template}_{label}_parent",
                payer=payer,
                txin=parent_input,
                deposits=None if child else deposits,
                children=children,
            )
            if label == "bad":
                # The earlier names predate the Dijkstra predicate failure rename.
                errors = (
                    ("DirectDepositAddressesWithWrongNetwork", "WrongNetworkInDirectDeposits")
                    if wrong_network
                    else ("DirectDepositAccountsMissing", "MissingAccountsInDirectDeposits")
                )
                account_utils.reject_payment(
                    cluster,
                    output,
                    signed,
                    errors=errors,
                    accounts=(registered.address, unregistered.address),
                    children=children,
                )
            else:
                account_utils.submit_payment(cluster, output, signed, children=children)
                assert account_utils.balance(cluster, registered.address) == amount


class TestAccountWithdrawals:
    """Check withdrawal bounds, accounting, and authorization."""

    @allure.link(helpers.get_vcs_link())
    @pytest.mark.testnets
    @pytest.mark.smoke
    @pytest.mark.dbsync
    def test_deregistration_requires_empty_account(
        self,
        cluster: clusterlib.ClusterLib,
        payer: clusterlib.AddressRecord,
        funded_account: clusterlib.AddressRecord,
    ):
        """Reject a residual balance, then withdraw it all and refund the registration deposit."""
        name = common.get_test_id(cluster)
        address = funded_account.address
        deposit = cluster.g_query.get_stake_addr_info(address).registration_deposit
        cert = cluster.g_stake_address.gen_stake_addr_deregistration_cert(
            addr_name=name, stake_vkey_file=funded_account.vkey_file, deposit_amt=deposit
        )
        txin = cluster.g_query.get_utxo_with_highest_amount(payer.address)
        for remaining in (1, 0):
            output, signed = account_utils.build_payment(
                cluster,
                name=f"{name}_remaining_{remaining}",
                payer=payer,
                txin=txin,
                certificates=(cert,),
                protocol_deposit=-deposit,
                withdrawals={address: ACCOUNT_BALANCE - remaining},
                signing_keys=(funded_account.skey_file,),
            )
            if remaining:
                account_utils.reject_payment(
                    cluster,
                    output,
                    signed,
                    errors=(
                        "StakeKeyHasNonZeroAccountBalanceDELEG",
                        "StakeKeyNonZeroAccountBalanceDELEG",
                    ),
                    accounts=(address,),
                )
            else:
                account_utils.submit_payment(cluster, output, signed)
                assert not cluster.g_query.get_stake_addr_info(address)
                dbsync_utils.check_tx(cluster_obj=cluster, tx_raw_output=output)

    @allure.link(helpers.get_vcs_link())
    @pytest.mark.testnets
    @pytest.mark.smoke
    @pytest.mark.dbsync
    @pytest.mark.parametrize("reverse", (False, True), ids=("forward", "reverse"))
    @pytest.mark.parametrize("excess", (0, 1), ids=("exact", "excess"))
    def test_independent_partial_withdrawals(
        self,
        cluster: clusterlib.ClusterLib,
        child_payers: list[clusterlib.AddressRecord],
        funded_account: clusterlib.AddressRecord,
        reverse: bool,
        excess: int,
    ):
        """Check two pre-signed withdrawals against the available balance in either order."""
        name = common.get_test_id(cluster)
        address = funded_account.address
        payments = []
        for i, (payer, amount) in enumerate(zip(child_payers, (400_000, 600_000 + excess))):
            output, signed = account_utils.build_payment(
                cluster,
                name=f"{name}_{i}",
                payer=payer,
                txin=cluster.g_query.get_utxo_with_highest_amount(payer.address),
                withdrawals={address: amount},
                signing_keys=(funded_account.skey_file,),
            )
            payments.append((output, signed, amount))
        if reverse:
            payments.reverse()

        first, second = payments
        account_utils.submit_payment(cluster, first[0], first[1])
        remaining = ACCOUNT_BALANCE - first[2]
        assert account_utils.balance(cluster, address) == remaining
        dbsync_utils.check_tx(cluster_obj=cluster, tx_raw_output=first[0])

        if excess:
            account_utils.reject_payment(
                cluster,
                second[0],
                second[1],
                errors=("WithdrawalAmountsExceedingOriginalBalance",),
                accounts=(address,),
            )
        else:
            account_utils.submit_payment(cluster, second[0], second[1])
            remaining -= second[2]
            dbsync_utils.check_tx(cluster_obj=cluster, tx_raw_output=second[0])
        assert account_utils.balance(cluster, address) == remaining

    @allure.link(helpers.get_vcs_link())
    @pytest.mark.testnets
    @pytest.mark.smoke
    @pytest.mark.dbsync
    def test_signed_full_withdrawal_survives_deposit(
        self,
        cluster: clusterlib.ClusterLib,
        payer: clusterlib.AddressRecord,
        child_payers: list[clusterlib.AddressRecord],
        funded_account: clusterlib.AddressRecord,
    ):
        """A third-party deposit can turn a signed full withdrawal into a partial one."""
        name = common.get_test_id(cluster)
        address = funded_account.address
        credit = 100_000
        output, signed = account_utils.build_payment(
            cluster,
            name=f"{name}_withdraw",
            payer=payer,
            txin=cluster.g_query.get_utxo_with_highest_amount(payer.address),
            withdrawals={address: ACCOUNT_BALANCE},
            signing_keys=(funded_account.skey_file,),
            invalid_hereafter=cluster.g_query.get_slot_no() + 1_000,
        )
        account_utils.deposit_to_account(
            cluster, child_payers[0], name=f"{name}_credit", address=address, amount=credit
        )
        assert account_utils.balance(cluster, address) == ACCOUNT_BALANCE + credit

        account_utils.submit_payment(cluster, output, signed)
        assert account_utils.balance(cluster, address) == credit
        dbsync_utils.check_tx(cluster_obj=cluster, tx_raw_output=output)

    @allure.link(helpers.get_vcs_link())
    @pytest.mark.testnets
    @pytest.mark.smoke
    @pytest.mark.dbsync
    @pytest.mark.parametrize("amount", (0, 1, ACCOUNT_BALANCE - 1, ACCOUNT_BALANCE))
    def test_key_withdrawal_amount(
        self,
        cluster: clusterlib.ClusterLib,
        payer: clusterlib.AddressRecord,
        funded_account: clusterlib.AddressRecord,
        amount: int,
    ):
        """Withdraw a boundary amount and check the exact account balance and UTxO payout."""
        temp_template = common.get_test_id(cluster)
        output, signed = account_utils.build_payment(
            cluster,
            name=f"{temp_template}_withdraw",
            payer=payer,
            txin=cluster.g_query.get_utxo_with_highest_amount(payer.address),
            withdrawals={funded_account.address: amount},
            signing_keys=(funded_account.skey_file,),
        )
        account_utils.submit_payment(cluster, output, signed)

        assert account_utils.balance(cluster, funded_account.address) == ACCOUNT_BALANCE - amount
        dbsync_utils.check_tx(cluster_obj=cluster, tx_raw_output=output)

    @allure.link(helpers.get_vcs_link())
    @pytest.mark.testnets
    @pytest.mark.smoke
    @pytest.mark.parametrize("recipient", ("excess", "empty", "unregistered", "wrong_network"))
    def test_invalid_key_withdrawal(
        self,
        cluster: clusterlib.ClusterLib,
        payer: clusterlib.AddressRecord,
        funded_account: clusterlib.AddressRecord,
        recipient: str,
    ):
        """Reject balanced transactions that cannot withdraw the specified account funds."""
        temp_template = common.get_test_id(cluster)
        account = funded_account
        if recipient == "unregistered":
            account = cluster.g_stake_address.gen_stake_addr_and_keys(
                name=f"{temp_template}_missing"
            )
        elif recipient == "empty":
            account = account_utils.register_key_account(cluster, payer, f"{temp_template}_empty")

        # Older Dijkstra builds used Conway-derived names for these errors.
        errors_by_case = {
            "excess": (
                "WithdrawalAmountsExceedingOriginalBalance",
                "ExceededBalancesInWithdrawals",
            ),
            "empty": ("WithdrawalAmountsExceedingOriginalBalance", "ExceededBalancesInWithdrawals"),
            "unregistered": ("WithdrawalAccountsMissing", "WithdrawalsMissingAccounts"),
            "wrong_network": ("WithdrawalAddressesWithWrongNetwork", "WrongNetworkInWithdrawals"),
        }
        address = (
            account_utils.other_network(account.address)
            if recipient == "wrong_network"
            else account.address
        )
        output, signed = account_utils.build_payment(
            cluster,
            name=f"{temp_template}_withdraw",
            payer=payer,
            txin=cluster.g_query.get_utxo_with_highest_amount(payer.address),
            withdrawals={address: ACCOUNT_BALANCE + 1 if recipient == "excess" else 1},
            signing_keys=(account.skey_file,),
        )
        account_utils.reject_payment(
            cluster,
            output,
            signed,
            errors=errors_by_case[recipient],
            accounts=(account.address, funded_account.address),
        )

    @allure.link(helpers.get_vcs_link())
    @pytest.mark.testnets
    @pytest.mark.smoke
    def test_key_withdrawal_witness(
        self,
        cluster: clusterlib.ClusterLib,
        payer: clusterlib.AddressRecord,
        funded_account: clusterlib.AddressRecord,
    ):
        """Sign one withdrawal body with no stake key, the wrong key, and the correct key."""
        temp_template = common.get_test_id(cluster)
        amount = 100_000
        unrelated = cluster.g_stake_address.gen_stake_addr_and_keys(name=f"{temp_template}_other")
        output, missing_witness = account_utils.build_payment(
            cluster,
            name=f"{temp_template}_missing",
            payer=payer,
            txin=cluster.g_query.get_utxo_with_highest_amount(payer.address),
            withdrawals={funded_account.address: amount},
        )
        wrong_witness = cluster.g_transaction.sign_tx(
            tx_body_file=output.out_file,
            signing_key_files=[payer.skey_file, unrelated.skey_file],
            tx_name=f"{temp_template}_wrong",
        )
        for signed in (missing_witness, wrong_witness):
            account_utils.reject_payment(
                cluster,
                output,
                signed,
                errors=("MissingVKeyWitnessesUTXOW",),
                accounts=(funded_account.address,),
            )

        authorized = cluster.g_transaction.sign_tx(
            tx_body_file=output.out_file,
            signing_key_files=[payer.skey_file, funded_account.skey_file],
            tx_name=f"{temp_template}_authorized",
        )
        account_utils.submit_payment(cluster, output, authorized)
        assert account_utils.balance(cluster, funded_account.address) == ACCOUNT_BALANCE - amount


class TestAccountBalanceIntervals:
    """Check exact and ranged assertions against registered account balances."""

    @allure.link(helpers.get_vcs_link())
    @pytest.mark.testnets
    @pytest.mark.smoke
    def test_signed_balance_assertions_after_deposits(
        self,
        cluster: clusterlib.ClusterLib,
        payer: clusterlib.AddressRecord,
        child_payers: list[clusterlib.AddressRecord],
        funded_account: clusterlib.AddressRecord,
    ):
        """Check pre-signed exact and range assertions as independent deposits arrive."""
        name = common.get_test_id(cluster)
        address = funded_account.address
        upper = ACCOUNT_BALANCE + 2
        interval = f">={ACCOUNT_BALANCE},<{upper}"
        second_payer, depositor = child_payers
        validity_end = cluster.g_query.get_slot_no() + 1_000
        payments = {}
        for label, signer, assertion in (
            ("inside", payer, interval),
            ("boundary", second_payer, interval),
            ("exact", second_payer, f"={ACCOUNT_BALANCE}"),
        ):
            payments[label] = account_utils.build_payment(
                cluster,
                name=f"{name}_{label}",
                payer=signer,
                txin=cluster.g_query.get_utxo_with_highest_amount(signer.address),
                intervals={address: assertion},
                invalid_hereafter=validity_end,
            )

        # A one-lovelace change invalidates exact equality but stays within the range.
        account_utils.deposit_to_account(
            cluster, depositor, name=f"{name}_inside_credit", address=address, amount=1
        )
        account_utils.reject_payment(
            cluster,
            *payments["exact"],
            errors=("BalancesOutsideAccountBalanceIntervals",),
            accounts=(address,),
        )
        account_utils.submit_payment(cluster, *payments["inside"])
        assert account_utils.balance(cluster, address) == upper - 1

        account_utils.deposit_to_account(
            cluster, depositor, name=f"{name}_boundary_credit", address=address, amount=1
        )
        account_utils.reject_payment(
            cluster,
            *payments["boundary"],
            errors=("BalancesOutsideAccountBalanceIntervals",),
            accounts=(address,),
        )
        assert account_utils.balance(cluster, address) == upper

    @allure.link(helpers.get_vcs_link())
    @pytest.mark.testnets
    @pytest.mark.smoke
    @pytest.mark.parametrize(
        ("interval", "valid"),
        (
            (f"={ACCOUNT_BALANCE}", True),
            (f">={ACCOUNT_BALANCE},<{ACCOUNT_BALANCE + 1}", True),
            (f">={ACCOUNT_BALANCE}", True),
            (f"<{ACCOUNT_BALANCE + 1}", True),
            (f"={ACCOUNT_BALANCE - 1}", False),
            (f"={ACCOUNT_BALANCE + 1}", False),
            (f">={ACCOUNT_BALANCE + 1}", False),
            (f"<{ACCOUNT_BALANCE}", False),
            (f">={ACCOUNT_BALANCE - 1},<{ACCOUNT_BALANCE}", False),
        ),
    )
    def test_balance_interval_boundaries(
        self,
        cluster: clusterlib.ClusterLib,
        payer: clusterlib.AddressRecord,
        funded_account: clusterlib.AddressRecord,
        interval: str,
        valid: bool,
    ):
        """Check exact, lower-inclusive, and upper-exclusive assertions without a witness."""
        address = funded_account.address
        account_utils.require_cli_flag("--account-balance-interval")
        temp_template = common.get_test_id(cluster)
        output, signed = account_utils.build_payment(
            cluster,
            name=f"{temp_template}_assert",
            payer=payer,
            txin=cluster.g_query.get_utxo_with_highest_amount(payer.address),
            intervals={address: interval},
        )
        if valid:
            account_utils.submit_payment(cluster, output, signed)
        else:
            account_utils.reject_payment(
                cluster,
                output,
                signed,
                errors=("BalancesOutsideAccountBalanceIntervals",),
                accounts=(address,),
            )
        assert account_utils.balance(cluster, address) == ACCOUNT_BALANCE

    @allure.link(helpers.get_vcs_link())
    @pytest.mark.testnets
    @pytest.mark.dbsync
    def test_intervals_follow_nested_order(
        self,
        cluster: clusterlib.ClusterLib,
        payer: clusterlib.AddressRecord,
        child_payers: list[clusterlib.AddressRecord],
        funded_account: clusterlib.AddressRecord,
        subtests: pytest_subtests.SubTests,
    ):
        """Check child order, parent entry state, and whole-transaction starting state.

        Build a credit followed by a debit and a parent credit. Move one
        interval at a time to the wrong state and require atomic rejection.
        """
        account_utils.require_cli_flag("--starting-account-balance-interval")
        account_utils.require_cli_flag("--account-balance-interval", child=True)
        account_utils.require_cli_flag("--direct-deposit", child=True)
        temp_template = common.get_test_id(cluster)
        address = funded_account.address
        first_payer, second_payer = child_payers
        first_input = cluster.g_query.get_utxo_with_highest_amount(first_payer.address)
        second_input = cluster.g_query.get_utxo_with_highest_amount(second_payer.address)
        parent_input = cluster.g_query.get_utxo_with_highest_amount(payer.address)
        initial = ACCOUNT_BALANCE
        cases = (
            ("first_after", initial + 30, initial + 30, initial + 10, initial, False),
            ("second_start", initial, initial, initial + 10, initial, False),
            ("second_after", initial, initial + 10, initial + 10, initial, False),
            ("parent_start", initial, initial + 30, initial, initial, False),
            ("parent_after", initial, initial + 30, initial + 15, initial, False),
            ("starting_after_children", initial, initial + 30, initial + 10, initial + 10, False),
            ("reverse_order", initial, initial + 30, initial + 10, initial, True),
            ("valid", initial, initial + 30, initial + 10, initial, False),
        )
        for label, first, second, parent, starting, reverse_order in cases:
            with subtests.test(ordering=label):
                children = (
                    account_utils.build_child_payment(
                        cluster,
                        name=f"{temp_template}_{label}_credit",
                        payer=first_payer,
                        txin=first_input,
                        deposits={address: 30},
                        intervals={address: f"={first}"},
                    ),
                    account_utils.build_child_payment(
                        cluster,
                        name=f"{temp_template}_{label}_debit",
                        payer=second_payer,
                        txin=second_input,
                        withdrawals={address: 20},
                        signing_keys=(funded_account.skey_file,),
                        intervals={address: f"={second}"},
                    ),
                )
                if reverse_order:
                    children = (children[1], children[0])
                output, signed = account_utils.build_payment(
                    cluster,
                    name=f"{temp_template}_{label}_parent",
                    payer=payer,
                    txin=parent_input,
                    deposits={address: 5},
                    intervals={address: f"={parent}"},
                    starting_intervals={address: f"={starting}"},
                    children=children,
                )
                if label == "valid":
                    account_utils.submit_payment(cluster, output, signed, children=children)
                    assert account_utils.balance(cluster, address) == initial + 15
                    dbsync_utils.check_tx(cluster_obj=cluster, tx_raw_output=output)
                else:
                    error = (
                        "BalancesOutsideStartingAccountBalanceIntervals"
                        if label == "starting_after_children"
                        else "BalancesOutsideAccountBalanceIntervals"
                    )
                    account_utils.reject_payment(
                        cluster,
                        output,
                        signed,
                        errors=(error,),
                        accounts=(address,),
                        children=children,
                    )

    @allure.link(helpers.get_vcs_link())
    @pytest.mark.testnets
    @pytest.mark.smoke
    @pytest.mark.parametrize("operation", ("deposit", "withdrawal", "registration"))
    def test_interval_precedes_own_account_changes(
        self,
        cluster: clusterlib.ClusterLib,
        payer: clusterlib.AddressRecord,
        funded_account: clusterlib.AddressRecord,
        operation: str,
    ):
        """Check account existence and balance before applying that body's own changes."""
        account_utils.require_cli_flag("--account-balance-interval")
        temp_template = common.get_test_id(cluster)
        amount = 100_000
        account = funded_account
        certificates: tuple[pl.Path, ...] = ()
        deposit_cost = 0
        after = ACCOUNT_BALANCE
        error = "BalancesOutsideAccountBalanceIntervals"
        if operation == "registration":
            account = cluster.g_stake_address.gen_stake_addr_and_keys(name=f"{temp_template}_fresh")
            deposit_cost = cluster.g_query.get_address_deposit()
            certificates = (
                cluster.g_stake_address.gen_stake_addr_registration_cert(
                    addr_name=temp_template,
                    stake_vkey_file=account.vkey_file,
                    deposit_amt=deposit_cost,
                ),
            )
            after = 0
            error = "MissingAccountsInAccountBalanceIntervals"
        elif operation == "deposit":
            after += amount
        else:
            after -= amount

        # A check for the resulting state fails; the pre-state check passes.
        txin = cluster.g_query.get_utxo_with_highest_amount(payer.address)
        for label, intervals in (
            ("after", {account.address: f"={after}"}),
            ("before", {} if certificates else {account.address: f"={ACCOUNT_BALANCE}"}),
        ):
            output, signed = account_utils.build_payment(
                cluster,
                name=f"{temp_template}_{label}",
                payer=payer,
                txin=txin,
                deposits={account.address: amount} if operation == "deposit" else None,
                withdrawals={account.address: amount} if operation == "withdrawal" else None,
                certificates=certificates,
                protocol_deposit=deposit_cost,
                signing_keys=() if operation == "deposit" else (account.skey_file,),
                intervals=intervals,
            )
            if label == "after":
                account_utils.reject_payment(
                    cluster, output, signed, errors=(error,), accounts=(account.address,)
                )
            else:
                account_utils.submit_payment(cluster, output, signed)
        assert account_utils.balance(cluster, account.address) == after

    @allure.link(helpers.get_vcs_link())
    @pytest.mark.testnets
    @pytest.mark.smoke
    def test_interval_map_for_key_and_script(
        self,
        cluster: clusterlib.ClusterLib,
        payer: clusterlib.AddressRecord,
        funded_account: clusterlib.AddressRecord,
    ):
        """Check multiple account assertions without their witnesses and reject atomically."""
        account_utils.require_cli_flag("--account-balance-interval")
        temp_template = common.get_test_id(cluster)
        script, signer = account_utils.native_account_script(cluster, f"{temp_template}_native")
        script_account = account_utils.register_script_account(
            cluster, payer, name=f"{temp_template}_script", script=script, signing_keys=(signer,)
        )
        key_account = funded_account.address
        txin = cluster.g_query.get_utxo_with_highest_amount(payer.address)
        amount = 100_000

        # An otherwise valid third-party credit must not be applied if one assertion fails.
        bad_output, bad_signed = account_utils.build_payment(
            cluster,
            name=f"{temp_template}_bad",
            payer=payer,
            txin=txin,
            deposits={key_account: amount},
            intervals={key_account: f"={ACCOUNT_BALANCE}", script_account: "=1"},
        )
        account_utils.reject_payment(
            cluster,
            bad_output,
            bad_signed,
            errors=("BalancesOutsideAccountBalanceIntervals",),
            accounts=(key_account, script_account),
        )

        output, signed = account_utils.build_payment(
            cluster,
            name=f"{temp_template}_good",
            payer=payer,
            txin=txin,
            deposits={key_account: amount},
            intervals={key_account: f"={ACCOUNT_BALANCE}", script_account: "=0"},
        )
        account_utils.submit_payment(cluster, output, signed)
        assert account_utils.balance(cluster, key_account) == ACCOUNT_BALANCE + amount
        assert account_utils.balance(cluster, script_account) == 0

    @allure.link(helpers.get_vcs_link())
    @pytest.mark.testnets
    @pytest.mark.smoke
    @pytest.mark.parametrize(
        ("interval", "raw_bounds", "valid"),
        (
            ("=0", None, True),
            (">=0,<1", None, True),
            ("<0", None, False),
            ("", (0, 0), False),
            ("", (1, 0), False),
        ),
    )
    def test_zero_and_unsatisfiable_intervals(
        self,
        cluster: clusterlib.ClusterLib,
        payer: clusterlib.AddressRecord,
        interval: str,
        raw_bounds: tuple[int, int] | None,
        valid: bool,
    ):
        """Check exact zero and reject representable intervals with no possible balance."""
        account_utils.require_cli_flag("--account-balance-interval")
        temp_template = common.get_test_id(cluster)
        account = account_utils.register_key_account(cluster, payer, f"{temp_template}_receiver")
        output, signed = account_utils.build_payment(
            cluster,
            name=f"{temp_template}_assert",
            payer=payer,
            txin=cluster.g_query.get_utxo_with_highest_amount(payer.address),
            intervals={account.address: interval} if interval else None,
        )
        if raw_bounds is not None:
            # The CLI's interval parser rejects equal or inverted bounds before signing.
            address_bytes = bytes.fromhex(helpers.decode_bech32(account.address))
            raw_body = sub_tx_utils.append_body_field(
                tx_file=output.out_file,
                out_file=pl.Path(f"{temp_template}_raw_interval.body"),
                key=26,
                value={address_bytes: list(raw_bounds)},
            )
            output = dataclasses.replace(output, out_file=raw_body)
            signed = cluster.g_transaction.sign_tx(
                tx_body_file=raw_body,
                signing_key_files=[payer.skey_file],
                tx_name=f"{temp_template}_raw_interval",
            )
        if valid:
            account_utils.submit_payment(cluster, output, signed)
        else:
            account_utils.reject_payment(
                cluster,
                output,
                signed,
                errors=("BalancesOutsideAccountBalanceIntervals",),
                accounts=(account.address,),
            )
        assert account_utils.balance(cluster, account.address) == 0

    @allure.link(helpers.get_vcs_link())
    @pytest.mark.testnets
    @pytest.mark.smoke
    @pytest.mark.parametrize("level", ("parent", "child", "starting"))
    def test_invalid_balance_interval_account(
        self,
        cluster: clusterlib.ClusterLib,
        payer: clusterlib.AddressRecord,
        child_payers: list[clusterlib.AddressRecord],
        funded_account: clusterlib.AddressRecord,
        subtests: pytest_subtests.SubTests,
        level: str,
    ):
        """Check registration, network, and balance failures independently at each level."""
        flag = "--account-balance-interval"
        interval_kind = "AccountBalanceIntervals"
        if level == "starting":
            flag = "--starting-account-balance-interval"
            interval_kind = "StartingAccountBalanceIntervals"
        account_utils.require_cli_flag(flag, child=level == "child")
        temp_template = common.get_test_id(cluster)
        address = funded_account.address
        missing = cluster.g_stake_address.gen_stake_addr_and_keys(name=f"{temp_template}_missing")
        participant = child_payers[0]
        child_input = cluster.g_query.get_utxo_with_highest_amount(participant.address)
        parent_input = cluster.g_query.get_utxo_with_highest_amount(payer.address)
        cases = (
            ("network", account_utils.other_network(address), ACCOUNT_BALANCE, "WrongNetworkIn"),
            ("registration", missing.address, 0, "MissingAccountsIn"),
            ("balance", address, ACCOUNT_BALANCE + 1, "BalancesOutside"),
            ("valid", address, ACCOUNT_BALANCE, ""),
        )
        for label, recipient, amount, error_prefix in cases:
            with subtests.test(failure=label):
                intervals = {recipient: f"={amount}"}
                children: tuple[sub_tx_utils.SignedChild, ...] = ()
                if level == "child":
                    children = (
                        account_utils.build_child_payment(
                            cluster,
                            name=f"{temp_template}_{label}_child",
                            payer=participant,
                            txin=child_input,
                            intervals=intervals,
                        ),
                    )
                output, signed = account_utils.build_payment(
                    cluster,
                    name=f"{temp_template}_{label}_parent",
                    payer=payer,
                    txin=parent_input,
                    intervals=intervals if level == "parent" else None,
                    starting_intervals=intervals if level == "starting" else None,
                    children=children,
                )
                if error_prefix:
                    account_utils.reject_payment(
                        cluster,
                        output,
                        signed,
                        errors=(f"{error_prefix}{interval_kind}",),
                        accounts=(address, missing.address),
                        children=children,
                    )
                else:
                    account_utils.submit_payment(cluster, output, signed, children=children)
        assert account_utils.balance(cluster, address) == ACCOUNT_BALANCE


class TestNestedAccounts:
    """Check registration and available funds across a nested transaction."""

    @allure.link(helpers.get_vcs_link())
    @pytest.mark.testnets
    @pytest.mark.smoke
    def test_child_credit_visible_to_assertion_only(
        self,
        cluster: clusterlib.ClusterLib,
        payer: clusterlib.AddressRecord,
        child_payers: list[clusterlib.AddressRecord],
    ):
        """A child can assert a prior credit even when it cannot withdraw that credit."""
        account_utils.require_cli_flag("--direct-deposit", child=True)
        account_utils.require_cli_flag("--account-balance-interval", child=True)
        name = common.get_test_id(cluster)
        account = account_utils.register_key_account(cluster, payer, f"{name}_receiver")
        address = account.address
        amount = 100_000
        depositor, observer = child_payers
        credit = account_utils.build_child_payment(
            cluster,
            name=f"{name}_credit",
            payer=depositor,
            txin=cluster.g_query.get_utxo_with_highest_amount(depositor.address),
            deposits={address: amount},
        )
        observer_input = cluster.g_query.get_utxo_with_highest_amount(observer.address)
        parent_input = cluster.g_query.get_utxo_with_highest_amount(payer.address)
        for withdraw in (True, False):
            label = f"{name}_{'withdraw' if withdraw else 'observe'}"
            assertion = account_utils.build_child_payment(
                cluster,
                name=f"{label}_child",
                payer=observer,
                txin=observer_input,
                intervals={address: f"={amount}"},
                withdrawals={address: 1} if withdraw else None,
                signing_keys=(account.skey_file,) if withdraw else (),
            )
            children = (credit, assertion)
            output, signed = account_utils.build_payment(
                cluster, name=label, payer=payer, txin=parent_input, children=children
            )
            if withdraw:
                account_utils.reject_payment(
                    cluster,
                    output,
                    signed,
                    errors=("WithdrawalAmountsExceedingOriginalBalance",),
                    accounts=(address,),
                    children=children,
                )
            else:
                account_utils.submit_payment(cluster, output, signed, children=children)
        assert account_utils.balance(cluster, address) == amount

    @allure.link(helpers.get_vcs_link())
    @pytest.mark.testnets
    @pytest.mark.smoke
    def test_parent_withdrawal_respects_original_balance(
        self,
        cluster: clusterlib.ClusterLib,
        payer: clusterlib.AddressRecord,
        child_payers: list[clusterlib.AddressRecord],
        funded_account: clusterlib.AddressRecord,
    ):
        """Bound combined child and parent withdrawals by the original balance.

        The child debits 60 and credits 30. The parent sees enough for either
        withdrawal, but only the smaller amount keeps the aggregate in bounds.
        """
        account_utils.require_cli_flag("--direct-deposit", child=True)
        temp_template = common.get_test_id(cluster)
        participant = child_payers[0]
        address = funded_account.address
        signers = (funded_account.skey_file,)
        children = (
            account_utils.build_child_payment(
                cluster,
                name=f"{temp_template}_child",
                payer=participant,
                txin=cluster.g_query.get_utxo_with_highest_amount(participant.address),
                deposits={address: 30},
                withdrawals={address: 60},
                signing_keys=signers,
            ),
        )
        parent_input = cluster.g_query.get_utxo_with_highest_amount(payer.address)
        for excess in (1, 0):
            output, signed = account_utils.build_payment(
                cluster,
                name=f"{temp_template}_parent_{excess}",
                payer=payer,
                txin=parent_input,
                withdrawals={address: ACCOUNT_BALANCE - 60 + excess},
                signing_keys=signers,
                children=children,
            )
            if excess:
                account_utils.reject_payment(
                    cluster,
                    output,
                    signed,
                    errors=("WithdrawalAmountsExceedingOriginalBalance",),
                    accounts=(address,),
                    children=children,
                )
            else:
                account_utils.submit_payment(cluster, output, signed, children=children)
        assert account_utils.balance(cluster, address) == 30

    @allure.link(helpers.get_vcs_link())
    @pytest.mark.testnets
    @pytest.mark.smoke
    def test_intervals_see_earlier_registration(
        self,
        cluster: clusterlib.ClusterLib,
        payer: clusterlib.AddressRecord,
        child_payers: list[clusterlib.AddressRecord],
        subtests: pytest_subtests.SubTests,
    ):
        """A child registration is visible to later levels but absent from the start state."""
        account_utils.require_cli_flag("--starting-account-balance-interval")
        account_utils.require_cli_flag("--account-balance-interval", child=True)
        temp_template = common.get_test_id(cluster)
        account = cluster.g_stake_address.gen_stake_addr_and_keys(name=f"{temp_template}_receiver")
        deposit = cluster.g_query.get_address_deposit()
        cert = cluster.g_stake_address.gen_stake_addr_registration_cert(
            addr_name=temp_template, stake_vkey_file=account.vkey_file, deposit_amt=deposit
        )
        first_payer, second_payer = child_payers
        first_input = cluster.g_query.get_utxo_with_highest_amount(first_payer.address)
        second_input = cluster.g_query.get_utxo_with_highest_amount(second_payer.address)
        parent_input = cluster.g_query.get_utxo_with_highest_amount(payer.address)
        assertion = {account.address: "=0"}

        for label in ("registering_child", "starting", "valid"):
            with subtests.test(assertion=label):
                children = (
                    account_utils.build_child_payment(
                        cluster,
                        name=f"{temp_template}_{label}_register",
                        payer=first_payer,
                        txin=first_input,
                        certificates=(cert,),
                        protocol_deposit=deposit,
                        signing_keys=(account.skey_file,),
                        intervals=assertion if label == "registering_child" else None,
                    ),
                    account_utils.build_child_payment(
                        cluster,
                        name=f"{temp_template}_{label}_assert",
                        payer=second_payer,
                        txin=second_input,
                        intervals=assertion,
                    ),
                )
                output, signed = account_utils.build_payment(
                    cluster,
                    name=f"{temp_template}_{label}_parent",
                    payer=payer,
                    txin=parent_input,
                    children=children,
                    intervals=assertion,
                    starting_intervals=assertion if label == "starting" else None,
                )
                if label == "valid":
                    account_utils.submit_payment(cluster, output, signed, children=children)
                    assert account_utils.balance(cluster, account.address) == 0
                    assert (
                        cluster.g_query.get_stake_addr_info(account.address).registration_deposit
                        == deposit
                    )
                else:
                    error = (
                        "MissingAccountsInStartingAccountBalanceIntervals"
                        if label == "starting"
                        else "SubMissingAccountsInAccountBalanceIntervals"
                    )
                    account_utils.reject_payment(
                        cluster,
                        output,
                        signed,
                        errors=(error,),
                        accounts=(account.address,),
                        children=children,
                    )


class TestAccountWireFormat:
    """Check that the CLI preserves Dijkstra account fields through serialization."""

    @allure.link(helpers.get_vcs_link())
    @pytest.mark.testnets
    @pytest.mark.smoke
    def test_account_operations_require_payment_input(
        self,
        cluster: clusterlib.ClusterLib,
        payer: clusterlib.AddressRecord,
        funded_account: clusterlib.AddressRecord,
    ):
        """Account credits and withdrawals cannot replace a spending input or carry a datum."""
        name = common.get_test_id(cluster)
        sender = funded_account.address
        receiver = account_utils.register_key_account(cluster, payer, f"{name}_receiver").address
        debit = 3_000_000
        credit = 100_000
        account_utils.deposit_to_account(
            cluster, payer, name=f"{name}_fund", address=sender, amount=debit
        )
        txin = cluster.g_query.get_utxo_with_highest_amount(payer.address)
        output, signed = account_utils.build_payment(
            cluster,
            name=f"{name}_valid",
            payer=payer,
            txin=txin,
            deposits={receiver: credit},
            withdrawals={sender: debit},
            signing_keys=(funded_account.skey_file,),
        )

        # Remove the input and its contribution to change, keeping value conserved.
        empty_inputs = sub_tx_utils.replace_body_field(
            tx_file=output.out_file,
            out_file=pl.Path(f"{name}_empty_inputs.body"),
            key=0,
            value_cbor=cbor2.dumps(cbor2.CBORTag(258, [])),
        )
        no_input = sub_tx_utils.replace_body_field(
            tx_file=empty_inputs,
            out_file=pl.Path(f"{name}_no_input.body"),
            key=1,
            value_cbor=cbor2.dumps(
                [[bytes.fromhex(helpers.decode_bech32(payer.address)), debit - credit - output.fee]]
            ),
        )
        no_input_signed = cluster.g_transaction.sign_tx(
            tx_body_file=no_input,
            tx_name=f"{name}_no_input",
            signing_key_files=[funded_account.skey_file],
        )
        account_utils.reject_payment(
            cluster,
            dataclasses.replace(output, out_file=no_input),
            no_input_signed,
            # Node 11.3 rejects an empty spending set in its mempool precheck.
            errors=("AllInputsAreSpent", "InputSetEmptyUTxO"),
            accounts=(sender, receiver),
        )

        # Neither the deposit coin nor a reward address can encode a datum-bearing output.
        datum_deposit = sub_tx_utils.replace_body_field(
            tx_file=output.out_file,
            out_file=pl.Path(f"{name}_datum_deposit.body"),
            key=25,
            value_cbor=cbor2.dumps({bytes.fromhex(helpers.decode_bech32(receiver)): [credit, 0]}),
        )
        with pytest.raises(clusterlib.CLIError) as excinfo:
            cluster.g_transaction.sign_tx(
                tx_body_file=datum_deposit,
                tx_name=f"{name}_datum_deposit",
                signing_key_files=output.tx_files.signing_key_files,
            )
        error = str(excinfo.value)
        with common.allow_unstable_error_messages():
            assert "DeserialiseFailure" in error, error

        with pytest.raises(clusterlib.CLIError) as excinfo:
            cluster.cli(
                [
                    "transaction",
                    "build-raw",
                    "--tx-in",
                    f"{txin.utxo_hash}#{txin.utxo_ix}",
                    "--tx-out",
                    f"{receiver}+2000000",
                    "--tx-out-inline-datum-value",
                    "0",
                    "--fee",
                    str(output.fee),
                    "--out-file",
                    f"{name}_reward_output.body",
                ]
            )
        error = str(excinfo.value)
        with common.allow_unstable_error_messages():
            assert "invalid address" in error and "--tx-out" in error, error

        account_utils.submit_payment(cluster, output, signed)
        assert account_utils.balance(cluster, sender) == ACCOUNT_BALANCE
        assert account_utils.balance(cluster, receiver) == credit

    @allure.link(helpers.get_vcs_link())
    @pytest.mark.testnets
    @pytest.mark.smoke
    def test_account_interval_cddl(
        self,
        cluster: clusterlib.ClusterLib,
        payer: clusterlib.AddressRecord,
        child_payers: list[clusterlib.AddressRecord],
        funded_account: clusterlib.AddressRecord,
        subtests: pytest_subtests.SubTests,
    ):
        """Check malformed account field decoding and submit legal boundary values."""
        account_utils.require_cli_flag("--starting-account-balance-interval")
        account_utils.require_cli_flag("--account-balance-interval", child=True)
        name = common.get_test_id(cluster)
        empty_account = account_utils.register_key_account(cluster, payer, f"{name}_empty")
        address = funded_account.address
        account_bytes = bytes.fromhex(helpers.decode_bech32(address))
        empty_bytes = bytes.fromhex(helpers.decode_bech32(empty_account.address))
        maximum = 2**64 - 1
        txin = cluster.g_query.get_utxo_with_highest_amount(payer.address)
        seed, _ = account_utils.build_payment(cluster, name=f"{name}_seed", payer=payer, txin=txin)

        # These bodies are structurally malformed and must fail before authorization.
        cases: tuple[tuple[str, int, dict[bytes, object], str], ...] = (
            ("no_bounds", 26, {account_bytes: [None, None]}, "bounds cannot be nil"),
            ("negative", 26, {account_bytes: -1}, "expected list"),
            ("too_large", 26, {account_bytes: maximum + 1}, "expected list"),
            ("wrong_shape", 26, {account_bytes: [0, 1, 2]}, "Size mismatch"),
            ("empty_deposits", 25, {}, "must be non-empty"),
            ("empty_intervals", 26, {}, "must be non-empty"),
            ("empty_start", 27, {}, "must be non-empty"),
        )
        for label, field, value, reason in cases:
            with subtests.test(cddl=label):
                body = sub_tx_utils.append_body_field(
                    tx_file=seed.out_file,
                    out_file=pl.Path(f"{name}_{label}.body"),
                    key=field,
                    value=value,
                )
                with pytest.raises(clusterlib.CLIError) as excinfo:
                    cluster.g_transaction.sign_tx(
                        tx_body_file=body,
                        tx_name=f"{name}_{label}",
                        signing_key_files=[payer.skey_file],
                    )
                error = str(excinfo.value)
                with common.allow_unstable_error_messages():
                    assert "DeserialiseFailure" in error and reason in error, error

        participant = child_payers[0]
        child = account_utils.build_child_payment(
            cluster,
            name=f"{name}_child",
            payer=participant,
            txin=cluster.g_query.get_utxo_with_highest_amount(participant.address),
        )
        child_body = sub_tx_utils.append_body_field(
            tx_file=child.output.out_file,
            out_file=pl.Path(f"{name}_child_starting.body"),
            key=27,
            value={empty_bytes: 0},
        )
        with pytest.raises(clusterlib.CLIError) as excinfo:
            cluster.g_sub_transaction.sign_tx(
                sub_tx_file=child_body,
                tx_name=f"{name}_child_starting",
                signing_key_files=[participant.skey_file],
            )
        error = str(excinfo.value)
        with common.allow_unstable_error_messages():
            assert "DeserialiseFailure" in error and "27" in error, error

        output, signed = account_utils.build_payment(
            cluster,
            name=f"{name}_valid",
            payer=payer,
            txin=txin,
            intervals={address: f"<{maximum}", empty_account.address: "=0"},
            starting_intervals={empty_account.address: "=0"},
        )
        body = cbor2.loads(bytes.fromhex(json.loads(signed.read_text())["cborHex"]))[0]
        assert body[26] == {account_bytes: [None, maximum], empty_bytes: 0}
        assert body[27] == {empty_bytes: 0}
        account_utils.submit_payment(cluster, output, signed)
        assert account_utils.balance(cluster, address) == ACCOUNT_BALANCE
        assert account_utils.balance(cluster, empty_account.address) == 0

    @allure.link(helpers.get_vcs_link())
    @pytest.mark.testnets
    @pytest.mark.smoke
    def test_account_fields_round_trip(
        self,
        cluster: clusterlib.ClusterLib,
        payer: clusterlib.AddressRecord,
        child_payers: list[clusterlib.AddressRecord],
        funded_account: clusterlib.AddressRecord,
    ):
        """Preserve zero withdrawals, account addresses, interval forms, and field placement."""
        account_utils.require_cli_flag("--starting-account-balance-interval")
        account_utils.require_cli_flag("--account-balance-interval", child=True)
        account_utils.require_cli_flag("--direct-deposit", child=True)
        temp_template = common.get_test_id(cluster)
        participant = child_payers[0]
        first = funded_account.address
        second = account_utils.register_key_account(
            cluster, payer, f"{temp_template}_second"
        ).address
        children = (
            account_utils.build_child_payment(
                cluster,
                name=f"{temp_template}_child",
                payer=participant,
                txin=cluster.g_query.get_utxo_with_highest_amount(participant.address),
                deposits={second: 2},
                intervals={first: f">={ACCOUNT_BALANCE},<{ACCOUNT_BALANCE + 1}"},
            ),
        )
        output, signed = account_utils.build_payment(
            cluster,
            name=f"{temp_template}_parent",
            payer=payer,
            txin=cluster.g_query.get_utxo_with_highest_amount(payer.address),
            deposits={first: 1},
            withdrawals={first: 0},
            signing_keys=(funded_account.skey_file,),
            intervals={first: f"={ACCOUNT_BALANCE}", second: ">=2"},
            starting_intervals={second: "<1"},
            children=children,
        )

        # Re-read the signed transaction through the CLI and check that its body survives.
        round_trip = cluster.g_transaction.sign_tx(
            tx_file=signed,
            signing_key_files=[payer.skey_file, funded_account.skey_file],
            tx_name=f"{temp_template}_round_trip",
        )
        original = cbor2.loads(bytes.fromhex(json.loads(signed.read_text())["cborHex"]))[0]
        body = cbor2.loads(bytes.fromhex(json.loads(round_trip.read_text())["cborHex"]))[0]
        assert body == original
        first_bytes = bytes.fromhex(helpers.decode_bech32(first))
        second_bytes = bytes.fromhex(helpers.decode_bech32(second))
        assert body[5] == {first_bytes: 0}
        assert body[25] == {first_bytes: 1}
        assert body[26] == {first_bytes: ACCOUNT_BALANCE, second_bytes: [2, None]}
        assert body[27] == {second_bytes: [None, 1]}
        child_body = body[23][0][0]
        assert child_body[25] == {second_bytes: 2}
        assert child_body[26] == {first_bytes: [ACCOUNT_BALANCE, ACCOUNT_BALANCE + 1]}
        assert 27 not in child_body
        assert cluster.g_transaction.get_txid(tx_file=round_trip) == cluster.g_transaction.get_txid(
            tx_file=signed
        )

        account_utils.submit_payment(cluster, output, round_trip, children=children)
        assert account_utils.balance(cluster, first) == ACCOUNT_BALANCE + 1
        assert account_utils.balance(cluster, second) == 2
