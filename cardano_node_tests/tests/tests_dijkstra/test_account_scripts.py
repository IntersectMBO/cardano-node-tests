"""Verify script-backed Dijkstra accounts and legacy withdrawal compatibility."""

import dataclasses
import pathlib as pl
import typing as tp

import allure
import pytest
from cardano_clusterlib import clusterlib

from cardano_node_tests.cluster_management import cluster_management
from cardano_node_tests.tests import addrs_common
from cardano_node_tests.tests import common
from cardano_node_tests.tests import markers
from cardano_node_tests.tests import plutus_common
from cardano_node_tests.tests.tests_dijkstra import account_utils
from cardano_node_tests.utils import helpers
from cardano_node_tests.utils.versions import VERSIONS

pytestmark = pytest.mark.skipif(
    VERSIONS.transaction_era < VERSIONS.DIJKSTRA_FIRST,
    reason="Account payments require Dijkstra or later",
)

PLUTUS_SCRIPTS = {
    "v1": plutus_common.STAKE_GUESS_42_PLUTUS_V1,
    "v2": plutus_common.STAKE_PLUTUS_V2,
    "v3": plutus_common.ALWAYS_SUCCEEDS_PLUTUS_V3,
    "v4": plutus_common.ALWAYS_SUCCEEDS_PLUTUS_V4,
}
LEGACY_VERSIONS = ("v1", "v2", "v3")
LEGACY_PARTIAL_ERRORS = (
    "WithdrawalPositiveNonDrainingAmountsInLegacyMode",
    "WithdrawalAmountsInexactInLegacyMode",
)


@dataclasses.dataclass(frozen=True)
class ScriptAccount:
    """Keep the registered account and the independent fee and collateral funding."""

    cluster: clusterlib.ClusterLib
    address: str
    payer: clusterlib.AddressRecord
    collateral_owner: clusterlib.AddressRecord
    collateral: list[clusterlib.UTXOData]
    script: pl.Path
    redeemer: str
    native_signers: tuple[pl.Path, ...]

    @property
    def signing_keys(self) -> tuple[pl.Path, ...]:
        """Return the script signers or the collateral owner's key."""
        return (self.collateral_owner.skey_file,) if self.redeemer else self.native_signers

    def withdrawal(
        self, amount: int, *, redeemer: str | None = None
    ) -> clusterlib.ScriptWithdrawal:
        """Construct an authorized withdrawal with an optional replacement redeemer."""
        return clusterlib.ScriptWithdrawal(
            txout=clusterlib.TxOut(address=self.address, amount=amount),
            script_file=self.script,
            collaterals=self.collateral if self.redeemer else (),
            redeemer_value=self.redeemer if redeemer is None else redeemer,
            execution_units=(20_000_000, 100_000) if self.redeemer else None,
        )


