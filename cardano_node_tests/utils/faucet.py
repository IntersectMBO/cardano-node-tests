"""Transfer funds between faucets and test addresses."""

import contextlib
import logging
import random

import cardano_clusterlib.types as cl_types
from cardano_clusterlib import clusterlib

from cardano_node_tests.utils import helpers
from cardano_node_tests.utils import locking
from cardano_node_tests.utils import temptools

LOGGER = logging.getLogger(__name__)


def _send_funding_tx(
    *,
    cluster_obj: clusterlib.ClusterLib,
    payments: list[clusterlib.AddressRecord],
    tx_name: str,
    txouts: list[clusterlib.TxOut],
    destination_dir: clusterlib.FileType,
) -> clusterlib.TxRawOutput:
    """Fund all outputs from the first faucet that can cover them and satisfy preflight checks."""
    # A -1 output receives the remaining balance after the fixed outputs and fee.
    amount = sum(out.amount for out in txouts if out.amount != -1)
    remainder_address = next((out.address for out in txouts if out.amount == -1), None)
    largest_balance = 0
    lock_dir = temptools.get_basetemp()
    for index, payment in enumerate(payments):
        with locking.FileLockIfXdist(f"{lock_dir}/{payment.address}.lock"):
            utxos = [
                utxo
                for utxo in cluster_obj.g_query.get_utxo(address=payment.address)
                if not utxo.datum_hash and not utxo.inline_datum_hash
            ]
            balance = clusterlib.calculate_utxos_balance(utxos)
            largest_balance = max(largest_balance, balance)
            if balance <= amount:
                continue

            tx_files = clusterlib.TxFiles(signing_key_files=[payment.skey_file])
            candidate_name = f"{tx_name}_{index}_funding" if index else f"{tx_name}_funding"
            fee = cluster_obj.g_transaction.calculate_tx_fee(
                src_address=payment.address,
                tx_name=candidate_name,
                txouts=txouts,
                tx_files=tx_files,
                src_addr_utxos=utxos,
                destination_dir=destination_dir,
            )
            # Use the same fee margin as clusterlib's send_tx.
            fee += fee // 10
            if balance < amount + fee:
                continue

            tx = cluster_obj.g_transaction.build_raw_tx(
                src_address=payment.address,
                tx_name=candidate_name,
                txouts=txouts,
                tx_files=tx_files,
                fee=fee,
                src_addr_utxos=utxos,
                destination_dir=destination_dir,
            )
            # Use the actual change bundle: the builder can select only some inputs.
            change_address = remainder_address or payment.address
            change_txouts = [out for out in tx.txouts if out.address == change_address]
            # The CLI calculation accepts only Shelley addresses. Byron change is validated
            # by the ledger on submission.
            if change_txouts and change_address.lower().startswith(("addr1", "addr_test1")):
                min_change = cluster_obj.g_transaction.calculate_min_req_utxo(txouts=change_txouts)
                if clusterlib.calculate_utxos_balance(change_txouts) < min_change.value:
                    continue

            signed_tx = cluster_obj.g_transaction.sign_tx(
                tx_body_file=tx.out_file,
                tx_name=candidate_name,
                signing_key_files=tx_files.signing_key_files,
                destination_dir=destination_dir,
            )
            cluster_obj.g_transaction.submit_tx(tx_file=signed_tx, txins=tx.txins)
            return tx

    msg = (
        f"Insufficient faucet funds for '{tx_name}_funding': need {amount} lovelace "
        "plus the fee and any required minimum change; "
        f"largest spendable balance across {len(payments)} faucet(s): {largest_balance} lovelace."
    )
    raise clusterlib.CLIError(msg)


def fund_from_faucet(
    *dst_addrs: clusterlib.AddressRecord,
    cluster_obj: clusterlib.ClusterLib,
    faucet_data: dict | None = None,
    all_faucets: dict[str, dict] | None = None,
    amount: int | list[int],
    tx_name: str | None = None,
    destination_dir: clusterlib.FileType = ".",
    force: bool = False,
) -> clusterlib.TxRawOutput | None:
    """Transfer `amount` to all destinations from a faucet that can cover the transaction."""
    if not (faucet_data or all_faucets):
        msg = "Either `faucet_data` or `all_faucets` must be provided."
        raise ValueError(msg)

    if isinstance(amount, int):
        amount = [amount] * len(dst_addrs)

    fund_txouts = [
        clusterlib.TxOut(address=d.address, amount=a)
        for d, a in zip(dst_addrs, amount)
        if force or cluster_obj.g_query.get_address_balance(d.address) < a
    ]
    if not fund_txouts:
        return None

    if faucet_data:
        payments = [faucet_data["payment"]]
    else:
        payments = [
            data["payment"] for key, data in (all_faucets or {}).items() if key.startswith("user")
        ]
        # Spread parallel workers across faucets when several can fund the transaction.
        random.shuffle(payments)
    if not payments:
        msg = "Faucet data are not available."
        raise ValueError(msg)

    return _send_funding_tx(
        cluster_obj=cluster_obj,
        payments=payments,
        tx_name=tx_name or helpers.get_timestamped_rand_str(),
        txouts=fund_txouts,
        destination_dir=destination_dir,
    )


def return_funds_to_faucet(
    *src_addrs: clusterlib.AddressRecord,
    cluster_obj: clusterlib.ClusterLib,
    faucet_addr: str,
    amount: int | list[int] = -1,
    tx_name: str | None = None,
    destination_dir: cl_types.FileType = ".",
) -> None:
    """Transfer `amount` from all `src_addrs` to `faucet_addr`.

    The amount of "-1" means all available funds.
    """
    tx_name = tx_name or helpers.get_timestamped_rand_str()
    tx_name = f"{tx_name}_return_funds"
    if isinstance(amount, int):
        amount = [amount] * len(src_addrs)

    with locking.FileLockIfXdist(f"{temptools.get_basetemp()}/{faucet_addr}.lock"):
        try:
            logging.disable(logging.ERROR)
            for addr, amount_rec in zip(src_addrs, amount):
                fund_txouts = [clusterlib.TxOut(address=faucet_addr, amount=amount_rec)]
                fund_tx_files = clusterlib.TxFiles(signing_key_files=[addr.skey_file])
                # Try to return funds; don't mind if there's not enough funds for fees etc.
                with contextlib.suppress(Exception):
                    cluster_obj.g_transaction.send_tx(
                        src_address=addr.address,
                        tx_name=tx_name,
                        txouts=fund_txouts,
                        tx_files=fund_tx_files,
                        destination_dir=destination_dir,
                    )
        finally:
            logging.disable(logging.NOTSET)
