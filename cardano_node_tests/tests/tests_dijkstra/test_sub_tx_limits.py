"""Measured transaction-size and fee boundaries for complete nested batches."""

import dataclasses
import fractions
import json
import math
import pathlib as pl

import allure
import cbor2
import pytest
import pytest_subtests
from cardano_clusterlib import clusterlib

from cardano_node_tests.cluster_management import cluster_management
from cardano_node_tests.tests import addrs_common
from cardano_node_tests.tests import common
from cardano_node_tests.tests import markers
from cardano_node_tests.tests import plutus_common
from cardano_node_tests.tests.tests_dijkstra import account_utils
from cardano_node_tests.tests.tests_dijkstra import sub_tx_utils
from cardano_node_tests.utils import cluster_nodes
from cardano_node_tests.utils import clusterlib_utils
from cardano_node_tests.utils import dbsync_utils
from cardano_node_tests.utils import helpers
from cardano_node_tests.utils import node_consistency
from cardano_node_tests.utils.versions import VERSIONS

pytestmark = pytest.mark.skipif(
    VERSIONS.transaction_era < VERSIONS.DIJKSTRA_FIRST,
    reason="Sub-transactions are available only in Dijkstra+ eras",
)


@pytest.fixture
def payment_addrs(
    cluster_manager: cluster_management.ClusterManager,
    cluster: clusterlib.ClusterLib,
) -> list[clusterlib.AddressRecord]:
    """Cache two independent metadata-bearing child owners and a fee sponsor."""
    if not clusterlib_utils.cli_has("dijkstra sub-transaction"):
        pytest.skip("The CLI does not support sub-transactions")
    return addrs_common.get_payment_addrs(
        name_template=common.get_test_id(cluster),
        cluster_manager=cluster_manager,
        cluster_obj=cluster,
        num=3,
        amount=3_000_000,
        min_amount=2_500_000,
        caching_key=helpers.get_current_line_str(),
    )


