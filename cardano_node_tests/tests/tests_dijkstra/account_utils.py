"""Build and check explicitly balanced Dijkstra account payments."""

import json
import pathlib as pl
import re

import pytest
from cardano_clusterlib import clusterlib

from cardano_node_tests.tests import common
from cardano_node_tests.tests.tests_dijkstra import sub_tx_utils
from cardano_node_tests.utils import clusterlib_utils
from cardano_node_tests.utils import helpers

# Match the allowance used by the existing Plutus stake delegation tests.
STAKE_SCRIPT_EXECUTION_UNITS = (218_855_869, 686_154)


def require_cli_flag(flag: str, *, child: bool = False) -> None:
    """Skip when the relevant raw builder lacks an account option."""
    command = "sub-transaction" if child else "transaction"
    if not clusterlib_utils.cli_has(f"dijkstra {command} build-raw {flag}"):
        pytest.skip(f"The Dijkstra {command} builder does not support {flag}")


def _script_withdrawal_args(
    cluster: clusterlib.ClusterLib, withdrawal: clusterlib.ScriptWithdrawal
) -> list[str]:
    args = [
        "--withdrawal",
        f"{withdrawal.txout.address}+{withdrawal.txout.amount}",
        "--withdrawal-script-file",
        str(withdrawal.script_file),
    ]
    if withdrawal.redeemer_value:
        cluster.create_pparams_file()
        args.extend(
            [
                "--withdrawal-redeemer-value",
                withdrawal.redeemer_value,
                "--withdrawal-execution-units",
                str(withdrawal.execution_units),
                "--protocol-params-file",
                str(cluster.pparams_file),
            ]
        )
    return args


def _account_args(
    deposits: dict[str, int], withdrawals: dict[str, int], intervals: dict[str, str] | None
) -> list[str]:
    args = []
    for address, amount in deposits.items():
        args.extend(["--direct-deposit", f"{address}+{amount}"])
    for address, amount in withdrawals.items():
        args.extend(["--withdrawal", f"{address}+{amount}"])
    for address, interval in (intervals or {}).items():
        args.extend(["--account-balance-interval", f"{address}{interval}"])
    return args


def _script_spend_args(cluster: clusterlib.ClusterLib, spend: clusterlib.ScriptTxIn) -> list[str]:
    (txin,) = spend.txins
    cluster.create_pparams_file()
    return [
        "--tx-in",
        f"{txin.utxo_hash}#{txin.utxo_ix}",
        "--tx-in-script-file",
        str(spend.script_file),
        "--tx-in-inline-datum-present",
        "--tx-in-redeemer-cbor-file",
        str(spend.redeemer_cbor_file),
        "--tx-in-execution-units",
        str(spend.execution_units),
        "--protocol-params-file",
        str(cluster.pparams_file),
    ]


