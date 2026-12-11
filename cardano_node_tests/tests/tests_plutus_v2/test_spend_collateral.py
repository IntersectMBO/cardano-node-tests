"""Test collateral return and collection for Plutus spending transactions."""

import itertools
import json
import os
import pathlib as pl
import shutil
import sysconfig

import allure
import pytest
import pytest_subtests
from cardano_clusterlib import clusterlib

from cardano_node_tests.cluster_management import cluster_management
from cardano_node_tests.cluster_management import resources_management
from cardano_node_tests.tests import addrs_common
from cardano_node_tests.tests import common
from cardano_node_tests.tests import markers
from cardano_node_tests.tests import plutus_common
from cardano_node_tests.tests.tests_plutus_v2 import spend_build
from cardano_node_tests.tests.tests_plutus_v2 import spend_raw
from cardano_node_tests.utils import cluster_nodes
from cardano_node_tests.utils import clusterlib_utils
from cardano_node_tests.utils import dbsync_utils
from cardano_node_tests.utils import helpers
from cardano_node_tests.utils import tx_view
from cardano_node_tests.utils.versions import VERSIONS


def _n2n_submit_command() -> list[str]:
    """Resolve the submitter command and skip if the executable is missing."""
    tool = "cardano-n2n-submit"
    if not (exe := shutil.which(tool)):
        pytest.skip(f"{tool} is not available on PATH")
    if not (nix_bintools := os.environ.get("NIX_BINTOOLS")):
        return [exe]

    # Alpine and NixOS may lack the standard interpreter path used by manylinux wheels.
    # Only use the Nix loader for the venv binary; PATH overrides manage their own linkage.
    loader_file = pl.Path(nix_bintools) / "nix-support" / "dynamic-linker"
    venv_exe = pl.Path(sysconfig.get_path("scripts")) / tool
    if pl.Path(exe).resolve() != venv_exe.resolve() or not loader_file.is_file():
        return [exe]

    loader = pl.Path(loader_file.read_text(encoding="utf-8").strip())
    return [str(loader), "--library-path", str(loader.parent), exe]


@pytest.fixture
def cluster_collateral(
    cluster_manager: cluster_management.ClusterManager,
) -> tuple[clusterlib.ClusterLib, list[str]]:
    """Check the submitter before reserving Plutus and an available pool."""
    submit_cmd = _n2n_submit_command()
    try:
        helpers.run_command([*submit_cmd, "--help"])
    except RuntimeError as exc:
        pytest.skip(f"Cannot run cardano-n2n-submit: {exc}")

    pools = cluster_management.Resources.ALL_POOLS
    cluster = cluster_manager.get(
        use_resources=[
            cluster_management.Resources.PLUTUS,
            resources_management.OneOf(resources=pools),
        ]
    )
    pool_name = cluster_manager.get_used_resources(from_set=pools)[0]
    pool_num = int(pool_name.removeprefix("node-pool"))
    ports = cluster_nodes.get_cluster_type().cluster_scripts.get_instance_ports(
        instance_num=cluster_manager.cluster_instance_num
    )
    return cluster, [*submit_cmd, "--peer", f"127.0.0.1:{ports.node_ports[pool_num].node}"]


def _mint_collateral_token(
    *, temp_template: str, cluster: clusterlib.ClusterLib, payment_addr: clusterlib.AddressRecord
) -> clusterlib_utils.Token:
    """Mint a native asset for a collateral output."""
    token = clusterlib_utils.new_tokens(
        f"qacoin{clusterlib.get_rand_str(5)}".encode().hex(),
        cluster_obj=cluster,
        temp_template=f"{temp_template}_mint",
        token_mint_addr=payment_addr,
        issuer_addr=payment_addr,
        amount=100,
    )[0]
    return clusterlib_utils.Token(coin=token.token, amount=token.amount)


