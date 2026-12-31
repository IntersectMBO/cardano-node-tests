"""Compare Plutus V1 contexts with redeemers generated from draft transactions."""

import dataclasses
import datetime
import json
import pathlib as pl
import shutil

import allure
import pytest
from cardano_clusterlib import clusterlib

from cardano_node_tests.cluster_management import cluster_management
from cardano_node_tests.tests import addrs_common
from cardano_node_tests.tests import common
from cardano_node_tests.tests import markers
from cardano_node_tests.tests import plutus_common
from cardano_node_tests.tests.tests_plutus import mint_build
from cardano_node_tests.tests.tests_plutus import mint_raw
from cardano_node_tests.tests.tests_plutus import spend_build
from cardano_node_tests.tests.tests_plutus import spend_raw
from cardano_node_tests.utils import clusterlib_utils
from cardano_node_tests.utils import dbsync_utils
from cardano_node_tests.utils import helpers
from cardano_node_tests.utils import node_consistency
from cardano_node_tests.utils import submit_utils
from cardano_node_tests.utils import tx_view
from cardano_node_tests.utils.versions import VERSIONS
from cardano_node_tests.utils.versions import EraName

pytestmark = [markers.SKIPIF_PLUTUS_UNUSABLE, pytest.mark.plutus]

_CONWAY_ONLY = pytest.mark.skipif(
    not (VERSIONS.transaction_era_name == VERSIONS.cluster_era_name == EraName.CONWAY),
    reason="create-script-context supports Conway transactions and UTxOs",
)
_REQUIRES_CONTEXT_QUERIES = pytest.mark.skipif(
    not (
        clusterlib_utils.cli_has("conway query era-history")
        and clusterlib_utils.cli_has("conway query utxo --output-cbor-bin")
    ),
    reason="cardano-cli must support querying era history and CBOR UTxOs",
)
_SPEND_SCRIPT = plutus_common.SCRIPTS_V1_DIR / "context-equivalence-test.plutus"
_MINT_SCRIPT = plutus_common.SCRIPTS_V1_DIR / "minting-context-equivalence-test.plutus"
# Leave headroom for build-raw, which does not estimate execution units.
_SPEND_BUDGET = plutus_common.ExecutionCost(
    per_time=1_000_000_000, per_space=4_000_000, fixed_cost=0
)
_MINT_BUDGET = plutus_common.ExecutionCost(per_time=500_000_000, per_space=2_000_000, fixed_cost=0)
_MINT_COST = plutus_common.ExecutionCost(
    per_time=298_265_802, per_space=1_351_776, fixed_cost=99_502
)


@pytest.fixture(scope="session")
def context_tool_cmd() -> list[str]:
    """Check that the context tool is runnable before setting up a cluster."""
    return common.require_test_app("create-script-context")


def _create_redeemer(
    *,
    context_tool_cmd: list[str],
    cluster: clusterlib.ClusterLib,
    redeemer_file: pl.Path,
    draft_file: pl.Path | None = None,
    payment_address: str = "",
) -> None:
    """Create a dummy redeemer or resolve a draft's inputs and generate its real redeemer."""
    args = [*context_tool_cmd, "--plutus-v1", "--out-file", str(redeemer_file)]
    if draft_file is not None:
        body = clusterlib_utils.load_envelope_cbor(envelope_file=draft_file)[0]
        # Query only ordinary inputs; collateral cannot appear in the Plutus V1 context.
        txins = [
            arg
            for tx_hash, index in sorted(body[0])
            for arg in ("--tx-in", f"{tx_hash.hex()}#{index}")
        ]
        utxo_file = redeemer_file.with_suffix(".utxos.cbor")
        era_history_file = redeemer_file.with_suffix(".era-history.json")
        cluster.g_query.query_cli(
            ["utxo", *txins, "--output-cbor-bin", "--out-file", str(utxo_file)]
        )
        cluster.g_query.query_cli(["era-history", "--out-file", str(era_history_file)])

        start = datetime.datetime.fromisoformat(cluster.genesis["systemStart"])
        system_start_ms = (start - datetime.datetime(1970, 1, 1, tzinfo=datetime.UTC)) // (
            datetime.timedelta(milliseconds=1)
        )
        args.extend(
            [
                "--generate-tx",
                str(draft_file),
                "--utxo-file",
                str(utxo_file),
                "--era-history-file",
                str(era_history_file),
                "--system-start-ms",
                str(system_start_ms),
            ]
        )
        if payment_address:
            outputs = cluster.g_transaction.view_tx_dict(tx_body_file=draft_file)["outputs"]
            (payment_index,) = (
                i for i, output in enumerate(outputs) if output["address"] == payment_address
            )
            args.extend(["--payment-output-index", str(payment_index)])
    helpers.run_command(args)