def build_payment(
    cluster: clusterlib.ClusterLib,
    *,
    name: str,
    payer: clusterlib.AddressRecord,
    txin: clusterlib.UTXOData,
    deposits: dict[str, int] | None = None,
    withdrawals: dict[str, int] | None = None,
    signing_keys: tuple[pl.Path, ...] = (),
    children: tuple[sub_tx_utils.SignedChild, ...] = (),
    intervals: dict[str, str] | None = None,
    starting_intervals: dict[str, str] | None = None,
    certificates: tuple[pl.Path, ...] = (),
    protocol_deposit: int = 0,
    script_withdrawal: clusterlib.ScriptWithdrawal | None = None,
    collateral: list[clusterlib.UTXOData] | None = None,
    script_spend: clusterlib.ScriptTxIn | None = None,
    invalid_hereafter: int | None = None,
) -> tuple[clusterlib.TxRawOutput, pl.Path]:
    """Build and sign a payment with an exact change output and account credits."""
    deposits = deposits or {}
    withdrawals = withdrawals or {}
    collateral = collateral or (list(script_withdrawal.collaterals) if script_withdrawal else [])
    fee = 500_000
    script_amount = script_withdrawal.txout.amount if script_withdrawal else 0
    script_input_amount = (
        clusterlib.calculate_utxos_balance(script_spend.txins) if script_spend else 0
    )
    change = (
        txin.amount
        - fee
        - sum(deposits.values())
        + sum(withdrawals.values())
        + script_amount
        + script_input_amount
        - protocol_deposit
    )
    body = pl.Path(f"{name}.body")
    tx_files = clusterlib.TxFiles(
        signing_key_files=[payer.skey_file, *signing_keys], certificate_files=list(certificates)
    )
    args = [
        "transaction",
        "build-raw",
        "--tx-in",
        f"{txin.utxo_hash}#{txin.utxo_ix}",
        "--tx-out",
        f"{payer.address}+{change}",
        "--fee",
        str(fee),
        "--out-file",
        str(body),
        *_account_args(deposits, withdrawals, intervals),
    ]
    for child in children:
        args.extend(["--signed-sub-tx-file", str(child.signed_file)])
    for address, interval in (starting_intervals or {}).items():
        args.extend(["--starting-account-balance-interval", f"{address}{interval}"])
    for certificate in certificates:
        args.extend(["--certificate-file", str(certificate)])
    if invalid_hereafter is not None:
        args.extend(["--invalid-hereafter", str(invalid_hereafter)])
    if script_withdrawal:
        args.extend(_script_withdrawal_args(cluster, script_withdrawal))
    for txout in collateral:
        args.extend(["--tx-in-collateral", f"{txout.utxo_hash}#{txout.utxo_ix}"])
    if script_spend:
        args.extend(_script_spend_args(cluster, script_spend))

    # The CLI exposes the account fields before clusterlib's top-level builder does.
    cluster.cli(args)
    signed = cluster.g_transaction.sign_tx(
        tx_body_file=body, signing_key_files=tx_files.signing_key_files, tx_name=name
    )
    output = clusterlib.TxRawOutput(
        txins=[txin],
        txouts=[clusterlib.TxOut(address=payer.address, amount=change)],
        txouts_count=1,
        tx_files=tx_files,
        out_file=body,
        fee=fee,
        build_args=args,
        era=cluster.era_in_use,
        withdrawals=[
            *(clusterlib.TxOut(address=a, amount=n) for a, n in withdrawals.items()),
            *([script_withdrawal.txout] if script_withdrawal else []),
        ],
        script_withdrawals=[script_withdrawal] if script_withdrawal else (),
        script_txins=[script_spend] if script_spend else (),
        collateral_txins=collateral,
        signed_sub_tx_files=[child.signed_file for child in children],
        invalid_hereafter=invalid_hereafter,
    )
    return output, signed


