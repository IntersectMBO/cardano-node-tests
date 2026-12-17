"""Unit tests for transaction submission helpers."""

import dataclasses
import os
import pathlib as pl
from unittest import mock

import pytest
import requests
from cardano_clusterlib import clusterlib
from cardano_clusterlib import transaction_group

from cardano_node_tests.utils import custom_clusterlib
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


@pytest.fixture
def tracked_bare_submit(cluster: mock.Mock, monkeypatch: pytest.MonkeyPatch) -> mock.Mock:
    """Use the custom transaction group with the underlying CLI operations mocked."""
    cluster.genesis = {"protocolParams": {"minFeeB": 44}}
    cluster.g_transaction = custom_clusterlib.TransactionGroup(clusterlib_obj=cluster)
    bare = mock.Mock(return_value="submitted")
    monkeypatch.setattr(transaction_group.TransactionGroup, "submit_tx_bare", bare)
    monkeypatch.setattr(
        transaction_group.TransactionGroup, "get_txid", mock.Mock(return_value="submitted")
    )
    return bare


def test_direct_bare_submission_creates_marker(
    cluster: mock.Mock, tracked_bare_submit: mock.Mock, tmp_path: pl.Path
):
    """Record accepted direct bare submissions and forward the configured retry limits."""
    tx_file = tmp_path / "direct.signed"
    tx_file.touch()
    assert (
        cluster.g_transaction.submit_tx_bare(tx_file, retry_timeout=10, retry_max_delay=5)
        == "submitted"
    )
    tracked_bare_submit.assert_called_once_with(
        tx_file=tx_file, retry_timeout=10, retry_max_delay=5
    )
    assert tx_file.with_suffix(".signed.submitted").readlink() == pl.Path(tx_file.name)
    cluster.wait_for_new_block.assert_not_called()
    cluster.g_query.get_utxo.assert_not_called()


def test_direct_bare_submission_survives_marker_write_failure(
    cluster: mock.Mock,
    tracked_bare_submit: mock.Mock,
    tmp_path: pl.Path,
    caplog: pytest.LogCaptureFixture,
):
    """Keep the CLI result when the filename fits but the marker name does not."""
    suffix = ".signed"
    name_max = os.pathconf(tmp_path, "PC_NAME_MAX")
    tx_file = tmp_path / ("t" * (name_max - len(suffix)) + suffix)
    tx_file.touch()

    assert cluster.g_transaction.submit_tx_bare(tx_file=tx_file) == "submitted"
    tracked_bare_submit.assert_called_once()
    assert "Could not record bare submission" in caplog.text


@pytest.mark.parametrize("confirm_by_output", [False, True])
def test_confirmed_submission_defers_markers_until_confirmation(
    cluster: mock.Mock,
    tracked_bare_submit: mock.Mock,
    tx_output: clusterlib.TxRawOutput,
    tmp_path: pl.Path,
    confirm_by_output: bool,
):
    """Leave no premature marker between accepted attempts and confirmation."""
    tx_file = tmp_path / "verified.signed"
    tx_file.touch()
    marker = tx_file.with_suffix(".signed.submitted")
    output = clusterlib.UTXOData(utxo_hash="submitted", utxo_ix=0, amount=3, address="recipient")
    responses = iter([tx_output.txins, [output] if confirm_by_output else []])

    def query(**_kwargs: object) -> list[clusterlib.UTXOData]:
        assert not marker.is_symlink()
        return next(responses)

    cluster.g_query.get_utxo.side_effect = query
    if confirm_by_output:
        assert submit_utils.submit_tx_with_output(
            cluster_obj=cluster, tx_file=tx_file, tx_raw_output=tx_output
        ) == [output]
    else:
        assert (
            cluster.g_transaction.submit_tx(tx_file=tx_file, txins=tx_output.txins) == "submitted"
        )

    assert tracked_bare_submit.call_count == 2
    assert marker.resolve() == tx_file


def test_failed_confirmation_does_not_mark_or_disable_later_bare_submissions(
    cluster: mock.Mock,
    tracked_bare_submit: mock.Mock,
    tx_output: clusterlib.TxRawOutput,
    tmp_path: pl.Path,
):
    """A failed confirmation leaves no marker and restores direct bare tracking."""
    tx_file = tmp_path / "unconfirmed.signed"
    tx_file.touch()
    cluster.g_query.get_utxo.return_value = tx_output.txins
    with pytest.raises(clusterlib.CLIError, match="didn't make it to the chain"):
        cluster.g_transaction.submit_tx(tx_file=tx_file, txins=tx_output.txins)

    assert tracked_bare_submit.call_count > 1
    assert not tx_file.with_suffix(".signed.submitted").is_symlink()
    cluster.g_transaction.submit_tx_bare(tx_file=tx_file)
    assert tx_file.with_suffix(".signed.submitted").resolve() == tx_file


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


def test_rejected_bare_submission_does_not_create_marker(
    cluster: mock.Mock, tracked_bare_submit: mock.Mock, tmp_path: pl.Path
):
    """Preserve the CLI error without recording a rejected transaction."""
    tx_file = tmp_path / "tx.signed"
    tx_file.touch()
    tracked_bare_submit.side_effect = clusterlib.CLIError("rejected")

    with pytest.raises(clusterlib.CLIError, match="rejected"):
        cluster.g_transaction.submit_tx_bare(tx_file=tx_file)

    assert not tx_file.with_suffix(".signed.submitted").is_symlink()


def test_bare_resubmission_keeps_existing_marker(
    cluster: mock.Mock, tracked_bare_submit: mock.Mock, tmp_path: pl.Path
):
    """Repeated acceptance of the same transaction does not fail on the existing marker."""
    tx_file = tmp_path / "tx.signed"
    tx_file.touch()
    cluster.g_transaction.submit_tx_bare(tx_file=tx_file)
    marker = tx_file.with_suffix(".signed.submitted")

    assert cluster.g_transaction.submit_tx_bare(tx_file=tx_file) == "submitted"

    assert tracked_bare_submit.call_count == 2
    assert marker.resolve() == tx_file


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