class TestSubTransactionLimits:
    """Measure actual serialized batches rather than sum guessed child sizes."""

    @pytest.fixture
    def reference_limit_cluster(
        self,
        cluster_manager: cluster_management.ClusterManager,
        tmp_path_factory: pytest.TempPathFactory,
        request: pytest.FixtureRequest,
    ) -> tuple[clusterlib.ClusterLib, bool]:
        """Enable a nonzero reference price only in an isolated managed cluster."""
        if not request.param:
            return cluster_manager.get(), False
        common.skip_unless_local_fast()
        scripts_dir = tmp_path_factory.mktemp("reference_fee") / "scripts"
        cluster_nodes.get_cluster_type().cluster_scripts.copy_scripts_files(destdir=scripts_dir)
        genesis = scripts_dir / "genesis.conway.spec.json"
        parameters = json.loads(genesis.read_text(encoding="utf-8"))
        parameters["minFeeRefScriptCostPerByte"] = 1
        helpers.write_json(out_file=genesis, content=parameters)
        return cluster_manager.get(
            lock_resources=[cluster_management.Resources.CLUSTER],
            cleanup=True,
            scriptsdir=scripts_dir,
        ), True

    @allure.link(helpers.get_vcs_link())
    @pytest.mark.testnets
    @pytest.mark.smoke
    @pytest.mark.dbsync
    def test_complete_batch_size_limit(
        self,
        cluster: clusterlib.ClusterLib,
        payment_addrs: list[clusterlib.AddressRecord],
    ):
        """Enforce measured whole-batch size and fee boundaries for individually fitting children.

        Search using actual signed parent/child CBOR sizes and current protocol
        parameters. Child metadata uses valid at-most-64-byte chunks. Reject the
        smallest oversized candidate without effects, then settle the adjacent
        valid candidate at its exact linear minimum fee. Reject one lovelace
        below that fee, checking every consumed input and originating output.
        """
        temp_template = common.get_test_id(cluster)
        sponsor = payment_addrs[2]
        inputs = [cluster.g_query.get_utxo(address=a.address) for a in payment_addrs]
        balances_lovelace = [clusterlib.calculate_utxos_balance(ins) for ins in inputs]
        pparams = cluster.g_query.get_protocol_params()
        max_size = pparams["maxTxSize"]
        before = cluster.g_query.get_utxo(address=[a.address for a in payment_addrs])

        def _child(padding: int, ix: int, name: str) -> sub_tx_utils.SignedChild:
            """Create legitimate local metadata with byte-granularity adjustable size."""
            chunks = [b"x" * min(64, padding - offset) for offset in range(0, padding, 64)]
            metadata = pl.Path(f"{name}.metadata.cbor")
            metadata.write_bytes(cbor2.dumps({ix: chunks}))
            owner = payment_addrs[ix]
            return sub_tx_utils.build_child(
                cluster=cluster,
                name=name,
                txins=inputs[ix],
                txouts=[clusterlib.TxOut(address=owner.address, amount=balances_lovelace[ix])],
                signing_keys=[owner.skey_file],
                tx_files=clusterlib.TxFiles(metadata_cbor_files=[metadata]),
            )

        def _size(signed: pl.Path) -> int:
            """Measure bytes actually submitted, including every child and key witness."""
            return len(bytes.fromhex(json.loads(signed.read_text(encoding="utf-8"))["cborHex"]))

        first_child = _child(max_size // 2, 0, f"{temp_template}_first")
        assert _size(first_child.signed_file) < max_size
        candidates: dict[
            int, tuple[clusterlib.TxRawOutput, pl.Path, sub_tx_utils.SignedChild, int]
        ] = {}

        def _candidate(
            padding: int,
        ) -> tuple[clusterlib.TxRawOutput, pl.Path, sub_tx_utils.SignedChild, int]:
            """Cache uniquely named signed candidates with an adequate measured-size fee."""
            if padding in candidates:
                return candidates[padding]
            name = f"{temp_template}_padding_{padding}"
            child = _child(padding, 1, f"{name}_second")
            assert _size(child.signed_file) < max_size
            output, signed = sub_tx_utils.build_parent(
                cluster=cluster,
                name=f"{name}_probe",
                sponsor=sponsor,
                txins=inputs[2],
                txouts=[
                    clusterlib.TxOut(address=sponsor.address, amount=balances_lovelace[2] - 500_000)
                ],
                children=[first_child, child],
            )
            size = _size(signed)
            # There are no scripts/reference fees here; both fee and change remain uint32.
            fee_lovelace = pparams["txFeeFixed"] + pparams["txFeePerByte"] * size + 1_000
            output, signed = sub_tx_utils.build_parent(
                cluster=cluster,
                name=f"{name}_funded",
                sponsor=sponsor,
                txins=inputs[2],
                txouts=[
                    clusterlib.TxOut(
                        address=sponsor.address, amount=balances_lovelace[2] - fee_lovelace
                    )
                ],
                fee_lovelace=fee_lovelace,
                children=[first_child, child],
            )
            assert _size(signed) == size, "Fee/change encoding changed the measured size"
            result = (output, signed, child, size)
            candidates[padding] = result
            return result

        # Search for the adjacent encodable sizes straddling the actual protocol boundary.
        low, high = 0, max_size // 2 + 2_048
        assert _candidate(low)[3] <= max_size < _candidate(high)[3]
        while high - low > 1:
            middle = (low + high) // 2
            if _candidate(middle)[3] <= max_size:
                low = middle
            else:
                high = middle
        accepted_output, accepted_signed, accepted_child, accepted_size = _candidate(low)
        rejected_output, rejected_signed, rejected_child, rejected_size = _candidate(high)
        assert accepted_size <= max_size < rejected_size
        # A CBOR chunk/list header can add bytes at an adjacent padding boundary.
        assert rejected_size - accepted_size <= 3

        with pytest.raises(clusterlib.CLIError) as excinfo:
            cluster.g_transaction.submit_tx_bare(tx_file=rejected_signed)
        exc_value = str(excinfo.value)
        with common.allow_unstable_error_messages():
            assert "MaxTxSizeUTxO" in exc_value, exc_value

        assert cluster.g_query.get_utxo(address=[a.address for a in payment_addrs]) == before
        assert not cluster.g_query.get_utxo(tx_raw_output=rejected_output)
        assert not cluster.g_query.get_utxo(
            txin=[f"{first_child.txid}#0", f"{rejected_child.txid}#0"]
        )

        # Both children and their witnesses/metadata contribute to the parent's minimum fee.
        minimum_fee_lovelace = pparams["txFeeFixed"] + pparams["txFeePerByte"] * accepted_size
        for name, fee_lovelace in (
            ("below_minimum_fee", minimum_fee_lovelace - 1),
            ("exact_minimum_fee", minimum_fee_lovelace),
        ):
            output, signed = sub_tx_utils.build_parent(
                cluster=cluster,
                name=f"{temp_template}_{name}",
                sponsor=sponsor,
                txins=inputs[2],
                txouts=[
                    clusterlib.TxOut(
                        address=sponsor.address, amount=balances_lovelace[2] - fee_lovelace
                    )
                ],
                children=[first_child, accepted_child],
                fee_lovelace=fee_lovelace,
            )
            assert _size(signed) == accepted_size
            if name == "below_minimum_fee":
                with pytest.raises(clusterlib.CLIError) as excinfo:
                    cluster.g_transaction.submit_tx_bare(tx_file=signed)
                exc_value = str(excinfo.value)
                with common.allow_unstable_error_messages():
                    assert "FeeTooSmallUTxO" in exc_value, exc_value

                assert (
                    cluster.g_query.get_utxo(address=[a.address for a in payment_addrs]) == before
                )
                assert not cluster.g_query.get_utxo(tx_raw_output=output)
                assert not cluster.g_query.get_utxo(
                    txin=[f"{first_child.txid}#0", f"{accepted_child.txid}#0"]
                )
            else:
                accepted_output, accepted_signed = output, signed

        # Exact signed child bodies survive the valid near-limit parent and node decoding.
        cluster.g_transaction.submit_tx(tx_file=accepted_signed, txins=inputs[2])
        assert not cluster.g_query.get_utxo(utxo=[u for group in inputs for u in group])
        for child in (first_child, accepted_child):
            sub_tx_utils.check_child_outputs(cluster=cluster, child=child)
        assert [u.amount for u in cluster.g_query.get_utxo(tx_raw_output=accepted_output)] == [
            balances_lovelace[2] - accepted_output.fee
        ]
        node_consistency.check_tx_on_all_nodes(cluster_obj=cluster, tx_raw_output=accepted_output)
        dbsync_utils.check_tx(cluster_obj=cluster, tx_raw_output=accepted_output)

    @allure.link(helpers.get_vcs_link())
    @markers.SKIPIF_ON_TESTNET
    @pytest.mark.usefixtures("require_sub_cli")
    @pytest.mark.dbsync
    @pytest.mark.parametrize(
        "reference_limit_cluster", (False, True), indirect=True, ids=("default_fee", "priced")
    )
    def test_batch_reference_script_byte_limit(
        self,
        reference_limit_cluster: tuple[clusterlib.ClusterLib, bool],
        cluster_manager: cluster_management.ClusterManager,
    ):
        """Count a repeated reference in every child and enforce the exact byte limit.

        Fund one large script reference and two smaller parent reference
        scripts. Reuse the large reference across children, and set the
        parent reference to bring the measured batch total to the live limit
        or one byte above it. Also check the minimum fee for the exact-size
        batch, including any nonzero reference-script fee on this cluster.
        """
        cluster, priced = reference_limit_cluster
        name = common.get_test_id(cluster)
        first, second = addrs_common.get_payment_addrs(
            name_template=f"{name}_owners",
            cluster_manager=cluster_manager,
            cluster_obj=cluster,
            num=2,
            fund_idx=[],
            caching_key=helpers.get_current_line_str(),
        )
        sponsor = addrs_common.get_payment_addr(
            name_template=f"{name}_funding",
            cluster_manager=cluster_manager,
            cluster_obj=cluster,
            amount=350_000_000,
            min_amount=275_000_000,
            caching_key=helpers.get_current_line_str(),
        )
        reference_holder = cluster.g_address.gen_payment_addr_and_keys(
            name=f"{name}_reference_holder"
        )
        params = cluster.g_query.get_protocol_params()
        max_bytes = params["maxRefScriptSizePerTx"]
        large_script = (
            plutus_common.SCRIPTS_V4_DIR
            / "batch7"
            / "1.1.0"
            / "succeedingValueKeepOverlong256EmptyPolicyScript_V4_110.plutus"
        )

        def _reference(label: str, script: pl.Path) -> tuple[clusterlib.UTXOData, int]:
            output = clusterlib.TxOut(
                address=reference_holder.address, amount=50_000_000, reference_script_file=script
            )
            minimum = cluster.g_transaction.calculate_min_req_utxo(txouts=[output]).value
            funded = cluster.g_transaction.send_tx(
                src_address=sponsor.address,
                tx_name=f"{name}_{label}",
                tx_files=clusterlib.TxFiles(signing_key_files=[sponsor.skey_file]),
                txouts=[dataclasses.replace(output, amount=minimum + 1_000_000)],
            )
            (ref,) = [
                u for u in cluster.g_query.get_utxo(tx_raw_output=funded) if u.reference_script
            ]
            return ref, cluster.g_query.get_ref_script_size(utxo=ref)["refInputScriptSize"]

        large_ref, large_size = _reference("large_reference", large_script)
        count = (max_bytes - 20) // large_size
        if not 2 <= count <= 50:
            pytest.skip(f"Cannot fit at least two and at most 50 references of {large_size} bytes")
        remainder = max_bytes - count * large_size

        def _padding(label: str, target: int) -> clusterlib.UTXOData:
            # A native "all" script with short after clauses has a controllable
            # size. Widen one clause's slot encoding to fill the final bytes.
            for clauses in range(target // 3, target // 3 - 4, -1):
                # The ledger uses an indefinite list above 23 clauses.
                list_overhead = 1 if clauses <= 23 else 2
                smallest = 2 + list_overhead + 3 * clauses
                extra = target - smallest
                if 0 <= extra <= 2:
                    break
            else:
                pytest.fail(f"Cannot construct a reference script of {target} bytes")
            scripts = [
                {"type": "after", "slot": slot}
                for slot in [0] * (clauses - 1) + [(0, 24, 256)[extra]]
            ]
            script = pl.Path(f"{name}_{label}.json")
            script.write_text(json.dumps({"type": "all", "scripts": scripts}), encoding="utf-8")
            ref, measured = _reference(label, script)
            assert measured == target
            return ref

        exact_ref = _padding("exact_reference", remainder)
        above_ref = _padding("above_reference", remainder + 1)
        owners = [first, second] * ((count + 1) // 2)
        payment_amount = 2_000_000
        funding = cluster.g_transaction.send_tx(
            src_address=sponsor.address,
            tx_name=f"{name}_child_funding",
            tx_files=clusterlib.TxFiles(signing_key_files=[sponsor.skey_file]),
            txouts=[
                clusterlib.TxOut(address=owner.address, amount=payment_amount)
                for owner in owners[:count]
            ],
            join_txouts=False,
        )
        child_inputs = [
            u for u in sorted(cluster.g_query.get_utxo(tx_raw_output=funding)) if u.utxo_ix < count
        ]
        assert len(child_inputs) == count
        children = [
            sub_tx_utils.build_child(
                cluster=cluster,
                name=f"{name}_child_{i}",
                txins=[utxo],
                txouts=[clusterlib.TxOut(address=owner.address, amount=payment_amount)],
                signing_keys=[owner.skey_file],
                reference_inputs=[large_ref],
            )
            for i, (owner, utxo) in enumerate(zip(owners[:count], child_inputs, strict=True))
        ]
        sponsor_input = cluster.g_query.get_utxo_with_highest_amount(sponsor.address)
        assert not sponsor_input.reference_script
        stride = int(params["refScriptCostStride"])
        multiplier = fractions.Fraction(str(params["refScriptCostMultiplier"]))
        base_price = fractions.Fraction(str(params["minFeeRefScriptCostPerByte"]))
        if priced:
            assert base_price == 1

        def _reference_fee(size: int) -> int:
            return math.floor(
                sum(
                    min(stride, size - start) * base_price * multiplier**tier
                    for tier, start in enumerate(range(0, size, stride))
                )
            )

        def _candidate(
            variant: str, ref: clusterlib.UTXOData, fee: int
        ) -> tuple[clusterlib.TxRawOutput, pl.Path, int]:
            out, signed = sub_tx_utils.build_parent(
                cluster=cluster,
                name=f"{name}_{variant}",
                sponsor=sponsor,
                txins=[sponsor_input],
                txouts=[
                    clusterlib.TxOut(address=sponsor.address, amount=sponsor_input.amount - fee)
                ],
                children=children,
                fee_lovelace=fee,
                reference_inputs=[ref],
            )
            size = len(bytes.fromhex(json.loads(signed.read_text(encoding="utf-8"))["cborHex"]))
            assert size <= params["maxTxSize"]
            return out, signed, size

        funded_fee = (
            params["txFeeFixed"]
            + params["txFeePerByte"] * params["maxTxSize"]
            + _reference_fee(max_bytes + 1)
        )
        references = [large_ref, exact_ref, above_ref]
        above, above_signed, _ = _candidate("above", above_ref, funded_fee)
        account_utils.reject_payment(
            cluster,
            above,
            above_signed,
            errors=("DijkstraTxRefScriptsSizeTooBig",),
            accounts=(),
            children=tuple(children),
        )
        assert sorted(cluster.g_query.get_utxo(utxo=references)) == sorted(references)

        _, _, size = _candidate("measure", exact_ref, funded_fee)
        minimum_fee = (
            params["txFeeFixed"] + params["txFeePerByte"] * size + _reference_fee(max_bytes)
        )
        below, below_signed, below_size = _candidate("low_fee", exact_ref, minimum_fee - 1)
        assert below_size == size
        account_utils.reject_payment(
            cluster,
            below,
            below_signed,
            errors=("FeeTooSmallUTxO",),
            accounts=(),
            children=tuple(children),
        )
        exact, exact_signed, exact_size = _candidate("exact", exact_ref, minimum_fee)
        assert exact_size == size
        account_utils.submit_payment(cluster, exact, exact_signed, children=tuple(children))
        assert sorted(cluster.g_query.get_utxo(utxo=references)) == sorted(references)
        node_consistency.check_tx_on_all_nodes(cluster_obj=cluster, tx_raw_output=exact)
        dbsync_utils.check_tx(cluster_obj=cluster, tx_raw_output=exact)


@pytest.mark.usefixtures("require_sub_cli")
class TestSubTransactionPlutusLimits:
    """Measure the parent limits for child-only Plutus execution."""

    @pytest.fixture
    def cluster_plutus(
        self, cluster_manager: cluster_management.ClusterManager
    ) -> clusterlib.ClusterLib:
        """Protect the execution and fee parameters used by the boundary tests."""
        return cluster_manager.get(use_resources=[cluster_management.Resources.PLUTUS])

    @pytest.fixture
    def plutus_addrs(
        self,
        cluster_manager: cluster_management.ClusterManager,
        cluster_plutus: clusterlib.ClusterLib,
    ) -> list[clusterlib.AddressRecord]:
        """Cache two child owners, a fee sponsor and a collateral owner."""
        return addrs_common.get_payment_addrs(
            name_template=common.get_test_id(cluster_plutus),
            cluster_manager=cluster_manager,
            cluster_obj=cluster_plutus,
            num=4,
            amount=15_000_000,
            min_amount=10_000_000,
            caching_key=helpers.get_current_line_str(),
        )

    @allure.link(helpers.get_vcs_link())
    @markers.SKIPIF_PLUTUSV4_UNUSABLE
    @pytest.mark.plutus
    @pytest.mark.testnets
    @pytest.mark.smoke
    @pytest.mark.dbsync
    def test_aggregate_child_execution_limits(
        self,
        cluster_plutus: clusterlib.ClusterLib,
        plutus_addrs: list[clusterlib.AddressRecord],
        subtests: pytest_subtests.SubTests,
    ):
        """Check exact aggregate memory, steps, and script fee for child-only executions.

        Fund two spending actions whose individual declarations fit. Reject
        budgets one unit over either transaction limit, with sufficient fees.
        Then reject one lovelace below the minimum fee for the exact-limit
        batch, and confirm the same children at the minimum with no parent
        redeemers and no collateral effects.
        """
        cluster = cluster_plutus
        name = common.get_test_id(cluster)
        first, second, sponsor, collateral_owner = plutus_addrs
        script = plutus_common.ALWAYS_SUCCEEDS_PLUTUS_V4
        address = cluster.g_address.gen_payment_addr(
            addr_name=f"{name}_script", payment_script_file=script
        )
        funding = cluster.g_transaction.send_tx(
            src_address=first.address,
            tx_name=f"{name}_lock",
            tx_files=clusterlib.TxFiles(signing_key_files=[first.skey_file]),
            txouts=[
                clusterlib.TxOut(address=address, amount=2_000_000, inline_datum_value=str(ix))
                for ix in range(2)
            ],
            join_txouts=False,
        )
        locked = clusterlib.filter_utxos(
            cluster.g_query.get_utxo(tx_raw_output=funding), address=address
        )
        first_input, second_input, sponsor_input, collateral = [
            cluster.g_query.get_utxo_with_highest_amount(owner.address) for owner in plutus_addrs
        ]
        params = cluster.g_query.get_protocol_params()
        max_steps = params["maxTxExecutionUnits"]["steps"]
        max_memory = params["maxTxExecutionUnits"]["memory"]
        first_budget = (max_steps // 2, max_memory // 2)
        second_budget = (max_steps - first_budget[0], max_memory - first_budget[1])
        steps_price = fractions.Fraction(str(params["executionUnitPrices"]["priceSteps"]))
        memory_price = fractions.Fraction(str(params["executionUnitPrices"]["priceMemory"]))
        script_fee = math.ceil(max_steps * steps_price + max_memory * memory_price)
        # A fee at the maximum serialized size cannot hide an over-budget result.
        funded_fee = (
            params["txFeeFixed"] + params["txFeePerByte"] * params["maxTxSize"] + script_fee + 1
        )
        first_locked, second_locked = locked

        def _spend(txin: clusterlib.UTXOData, budget: tuple[int, int]) -> clusterlib.ScriptTxIn:
            return clusterlib.ScriptTxIn(
                txins=[txin],
                script_file=script,
                inline_datum_present=True,
                redeemer_cbor_file=plutus_common.REDEEMER_42_CBOR,
                execution_units=budget,
            )

        first_child = account_utils.build_child_payment(
            cluster,
            name=f"{name}_first",
            payer=first,
            txin=first_input,
            script_spend=_spend(first_locked, first_budget),
        )

        def _build(
            variant: str,
            children: tuple[sub_tx_utils.SignedChild, sub_tx_utils.SignedChild],
            fee: int,
        ) -> tuple[clusterlib.TxRawOutput, pl.Path]:
            return sub_tx_utils.build_parent(
                cluster=cluster,
                name=f"{name}_{variant}_parent",
                sponsor=sponsor,
                txins=[sponsor_input],
                txouts=[
                    clusterlib.TxOut(address=sponsor.address, amount=sponsor_input.amount - fee)
                ],
                children=list(children),
                fee_lovelace=fee,
                collateral_inputs=[collateral],
                signing_keys=[sponsor.skey_file, collateral_owner.skey_file],
            )

        for variant, extra_steps, extra_memory in (
            ("steps", 1, 0),
            ("memory", 0, 1),
            ("exact", 0, 0),
        ):
            second_child = account_utils.build_child_payment(
                cluster,
                name=f"{name}_{variant}_second",
                payer=second,
                txin=second_input,
                script_spend=_spend(
                    second_locked, (second_budget[0] + extra_steps, second_budget[1] + extra_memory)
                ),
            )
            children = (first_child, second_child)
            output, signed = _build(variant, children, funded_fee)
            if variant != "exact":
                with subtests.test(limit=variant):
                    account_utils.reject_payment(
                        cluster,
                        output,
                        signed,
                        errors=("ExUnitsTooBigUTxO",),
                        accounts=(),
                        children=children,
                    )

        def _signed_size(tx_file: pl.Path) -> int:
            return len(bytes.fromhex(json.loads(tx_file.read_text(encoding="utf-8"))["cborHex"]))

        # Signed parent and child witnesses count toward the linear part of the fee.
        size = _signed_size(signed)
        minimum_fee = params["txFeeFixed"] + params["txFeePerByte"] * size + script_fee
        below_output, below_signed = _build("below_fee", children, minimum_fee - 1)
        assert _signed_size(below_signed) == size
        account_utils.reject_payment(
            cluster,
            below_output,
            below_signed,
            errors=("FeeTooSmallUTxO",),
            accounts=(),
            children=children,
        )
        exact_output, exact_signed = _build("exact_fee", children, minimum_fee)
        assert _signed_size(exact_signed) == size
        account_utils.submit_payment(cluster, exact_output, exact_signed, children=children)
        node_consistency.check_tx_on_all_nodes(cluster_obj=cluster, tx_raw_output=exact_output)
        if db_tx := dbsync_utils.get_tx(cluster_obj=cluster, tx_raw_output=exact_output):
            assert db_tx.fee == minimum_fee

    @allure.link(helpers.get_vcs_link())
    @markers.SKIPIF_PLUTUSV4_UNUSABLE
    @pytest.mark.plutus
    @pytest.mark.testnets
    @pytest.mark.smoke
    @pytest.mark.dbsync
    def test_child_only_collateral_boundaries(
        self,
        cluster_plutus: clusterlib.ClusterLib,
        plutus_addrs: list[clusterlib.AddressRecord],
        subtests: pytest_subtests.SubTests,
    ):
        """Enforce exact collateral amount and count for a child-only script.

        Prepare just enough declared collateral and exactly the maximum
        allowed inputs. Reject one lovelace below the required amount and one
        input above the limit, adjusting collateral return in both cases.
        Settle the original signed action at both boundaries.
        """
        cluster = cluster_plutus
        name = common.get_test_id(cluster)
        owner, _, sponsor, collateral_owner = plutus_addrs
        params = cluster.g_query.get_protocol_params()
        max_inputs = params["maxCollateralInputs"]
        if not max_inputs:
            pytest.skip("The cluster does not allow collateral inputs")
        fee = 500_000
        required = (fee * params["collateralPercentage"] + 99) // 100
        if not required:
            pytest.skip("The cluster has no minimum collateral amount")

        # Use a single funding transaction to make distinct ADA-only collateral UTxOs.
        script = plutus_common.ALWAYS_SUCCEEDS_PLUTUS_V4
        script_address = cluster.g_address.gen_payment_addr(
            addr_name=f"{name}_script", payment_script_file=script
        )
        collateral_template = clusterlib.TxOut(address=collateral_owner.address, amount=0)
        min_return = cluster.g_transaction.calculate_min_req_utxo(
            txouts=[dataclasses.replace(collateral_template, amount=2_000_000)]
        ).value
        collateral_amount = required + 2 * min_return
        collateral_outputs = max_inputs + 1
        funding = cluster.g_transaction.send_tx(
            src_address=collateral_owner.address,
            tx_name=f"{name}_fund",
            tx_files=clusterlib.TxFiles(signing_key_files=[collateral_owner.skey_file]),
            txouts=[
                *(
                    dataclasses.replace(collateral_template, amount=collateral_amount)
                    for _ in range(collateral_outputs)
                ),
                clusterlib.TxOut(address=script_address, amount=2_000_000, inline_datum_value="0"),
            ],
            join_txouts=False,
        )
        funded = cluster.g_query.get_utxo(tx_raw_output=funding)
        (locked,) = clusterlib.filter_utxos(funded, address=script_address)
        collateral = [
            u
            for u in funded
            if u.address == collateral_owner.address and u.utxo_ix < collateral_outputs
        ]
        assert len(collateral) == collateral_outputs
        owner_in = cluster.g_query.get_utxo_with_highest_amount(owner.address)
        sponsor_in = cluster.g_query.get_utxo_with_highest_amount(sponsor.address)
        child = account_utils.build_child_payment(
            cluster,
            name=f"{name}_child",
            payer=owner,
            txin=owner_in,
            script_spend=clusterlib.ScriptTxIn(
                txins=[locked],
                script_file=script,
                inline_datum_present=True,
                redeemer_cbor_file=plutus_common.REDEEMER_42_CBOR,
                execution_units=(1_000_000, 10_000),
            ),
        )

        for variant, count, charge, error in (
            ("below_amount", max_inputs, required - 1, "InsufficientCollateral"),
            ("over_count", max_inputs + 1, required, "TooManyCollateralInputs"),
            ("exact", max_inputs, required, ""),
        ):
            with subtests.test(variant=variant):
                selected = collateral[:count]
                returned = clusterlib.calculate_utxos_balance(selected) - charge
                output = cluster.g_transaction.build_raw_tx(
                    src_address=sponsor.address,
                    tx_name=f"{name}_{variant}",
                    txins=[sponsor_in],
                    txouts=[
                        clusterlib.TxOut(address=sponsor.address, amount=sponsor_in.amount - fee)
                    ],
                    fee=fee,
                    collateral_txins=selected,
                    total_collateral_amount=charge,
                    return_collateral_txouts=[
                        dataclasses.replace(collateral_template, amount=returned)
                    ],
                    sub_transaction_files=[child.signed_file],
                )
                signed = cluster.g_transaction.sign_tx(
                    tx_body_file=output.out_file,
                    tx_name=f"{name}_{variant}",
                    signing_key_files=[sponsor.skey_file, collateral_owner.skey_file],
                )
                if error:
                    account_utils.reject_payment(
                        cluster, output, signed, errors=(error,), accounts=(), children=(child,)
                    )
                else:
                    account_utils.submit_payment(cluster, output, signed, children=(child,))
                    node_consistency.check_tx_on_all_nodes(
                        cluster_obj=cluster, tx_raw_output=output
                    )
                    if db_tx := dbsync_utils.get_tx(cluster_obj=cluster, tx_raw_output=output):
                        assert db_tx.fee == fee

                assert sorted(cluster.g_query.get_utxo(utxo=collateral)) == sorted(collateral)
                parent_id = cluster.g_transaction.get_txid(tx_file=signed)
                assert not cluster.g_query.get_utxo(txin=f"{parent_id}#{output.txouts_count}")
