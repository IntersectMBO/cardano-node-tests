"""Unit tests for transaction submission helpers."""

import dataclasses
import pathlib as pl
from unittest import mock

import pytest
import requests
from cardano_clusterlib import clusterlib

from cardano_node_tests.utils import submit_api
from cardano_node_tests.utils import submit_utils


@pytest.fixture
def cluster() -> mock.Mock:
    """Provide a cluster that can submit, wait for blocks, and query UTxOs."""
    cluster = mock.Mock(spec=clusterlib.ClusterLib)
    cluster.confirm_blocks = 2
    cluster.g_transaction.get_txid.return_value = "submitted"
    return cluster


@pytest.fixture
def tx_output(tmp_path: pl.Path) -> clusterlib.TxRawOutput:
    """Describe a transaction with one funding input, one payment, and change."""
    return clusterlib.TxRawOutput(
        txins=[clusterlib.UTXOData(utxo_hash="funding", utxo_ix=0, amount=10, address="payer")],
        txouts=[clusterlib.TxOut(address="recipient", amount=3)],
        txouts_count=1,
        tx_files=clusterlib.TxFiles(),
        out_file=tmp_path / "tx.body",
        fee=1,
        build_args=[],
        change_address="payer",
    )


def test_retry_until_output_found(
    cluster: mock.Mock, tx_output: clusterlib.TxRawOutput, tmp_path: pl.Path
):
    """Retry when only the funding input exists, and confirm using any output."""
    change = clusterlib.UTXOData(utxo_hash="submitted", utxo_ix=1, amount=6, address="payer")
    cluster.g_query.get_utxo.side_effect = [tx_output.txins, [change]]
    tx_file = tmp_path / "tx.signed"
    tx_file.touch()

    confirmed = submit_utils.submit_tx_with_output(
        cluster_obj=cluster,
        tx_file=tx_file,
        tx_raw_output=tx_output,
    )

    assert confirmed == [change]
    assert cluster.g_transaction.submit_tx_bare.call_args_list == [mock.call(tx_file=tx_file)] * 2
    assert cluster.wait_for_new_block.call_args_list == [mock.call(new_blocks=2)] * 2
    expected_query = mock.call(txin=["submitted#0", "submitted#1", "funding#0"])
    assert cluster.g_query.get_utxo.call_args_list == [expected_query] * 2
    assert (tmp_path / "tx.signed.submitted").resolve() == tx_file


def test_rolled_back_funding_does_not_confirm(
    cluster: mock.Mock, tx_output: clusterlib.TxRawOutput, tmp_path: pl.Path
):
    """Do not record success or resubmit when a fork removes the funding input."""
    cluster.g_query.get_utxo.return_value = []
    tx_file = tmp_path / "tx.signed"

    with pytest.raises(clusterlib.CLIError, match=r"spending inputs missing .*: funding#0"):
        submit_utils.submit_tx_with_output(
            cluster_obj=cluster,
            tx_file=tx_file,
            tx_raw_output=tx_output,
        )

    cluster.g_transaction.submit_tx_bare.assert_called_once_with(tx_file=tx_file)
    assert not (tmp_path / "tx.signed.submitted").is_symlink()


def test_missing_script_input_prevents_resubmission(
    cluster: mock.Mock, tx_output: clusterlib.TxRawOutput, tmp_path: pl.Path
):
    """Do not retry when the fee input exists but a script input is missing."""
    script_utxo = clusterlib.UTXOData(utxo_hash="script", utxo_ix=1, amount=5, address="script")
    tx_output = dataclasses.replace(
        tx_output,
        script_txins=[clusterlib.ScriptTxIn(txins=[script_utxo], script_file="spend.script")],
    )
    cluster.g_query.get_utxo.return_value = tx_output.txins
    tx_file = tmp_path / "tx.signed"

    with pytest.raises(clusterlib.CLIError, match=r"spending inputs missing .*: script#1"):
        submit_utils.submit_tx_with_output(
            cluster_obj=cluster, tx_file=tx_file, tx_raw_output=tx_output
        )

    cluster.g_query.get_utxo.assert_called_once_with(
        txin=["submitted#0", "submitted#1", "funding#0", "script#1"]
    )
    cluster.g_transaction.submit_tx_bare.assert_called_once_with(tx_file=tx_file)
    assert not (tmp_path / "tx.signed.submitted").is_symlink()


