"""Helpers for submitting and confirming transactions."""

import enum
import logging
import shutil
import subprocess

import pytest
import requests
from cardano_clusterlib import clusterlib

from cardano_node_tests.utils import custom_clusterlib
from cardano_node_tests.utils import helpers
from cardano_node_tests.utils import submit_api

LOGGER = logging.getLogger(__name__)


class SubmitMethods(enum.StrEnum):
    API = "api"
    CLI = "cli"


# The "submit_method" is a fixture defined in `conftest.py`.
PARAM_SUBMIT_METHOD = pytest.mark.parametrize(
    "submit_method",
    (
        SubmitMethods.CLI,
        pytest.param(
            SubmitMethods.API,
            marks=pytest.mark.skipif(
                not shutil.which("cardano-submit-api"),
                reason="`cardano-submit-api` is not available",
            ),
        ),
    ),
    ids=("submit_cli", "submit_api"),
    indirect=True,
)


def is_submit_api_available() -> bool:
    """Check if `cardano-submit-api` is available."""
    return bool(shutil.which("cardano-submit-api") and submit_api.is_running())


def submit_tx(
    *,
    submit_method: str,
    cluster_obj: clusterlib.ClusterLib,
    tx_file: clusterlib.FileType,
    txins: list[clusterlib.UTXOData],
    wait_blocks: int = 2,
) -> None:
    """Submit a transaction using the selected method.

    Args:
        submit_method: A method to use for submitting the transaction.
        cluster_obj: An instance of `clusterlib.ClusterLib`.
        tx_file: A path to signed transaction file.
        txins: An iterable of `clusterlib.UTXOData`, specifying input UTxOs.
        wait_blocks: A number of new blocks to wait for (default = 2).
    """
    if submit_method == SubmitMethods.CLI:
        cluster_obj.g_transaction.submit_tx(tx_file=tx_file, txins=txins, wait_blocks=wait_blocks)
    elif submit_method == SubmitMethods.API:
        submit_api.submit_tx(
            cluster_obj=cluster_obj, tx_file=tx_file, txins=txins, wait_blocks=wait_blocks
        )
    else:
        msg = f"Unknown submit method: {submit_method}"
        raise ValueError(msg)


def _query_after_confirmation_wait(
    *,
    cluster_obj: clusterlib.ClusterLib,
    query_refs: list[str],
    first_rejection: Exception | None,
) -> list[clusterlib.UTXOData]:
    """Wait for blocks and query UTxOs, preserving an ambiguous rejection if the check fails."""
    try:
        cluster_obj.wait_for_new_block(new_blocks=cluster_obj.confirm_blocks)
        return cluster_obj.g_query.get_utxo(txin=query_refs)
    except (clusterlib.CLIError, subprocess.TimeoutExpired) as exc:
        if first_rejection is not None:
            raise first_rejection from exc
        raise


def submit_tx_with_output(
    *,
    cluster_obj: clusterlib.ClusterLib,
    tx_file: clusterlib.FileType,
    tx_raw_output: clusterlib.TxRawOutput,
    submit_method: str = SubmitMethods.CLI,
) -> list[clusterlib.UTXOData]:
    """Submit a transaction and confirm it by finding any of its regular outputs.

    Args:
        cluster_obj: The cluster to submit to and query.
        tx_file: The signed transaction file.
        tx_raw_output: Build result for the transaction.
        submit_method: Whether to submit using the CLI (default) or submit API.

    Returns:
        The transaction's unspent outputs, sorted by output index.

    Raises:
        ValueError: If the submit method is unknown.
        clusterlib.CLIError: If CLI submission or output confirmation fails.
        submit_api.SubmitApiError: If API submission or output confirmation fails.
    """
    if submit_method not in (SubmitMethods.CLI, SubmitMethods.API):
        msg = f"Unknown submit method: {submit_method}"
        raise ValueError(msg)

    tx_group = cluster_obj.g_transaction
    use_api = submit_method == SubmitMethods.API
    submit_bare = submit_api.submit_tx_bare if use_api else tx_group.submit_tx_bare
    error_type = submit_api.SubmitApiError if use_api else clusterlib.CLIError

    txid = tx_group.get_txid(tx_file=tx_file)
    output_count = tx_raw_output.txouts_count + bool(tx_raw_output.change_address)
    output_refs = [f"{txid}#{index}" for index in range(output_count)]
    # Clusterlib uses the first row of each ScriptTxIn as the spending UTxO.
    script_inputs = [s.txins[0] for s in tx_raw_output.script_txins if s.txins]
    input_refs = {f"{u.utxo_hash}#{u.utxo_ix}" for u in [*tx_raw_output.txins, *script_inputs]}
    query_refs = [*output_refs, *sorted(input_refs)]

    attempts = 20
    for attempt in range(attempts):
        if attempt:
            LOGGER.warning(
                "Resubmitting transaction '%s' (attempt %s/%s).", txid, attempt + 1, attempts
            )

        submit_error: Exception | None = None
        try:
            with custom_clusterlib.defer_submission_marker():
                submit_bare(tx_file=tx_file)
        except (subprocess.TimeoutExpired, requests.exceptions.ReadTimeout) as exc:
            # The node may have accepted the transaction before the client timed out.
            submit_error = exc
        except error_type as exc:
            if not helpers.is_inputs_spent_err(str(exc)):
                raise
            submit_error = exc

        # A first submission can also report spent inputs if the client retried internally.
        first_rejection = (
            submit_error if not attempt and isinstance(submit_error, error_type) else None
        )
        # Query inputs and outputs at the same tip. A rollback can remove the
        # funding inputs without ever creating the outputs of this transaction.
        utxos = _query_after_confirmation_wait(
            cluster_obj=cluster_obj, query_refs=query_refs, first_rejection=first_rejection
        )
        outputs = clusterlib.filter_utxos(utxos=utxos, utxo_hash=txid)
        if outputs:
            custom_clusterlib.create_submitted_file(tx_file=tx_file)
            return sorted(outputs, key=lambda u: u.utxo_ix)

        if first_rejection is not None:
            raise first_rejection

        missing_inputs = input_refs - {f"{u.utxo_hash}#{u.utxo_ix}" for u in utxos}
        if missing_inputs:
            msg = (
                f"No outputs of transaction '{txid}' were found. Cannot resubmit: "
                f"spending inputs missing from the current chain: "
                f"{', '.join(sorted(missing_inputs))}."
            )
            raise error_type(msg) from submit_error

    msg = f"No outputs of transaction '{txid}' were found after {attempts} attempts."
    raise error_type(msg) from submit_error