@pytest.fixture
def script_account(
    cluster_manager: cluster_management.ClusterManager, script_version: str
) -> tp.Generator[ScriptAccount]:
    """Register a script credential and deregister it before releasing its resource lock."""
    account_utils.require_cli_flag("--direct-deposit")
    script = PLUTUS_SCRIPTS.get(script_version)
    if script is not None:
        cluster = cluster_manager.get(
            lock_resources=[helpers.checksum(script)],
            use_resources=[cluster_management.Resources.PLUTUS],
        )
    else:
        cluster = cluster_manager.get()
    temp_template = common.get_test_id(cluster)
    payer, collateral_owner = addrs_common.get_payment_addrs(
        name_template=f"{temp_template}_script_funds",
        cluster_manager=cluster_manager,
        cluster_obj=cluster,
        num=2,
        amount=20_000_000,
        min_amount=10_000_000,
        caching_key=helpers.get_current_line_str(),
    )
    native_signers = ()
    redeemer = ""
    collateral = []
    if script is None:
        script, signer = account_utils.native_account_script(cluster, f"{temp_template}_native")
        native_signers = (signer,)
    else:
        collateral = [account_utils.get_payment_input(cluster, collateral_owner)]
        redeemer = "42"

    # The registration may execute the script; the test's deposit must not.
    with cluster_manager.respin_on_failure():
        address = account_utils.register_script_account(
            cluster,
            payer,
            name=f"{temp_template}_script",
            script=script,
            signing_keys=(collateral_owner.skey_file,) if redeemer else native_signers,
            collateral=collateral,
            redeemer=redeemer,
        )
    account = ScriptAccount(
        cluster, address, payer, collateral_owner, collateral, script, redeemer, native_signers
    )
    try:
        yield account
    finally:
        with cluster_manager.respin_on_failure():
            state = cluster.g_query.get_stake_addr_info(address)
            cert = cluster.g_stake_address.gen_stake_addr_deregistration_cert(
                addr_name=f"{temp_template}_cleanup",
                stake_script_file=script,
                deposit_amt=state.registration_deposit,
            )
            cluster.g_transaction.send_tx(
                src_address=payer.address,
                tx_name=f"{temp_template}_cleanup",
                txins=[account_utils.get_payment_input(cluster, payer)],
                tx_files=clusterlib.TxFiles(
                    signing_key_files=[payer.skey_file, *account.signing_keys]
                ),
                complex_certs=[
                    clusterlib.ComplexCert(
                        certificate_file=cert,
                        script_file=script,
                        collaterals=collateral,
                        redeemer_value=redeemer,
                        execution_units=(20_000_000, 100_000) if redeemer else None,
                    )
                ],
                script_withdrawals=[account.withdrawal(state.reward_account_balance)]
                if state.reward_account_balance
                else [],
                deposit=-state.registration_deposit,
                fee=500_000,
            )
            assert not cluster.g_query.get_stake_addr_info(address)


@pytest.fixture
def independent_payer(
    cluster_manager: cluster_management.ClusterManager, script_account: ScriptAccount
) -> clusterlib.AddressRecord:
    """Fund a payer with a separate input for a child or third-party deposit."""
    cluster = script_account.cluster
    return addrs_common.get_payment_addr(
        name_template=f"{common.get_test_id(cluster)}_participant",
        cluster_manager=cluster_manager,
        cluster_obj=cluster,
        amount=8_000_000,
        min_amount=5_000_000,
        caching_key=helpers.get_current_line_str(),
    )


class TestScriptAccountDeposits:
    """Verify that direct deposits do not authorize against the receiving script."""

    @allure.link(helpers.get_vcs_link())
    @pytest.mark.testnets
    @pytest.mark.smoke
    @pytest.mark.parametrize(
        "script_version", ("native", pytest.param("v1", marks=pytest.mark.plutus))
    )
    def test_direct_deposit_to_script(self, script_account: ScriptAccount):
        """Credit a registered native or Plutus script without a script, signer, or redeemer."""
        account = script_account
        account_utils.deposit_to_account(
            account.cluster,
            account.payer,
            name=f"{common.get_test_id(account.cluster)}_deposit",
            address=account.address,
            amount=1,
        )
        assert account_utils.balance(account.cluster, account.address) == 1


