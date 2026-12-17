"""Unit tests for submit API mempool retry behavior."""

import functools
import pathlib as pl
import types
from unittest import mock

import pytest
import requests
from cardano_clusterlib import clusterlib

from cardano_node_tests.utils import submit_api
from cardano_node_tests.utils import submit_utils


def _response(status: int, text: str) -> requests.Response:
    """Create a response without making an HTTP request."""
    response = requests.Response()
    response.status_code = status
    response._content = text.encode()
    return response


@pytest.fixture
def submission(tmp_path: pl.Path, monkeypatch: pytest.MonkeyPatch) -> types.SimpleNamespace:
    """Provide a fake API session, payload and monotonic clock."""
    cbor_file = tmp_path / "tx.cbor"
    cbor_file.write_bytes(b"transaction")
    clock = types.SimpleNamespace(now=0.0)

    def sleep(delay: float) -> None:
        clock.now += delay

    sleeper = mock.Mock(side_effect=sleep)
    monkeypatch.setattr(
        submit_api, "time", types.SimpleNamespace(monotonic=lambda: clock.now, sleep=sleeper)
    )
    jitter = mock.Mock(side_effect=lambda _low, high: high)
    monkeypatch.setattr(submit_api, "random", types.SimpleNamespace(uniform=jitter))
    post = mock.Mock(return_value=_response(202, '"txid"'))
    monkeypatch.setattr(
        submit_api.http_client, "get_session", lambda: types.SimpleNamespace(post=post)
    )
    return types.SimpleNamespace(
        submit=functools.partial(submit_api.post_cbor, cbor_file=cbor_file, url="http://submit"),
        post=post,
        clock=clock,
        sleep=sleeper,
        jitter=jitter,
    )


def test_submission_success(submission: types.SimpleNamespace) -> None:
    """Return the successful response without sleeping."""
    assert submission.submit() is submission.post.return_value
    assert submission.post.call_count == 1
    assert submission.post.call_args.kwargs["data"] == b"transaction"
    assert submission.post.call_args.kwargs["timeout"] == 180
    submission.sleep.assert_not_called()


def test_exponential_backoff(submission: types.SimpleNamespace) -> None:
    """Match CLI retry delays, capping jittered backoff without a fixed attempt limit."""
    submission.post.side_effect = [_response(400, "MempoolTxTooSlow")] * 7 + [
        submission.post.return_value
    ]
    assert submission.submit(retry_max_delay=5) is submission.post.return_value
    assert submission.sleep.call_args_list == [mock.call(d) for d in (2, 4, 5, 5, 5, 5, 5)]
    assert submission.jitter.call_args_list == [mock.call(d / 2, d) for d in (2, 4, 5, 5, 5, 5, 5)]
    assert [c.kwargs["timeout"] for c in submission.post.call_args_list] == [
        180,
        178,
        174,
        169,
        164,
        159,
        154,
        149,
    ]


def test_retry_budget(submission: types.SimpleNamespace, caplog: pytest.LogCaptureFixture) -> None:
    """Stop rather than sleep beyond the budget, retaining the last rejection."""
    submission.post.side_effect = [
        _response(400, "MempoolTxTooSlow (first rejection)"),
        _response(400, "MempoolTxTooSlow (last rejection)"),
        _response(400, "MempoolTxTooSlow (last rejection)"),
    ]
    with pytest.raises(submit_api.SubmitApiError, match=r"3 attempts.*7s retry budget") as excinfo:
        submission.submit(retry_timeout=7)
    assert "last rejection" in str(excinfo.value)
    assert "first rejection" not in str(excinfo.value)
    assert "retrying submit-api in 2.00s: MempoolTxTooSlow (first rejection)" in caplog.text
    assert "retrying submit-api in 4.00s: MempoolTxTooSlow (last rejection)" in caplog.text
    assert submission.sleep.call_args_list == [mock.call(2), mock.call(4)]
    assert submission.clock.now == 6


def test_default_backoff_cap(submission: types.SimpleNamespace) -> None:
    """Stop increasing the delay at the default thirty-second cap."""
    submission.post.side_effect = [_response(400, "MempoolTxTooSlow")] * 8 + [
        submission.post.return_value
    ]
    assert submission.submit() is submission.post.return_value
    assert submission.sleep.call_args_list == [mock.call(d) for d in (2, 4, 8, 16, 30, 30, 30, 30)]


@pytest.mark.parametrize("cap", [0.5, 30])
def test_lower_jitter_bound(submission: types.SimpleNamespace, cap: float) -> None:
    """Keep equal jitter above zero and respect caps smaller than the initial delay."""
    submission.jitter.side_effect = lambda low, _high: low
    submission.post.side_effect = [_response(400, "MempoolTxTooSlow")] * 3 + [
        submission.post.return_value
    ]
    assert submission.submit(retry_max_delay=cap) is submission.post.return_value
    assert submission.sleep.call_args_list == [mock.call(min(d, cap) / 2) for d in (2, 4, 8)]


def test_slow_attempt_consumes_budget(submission: types.SimpleNamespace) -> None:
    """Count time inside HTTP requests and do not retry after expiry."""

    def reject(*_args: object, **_kwargs: object) -> requests.Response:
        submission.clock.now += 7
        return _response(400, "MempoolTxTooSlow")

    submission.post.side_effect = reject
    with pytest.raises(submit_api.SubmitApiError, match="1 attempts"):
        submission.submit(retry_timeout=7)
    assert submission.post.call_count == 1
    submission.sleep.assert_not_called()


