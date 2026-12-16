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
        "user1": 1_000_000,
        "user2": 2_100_000,
        "user3": dust_balance,
        "user4": funded_balance,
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
        all_faucets={name: {"payment": _address(name)} for name in balances},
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
    expected_sources = ["user3", "user4"] if dust_balance else ["user4"]
    assert [call.kwargs["src_address"] for call in build_calls] == expected_sources
    assert len({call.kwargs["tx_name"] for call in build_calls}) == len(build_calls)
    build_args = build_calls[-1].kwargs
    assert build_args["fee"] == 220_000
    assert build_args["src_addr_utxos"] == get_utxo("user4")
    if dust_balance:
        cluster.g_transaction.calculate_min_req_utxo.assert_any_call(
            txouts=[clusterlib.TxOut(address="user3", amount=280_000)]
        )
    cluster.g_transaction.sign_tx.assert_called_once()
    assert cluster.g_transaction.sign_tx.call_args.kwargs["tx_body_file"] == result.out_file
    cluster.g_transaction.submit_tx.assert_called_once()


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