def build_child_payment(
    cluster: clusterlib.ClusterLib,
    *,
    name: str,
    payer: clusterlib.AddressRecord,
    txin: clusterlib.UTXOData,
    intervals: dict[str, str] | None = None,
    deposits: dict[str, int] | None = None,
    withdrawals: dict[str, int] | None = None,
    signing_keys: tuple[pl.Path, ...] = (),
    certificates: tuple[pl.Path, ...] = (),
    protocol_deposit: int = 0,
    script_spend: clusterlib.ScriptTxIn | None = None,
) -> sub_tx_utils.SignedChild:
    """Build and independently sign a child's account changes and assertions."""
    deposits = deposits or {}
    withdrawals = withdrawals or {}
    script_input_amount = (
        clusterlib.calculate_utxos_balance(script_spend.txins) if script_spend else 0
    )
    change = (
        txin.amount
        + script_input_amount
        - sum(deposits.values())
        + sum(withdrawals.values())
        - protocol_deposit
    )
    body = pl.Path(f"{name}.body")
    tx_files = clusterlib.TxFiles(
        signing_key_files=[payer.skey_file, *signing_keys], certificate_files=list(certificates)
    )
    args = [
        "sub-transaction",
        "build-raw",
        "--tx-in",
        f"{txin.utxo_hash}#{txin.utxo_ix}",
        "--tx-out",
        f"{payer.address}+{change}",
        "--out-file",
        str(body),
        *_account_args(deposits, withdrawals, intervals),
    ]
    for certificate in certificates:
        args.extend(["--certificate-file", str(certificate)])
    if script_spend:
        args.extend(_script_spend_args(cluster, script_spend))
    cluster.cli(args)
    signed = cluster.g_sub_transaction.sign_tx(
        sub_tx_file=body, signing_key_files=tx_files.signing_key_files, tx_name=name
    )
    return sub_tx_utils.SignedChild(
        output=clusterlib.SubTxRawOutput(
            txins=[txin],
            txouts=[clusterlib.TxOut(address=payer.address, amount=change)],
            txouts_count=1,
            tx_files=tx_files,
            out_file=body,
            build_args=args,
            direct_deposits=[clusterlib.TxOut(address=a, amount=n) for a, n in deposits.items()],
            withdrawals=[clusterlib.TxOut(address=a, amount=n) for a, n in withdrawals.items()],
            script_txins=[script_spend] if script_spend else (),
        ),
        signed_file=signed,
        txid=cluster.g_sub_transaction.get_txid(signed_sub_tx_file=signed),
    )


def submit_payment(
    cluster: clusterlib.ClusterLib,
    output: clusterlib.TxRawOutput,
    signed: pl.Path,
    *,
    children: tuple[sub_tx_utils.SignedChild, ...] = (),
) -> None:
    """Confirm a payment and check the consumed input and exact change."""
    cluster.g_transaction.submit_tx(tx_file=signed, txins=output.txins)
    assert not cluster.g_query.get_utxo(utxo=output.txins)
    for script_input in output.script_txins:
        assert not cluster.g_query.get_utxo(utxo=script_input.txins)
    if output.collateral_txins:
        assert cluster.g_query.get_utxo(utxo=output.collateral_txins) == output.collateral_txins
    assert [(u.address, u.amount) for u in cluster.g_query.get_utxo(tx_raw_output=output)] == [
        (o.address, o.amount) for o in output.txouts
    ]
    for child in children:
        if child.output.txins:
            assert not cluster.g_query.get_utxo(utxo=child.output.txins)
        for script_input in child.output.script_txins:
            assert not cluster.g_query.get_utxo(utxo=script_input.txins)
        sub_tx_utils.check_child_outputs(cluster=cluster, child=child)


def reject_payment(
    cluster: clusterlib.ClusterLib,
    output: clusterlib.TxRawOutput,
    signed: pl.Path,
    *,
    errors: tuple[str, ...],
    accounts: tuple[str, ...],
    children: tuple[sub_tx_utils.SignedChild, ...] = (),
    match_error_constructors: bool = False,
) -> None:
    """Require node rejection without account or UTxO effects.

    Set match_error_constructors to match whole constructor names rather than substrings.
    """
    inputs = [*output.txins, *output.collateral_txins]
    for script_input in output.script_txins:
        inputs.extend(script_input.txins)
    for child in children:
        inputs.extend(child.output.txins)
        for script_input in child.output.script_txins:
            inputs.extend(script_input.txins)
    before_inputs = cluster.g_query.get_utxo(utxo=inputs)
    before_accounts = [cluster.g_query.get_stake_addr_info(address) for address in accounts]

    with pytest.raises(clusterlib.CLIError) as excinfo:
        cluster.g_transaction.submit_tx_bare(tx_file=signed)
    error = str(excinfo.value)
    with common.allow_unstable_error_messages():
        if match_error_constructors:
            assert any(re.search(rf"\b{re.escape(expected)}\b", error) for expected in errors), (
                error
            )
        else:
            assert any(expected in error for expected in errors), error

    assert cluster.g_query.get_utxo(utxo=inputs) == before_inputs
    assert [cluster.g_query.get_stake_addr_info(address) for address in accounts] == before_accounts
    assert not cluster.g_query.get_utxo(tx_raw_output=output)
    for child in children:
        refs = [f"{child.txid}#{ix}" for ix in range(child.output.txouts_count)]
        assert not cluster.g_query.get_utxo(txin=refs)