class TestScriptAccountWithdrawals:
    """Check account withdrawals against native and Plutus credentials."""

    @allure.link(helpers.get_vcs_link())
    @pytest.mark.testnets
    @pytest.mark.smoke
    @pytest.mark.parametrize(
        "script_version",
        (
            "native",
            pytest.param("v4", marks=(pytest.mark.plutus, markers.SKIPIF_PLUTUSV4_UNUSABLE)),
        ),
    )
    def test_partial_script_withdrawal(self, script_account: ScriptAccount):
        """Authorize a non-draining withdrawal using a native or V4 stake script."""
        account = script_account
        cluster = account.cluster
        temp_template = common.get_test_id(cluster)
        account_utils.deposit_to_account(
            cluster,
            account.payer,
            name=f"{temp_template}_seed",
            address=account.address,
            amount=100,
        )

        output, signed = account_utils.build_payment(
            cluster,
            name=f"{temp_template}_withdraw",
            payer=account.payer,
            txin=account_utils.get_payment_input(cluster, account.payer),
            script_withdrawal=account.withdrawal(40),
            signing_keys=account.signing_keys,
        )
        account_utils.submit_payment(cluster, output, signed)
        assert account_utils.balance(cluster, account.address) == 60

    @allure.link(helpers.get_vcs_link())
    @pytest.mark.testnets
    @pytest.mark.smoke
    @pytest.mark.parametrize(
        "script_version", ("native", pytest.param("v1", marks=pytest.mark.plutus))
    )
    def test_explicit_zero_requires_script(self, script_account: ScriptAccount):
        """Require the script witness even when no funds leave the account."""
        account = script_account
        cluster = account.cluster
        temp_template = common.get_test_id(cluster)
        txin = account_utils.get_payment_input(cluster, account.payer)
        output, signed = account_utils.build_payment(
            cluster,
            name=f"{temp_template}_missing",
            payer=account.payer,
            txin=txin,
            withdrawals={account.address: 0},
        )
        account_utils.reject_payment(
            cluster,
            output,
            signed,
            errors=("MissingScriptWitnessesUTXOW",),
            accounts=(account.address,),
        )

        output, signed = account_utils.build_payment(
            cluster,
            name=f"{temp_template}_authorized",
            payer=account.payer,
            txin=txin,
            script_withdrawal=account.withdrawal(0),
            signing_keys=account.signing_keys,
        )
        account_utils.submit_payment(cluster, output, signed)
        assert account_utils.balance(cluster, account.address) == 0