class TestSpendCollateral:
    """Test full collateral collection and collateral return."""

    @allure.link(helpers.get_vcs_link())
    @markers.SKIPIF_ON_TESTNET
    @markers.SKIPIF_PLUTUSV2_UNUSABLE
    @pytest.mark.skipif(
        VERSIONS.transaction_era != VERSIONS.cluster_era,
        reason="transaction build needs matching cluster and CLI eras",
    )
    @pytest.mark.plutus
    @pytest.mark.smoke
    @pytest.mark.dbsync
    def test_build_automatic_collateral_return(
        self, cluster: clusterlib.ClusterLib, cluster_manager: cluster_management.ClusterManager
    ):
        """Check that `transaction build` returns native assets in token-bearing collateral.

        Fund a Plutus script and a collateral input with a native asset. Build a valid
        spend without specifying total or return collateral and inspect the generated
        collateral return in the transaction body.
        """
        temp_template = common.get_test_id(cluster)
        payment_addr, dst_addr = addrs_common.get_payment_addrs(
            name_template=temp_template,
            cluster_manager=cluster_manager,
            cluster_obj=cluster,
            num=2,
            fund_idx=[0],
        )
        token = _mint_collateral_token(
            temp_template=temp_template, cluster=cluster, payment_addr=payment_addr
        )
        collateral_amount = 10_000_000
        plutus_op = spend_build.PLUTUS_OP_ALWAYS_SUCCEEDS
        script_utxos, collateral_utxos, *__ = spend_build._build_fund_script(
            temp_template=temp_template,
            cluster=cluster,
            payment_addr=payment_addr,
            dst_addr=dst_addr,
            plutus_op=plutus_op,
            amount=10_000_000,
            collateral_amount=collateral_amount,
            tokens_collateral=[token],
        )

        # A successful script lets the CLI evaluate the spend and auto-balance both eras.
        tx_output = cluster.g_transaction.build_tx(
            src_address=payment_addr.address,
            tx_name=f"{temp_template}_spend",
            change_address=dst_addr.address,
            txouts=[clusterlib.TxOut(address=dst_addr.address, amount=2_000_000)],
            script_txins=[
                clusterlib.ScriptTxIn(
                    txins=script_utxos,
                    script_file=plutus_op.script_file,
                    collaterals=collateral_utxos,
                    inline_datum_present=True,
                    redeemer_cbor_file=plutus_op.redeemer_cbor_file or "",
                )
            ],
        )

        # Check the body directly so the builder is covered even without Dijkstra `view`.
        body = clusterlib_utils.load_envelope_cbor(envelope_file=tx_output.out_file)[0]
        fee, return_collateral, total_collateral = body[2], body[16], body[17]
        collateral_percentage = cluster.g_query.get_protocol_params()["collateralPercentage"]
        expected_collateral = (fee * collateral_percentage + 99) // 100
        policy_id, asset_name = (bytes.fromhex(part) for part in token.coin.split("."))
        assert total_collateral == expected_collateral
        assert return_collateral[0].hex() == helpers.decode_bech32(dst_addr.address)
        assert return_collateral[1] == [
            collateral_amount - expected_collateral,
            {policy_id: {asset_name: token.amount}},
        ]

    @allure.link(helpers.get_vcs_link())
    @markers.SKIPIF_ON_TESTNET
    @markers.SKIPIF_PLUTUS_UNUSABLE
    @pytest.mark.skipif(
        VERSIONS.cluster_era < VERSIONS.CONWAY_FIRST
        or VERSIONS.transaction_era != VERSIONS.cluster_era,
        reason="node-to-node submission needs matching Conway or Dijkstra cluster and CLI eras",
    )
    @pytest.mark.plutus
    @pytest.mark.dbsync
    def test_spend_collateral(
        self,
        cluster_collateral: tuple[clusterlib.ClusterLib, list[str]],
        cluster_manager: cluster_management.ClusterManager,
        subtests: pytest_subtests.SubTests,
    ):
        """Check that the node includes a peer's failing transaction with collateral-only effects.

        Check full collection for every supported Plutus version, the combinations of total
        and return collateral, and the return of native assets from token-bearing collateral.
        """
        cluster, submit_cmd = cluster_collateral
        temp_template = common.get_test_id(cluster)

        plutus_versions = ["v1", "v2", "v3"]
        if VERSIONS.transaction_era >= VERSIONS.DIJKSTRA_FIRST:
            plutus_versions.append("v4")

        for plutus_version in plutus_versions:
            with subtests.test("full collateral", plutus_version=plutus_version):
                self._check_collateral(
                    temp_template=f"{temp_template}_full_{plutus_version}",
                    cluster=cluster,
                    cluster_manager=cluster_manager,
                    submit_cmd=submit_cmd,
                    plutus_version=plutus_version,
                )

        for use_total, use_return in itertools.product((True, False), repeat=2):
            with subtests.test(
                "total and return collateral",
                use_total_collateral=use_total,
                use_return_collateral=use_return,
            ):
                self._check_collateral(
                    temp_template=f"{temp_template}_total{int(use_total)}_return{int(use_return)}",
                    cluster=cluster,
                    cluster_manager=cluster_manager,
                    submit_cmd=submit_cmd,
                    plutus_version="v2",
                    use_total_collateral=use_total,
                    use_return_collateral=use_return,
                )

        with subtests.test("collateral with tokens"):
            self._check_collateral(
                temp_template=f"{temp_template}_tokens",
                cluster=cluster,
                cluster_manager=cluster_manager,
                submit_cmd=submit_cmd,
                plutus_version="v2",
                use_total_collateral=True,
                use_return_collateral=True,
                with_token=True,
            )

    def _check_collateral(
        self,
        *,
        temp_template: str,
        cluster: clusterlib.ClusterLib,
        cluster_manager: cluster_management.ClusterManager,
        submit_cmd: list[str],
        plutus_version: str,
        use_total_collateral: bool = False,
        use_return_collateral: bool = False,
        with_token: bool = False,
    ) -> None:
        """Submit a failing spend over node-to-node and check its ledger effects."""
        payment_addr, dst_addr = addrs_common.get_payment_addrs(
            name_template=temp_template,
            cluster_manager=cluster_manager,
            cluster_obj=cluster,
            num=2,
            fund_idx=[0],
            amount=3_000_000_000,
        )
        failing_script = plutus_common.ALWAYS_FAILS[plutus_version]
        plutus_op = plutus_common.PlutusOp(
            script_file=failing_script.script_file,
            datum_file=plutus_common.DATUM_42_TYPED,
            redeemer_cbor_file=plutus_common.REDEEMER_42_CBOR,
            execution_cost=failing_script.execution_cost,
        )
        assert plutus_op.execution_cost

        redeem_cost = plutus_common.compute_cost(
            execution_cost=plutus_op.execution_cost,
            protocol_params=cluster.g_query.get_protocol_params(),
        )
        amount = 2_000_000
        return_amount = redeem_cost.collateral * 3 if use_return_collateral else 0
        return_txouts = (
            [clusterlib.TxOut(address=dst_addr.address, amount=return_amount)]
            if use_return_collateral
            else []
        )
        collateral_tokens = []

        # Create any native collateral asset and fund the script and collateral outputs.
        if with_token:
            token = _mint_collateral_token(
                temp_template=temp_template, cluster=cluster, payment_addr=payment_addr
            )
            collateral_tokens.append(token)
            return_txouts.append(
                clusterlib.TxOut(address=dst_addr.address, amount=token.amount, coin=token.coin)
            )

        script_utxos, collateral_utxos, *__ = spend_raw._fund_script(
            temp_template=temp_template,
            cluster=cluster,
            payment_addr=payment_addr,
            dst_addr=dst_addr,
            plutus_op=plutus_op,
            amount=amount,
            redeem_cost=redeem_cost,
            collateral_amount=redeem_cost.collateral + return_amount,
            tokens_collateral=collateral_tokens,
        )

        # Build a balanced transaction with explicit execution units. Its ordinary inputs
        # and outputs include a payment as well as the script spend.
        payment_utxo = next(
            r
            for r in clusterlib_utils.get_just_lovelace_utxos(
                address_utxos=cluster.g_query.get_utxo(address=payment_addr.address)
            )
            if r.amount >= 100_000_000
        )
        signing_keys = [payment_addr.skey_file, dst_addr.skey_file]
        tx_output = cluster.g_transaction.build_raw_tx_bare(
            out_file=f"{temp_template}_spend.body",
            txins=[payment_utxo],
            txouts=[
                clusterlib.TxOut(address=dst_addr.address, amount=amount),
                clusterlib.TxOut(address=payment_addr.address, amount=payment_utxo.amount),
            ],
            tx_files=clusterlib.TxFiles(signing_key_files=signing_keys),
            fee=redeem_cost.fee + spend_raw.FEE_REDEEM_TXSIZE,
            script_txins=[
                clusterlib.ScriptTxIn(
                    txins=script_utxos,
                    script_file=plutus_op.script_file,
                    collaterals=collateral_utxos,
                    execution_units=(
                        plutus_op.execution_cost.per_time,
                        plutus_op.execution_cost.per_space,
                    ),
                    redeemer_cbor_file=plutus_op.redeemer_cbor_file or "",
                    datum_file=plutus_op.datum_file or "",
                )
            ],
            return_collateral_txouts=return_txouts,
            total_collateral_amount=redeem_cost.collateral if use_total_collateral else None,
        )
        signed = cluster.g_transaction.sign_tx(
            tx_body_file=tx_output.out_file,
            signing_key_files=signing_keys,
            tx_name=f"{temp_template}_spend",
        )

        # Let the node pull and evaluate the unchanged transaction.
        response = json.loads(
            helpers.run_command(
                [
                    *submit_cmd,
                    "--network-magic",
                    cluster.network_magic,
                    "--tx-file",
                    signed,
                ]
            )
        )
        tx_id = cluster.g_transaction.get_txid(tx_file=signed)
        assert response == {"tx_id": tx_id, "status": "acknowledged"}, response

        # An acknowledgement is not proof of inclusion. Wait for collateral collection,
        # then check that the ordinary inputs and outputs were unaffected.
        clusterlib_utils.check_txins_spent(cluster_obj=cluster, txins=collateral_utxos)
        ordinary_inputs = [*script_utxos, payment_utxo]
        assert set(cluster.g_query.get_utxo(utxo=ordinary_inputs)) == set(ordinary_inputs)
        assert not cluster.g_query.get_utxo(
            txin=[f"{tx_id}#{index}" for index in range(tx_output.txouts_count)]
        )
        returned = cluster.g_query.get_utxo(txin=f"{tx_id}#{tx_output.txouts_count}")
        assert {(r.address, r.coin, r.amount) for r in returned} == {
            (r.address, r.coin, r.amount) for r in return_txouts
        }
        charged = clusterlib.calculate_utxos_balance(
            utxos=collateral_utxos
        ) - clusterlib.calculate_utxos_balance(utxos=returned)
        assert charged == redeem_cost.collateral, f"Incorrect collateral charged: {charged}"

        # Local submission reports the error when the collateral is already spent.
        with pytest.raises(clusterlib.CLIError) as excinfo:
            cluster.g_transaction.submit_tx_bare(tx_file=signed)
        with common.allow_unstable_error_messages():
            assert helpers.is_inputs_spent_err(str(excinfo.value)), str(excinfo.value)

        tx_view.check_tx_view(cluster_obj=cluster, tx_raw_output=tx_output)
        if return_txouts:
            dbsync_utils.check_tx_phase_2_failure(
                cluster_obj=cluster, tx_raw_output=tx_output, collateral_charged=charged
            )
        elif db_tx := dbsync_utils.get_tx(cluster_obj=cluster, tx_raw_output=tx_output):
            assert not db_tx.txouts, db_tx.txouts
            assert db_tx.fee == charged, f"Incorrect collateral charged in db-sync: {db_tx.fee}"