def other_network(address: str) -> str:
    """Change the reward address network tag while keeping the credential identical."""
    encoded = helpers.decode_bech32(address)
    prefix, network = ("stake", "1") if address.startswith("stake_test") else ("stake_test", "0")
    return helpers.encode_bech32(prefix=prefix, data=f"{encoded[0]}{network}{encoded[2:]}")


def balance(cluster: clusterlib.ClusterLib, address: str) -> int:
    """Query a registered account, distinguishing missing accounts from zero balances."""
    account = cluster.g_query.get_stake_addr_info(address)
    assert account, f"Account is not registered: {address}"
    return account.reward_account_balance


def deposit_to_account(
    cluster: clusterlib.ClusterLib,
    payer: clusterlib.AddressRecord,
    *,
    name: str,
    address: str,
    amount: int,
) -> None:
    """Confirm a direct deposit before a test uses the credited balance."""
    output, signed = build_payment(
        cluster,
        name=name,
        payer=payer,
        txin=cluster.g_query.get_utxo_with_highest_amount(payer.address),
        deposits={address: amount},
    )
    submit_payment(cluster, output, signed)


def register_key_account(
    cluster: clusterlib.ClusterLib, payer: clusterlib.AddressRecord, name: str
) -> clusterlib.AddressRecord:
    """Create and register a fresh key account without delegating its stake."""
    account = cluster.g_stake_address.gen_stake_addr_and_keys(name=name)
    clusterlib_utils.register_stake_address(
        cluster_obj=cluster,
        pool_user=clusterlib.PoolUser(payment=payer, stake=account),
        name_template=name,
        deposit_amt=cluster.g_query.get_address_deposit(),
    )
    assert balance(cluster, account.address) == 0
    return account


def native_account_script(cluster: clusterlib.ClusterLib, name: str) -> tuple[pl.Path, pl.Path]:
    """Create a native script with a fresh signer independent of the payer."""
    keys = cluster.g_address.gen_payment_key_pair(key_name=f"{name}_owner")
    key_hash = cluster.g_address.get_payment_vkey_hash(payment_vkey_file=keys.vkey_file)
    script = pl.Path(f"{name}.script")
    script.write_text(json.dumps({"type": "sig", "keyHash": key_hash}), encoding="utf-8")
    return script, keys.skey_file


def register_script_account(
    cluster: clusterlib.ClusterLib,
    payer: clusterlib.AddressRecord,
    *,
    name: str,
    script: pl.Path,
    signing_keys: tuple[pl.Path, ...] = (),
    collateral: list[clusterlib.UTXOData] | None = None,
    redeemer: str = "",
) -> str:
    """Register a native or Plutus script account with its required certificate witness."""
    address = cluster.g_stake_address.gen_stake_addr(addr_name=name, stake_script_file=script)
    deposit = cluster.g_query.get_address_deposit()
    cert = cluster.g_stake_address.gen_stake_addr_registration_cert(
        addr_name=name, stake_script_file=script, deposit_amt=deposit
    )
    cluster.g_transaction.send_tx(
        src_address=payer.address,
        tx_name=f"{name}_register",
        txins=[cluster.g_query.get_utxo_with_highest_amount(payer.address)],
        tx_files=clusterlib.TxFiles(signing_key_files=[payer.skey_file, *signing_keys]),
        complex_certs=[
            clusterlib.ComplexCert(
                certificate_file=cert,
                script_file=script,
                collaterals=collateral or (),
                redeemer_value=redeemer,
                execution_units=STAKE_SCRIPT_EXECUTION_UNITS if redeemer else None,
            )
        ],
        deposit=deposit,
        fee=500_000,
    )
    assert balance(cluster, address) == 0
    return address
