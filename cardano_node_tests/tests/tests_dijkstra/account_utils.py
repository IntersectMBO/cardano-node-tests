"""Build and check explicitly balanced Dijkstra account payments."""

import pathlib as pl

import pytest
from cardano_clusterlib import clusterlib

from cardano_node_tests.utils import clusterlib_utils


def require_cli_flag(flag: str, *, child: bool = False) -> None:
    """Skip when the relevant raw builder lacks an account option."""
    command = "sub-transaction" if child else "transaction"
    if not clusterlib_utils.cli_has(f"dijkstra {command} build-raw {flag}"):
        pytest.skip(f"The Dijkstra {command} builder does not support {flag}")


def get_payment_input(
    cluster: clusterlib.ClusterLib, payer: clusterlib.AddressRecord
) -> clusterlib.UTXOData:
    """Pick a single lovelace input from the funded test payer."""
    return max(cluster.g_query.get_utxo(address=payer.address), key=lambda utxo: utxo.amount)


def build_payment(
    cluster: clusterlib.ClusterLib,
    *,
    name: str,
    payer: clusterlib.AddressRecord,
    txin: clusterlib.UTXOData,
    deposits: dict[str, int] | None = None,
) -> tuple[clusterlib.TxRawOutput, pl.Path]:
    """Build and sign a payment with an exact change output and account credits."""
    deposits = deposits or {}
    fee = 500_000
    change = txin.amount - fee - sum(deposits.values())
    body = pl.Path(f"{name}.body")
    tx_files = clusterlib.TxFiles(signing_key_files=[payer.skey_file])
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
    ]
    for address, amount in deposits.items():
        args.extend(["--direct-deposit", f"{address}+{amount}"])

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
    )
    return output, signed


def submit_payment(
    cluster: clusterlib.ClusterLib, output: clusterlib.TxRawOutput, signed: pl.Path
) -> None:
    """Confirm a payment and check the consumed input and exact change."""
    cluster.g_transaction.submit_tx(tx_file=signed, txins=output.txins)
    assert not cluster.g_query.get_utxo(utxo=output.txins)
    assert [(u.address, u.amount) for u in cluster.g_query.get_utxo(tx_raw_output=output)] == [
        (o.address, o.amount) for o in output.txouts
    ]


def balance(cluster: clusterlib.ClusterLib, address: str) -> int:
    """Query a registered account, distinguishing missing accounts from zero balances."""
    account = cluster.g_query.get_stake_addr_info(address)
    assert account, f"Account is not registered: {address}"
    return account.reward_account_balance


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
