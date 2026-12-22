"""Verify script-backed Dijkstra accounts and legacy withdrawal compatibility."""

import dataclasses
import json
import pathlib as pl
import typing as tp

import allure
import cbor2
import pytest
from cardano_clusterlib import clusterlib

from cardano_node_tests.cluster_management import cluster_management
from cardano_node_tests.cluster_management import resources_management
from cardano_node_tests.tests import addrs_common
from cardano_node_tests.tests import common
from cardano_node_tests.tests import markers
from cardano_node_tests.tests import plutus_common
from cardano_node_tests.tests.tests_dijkstra import account_utils
from cardano_node_tests.tests.tests_dijkstra import sub_tx_utils
from cardano_node_tests.utils import cluster_nodes
from cardano_node_tests.utils import clusterlib_utils
from cardano_node_tests.utils import dbsync_utils
from cardano_node_tests.utils import faucet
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
CONTEXT_SCRIPT = plutus_common.SCRIPTS_V4_DIR / "check-account-fields.plutus"


def _credential_data(address: str) -> cbor2.CBORTag:
    """Encode the credential only, using the Plutus credential constructors."""
    reward_account = bytes.fromhex(helpers.decode_bech32(address))
    is_script = reward_account[0] >> 4 == 15
    return cbor2.CBORTag(122 if is_script else 121, (reward_account[1:],))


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
            execution_units=account_utils.STAKE_SCRIPT_EXECUTION_UNITS if self.redeemer else None,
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
        fund_idx=[],
        caching_key=helpers.get_current_line_str(),
    )
    # Raw account payments spend one input at a time, so total balance is not enough.
    needs_funding = [
        payee
        for payee in (payer, collateral_owner)
        if not any(
            u.amount >= 10_000_000
            for u in cluster.g_query.get_utxo(
                address=payee.address, coins=[clusterlib.DEFAULT_COIN]
            )
        )
    ]
    if needs_funding:
        faucet.fund_from_faucet(
            *needs_funding,
            cluster_obj=cluster,
            all_faucets=cluster_manager.cache.addrs_data,
            amount=20_000_000,
            tx_name=f"{temp_template}_script_funds",
            force=True,
        )
    native_signers: tuple[pl.Path, ...] = ()
    redeemer = ""
    collateral = []
    if script is None:
        script, signer = account_utils.native_account_script(cluster, f"{temp_template}_native")
        native_signers = (signer,)
    else:
        collateral = [cluster.g_query.get_utxo_with_highest_amount(collateral_owner.address)]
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
                txins=[cluster.g_query.get_utxo_with_highest_amount(payer.address)],
                tx_files=clusterlib.TxFiles(
                    signing_key_files=[payer.skey_file, *account.signing_keys]
                ),
                complex_certs=[
                    clusterlib.ComplexCert(
                        certificate_file=cert,
                        script_file=script,
                        collaterals=collateral,
                        redeemer_value=redeemer,
                        execution_units=(
                            account_utils.STAKE_SCRIPT_EXECUTION_UNITS if redeemer else None
                        ),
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
            txin=cluster.g_query.get_utxo_with_highest_amount(account.payer.address),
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
        txin = cluster.g_query.get_utxo_with_highest_amount(account.payer.address)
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
        if account.redeemer:
            # Keep the Plutus script and integrity hash, but omit the explicit redeemer.
            raw = bytes.fromhex(json.loads(output.out_file.read_text())["cborHex"])
            witnesses = cbor2.loads(raw)[1]
            assert 3 in witnesses
            assert 5 in witnesses
            del witnesses[5]
            body = sub_tx_utils.replace_witnesses(
                tx_file=output.out_file,
                out_file=pl.Path(f"{temp_template}_missing_redeemer.body"),
                witnesses=witnesses,
            )
            missing_redeemer = cluster.g_transaction.sign_tx(
                tx_body_file=body,
                signing_key_files=output.tx_files.signing_key_files,
                tx_name=f"{temp_template}_missing_redeemer",
            )
            account_utils.reject_payment(
                cluster,
                dataclasses.replace(output, out_file=body),
                missing_redeemer,
                errors=("MissingRedeemers",),
                accounts=(account.address,),
            )
        account_utils.submit_payment(cluster, output, signed)
        assert account_utils.balance(cluster, account.address) == 0


class TestLegacyAccountWithdrawals:
    """Keep legacy script execution compatible with account funding and nesting."""

    @allure.link(helpers.get_vcs_link())
    @pytest.mark.plutus
    @pytest.mark.testnets
    @pytest.mark.smoke
    @pytest.mark.parametrize("script_version", LEGACY_VERSIONS)
    def test_isolate_intervals_from_legacy_context(
        self, script_account: ScriptAccount, independent_payer: clusterlib.AddressRecord
    ):
        """Reject legacy parent interval fields and allow an ordinary interval in a child."""
        account = script_account
        cluster = account.cluster
        account_utils.require_cli_flag("--starting-account-balance-interval")
        account_utils.require_cli_flag("--account-balance-interval", child=True)
        name = common.get_test_id(cluster)
        txin = cluster.g_query.get_utxo_with_highest_amount(account.payer.address)
        assertion = {account.address: "=0"}
        for starting, error in (
            (False, "AccountBalanceIntervalsNotSupported"),
            (True, "StartingAccountBalanceIntervalsNotSupported"),
        ):
            output, signed = account_utils.build_payment(
                cluster,
                name=f"{name}_starting_{starting}",
                payer=account.payer,
                txin=txin,
                intervals=None if starting else assertion,
                starting_intervals=assertion if starting else None,
                script_withdrawal=account.withdrawal(0),
                signing_keys=account.signing_keys,
            )
            account_utils.reject_payment(
                cluster,
                output,
                signed,
                errors=(error,),
                accounts=(account.address,),
                match_error_constructors=True,
            )

        children = (
            account_utils.build_child_payment(
                cluster,
                name=f"{name}_assertion",
                payer=independent_payer,
                txin=cluster.g_query.get_utxo_with_highest_amount(independent_payer.address),
                intervals=assertion,
            ),
        )
        output, signed = account_utils.build_payment(
            cluster,
            name=f"{name}_valid",
            payer=account.payer,
            txin=txin,
            script_withdrawal=account.withdrawal(0),
            signing_keys=account.signing_keys,
            children=children,
        )
        account_utils.submit_payment(cluster, output, signed, children=children)
        assert account_utils.balance(cluster, account.address) == 0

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
                    txin=cluster.g_query.get_utxo_with_highest_amount(independent_payer.address),
                    withdrawals={address: 30},
                    signing_keys=(key_account.skey_file,),
                ),
            )
            output, signed = account_utils.build_payment(
                cluster,
                name=f"{temp_template}_parent_{withdrawal}",
                payer=account.payer,
                txin=cluster.g_query.get_utxo_with_highest_amount(account.payer.address),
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
        txin = cluster.g_query.get_utxo_with_highest_amount(account.payer.address)
        child_input = cluster.g_query.get_utxo_with_highest_amount(independent_payer.address)
        accounts = (account.address, key_account.address)

        # The child builder rejects legacy scripts locally. Transfer the script
        # witness and integrity hash from an equivalent unsigned parent.
        legacy_source, _ = account_utils.build_payment(
            cluster,
            name=f"{temp_template}_legacy_source",
            payer=independent_payer,
            txin=child_input,
            script_withdrawal=account.withdrawal(0),
            signing_keys=account.signing_keys,
        )
        child = account_utils.build_child_payment(
            cluster,
            name=f"{temp_template}_legacy_seed",
            payer=independent_payer,
            txin=child_input,
            withdrawals={account.address: 0},
        )
        source = cbor2.loads(
            bytes.fromhex(json.loads(legacy_source.out_file.read_text())["cborHex"])
        )
        integrity_body = sub_tx_utils.append_body_field(
            tx_file=child.output.out_file,
            out_file=pl.Path(f"{temp_template}_legacy_hash.body"),
            key=11,
            value=source[0][11],
        )
        child_body = sub_tx_utils.replace_witnesses(
            tx_file=integrity_body,
            out_file=pl.Path(f"{temp_template}_legacy_child.body"),
            witnesses=source[1],
        )
        child_signed = cluster.g_sub_transaction.sign_tx(
            sub_tx_file=child_body,
            signing_key_files=[independent_payer.skey_file],
            tx_name=f"{temp_template}_legacy_child",
        )
        children = (
            sub_tx_utils.SignedChild(
                output=dataclasses.replace(child.output, out_file=child_body),
                signed_file=child_signed,
                txid=cluster.g_sub_transaction.get_txid(signed_sub_tx_file=child_signed),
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
        txin = cluster.g_query.get_utxo_with_highest_amount(account.payer.address)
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
                txin=cluster.g_query.get_utxo_with_highest_amount(account.payer.address),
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


class TestAccountScriptContext:
    """Check the account fields delivered to an ordinary Plutus V4 script."""

    @allure.link(helpers.get_vcs_link())
    @markers.SKIPIF_ON_TESTNET
    @markers.SKIPIF_PLUTUSV4_UNUSABLE
    @pytest.mark.plutus
    @pytest.mark.dbsync
    def test_account_validation_and_collateral(
        self, cluster_manager: cluster_management.ClusterManager
    ):
        """Check Phase 1 rejection and Phase 2 collateral settlement for a nested batch.

        CIP-0167 removes the author-supplied validity flag from Dijkstra
        submissions. Use peer submission to let a block producer classify
        the failing transaction and include it with collateral-only effects.
        """
        account_utils.require_cli_flag("--account-balance-interval")
        account_utils.require_cli_flag("--direct-deposit", child=True)
        submit_cmd = common.require_test_app("cardano-n2n-submit")
        pools = cluster_management.Resources.ALL_POOLS
        cluster = cluster_manager.get(
            use_resources=[
                cluster_management.Resources.PLUTUS,
                resources_management.OneOf(resources=pools),
            ]
        )
        pool = cluster_manager.get_used_resources(from_set=pools)[0]
        ports = cluster_nodes.get_cluster_type().cluster_scripts.get_instance_ports(
            instance_num=cluster_manager.cluster_instance_num
        )
        peer = f"127.0.0.1:{ports.node_ports[int(pool.removeprefix('node-pool'))].node}"
        name = common.get_test_id(cluster)
        payer, participant, collateral_owner = addrs_common.get_payment_addrs(
            name_template=name, cluster_manager=cluster_manager, cluster_obj=cluster, num=3
        )
        parent_account = account_utils.register_key_account(cluster, payer, f"{name}_parent")
        child_account = account_utils.register_key_account(cluster, payer, f"{name}_child")
        address = parent_account.address
        script_address = cluster.g_address.gen_payment_addr(
            addr_name=f"{name}_context", payment_script_file=CONTEXT_SCRIPT
        )
        locked = cluster.g_transaction.send_tx(
            src_address=payer.address,
            tx_name=f"{name}_lock",
            tx_files=clusterlib.TxFiles(signing_key_files=[payer.skey_file]),
            txouts=[
                clusterlib.TxOut(address=script_address, amount=2_000_000, inline_datum_value="0")
            ],
        )
        script_inputs = clusterlib.filter_utxos(
            cluster.g_query.get_utxo(tx_raw_output=locked), address=script_address
        )
        assert len(script_inputs) == 1
        children = (
            account_utils.build_child_payment(
                cluster,
                name=f"{name}_child",
                payer=participant,
                txin=cluster.g_query.get_utxo_with_highest_amount(participant.address),
                deposits={child_account.address: 10},
            ),
        )
        credential = _credential_data(address)
        txin = cluster.g_query.get_utxo_with_highest_amount(payer.address)
        collateral = [cluster.g_query.get_utxo_with_highest_amount(collateral_owner.address)]
        cases = (
            ("interval", 1, 5, "BalancesOutsideAccountBalanceIntervals"),
            ("script", 0, 6, "The PlutusV4 script failed"),
        )

        for label, asserted_balance, expected_deposit, error in cases:
            redeemer = pl.Path(f"{name}_{label}.redeemer.cbor")
            redeemer.write_bytes(
                cbor2.dumps(
                    [
                        {},
                        {credential: expected_deposit},
                        {credential: cbor2.CBORTag(124, [asserted_balance])},
                    ]
                )
            )
            output, signed = account_utils.build_payment(
                cluster,
                name=f"{name}_{label}",
                payer=payer,
                txin=txin,
                deposits={address: 5},
                intervals={address: f"={asserted_balance}"},
                children=children,
                script_spend=clusterlib.ScriptTxIn(
                    txins=script_inputs,
                    script_file=CONTEXT_SCRIPT,
                    inline_datum_present=True,
                    redeemer_cbor_file=redeemer,
                    execution_units=(20_000_000, 100_000),
                ),
                collateral=collateral,
                signing_keys=(collateral_owner.skey_file,),
            )
            account_utils.reject_payment(
                cluster,
                output,
                signed,
                errors=(error,),
                accounts=(address, child_account.address),
                children=children,
            )

        # Send only the Phase 2 failure to the peer. An acknowledgement alone
        # does not prove that the transaction was included in a block.
        txid = cluster.g_transaction.get_txid(tx_file=signed)
        response = json.loads(
            helpers.run_command(
                [
                    *submit_cmd,
                    "--peer",
                    peer,
                    "--network-magic",
                    cluster.network_magic,
                    "--tx-file",
                    signed,
                ]
            )
        )
        assert response == {"tx_id": txid, "status": "acknowledged"}, response
        clusterlib_utils.check_txins_spent(cluster_obj=cluster, txins=collateral)

        ordinary_inputs = [txin, *script_inputs, *children[0].output.txins]
        assert sorted(cluster.g_query.get_utxo(utxo=ordinary_inputs)) == sorted(ordinary_inputs)
        assert not cluster.g_query.get_utxo(tx_raw_output=output)
        assert not cluster.g_query.get_utxo(txin=f"{children[0].txid}#0")
        assert not cluster.g_query.get_utxo(txin=f"{txid}#{output.txouts_count}")
        assert account_utils.balance(cluster, address) == 0
        assert account_utils.balance(cluster, child_account.address) == 0
        if db_tx := dbsync_utils.get_tx(cluster_obj=cluster, tx_raw_output=output):
            assert not db_tx.txouts
            assert db_tx.fee == collateral[0].amount

    @allure.link(helpers.get_vcs_link())
    @markers.SKIPIF_PLUTUSV4_UNUSABLE
    @pytest.mark.plutus
    @pytest.mark.testnets
    @pytest.mark.parametrize("script_version", ("v4",))
    def test_v4_nested_local_account_context(
        self,
        cluster_manager: cluster_management.ClusterManager,
        script_account: ScriptAccount,
        independent_payer: clusterlib.AddressRecord,
    ):
        """Check both local contexts and compare parent costs across a balance change.

        The existing validator compares its three account maps with the redeemer.
        Provide different withdrawals, deposits, and intervals at each level.
        """
        account = script_account
        cluster = account.cluster
        account_utils.require_cli_flag("--starting-account-balance-interval")
        account_utils.require_cli_flag("--account-balance-interval", child=True)
        if not clusterlib_utils.cli_has("dijkstra transaction calculate-plutus-script-cost online"):
            pytest.skip("The Dijkstra CLI does not support online script cost calculation")
        name = common.get_test_id(cluster)
        key_account = account_utils.register_key_account(cluster, account.payer, f"{name}_key")
        key_address = key_account.address
        key_credential = _credential_data(key_address)
        script_credential = _credential_data(account.address)
        account_utils.deposit_to_account(
            cluster, account.payer, name=f"{name}_seed", address=key_address, amount=100
        )
        depositor = addrs_common.get_payment_addr(
            name_template=f"{name}_depositor",
            cluster_manager=cluster_manager,
            cluster_obj=cluster,
            amount=8_000_000,
            min_amount=5_000_000,
            caching_key=helpers.get_current_line_str(),
        )

        # Use separate original UTxOs for the two executions of the same script.
        script_address = cluster.g_address.gen_payment_addr(
            addr_name=f"{name}_context", payment_script_file=CONTEXT_SCRIPT
        )
        locked = cluster.g_transaction.send_tx(
            src_address=account.payer.address,
            tx_name=f"{name}_lock",
            tx_files=clusterlib.TxFiles(signing_key_files=[account.payer.skey_file]),
            txouts=[
                clusterlib.TxOut(address=script_address, amount=amount, inline_datum_value="0")
                for amount in (2_000_000, 3_000_000)
            ],
            join_txouts=False,
        )
        child_input, parent_input = clusterlib.filter_utxos(
            cluster.g_query.get_utxo(tx_raw_output=locked), address=script_address
        )
        script_spends = []
        for i, (txin, upper) in enumerate(((child_input, 120), (parent_input, 130)), start=1):
            redeemer = pl.Path(f"{name}_{i}.redeemer.cbor")
            redeemer.write_bytes(
                cbor2.dumps(
                    [
                        {key_credential: i},
                        {script_credential: i + 2},
                        {key_credential: cbor2.CBORTag(123, [90, upper])},
                    ]
                )
            )
            script_spends.append(
                clusterlib.ScriptTxIn(
                    txins=[txin],
                    script_file=CONTEXT_SCRIPT,
                    inline_datum_present=True,
                    redeemer_cbor_file=redeemer,
                    execution_units=(20_000_000, 100_000),
                )
            )
        child_spend, parent_spend = script_spends
        children = (
            account_utils.build_child_payment(
                cluster,
                name=f"{name}_child",
                payer=independent_payer,
                txin=cluster.g_query.get_utxo_with_highest_amount(independent_payer.address),
                deposits={account.address: 3},
                withdrawals={key_address: 1},
                signing_keys=(key_account.skey_file,),
                intervals={key_address: ">=90,<120"},
                script_spend=child_spend,
            ),
        )
        payer_input = cluster.g_query.get_utxo_with_highest_amount(account.payer.address)
        parents = [
            account_utils.build_payment(
                cluster,
                name=f"{name}_parent_{upper}",
                payer=account.payer,
                txin=payer_input,
                deposits={account.address: 4},
                withdrawals={key_address: 2},
                intervals={key_address: ">=90,<130"},
                starting_intervals={key_address: f">=100,<{upper}"},
                children=children,
                script_spend=parent_spend,
                collateral=account.collateral,
                signing_keys=(key_account.skey_file, *account.signing_keys),
            )
            for upper in (110, 115)
        ]

        def costs(tx_file: pl.Path) -> list[dict]:
            result = cluster.cli(
                [
                    "transaction",
                    "calculate-plutus-script-cost",
                    "online",
                    "--tx-file",
                    str(tx_file),
                    *cluster.magic_args,
                    *cluster.socket_args,
                ]
            )
            return [cost["executionUnits"] for cost in json.loads(result.stdout)]

        first, second = parents
        before = costs(first[1])
        # The CLI cost command reports the parent's redeemers. The child
        # validator runs when the full batch is submitted below.
        assert len(before) == 1
        account_utils.deposit_to_account(
            cluster, depositor, name=f"{name}_credit", address=key_address, amount=5
        )
        assert account_utils.balance(cluster, key_address) == 105
        assert costs(first[1]) == costs(second[1]) == before

        account_utils.submit_payment(cluster, *second, children=children)
        assert account_utils.balance(cluster, key_address) == 102
        assert account_utils.balance(cluster, account.address) == 7

    @allure.link(helpers.get_vcs_link())
    @markers.SKIPIF_PLUTUSV4_UNUSABLE
    @pytest.mark.plutus
    @pytest.mark.testnets
    @pytest.mark.parametrize("script_version", ("v4",))
    def test_account_fields_in_v4_context(self, script_account: ScriptAccount):
        """Check ADA deltas, credential keys, absent maps, and all interval constructors.

        The fixture's UPLC source compares just the three account fields of
        the local TxInfo to the redeemer. Its text envelope is produced with
        uplc 1.3.3 using flatten(parse(source)), with no optimizer.
        """
        account = script_account
        cluster = account.cluster
        account_utils.require_cli_flag("--account-balance-interval")
        temp_template = common.get_test_id(cluster)
        key_account = account_utils.register_key_account(
            cluster, account.payer, f"{temp_template}_receiver"
        )
        key_address = key_account.address
        key_balance = 100
        script_balance = 0
        account_utils.deposit_to_account(
            cluster,
            account.payer,
            name=f"{temp_template}_seed",
            address=key_address,
            amount=key_balance,
        )
        script_address = cluster.g_address.gen_payment_addr(
            addr_name=f"{temp_template}_context", payment_script_file=CONTEXT_SCRIPT
        )
        key_credential = _credential_data(key_address)
        script_credential = _credential_data(account.address)

        for label in ("absent", "exact", "lower", "upper", "range"):
            funding = cluster.g_transaction.send_tx(
                src_address=account.payer.address,
                tx_name=f"{temp_template}_{label}_lock",
                tx_files=clusterlib.TxFiles(signing_key_files=[account.payer.skey_file]),
                txouts=[
                    clusterlib.TxOut(
                        address=script_address, amount=2_000_000, inline_datum_value="0"
                    )
                ],
            )
            script_inputs = clusterlib.filter_utxos(
                cluster.g_query.get_utxo(tx_raw_output=funding), address=script_address
            )
            assert len(script_inputs) == 1
            txin = cluster.g_query.get_utxo_with_highest_amount(account.payer.address)

            # The constructor tags are independent of the wire representation in the body.
            forms = {
                "exact": (key_address, f"={key_balance}", 124, [key_balance]),
                "lower": (account.address, f">={script_balance}", 121, [script_balance]),
                "upper": (account.address, f"<{script_balance + 1}", 122, [script_balance + 1]),
                "range": (
                    key_address,
                    f">={key_balance},<{key_balance + 1}",
                    123,
                    [key_balance, key_balance + 1],
                ),
            }
            if label == "absent":
                intervals = {}
                withdrawals = {}
                deposits = {}
                expected: list[dict] = [{}, {}, {}]
            else:
                address, interval, tag, bounds = forms[label]
                intervals = {address: interval}
                withdrawals = {key_address: 1}
                deposits = {account.address: 3}
                credential = key_credential if address == key_address else script_credential
                expected = [
                    {key_credential: 1},
                    {script_credential: 3},
                    {credential: cbor2.CBORTag(tag, bounds)},
                ]

            # A range and exact coin can both hold, but the wrong constructor must fail.
            expectations: tuple[tuple[str, list[dict]], ...]
            if label == "range":
                wrong = [*expected[:2], {key_credential: cbor2.CBORTag(124, [key_balance])}]
                expectations = (("wrong", wrong), ("right", expected))
            else:
                expectations = (("right", expected),)
            for check, redeemer in expectations:
                name = f"{temp_template}_{label}_{check}"
                redeemer_file = pl.Path(f"{name}.redeemer.cbor")
                redeemer_file.write_bytes(cbor2.dumps(redeemer))
                output, signed = account_utils.build_payment(
                    cluster,
                    name=name,
                    payer=account.payer,
                    txin=txin,
                    deposits=deposits,
                    withdrawals=withdrawals,
                    intervals=intervals,
                    script_spend=clusterlib.ScriptTxIn(
                        txins=script_inputs,
                        script_file=CONTEXT_SCRIPT,
                        inline_datum_present=True,
                        redeemer_cbor_file=redeemer_file,
                        execution_units=(20_000_000, 100_000),
                    ),
                    collateral=account.collateral,
                    signing_keys=(key_account.skey_file, *account.signing_keys),
                )
                if check == "wrong":
                    account_utils.reject_payment(
                        cluster,
                        output,
                        signed,
                        errors=("The PlutusV4 script failed",),
                        accounts=(key_address, account.address),
                    )
                else:
                    account_utils.submit_payment(cluster, output, signed)
            key_balance -= withdrawals.get(key_address, 0)
            script_balance += deposits.get(account.address, 0)
            assert account_utils.balance(cluster, key_address) == key_balance
            assert account_utils.balance(cluster, account.address) == script_balance