class TestContextEquivalence:
    """Check that the node supplies the expected context to Plutus V1 scripts."""

    @allure.link(helpers.get_vcs_link())
    @_CONWAY_ONLY
    @_REQUIRES_CONTEXT_QUERIES
    @pytest.mark.parametrize(
        "build_method",
        (
            pytest.param("build", marks=markers.SKIPIF_BUILD_UNUSABLE),
            "build-raw",
        ),
    )
    @pytest.mark.smoke
    @pytest.mark.testnets
    @pytest.mark.dbsync
    def test_spending_context_equivalence(
        self,
        context_tool_cmd: list[str],
        cluster: clusterlib.ClusterLib,
        cluster_manager: cluster_management.ClusterManager,
        build_method: str,
    ):
        """Lock a datum-bearing UTxO, build a draft spend, and spend it with the real redeemer.

        Include a Conway stake registration certificate so the validator checks the V1
        certificate projection alongside the input, output, datum, and validity interval.
        """
        temp_template = common.get_test_id(cluster)
        sender, recipient = addrs_common.get_pool_users(
            name_template=temp_template,
            cluster_manager=cluster_manager,
            cluster_obj=cluster,
            num=2,
            fund_idx=[0],
            amount=3_000_000_000,
        )
        deposit = addrs_common.get_conway_address_deposit(cluster_obj=cluster)
        certificate = cluster.g_stake_address.gen_stake_addr_registration_cert(
            addr_name=temp_template,
            deposit_amt=deposit,
            stake_vkey_file=sender.stake.vkey_file,
        )
        tx_files = clusterlib.TxFiles(
            certificate_files=[certificate],
            signing_key_files=[sender.stake.skey_file],
        )
        dummy_file = pl.Path(f"{temp_template}_dummy.redeemer")
        _create_redeemer(
            context_tool_cmd=context_tool_cmd, cluster=cluster, redeemer_file=dummy_file
        )

        # Fund the script and a separate collateral output.
        plutus_op = plutus_common.PlutusOp(
            script_file=_SPEND_SCRIPT,
            datum_file=plutus_common.DATUM_42_TYPED,
            redeemer_file=dummy_file,
            execution_cost=_SPEND_BUDGET,
        )
        amount = 3_000_000
        fund = spend_build._build_fund_script if build_method == "build" else spend_raw._fund_script
        script_utxos, collateral_utxos, __ = fund(
            temp_template=temp_template,
            cluster_obj=cluster,
            payment_addr=sender.payment,
            dst_addr=recipient.payment,
            plutus_op=plutus_op,
            amount=amount,
        )
        invalid_hereafter = cluster.g_query.get_slot_no() + 200

        def spend(name: str, op: plutus_common.PlutusOp, *, submit: bool) -> clusterlib.TxRawOutput:
            spend_tx = (
                spend_build._build_spend_locked_txin
                if build_method == "build"
                else spend_raw._spend_locked_txin
            )
            result = spend_tx(
                temp_template=f"{temp_template}_{name}",
                cluster_obj=cluster,
                payment_addr=sender.payment,
                dst_addr=recipient.payment,
                script_utxos=script_utxos,
                collateral_utxos=collateral_utxos,
                plutus_op=op,
                amount=amount,
                deposit_amount=deposit,
                tx_files=tx_files,
                invalid_before=1,
                invalid_hereafter=invalid_hereafter,
                script_valid=submit,
                submit_tx=submit,
            )[1]
            assert result
            return result

        # Keep the draft unsubmitted so its inputs are available to the context generator.
        draft = spend("draft", plutus_op, submit=False)
        redeemer_file = pl.Path(f"{temp_template}_context.redeemer")
        _create_redeemer(
            context_tool_cmd=context_tool_cmd,
            cluster=cluster,
            redeemer_file=redeemer_file,
            draft_file=draft.out_file,
            payment_address=recipient.payment.address,
        )

        # Submit with the real redeemer; the spend helpers check the outputs and db-sync.
        spent = spend(
            "final", dataclasses.replace(plutus_op, redeemer_file=redeemer_file), submit=True
        )
        if build_method == "build":
            assert common.is_fee_in_interval(spent.fee, 578_609, frac=0.15)
        assert cluster.g_query.get_utxo(utxo=collateral_utxos) == collateral_utxos

    @allure.link(helpers.get_vcs_link())
    @_CONWAY_ONLY
    @_REQUIRES_CONTEXT_QUERIES
    @pytest.mark.parametrize(
        ("build_method", "submit_method"),
        (
            pytest.param(
                "build", submit_utils.SubmitMethods.CLI, marks=markers.SKIPIF_BUILD_UNUSABLE
            ),
            pytest.param(
                "build",
                submit_utils.SubmitMethods.API,
                marks=(
                    markers.SKIPIF_BUILD_UNUSABLE,
                    pytest.mark.skipif(
                        not shutil.which("cardano-submit-api"),
                        reason="cardano-submit-api is not available",
                    ),
                ),
            ),
            ("build-raw", submit_utils.SubmitMethods.CLI),
        ),
        ids=("build-cli", "build-api", "build-raw"),
        indirect=("submit_method",),
    )
    @pytest.mark.smoke
    @pytest.mark.testnets
    @pytest.mark.dbsync
    def test_minting_context_equivalence(
        self,
        context_tool_cmd: list[str],
        cluster: clusterlib.ClusterLib,
        cluster_manager: cluster_management.ClusterManager,
        build_method: str,
        submit_method: str,
    ):
        """Mint with a redeemer generated from a draft, then check the token and collateral.

        The policy checks the minted value, the validity bounds, the required signer
        and the script purpose in the context. Confirm the transaction in db-sync when available.
        """
        temp_template = common.get_test_id(cluster)
        payer, issuer = addrs_common.get_payment_addrs(
            name_template=temp_template,
            cluster_manager=cluster_manager,
            cluster_obj=cluster,
            num=2,
            fund_idx=[0],
            amount=3_000_000_000,
        )
        cost = plutus_common.compute_cost(
            execution_cost=_MINT_BUDGET, protocol_params=cluster.g_query.get_protocol_params()
        )
        lovelace = 3_000_000
        fee = cost.fee + mint_raw.FEE_MINT_TXSIZE

        # Fund the issuer with a separate collateral output.
        if build_method == "build":
            mint_utxos, collateral_utxos, funding_tx = mint_build._fund_issuer(
                cluster_obj=cluster,
                temp_template=temp_template,
                payment_addr=payer,
                issuer_addr=issuer,
                minting_cost=cost,
                amount=10_000_000,
                submit_method=submit_method,
            )
        else:
            mint_utxos, collateral_utxos, funding_tx = mint_raw._fund_issuer(
                cluster_obj=cluster,
                temp_template=temp_template,
                payment_addr=payer,
                issuer_addr=issuer,
                minting_cost=cost,
                amount=lovelace,
            )

        # Set the same validity bounds and required signer in both bodies.
        invalid_hereafter = cluster.g_query.get_slot_no() + 200
        signer = plutus_common.SIGNING_KEY_GOLDEN
        tx_files = clusterlib.TxFiles(signing_key_files=[issuer.skey_file, signer])
        policy_id = cluster.g_transaction.get_policyid(_MINT_SCRIPT)
        token = f"{policy_id}.{b'qacoin'.hex()}"
        asset = clusterlib.TxOut(address=issuer.address, amount=5, coin=token)
        outputs = [clusterlib.TxOut(address=issuer.address, amount=lovelace), asset]
        dummy_file = pl.Path(f"{temp_template}_dummy.redeemer")
        _create_redeemer(
            context_tool_cmd=context_tool_cmd, cluster=cluster, redeemer_file=dummy_file
        )
        # Only build-raw uses the manual budget. For build, check the evaluated units below.
        execution_units = (
            (_MINT_BUDGET.per_time, _MINT_BUDGET.per_space) if build_method == "build-raw" else None
        )
        mint = clusterlib.Mint(
            txouts=[asset],
            script_file=_MINT_SCRIPT,
            collaterals=collateral_utxos,
            execution_units=execution_units,
            redeemer_file=dummy_file,
        )

        def build(
            name: str, mint: clusterlib.Mint, *, script_valid: bool
        ) -> clusterlib.TxRawOutput:
            if build_method == "build":
                return cluster.g_transaction.build_tx(
                    src_address=issuer.address,
                    tx_name=f"{temp_template}_{name}",
                    txins=mint_utxos,
                    txouts=outputs,
                    mint=[mint],
                    tx_files=tx_files,
                    required_signers=[signer],
                    invalid_before=1,
                    invalid_hereafter=invalid_hereafter,
                    script_valid=script_valid,
                )
            return cluster.g_transaction.build_raw_tx_bare(
                out_file=f"{temp_template}_{name}.body",
                txins=mint_utxos,
                txouts=outputs,
                mint=[mint],
                tx_files=tx_files,
                required_signers=[signer],
                invalid_before=1,
                invalid_hereafter=invalid_hereafter,
                script_valid=script_valid,
                fee=fee,
            )

        draft = build("draft", mint, script_valid=False)
        redeemer_file = pl.Path(f"{temp_template}_context.redeemer")
        _create_redeemer(
            context_tool_cmd=context_tool_cmd,
            cluster=cluster,
            redeemer_file=redeemer_file,
            draft_file=draft.out_file,
        )
        tx_output = build(
            "mint", dataclasses.replace(mint, redeemer_file=redeemer_file), script_valid=True
        )

        # Submit the real transaction and confirm its outputs by transaction ID.
        signed = cluster.g_transaction.sign_tx(
            tx_body_file=tx_output.out_file,
            signing_key_files=tx_files.signing_key_files,
            tx_name=f"{temp_template}_mint",
        )
        plutus_costs = []
        if build_method == "build":
            costs = cluster.cli(
                [
                    "transaction",
                    "calculate-plutus-script-cost",
                    "online",
                    "--tx-file",
                    str(signed),
                    *cluster.magic_args,
                    *cluster.socket_args,
                ]
            )
            plutus_costs = json.loads(costs.stdout)
            assert len(plutus_costs) == 1
            plutus_common.check_plutus_costs(plutus_costs=plutus_costs, expected_costs=[_MINT_COST])

        out_utxos = submit_utils.submit_tx_with_output(
            submit_method=submit_method,
            cluster_obj=cluster,
            tx_file=signed,
            tx_raw_output=tx_output,
        )
        minted = clusterlib.filter_utxos(utxos=out_utxos, address=issuer.address, coin=token)
        assert clusterlib.calculate_utxos_balance(utxos=minted, coin=token) == asset.amount
        assert clusterlib.calculate_utxos_balance(utxos=out_utxos) == (
            clusterlib.calculate_utxos_balance(utxos=mint_utxos) - tx_output.fee
        )
        assert cluster.g_query.get_utxo(utxo=collateral_utxos) == collateral_utxos
        node_consistency.check_tx_on_all_nodes(cluster_obj=cluster, tx_raw_output=tx_output)
        tx_view.check_tx_view(cluster_obj=cluster, tx_raw_output=tx_output)
        dbsync_utils.check_tx(cluster_obj=cluster, tx_raw_output=funding_tx)
        tx_record = dbsync_utils.check_tx(cluster_obj=cluster, tx_raw_output=tx_output)
        if tx_record and plutus_costs:
            dbsync_utils.check_plutus_costs(
                redeemer_records=tx_record.redeemers, cost_records=plutus_costs
            )