def test_submit_api_confirms_after_read_timeout(
    cluster: mock.Mock, tx_output: clusterlib.TxRawOutput, tmp_path: pl.Path
):
    """Confirm an API submission that took effect after a timeout and duplicate rejection."""
    payment = clusterlib.UTXOData(utxo_hash="submitted", utxo_ix=0, amount=3, address="recipient")
    cluster.g_query.get_utxo.side_effect = [tx_output.txins, [payment]]
    tx_file = tmp_path / "tx.signed"
    tx_file.touch()

    with mock.patch.object(
        submit_api,
        "submit_tx_bare",
        side_effect=[
            requests.exceptions.ReadTimeout(),
            submit_api.SubmitApiError("AllInputsAreSpent"),
        ],
    ) as submit_bare:
        confirmed = submit_utils.submit_tx_with_output(
            cluster_obj=cluster,
            tx_file=tx_file,
            tx_raw_output=tx_output,
            submit_method=submit_utils.SubmitMethods.API,
        )

    assert confirmed == [payment]
    assert submit_bare.call_args_list == [mock.call(tx_file=tx_file)] * 2
    cluster.g_transaction.submit_tx_bare.assert_not_called()
    assert (tmp_path / "tx.signed.submitted").resolve() == tx_file


@pytest.mark.parametrize("error", ("BadInputsUTxO", "AllInputsAreSpent"))
def test_confirm_after_first_spent_inputs_error(
    cluster: mock.Mock, tx_output: clusterlib.TxRawOutput, tmp_path: pl.Path, error: str
):
    """Confirm a transaction accepted before the client's internal retry."""
    payment = clusterlib.UTXOData(utxo_hash="submitted", utxo_ix=0, amount=3, address="recipient")
    cluster.g_transaction.submit_tx_bare.side_effect = clusterlib.CLIError(error)
    cluster.g_query.get_utxo.return_value = [payment]
    tx_file = tmp_path / "tx.signed"
    tx_file.touch()

    confirmed = submit_utils.submit_tx_with_output(
        cluster_obj=cluster, tx_file=tx_file, tx_raw_output=tx_output
    )

    assert confirmed == [payment]
    cluster.g_transaction.submit_tx_bare.assert_called_once_with(tx_file=tx_file)
    assert (tmp_path / "tx.signed.submitted").is_symlink()


@pytest.mark.parametrize("wait_fails", (False, True))
def test_preserve_first_rejection_when_unconfirmed(
    cluster: mock.Mock, tx_output: clusterlib.TxRawOutput, tmp_path: pl.Path, wait_fails: bool
):
    """Preserve the first rejection when the output is missing or the chain stalls."""
    rejection = clusterlib.CLIError("BadInputsUTxO")
    cluster.g_transaction.submit_tx_bare.side_effect = rejection
    cluster.g_query.get_utxo.return_value = []
    if wait_fails:
        cluster.wait_for_new_block.side_effect = clusterlib.CLIError("No new blocks")
    tx_file = tmp_path / "tx.signed"

    with pytest.raises(clusterlib.CLIError, match="BadInputsUTxO") as excinfo:
        submit_utils.submit_tx_with_output(
            cluster_obj=cluster, tx_file=tx_file, tx_raw_output=tx_output
        )

    assert excinfo.value is rejection
    cluster.g_transaction.submit_tx_bare.assert_called_once_with(tx_file=tx_file)
    if not wait_fails:
        cluster.g_query.get_utxo.assert_called_once()
    assert not (tmp_path / "tx.signed.submitted").is_symlink()