class TestLegacyAccountWithdrawals:
    """Keep legacy script execution compatible with account funding and nesting."""

    @allure.link(helpers.get_vcs_link())
    @pytest.mark.plutus
    @pytest.mark.testnets
    @pytest.mark.parametrize("script_version", LEGACY_VERSIONS)
    def test_legacy_full_balance_after_child(
        self, script_account: ScriptAccount, independent_payer: clusterlib.AddressRecord
    ):
        """Check legacy full-or-zero withdrawals against the balance left by the child."""
        account = script_account
        cluster = account.cluster
        temp_template = common.get_test_id(cluster)
        key_account = account_utils.register_key_account(
            cluster, account.payer, f"{temp_template}_receiver"
        )
        address = key_account.address
        account_utils.deposit_to_account(
            cluster, account.payer, name=f"{temp_template}_seed", address=address, amount=100
        )

        # Restore the starting balance between the two accepted batches.
        for withdrawal in (69, 0, 70):
            children = (
                account_utils.build_child_payment(
                    cluster,
                    name=f"{temp_template}_child_{withdrawal}",
                    payer=independent_payer,
                    txin=account_utils.get_payment_input(cluster, independent_payer),
                    withdrawals={address: 30},
                    signing_keys=(key_account.skey_file,),
                ),
            )
            output, signed = account_utils.build_payment(
                cluster,
                name=f"{temp_template}_parent_{withdrawal}",
                payer=account.payer,
                txin=account_utils.get_payment_input(cluster, account.payer),
                withdrawals={address: withdrawal},
                script_withdrawal=account.withdrawal(0),
                signing_keys=(key_account.skey_file, *account.signing_keys),
                children=children,
            )
            if withdrawal == 69:
                account_utils.reject_payment(
                    cluster,
                    output,
                    signed,
                    errors=LEGACY_PARTIAL_ERRORS,
                    accounts=(address, account.address),
                    children=children,
                )
                continue
            account_utils.submit_payment(cluster, output, signed, children=children)
            assert account_utils.balance(cluster, address) == 70 - withdrawal
            if withdrawal == 0:
                account_utils.deposit_to_account(
                    cluster,
                    account.payer,
                    name=f"{temp_template}_restore",
                    address=address,
                    amount=30,
                )

    @allure.link(helpers.get_vcs_link())
    @pytest.mark.plutus
    @pytest.mark.testnets
    @pytest.mark.parametrize("script_version", LEGACY_VERSIONS)
    def test_isolate_deposits_from_legacy_context(
        self, script_account: ScriptAccount, independent_payer: clusterlib.AddressRecord
    ):
        """Put new account operations in a child while executing legacy Plutus in the parent."""
        account = script_account
        cluster = account.cluster
        temp_template = common.get_test_id(cluster)
        account_utils.require_cli_flag("--direct-deposit", child=True)
        key_account = account_utils.register_key_account(
            cluster, account.payer, f"{temp_template}_key_account"
        )
        account_utils.deposit_to_account(
            cluster,
            account.payer,
            name=f"{temp_template}_seed",
            address=key_account.address,
            amount=100,
        )
        txin = account_utils.get_payment_input(cluster, account.payer)
        child_input = account_utils.get_payment_input(cluster, independent_payer)
        accounts = (account.address, key_account.address)

        children = (
            account_utils.build_child_payment(
                cluster,
                name=f"{temp_template}_legacy_child",
                payer=independent_payer,
                txin=child_input,
                script_withdrawal=account.withdrawal(0),
            ),
        )
        output, signed = account_utils.build_payment(
            cluster,
            name=f"{temp_template}_legacy_child_parent",
            payer=account.payer,
            txin=txin,
            children=children,
            collateral=account.collateral,
            signing_keys=account.signing_keys,
        )
        account_utils.reject_payment(
            cluster,
            output,
            signed,
            errors=("UnsupportedScriptInSubTx",),
            accounts=accounts,
            children=children,
        )

        # A parent with legacy execution cannot directly use the direct deposit field.
        output, signed = account_utils.build_payment(
            cluster,
            name=f"{temp_template}_parent_deposit",
            payer=account.payer,
            txin=txin,
            deposits={account.address: 1},
            script_withdrawal=account.withdrawal(0),
            signing_keys=account.signing_keys,
        )
        account_utils.reject_payment(
            cluster, output, signed, errors=("DirectDepositsNotSupported",), accounts=accounts
        )

        # Both levels balance independently. The older script sees only the parent withdrawal.
        children = (
            account_utils.build_child_payment(
                cluster,
                name=f"{temp_template}_account_child",
                payer=independent_payer,
                txin=child_input,
                deposits={account.address: 1},
                withdrawals={key_account.address: 40},
                signing_keys=(key_account.skey_file,),
            ),
        )
        output, signed = account_utils.build_payment(
            cluster,
            name=f"{temp_template}_compatible_parent",
            payer=account.payer,
            txin=txin,
            children=children,
            script_withdrawal=account.withdrawal(0),
            signing_keys=account.signing_keys,
        )
        account_utils.submit_payment(cluster, output, signed, children=children)
        assert account_utils.balance(cluster, account.address) == 1
        assert account_utils.balance(cluster, key_account.address) == 60

    @allure.link(helpers.get_vcs_link())
    @pytest.mark.plutus
    @pytest.mark.testnets
    @pytest.mark.smoke
    @pytest.mark.parametrize("script_version", ("v1",))
    def test_signed_zero_withdrawal_survives_deposit(
        self, cluster_manager: cluster_management.ClusterManager, script_account: ScriptAccount
    ):
        """Sign at zero, credit the account independently, and execute the original withdrawal."""
        account = script_account
        cluster = account.cluster
        temp_template = common.get_test_id(cluster)
        depositor = addrs_common.get_payment_addr(
            name_template=f"{temp_template}_depositor",
            cluster_manager=cluster_manager,
            cluster_obj=cluster,
            amount=8_000_000,
            min_amount=5_000_000,
            caching_key=helpers.get_current_line_str(),
        )
        txin = account_utils.get_payment_input(cluster, account.payer)
        good_output, good_signed = account_utils.build_payment(
            cluster,
            name=f"{temp_template}_good",
            payer=account.payer,
            txin=txin,
            script_withdrawal=account.withdrawal(0),
            signing_keys=account.signing_keys,
        )
        bad_output, bad_signed = account_utils.build_payment(
            cluster,
            name=f"{temp_template}_bad",
            payer=account.payer,
            txin=txin,
            script_withdrawal=account.withdrawal(0, redeemer="43"),
            signing_keys=account.signing_keys,
        )
        assert account_utils.balance(cluster, account.address) == 0
        account_utils.deposit_to_account(
            cluster, depositor, name=f"{temp_template}_credit", address=account.address, amount=1
        )

        # A wrong redeemer shows the script still runs when the requested amount is zero.
        account_utils.reject_payment(
            cluster,
            bad_output,
            bad_signed,
            errors=("The PlutusV1 script failed",),
            accounts=(account.address,),
        )
        account_utils.submit_payment(cluster, good_output, good_signed)
        assert account_utils.balance(cluster, account.address) == 1

    @allure.link(helpers.get_vcs_link())
    @pytest.mark.plutus
    @pytest.mark.testnets
    @pytest.mark.parametrize("script_version", LEGACY_VERSIONS)
    def test_legacy_withdrawal_amounts(self, script_account: ScriptAccount, script_version: str):
        """Accept zero or full withdrawals, and reject partial ones even for an unrelated script."""
        account = script_account
        cluster = account.cluster
        temp_template = common.get_test_id(cluster)
        amount = 100
        account_utils.deposit_to_account(
            cluster,
            account.payer,
            name=f"{temp_template}_seed",
            address=account.address,
            amount=amount,
        )

        # A legacy script also imposes the full-or-zero rule on a key account.
        key_account = account_utils.register_key_account(
            cluster, account.payer, f"{temp_template}_key_account"
        )
        account_utils.deposit_to_account(
            cluster,
            account.payer,
            name=f"{temp_template}_seed_key",
            address=key_account.address,
            amount=amount,
        )
        spending_script = plutus_common.ALWAYS_SUCCEEDS[script_version].script_file
        script_address = cluster.g_address.gen_payment_addr(
            addr_name=f"{temp_template}_spending", payment_script_file=spending_script
        )
        funding = cluster.g_transaction.send_tx(
            src_address=account.payer.address,
            tx_name=f"{temp_template}_lock",
            tx_files=clusterlib.TxFiles(signing_key_files=[account.payer.skey_file]),
            txouts=[
                clusterlib.TxOut(address=script_address, amount=2_000_000, datum_hash_value="42")
            ],
        )
        script_inputs = clusterlib.filter_utxos(
            cluster.g_query.get_utxo(tx_raw_output=funding), address=script_address
        )
        assert len(script_inputs) == 1
        output = cluster.g_transaction.build_raw_tx_bare(
            out_file=f"{temp_template}_unrelated.body",
            txouts=[clusterlib.TxOut(address=account.payer.address, amount=1_500_001)],
            tx_files=clusterlib.TxFiles(),
            fee=500_000,
            collateral_txins=account.collateral,
            script_txins=[
                clusterlib.ScriptTxIn(
                    txins=script_inputs,
                    script_file=spending_script,
                    datum_value="42",
                    redeemer_value="0",
                    execution_units=(20_000_000, 100_000),
                )
            ],
            withdrawals=[clusterlib.TxOut(address=key_account.address, amount=1)],
        )
        signed = cluster.g_transaction.sign_tx(
            tx_body_file=output.out_file,
            signing_key_files=[key_account.skey_file, *account.signing_keys],
            tx_name=f"{temp_template}_unrelated",
        )
        account_utils.reject_payment(
            cluster, output, signed, errors=LEGACY_PARTIAL_ERRORS, accounts=(key_account.address,)
        )

        for withdrawal in (1, 0, amount):
            output, signed = account_utils.build_payment(
                cluster,
                name=f"{temp_template}_withdraw_{withdrawal}",
                payer=account.payer,
                txin=account_utils.get_payment_input(cluster, account.payer),
                script_withdrawal=account.withdrawal(withdrawal),
                signing_keys=account.signing_keys,
            )
            if withdrawal == 1:
                account_utils.reject_payment(
                    cluster,
                    output,
                    signed,
                    errors=LEGACY_PARTIAL_ERRORS,
                    accounts=(account.address,),
                )
            else:
                account_utils.submit_payment(cluster, output, signed)
                assert account_utils.balance(cluster, account.address) == amount - withdrawal
