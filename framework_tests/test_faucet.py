"""Unit tests for choosing and initializing test faucets."""

import pathlib as pl
import types
from functools import partial
from unittest import mock

import pytest
from cardano_clusterlib import clusterlib

from cardano_node_tests.utils import cluster_nodes
from cardano_node_tests.utils import faucet


def _address(name: str) -> clusterlib.AddressRecord:
    """Create an address record without writing key files."""
    return clusterlib.AddressRecord(
        address=name, vkey_file=pl.Path(f"{name}.vkey"), skey_file=pl.Path(f"{name}.skey")
    )


@pytest.mark.parametrize(
    ("dust_balance", "funded_balance"), [(0, 0), (0, 5_000_000), (2_500_000, 5_000_000)]
)
def test_funding_checks_balance_and_fee(
    tmp_path: pl.Path, monkeypatch: pytest.MonkeyPatch, dust_balance: int, funded_balance: int
):
    """Skip faucets that cannot cover the payment, fee, or minimum change."""
    monkeypatch.setattr(faucet.random, "shuffle", lambda _: None)
    monkeypatch.setattr(faucet.temptools, "get_basetemp", lambda: tmp_path)
    amount = 2_000_000
    balances = {
        "addr_test1user1": 1_000_000,
        "addr_test1user2": 2_100_000,
        "addr_test1user3": dust_balance,
        "addr_test1user4": funded_balance,
    }

    def get_utxo(address: str) -> list[clusterlib.UTXOData]:
        return [
            clusterlib.UTXOData(
                utxo_hash=address, utxo_ix=0, amount=balances[address], address=address
            )
        ]

    def build_raw_tx(
        *, src_address: str, tx_name: str, txouts: list[clusterlib.TxOut], fee: int, **_: object
    ) -> types.SimpleNamespace:
        change = clusterlib.TxOut(address=src_address, amount=balances[src_address] - amount - fee)
        return types.SimpleNamespace(
            txouts=[*txouts, change],
            out_file=tmp_path / f"{tx_name}.body",
            txins=get_utxo(src_address),
        )

    cluster = mock.Mock()
    cluster.g_query.get_utxo.side_effect = get_utxo
    cluster.g_transaction.calculate_tx_fee.return_value = 200_000
    cluster.g_transaction.build_raw_tx.side_effect = build_raw_tx
    cluster.g_transaction.calculate_min_req_utxo.return_value = clusterlib.Value(
        value=849_070, coin="Lovelace"
    )
    fund = partial(
        faucet.fund_from_faucet,
        _address("dst"),
        cluster_obj=cluster,
        all_faucets={
            f"user{i}": {"payment": _address(addr)} for i, addr in enumerate(balances, start=1)
        },
        amount=amount,
        tx_name="test",
        force=True,
    )

    if not funded_balance:
        with pytest.raises(clusterlib.CLIError, match=r"Insufficient faucet funds.*2100000"):
            fund()
        cluster.g_transaction.build_raw_tx.assert_not_called()
        cluster.g_transaction.submit_tx.assert_not_called()
        return

    result = fund()
    assert result is not None
    build_calls = cluster.g_transaction.build_raw_tx.call_args_list
    expected_sources = (
        ["addr_test1user3", "addr_test1user4"] if dust_balance else ["addr_test1user4"]
    )
    assert [call.kwargs["src_address"] for call in build_calls] == expected_sources
    assert len({call.kwargs["tx_name"] for call in build_calls}) == len(build_calls)
    build_args = build_calls[-1].kwargs
    assert build_args["fee"] == 220_000
    assert build_args["src_addr_utxos"] == get_utxo("addr_test1user4")
    if dust_balance:
        cluster.g_transaction.calculate_min_req_utxo.assert_any_call(
            txouts=[clusterlib.TxOut(address="addr_test1user3", amount=280_000)]
        )
    cluster.g_transaction.sign_tx.assert_called_once()
    assert cluster.g_transaction.sign_tx.call_args.kwargs["tx_body_file"] == result.out_file
    cluster.g_transaction.submit_tx.assert_called_once()


def test_funding_with_byron_change(tmp_path: pl.Path, monkeypatch: pytest.MonkeyPatch):
    """Send Byron faucet change without calling the Shelley-only minimum-UTxO calculator."""
    monkeypatch.setattr(faucet.temptools, "get_basetemp", lambda: tmp_path)
    payment = _address("2657WMsDfac5QNrfvHAVE4nTB52ZUyhdM3MxAWMGgEHdMkzhUQhJNrQweZfbbTQad")
    dst = _address("addr_test1dst")
    txins = [
        clusterlib.UTXOData(
            utxo_hash="genesis", utxo_ix=0, amount=5_000_000, address=payment.address
        )
    ]
    tx = types.SimpleNamespace(
        txouts=[
            clusterlib.TxOut(address=dst.address, amount=2_000_000),
            clusterlib.TxOut(address=payment.address, amount=2_780_000),
        ],
        out_file=tmp_path / "funding.body",
        txins=txins,
    )
    cluster = mock.Mock()
    cluster.g_query.get_utxo.return_value = txins
    cluster.g_transaction.calculate_tx_fee.return_value = 200_000
    cluster.g_transaction.build_raw_tx.return_value = tx

    result = faucet.fund_from_faucet(
        dst, cluster_obj=cluster, faucet_data={"payment": payment}, amount=2_000_000, force=True
    )

    assert result is tx
    cluster.g_transaction.calculate_min_req_utxo.assert_not_called()
    cluster.g_transaction.submit_tx.assert_called_once_with(
        tx_file=cluster.g_transaction.sign_tx.return_value, txins=txins
    )


def test_testnet_keeps_all_funded_faucets(tmp_path: pl.Path, monkeypatch: pytest.MonkeyPatch):
    """Fund only the addresses whose keys remain available to the tests."""
    shelley_dir = tmp_path / "shelley"
    shelley_dir.mkdir()
    (shelley_dir / "faucet.addr").write_text("faucet")
    monkeypatch.setattr(
        cluster_nodes, "get_cluster_env", lambda: types.SimpleNamespace(state_dir=tmp_path)
    )
    fund = mock.Mock()
    monkeypatch.setattr(faucet, "fund_from_faucet", fund)
    cluster = mock.Mock()
    cluster.g_query.get_address_balance.return_value = 100_000_000
    cluster.g_address.gen_payment_addr_and_keys.side_effect = lambda *, name, **_: _address(name)

    addrs_data = cluster_nodes.TestnetCluster().create_addrs_data(cluster_obj=cluster)

    original_faucet = addrs_data["user2"]
    assert original_faucet["payment"].address == "faucet"
    assert list(fund.call_args.args) == [
        addrs_data[name]["payment"] for name in ("user3", "user4", "user5")
    ]
    assert fund.call_args.kwargs["faucet_data"] == original_faucet
    assert fund.call_args.kwargs["amount"] == 25_000_000