def test_oversleep_consumes_budget(submission: types.SimpleNamespace) -> None:
    """Recheck the deadline after waking up late."""
    submission.post.return_value = _response(400, "MempoolTxTooSlow")
    submission.sleep.side_effect = lambda _delay: setattr(submission.clock, "now", 1000)
    with pytest.raises(submit_api.SubmitApiError, match="1 attempts"):
        submission.submit()
    assert submission.post.call_count == 1


@pytest.mark.parametrize(
    ("status", "text"),
    [(400, "BadInputsUTxO"), (500, "MempoolTxTooSlow"), (202, "MempoolTxTooSlow")],
)
def test_other_responses_return(submission: types.SimpleNamespace, status: int, text: str) -> None:
    """Only retry a 400 response containing the explicit rejection."""
    response = _response(status, text)
    submission.post.return_value = response
    assert submission.submit() is response
    assert submission.post.call_count == 1
    submission.sleep.assert_not_called()


@pytest.mark.parametrize("error", [requests.ReadTimeout("ambiguous"), requests.ConnectionError()])
def test_transport_errors_propagate(submission: types.SimpleNamespace, error: Exception) -> None:
    """Do not retry errors that leave submission status unknown."""
    submission.post.side_effect = error
    with pytest.raises(type(error)) as excinfo:
        submission.submit()
    assert excinfo.value is error
    assert submission.post.call_count == 1
    submission.sleep.assert_not_called()


def test_request_timeout_cap(submission: types.SimpleNamespace) -> None:
    """Preserve the request timeout cap for larger budgets."""
    submission.submit(retry_timeout=900)
    assert submission.post.call_args.kwargs["timeout"] == 300


@pytest.mark.parametrize("setting", ["retry_timeout", "retry_max_delay"])
@pytest.mark.parametrize("value", [0, -1, float("inf"), float("nan")])
def test_invalid_settings(submission: types.SimpleNamespace, setting: str, value: float) -> None:
    """Reject invalid retry settings before submitting anything."""
    with pytest.raises(ValueError, match=f"{setting} must be finite and positive"):
        submission.submit(**{setting: value})
    submission.post.assert_not_called()


@pytest.fixture
def signed_tx(tmp_path: pl.Path, monkeypatch: pytest.MonkeyPatch) -> pl.Path:
    """Provide a signed envelope and an isolated location for the API artifacts."""
    tx_file = tmp_path / "test.signed"
    tx_file.write_text('{"cborHex": "0102"}')
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(submit_api.cluster_nodes, "get_instance_num", lambda: 0)
    monkeypatch.setattr(submit_api.cluster_nodes, "get_cluster_type", mock.Mock())
    return tx_file


def test_bare_submission_records_acceptance(
    signed_tx: pl.Path, submission: types.SimpleNamespace
) -> None:
    """An accepted bare API submission creates a relative marker."""
    result = submit_api.submit_tx_bare(tx_file=signed_tx)
    assert result.txid == "txid"
    assert result.response is submission.post.return_value
    assert signed_tx.with_suffix(".signed.submitted").readlink() == pl.Path(signed_tx.name)


def test_bare_api_submission_survives_marker_write_failure(
    signed_tx: pl.Path, submission: types.SimpleNamespace, caplog: pytest.LogCaptureFixture
) -> None:
    """Return the accepted API response even when the marker path cannot be created."""
    marker = signed_tx.with_suffix(".signed.submitted")
    marker.write_text("occupied")

    result = submit_api.submit_tx_bare(tx_file=signed_tx)

    assert result.txid == "txid"
    assert result.response is submission.post.return_value
    submission.post.assert_called_once()
    assert marker.read_text() == "occupied"
    assert "Could not record bare submission" in caplog.text


def test_bare_rejection_does_not_create_marker(
    signed_tx: pl.Path, submission: types.SimpleNamespace
) -> None:
    """A rejected API submission still raises its original error and leaves no marker."""
    submission.post.return_value = _response(400, "BadInputsUTxO")
    with pytest.raises(submit_api.SubmitApiError, match="BadInputsUTxO"):
        submit_api.submit_tx_bare(tx_file=signed_tx)
    assert not signed_tx.with_suffix(".signed.submitted").is_symlink()


@pytest.mark.parametrize("confirm_by_output", [False, True])
def test_confirmed_api_submission_defers_marker(
    signed_tx: pl.Path, submission: types.SimpleNamespace, confirm_by_output: bool
) -> None:
    """Both confirmation paths leave the marker absent until the transaction is confirmed."""
    marker = signed_tx.with_suffix(".signed.submitted")
    txin = clusterlib.UTXOData(utxo_hash="payer_tx", utxo_ix=0, amount=10, address="payer")
    output = clusterlib.UTXOData(utxo_hash="txid", utxo_ix=0, amount=9, address="recipient")
    replies = iter([[txin], [output] if confirm_by_output else []])

    def query(**_kwargs: object) -> list[clusterlib.UTXOData]:
        assert not marker.is_symlink()
        return next(replies)

    cluster = mock.Mock()
    cluster.g_query.get_utxo.side_effect = query
    cluster.g_transaction.get_txid.return_value = "txid"
    if confirm_by_output:
        tx_data = mock.Mock(txins=[txin], txouts_count=1, change_address="", script_txins=[])
        assert submit_utils.submit_tx_with_output(
            cluster_obj=cluster,
            tx_file=signed_tx,
            tx_raw_output=tx_data,
            submit_method=submit_utils.SubmitMethods.API,
        ) == [output]
    else:
        assert submit_api.submit_tx(cluster_obj=cluster, tx_file=signed_tx, txins=[txin]) == "txid"

    assert submission.post.call_count == 2
    assert marker.resolve() == signed_tx
