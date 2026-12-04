"""Test collateral charged for phase-2-invalid Plutus spending transactions."""

import contextlib
import dataclasses
import itertools
import typing as tp

import allure
import pytest
import pytest_subtests
from cardano_clusterlib import clusterlib
from packaging import version

from cardano_node_tests.cluster_management import cluster_management
from cardano_node_tests.tests import addrs_common
from cardano_node_tests.tests import common
from cardano_node_tests.tests import issues
from cardano_node_tests.tests import markers
from cardano_node_tests.tests import plutus_common
from cardano_node_tests.tests.tests_plutus import spend_build
from cardano_node_tests.tests.tests_plutus import spend_raw
from cardano_node_tests.tests.tests_plutus_v2 import spend_build as spend_build_v2
from cardano_node_tests.tests.tests_plutus_v2 import spend_raw as spend_raw_v2
from cardano_node_tests.utils import clusterlib_utils
from cardano_node_tests.utils import helpers
from cardano_node_tests.utils import tx_view
from cardano_node_tests.utils.versions import VERSIONS


@dataclasses.dataclass
class _CollateralSubtests:
    """Track unexpected failures and defer known blockers to the parent test."""

    subtests: pytest_subtests.SubTests
    xfail_reasons: list[str] = dataclasses.field(default_factory=list)
    failed: bool = False

    @contextlib.contextmanager
    def test(self, name: str, **params: str | bool) -> tp.Iterator[None]:
        """Report unexpected failures immediately and collect expected failures."""
        with self.subtests.test(name, **params):
            try:
                yield
            except pytest.xfail.Exception as exc:
                case_params = ", ".join(f"{key}={value}" for key, value in params.items())
                self.xfail_reasons.append(f"{name} ({case_params}): {exc}")
            except (Exception, pytest.fail.Exception):
                self.failed = True
                raise


class TestSpendCollateral:
    """Test full collateral collection and collateral return."""

    @allure.link(helpers.get_vcs_link())
    @markers.SKIPIF_PLUTUS_UNUSABLE
    @pytest.mark.plutus
    @pytest.mark.dbsync
    def test_spend_collateral(
        self,
        cluster: clusterlib.ClusterLib,
        cluster_manager: cluster_management.ClusterManager,
        subtests: pytest_subtests.SubTests,
    ):
        """Check collateral-only inclusion on a single testnet.

        For both build methods, check full collateral collection across the supported
        Plutus versions. For Plutus V2, vary the total and return collateral fields
        and check that native tokens in the collateral are returned.
        """
        temp_template = common.get_test_id(cluster)
        cases = _CollateralSubtests(subtests)

        def fund_addresses(name_template: str, amount: int) -> list[clusterlib.AddressRecord]:
            return addrs_common.get_payment_addrs(
                name_template=name_template,
                cluster_manager=cluster_manager,
                cluster_obj=cluster,
                num=2,
                fund_idx=[0],
                amount=amount,
            )

        plutus_versions = [
            plutus_version
            for plutus_version, min_era in (
                ("v1", VERSIONS.ALONZO_FIRST),
                ("v2", VERSIONS.BABBAGE_FIRST),
                ("v3", VERSIONS.CONWAY_FIRST),
                ("v4", VERSIONS.DIJKSTRA_FIRST),
            )
            if VERSIONS.transaction_era >= min_era
        ]
        for build_method, full_collateral, total_return_collateral in (
            (
                clusterlib_utils.BuildMethods.BUILD,
                self._full_collateral_build,
                self._total_return_collateral_build,
            ),
            (
                clusterlib_utils.BuildMethods.BUILD_RAW,
                self._full_collateral_raw,
                self._total_return_collateral_raw,
            ),
        ):
            use_build = build_method == clusterlib_utils.BuildMethods.BUILD
            if use_build and markers.BUILD_UNUSABLE:
                continue
            funding = 1_000_000_000 if use_build else 3_000_000_000
            method_template = f"{temp_template}_{build_method}"

            for plutus_version in plutus_versions:
                with cases.test(
                    "full collateral",
                    build_method=build_method.value,
                    plutus_version=plutus_version,
                ):
                    name_template = f"{method_template}_full_{plutus_version}"
                    full_collateral(
                        temp_template=name_template,
                        cluster=cluster,
                        payment_addrs=fund_addresses(name_template, funding),
                        plutus_version=plutus_version,
                    )

            if VERSIONS.transaction_era < VERSIONS.BABBAGE_FIRST:
                continue

            for use_total, use_return in itertools.product((True, False), repeat=2):
                with cases.test(
                    "total and return collateral",
                    build_method=build_method.value,
                    plutus_version="v2",
                    use_total_collateral=use_total,
                    use_return_collateral=use_return,
                ):
                    name_template = (
                        f"{method_template}_total{int(use_total)}_return{int(use_return)}"
                    )
                    total_return_collateral(
                        temp_template=name_template,
                        cluster=cluster,
                        payment_addrs=fund_addresses(name_template, funding),
                        use_total_collateral=use_total,
                        use_return_collateral=use_return,
                    )

            return_variants = (
                (True, False)
                if use_build and VERSIONS.cli >= version.parse("10.0.0.0")
                else (True,)
            )
            for use_return in return_variants:
                with cases.test(
                    "collateral with tokens",
                    build_method=build_method.value,
                    plutus_version="v2",
                    use_return_collateral=use_return,
                ):
                    name_template = f"{method_template}_tokens_return{int(use_return)}"
                    payment_addrs = fund_addresses(name_template, funding)
                    if use_build:
                        self._collateral_with_tokens_build(
                            temp_template=name_template,
                            cluster=cluster,
                            payment_addrs=payment_addrs,
                            use_return_collateral=use_return,
                        )
                    else:
                        self._collateral_with_tokens_raw(
                            temp_template=name_template,
                            cluster=cluster,
                            payment_addrs=payment_addrs,
                        )

        # A parent xfail would clear unexpected subtest failures from pytest's --lf cache.
        if cases.xfail_reasons and not cases.failed:
            pytest.xfail("\n".join(cases.xfail_reasons))

    def _full_collateral_build(
        self,
        temp_template: str,
        cluster: clusterlib.ClusterLib,
        payment_addrs: list[clusterlib.AddressRecord],
        plutus_version: str,
    ) -> None:
        """Check full collateral collection using `transaction build`."""
        plutus_v_record = plutus_common.ALWAYS_FAILS[plutus_version]
        plutus_op = plutus_common.PlutusOp(
            script_file=plutus_v_record.script_file,
            datum_file=plutus_common.DATUM_42_TYPED,
            redeemer_file=plutus_common.REDEEMER_42_TYPED,
            execution_cost=plutus_v_record.execution_cost,
        )

        script_utxos, collateral_utxos, tx_output_fund = spend_build._build_fund_script(
            temp_template=temp_template,
            cluster_obj=cluster,
            payment_addr=payment_addrs[0],
            dst_addr=payment_addrs[1],
            plutus_op=plutus_op,
            amount=1_000_000,
        )
        _error, tx_output, _costs = plutus_common.run_with_invalid_script_check(
            func=lambda: spend_build._build_spend_locked_txin(
                temp_template=temp_template,
                cluster_obj=cluster,
                payment_addr=payment_addrs[0],
                dst_addr=payment_addrs[1],
                script_utxos=script_utxos,
                collateral_utxos=collateral_utxos,
                plutus_op=plutus_op,
                amount=-1,
                script_valid=False,
            )
        )

        # Check expected fees
        expected_fee_fund = 168_845
        assert common.is_fee_in_interval(tx_output_fund.fee, expected_fee_fund, frac=0.15)

        if tx_output:
            expected_fee = 171_309
            assert common.is_fee_in_interval(tx_output.fee, expected_fee, frac=0.15)

    def _full_collateral_raw(
        self,
        temp_template: str,
        cluster: clusterlib.ClusterLib,
        payment_addrs: list[clusterlib.AddressRecord],
        plutus_version: str,
    ) -> None:
        """Check full collateral collection using `transaction build-raw`."""
        amount = 1_000_000
        plutus_op = plutus_common.PlutusOp(
            script_file=plutus_common.ALWAYS_FAILS[plutus_version].script_file,
            datum_file=plutus_common.DATUM_42_TYPED,
            redeemer_cbor_file=plutus_common.REDEEMER_42_CBOR,
            execution_cost=plutus_common.ALWAYS_FAILS[plutus_version].execution_cost,
        )

        script_utxos, collateral_utxos, _ = spend_raw._fund_script(
            temp_template=temp_template,
            cluster_obj=cluster,
            payment_addr=payment_addrs[0],
            dst_addr=payment_addrs[1],
            plutus_op=plutus_op,
            amount=amount,
        )
        plutus_common.run_with_invalid_script_check(
            func=lambda: spend_raw._spend_locked_txin(
                temp_template=temp_template,
                cluster_obj=cluster,
                payment_addr=payment_addrs[0],
                dst_addr=payment_addrs[1],
                script_utxos=script_utxos,
                collateral_utxos=collateral_utxos,
                plutus_op=plutus_op,
                amount=amount,
                script_valid=False,
            )
        )

    def _build_spend_locked_txin(
        self,
        temp_template: str,
        cluster: clusterlib.ClusterLib,
        payment_addr: clusterlib.AddressRecord,
        dst_addr: clusterlib.AddressRecord,
        script_utxos: list[clusterlib.UTXOData],
        collateral_utxos: list[clusterlib.UTXOData],
        plutus_op: plutus_common.PlutusOp,
        total_collateral_amount: int | None = None,
        return_collateral_txouts: clusterlib.OptionalTxOuts = (),
    ) -> clusterlib.TxRawOutput:
        """Build and submit a Plutus V2 spend marked script-invalid."""
        # For mypy
        assert plutus_op.execution_cost
        assert plutus_op.redeemer_cbor_file

        script_amount = clusterlib.calculate_utxos_balance(utxos=script_utxos)

        plutus_txins = [
            clusterlib.ScriptTxIn(
                txins=script_utxos,
                script_file=plutus_op.script_file,
                collaterals=collateral_utxos,
                execution_units=(
                    plutus_op.execution_cost.per_time,
                    plutus_op.execution_cost.per_space,
                ),
                redeemer_cbor_file=plutus_op.redeemer_cbor_file,
                inline_datum_present=True,
            )
        ]

        tx_files_redeem = clusterlib.TxFiles(
            signing_key_files=[payment_addr.skey_file, dst_addr.skey_file],
        )
        txouts_redeem = [
            clusterlib.TxOut(address=dst_addr.address, amount=script_amount),
        ]
        # Include a payment txin
        txin = next(
            r
            for r in clusterlib_utils.get_just_lovelace_utxos(
                address_utxos=cluster.g_query.get_utxo(address=payment_addr.address)
            )
            if r.amount >= 100_000_000
        )

        tx_output_redeem = cluster.g_transaction.build_tx(
            src_address=payment_addr.address,
            tx_name=f"{temp_template}_step2",
            txins=[txin],
            tx_files=tx_files_redeem,
            txouts=txouts_redeem,
            script_txins=plutus_txins,
            return_collateral_txouts=return_collateral_txouts,
            total_collateral_amount=total_collateral_amount,
            change_address=payment_addr.address,
            script_valid=False,
        )
        tx_signed = cluster.g_transaction.sign_tx(
            tx_body_file=tx_output_redeem.out_file,
            signing_key_files=tx_files_redeem.signing_key_files,
            tx_name=f"{temp_template}_step2",
        )
        cluster.g_transaction.submit_tx_bare(tx_file=tx_signed)

        return tx_output_redeem

    def _total_return_collateral_build(
        self,
        temp_template: str,
        cluster: clusterlib.ClusterLib,
        payment_addrs: list[clusterlib.AddressRecord],
        use_return_collateral: bool,
        use_total_collateral: bool,
    ) -> None:
        """Test failing script with combination of total and return collateral set.

        * Fund the script address and create a UTxO for collateral
        * Spend the locked UTxO
        * Check that the expected amount of collateral was spent
        """
        payment_addr = payment_addrs[0]
        dst_addr = payment_addrs[1]

        plutus_op = spend_build_v2.PLUTUS_OP_ALWAYS_FAILS

        # For mypy
        assert plutus_op.execution_cost
        assert plutus_op.datum_file
        assert plutus_op.redeemer_cbor_file

        protocol_params = cluster.g_query.get_protocol_params()

        redeem_cost = plutus_common.compute_cost(
            execution_cost=plutus_op.execution_cost, protocol_params=protocol_params
        )

        # Fund the script address and create a UTxO for collateral

        amount_for_collateral = (
            redeem_cost.collateral * 4 if use_return_collateral else redeem_cost.collateral
        )
        return_collateral_amount = amount_for_collateral - redeem_cost.collateral

        script_utxos, collateral_utxos, *__ = spend_build_v2._build_fund_script(
            temp_template=temp_template,
            cluster=cluster,
            payment_addr=payment_addr,
            dst_addr=dst_addr,
            plutus_op=plutus_op,
            amount=1_000_000,
            collateral_amount=amount_for_collateral,
        )

        # Spend the "locked" UTxO

        return_collateral_txouts = [
            clusterlib.TxOut(dst_addr.address, amount=return_collateral_amount)
        ]

        tx_output_redeem = plutus_common.run_with_invalid_script_check(
            func=lambda: self._build_spend_locked_txin(
                temp_template=temp_template,
                cluster=cluster,
                payment_addr=payment_addr,
                dst_addr=dst_addr,
                script_utxos=script_utxos,
                collateral_utxos=collateral_utxos,
                plutus_op=plutus_op,
                total_collateral_amount=redeem_cost.collateral if use_total_collateral else None,
                return_collateral_txouts=return_collateral_txouts if use_return_collateral else (),
            )
        )

        # Check that the collateral UTxO was spent
        try:
            clusterlib_utils.check_txins_spent(cluster_obj=cluster, txins=collateral_utxos)
        except AssertionError:
            issues.consensus_973.finish_test()

        try:
            cluster.g_transaction.submit_tx_bare(
                tx_file=tx_output_redeem.out_file.with_suffix(".signed")
            )
        except clusterlib.CLIError as exc:
            str_exc = str(exc)
            if (
                VERSIONS.transaction_era >= VERSIONS.CONWAY_FIRST
                and "(DeserialiseFailure" in str_exc
            ):
                issues.ledger_4198.finish_test()
            # Check if resubmitting failed because an input UTxO was already spent
            if not helpers.is_inputs_spent_err(str_exc):
                raise
        else:
            pytest.fail("Transaction was not submitted successfully")

        # Check that input UTxOs were not spent
        assert cluster.g_query.get_utxo(utxo=tx_output_redeem.txins), "Payment UTxO was spent"
        assert cluster.g_query.get_utxo(utxo=script_utxos), "Script UTxO was spent"

        # Check that collateral was correctly returned
        plutus_common.check_return_collateral(cluster_obj=cluster, tx_output=tx_output_redeem)

        # Check "transaction view"
        tx_view.check_tx_view(cluster_obj=cluster, tx_raw_output=tx_output_redeem)

    def _collateral_with_tokens_build(
        self,
        temp_template: str,
        cluster: clusterlib.ClusterLib,
        payment_addrs: list[clusterlib.AddressRecord],
        use_return_collateral: bool,
    ) -> None:
        """Test failing script using collaterals with tokens.

        * Create the token
        * Fund the script address and create a UTxO for collateral
        * Spend the locked UTxO
        * Check that the expected amount of collateral was spent
        """
        payment_addr = payment_addrs[0]
        dst_addr = payment_addrs[1]

        plutus_op = spend_build_v2.PLUTUS_OP_ALWAYS_FAILS

        # For mypy
        assert plutus_op.execution_cost
        assert plutus_op.datum_file
        assert plutus_op.redeemer_cbor_file

        token_amount = 100

        if use_return_collateral:
            redeem_cost = plutus_common.compute_cost(
                execution_cost=plutus_op.execution_cost,
                protocol_params=cluster.g_query.get_protocol_params(),
            )
            total_collateral_amount = redeem_cost.collateral
            amount_for_collateral = total_collateral_amount * 4
            return_collateral_amount = amount_for_collateral - total_collateral_amount
        else:
            total_collateral_amount = None
            amount_for_collateral = None
            return_collateral_amount = 0

        # Create the token
        token_rand = clusterlib.get_rand_str(5)
        token = clusterlib_utils.new_tokens(
            *[f"qacoin{token_rand}".encode().hex()],
            cluster_obj=cluster,
            temp_template=f"{temp_template}_{token_rand}",
            token_mint_addr=payment_addr,
            issuer_addr=payment_addr,
            amount=token_amount,
        )
        tokens_rec = [clusterlib_utils.Token(coin=token[0].token, amount=token[0].amount)]

        # Fund the script address and create a UTxO for collateral

        script_utxos, collateral_utxos, *__ = spend_build_v2._build_fund_script(
            temp_template=temp_template,
            cluster=cluster,
            payment_addr=payment_addr,
            dst_addr=dst_addr,
            plutus_op=plutus_op,
            amount=1_000_000,
            collateral_amount=amount_for_collateral,
            tokens_collateral=tokens_rec,
        )

        # Spend the "locked" UTxO

        txouts_return_collateral = (
            [
                clusterlib.TxOut(
                    address=dst_addr.address,
                    amount=return_collateral_amount,
                ),
                clusterlib.TxOut(
                    address=dst_addr.address, amount=token_amount, coin=tokens_rec[0].coin
                ),
            ]
            if return_collateral_amount
            else []
        )

        tx_output_redeem = plutus_common.run_with_invalid_script_check(
            func=lambda: self._build_spend_locked_txin(
                temp_template=temp_template,
                cluster=cluster,
                payment_addr=payment_addr,
                dst_addr=dst_addr,
                script_utxos=script_utxos,
                collateral_utxos=collateral_utxos,
                plutus_op=plutus_op,
                total_collateral_amount=total_collateral_amount,
                return_collateral_txouts=txouts_return_collateral,
            )
        )

        # Check that the collateral UTxO was spent
        try:
            clusterlib_utils.check_txins_spent(cluster_obj=cluster, txins=collateral_utxos)
        except AssertionError:
            issues.consensus_973.finish_test()

        try:
            cluster.g_transaction.submit_tx_bare(
                tx_file=tx_output_redeem.out_file.with_suffix(".signed")
            )
        except clusterlib.CLIError as exc:
            str_exc = str(exc)
            if (
                VERSIONS.transaction_era >= VERSIONS.CONWAY_FIRST
                and "(DeserialiseFailure" in str_exc
            ):
                issues.ledger_4198.finish_test()
            # Check if resubmitting failed because an input UTxO was already spent
            if not helpers.is_inputs_spent_err(str_exc):
                raise
        else:
            pytest.fail("Transaction was not submitted successfully")

        # Check that input UTxOs were not spent
        assert cluster.g_query.get_utxo(utxo=tx_output_redeem.txins), "Payment UTxO was spent"
        assert cluster.g_query.get_utxo(utxo=script_utxos), "Script UTxO was spent"

        # Check that collateral was correctly returned
        plutus_common.check_return_collateral(cluster_obj=cluster, tx_output=tx_output_redeem)

        # Check "transaction view"
        tx_view_out = tx_view.check_tx_view(cluster_obj=cluster, tx_raw_output=tx_output_redeem)
        if tx_view_out:
            policyid, asset_name = token[0].token.split(".")
            tx_view_policy_key = f"policy {policyid}"
            tx_view_token_rec = tx_view_out["return collateral"]["amount"][tx_view_policy_key]
            tx_view_asset_key = next(iter(tx_view_token_rec))
            assert asset_name in tx_view_asset_key, (
                "Token is missing from tx view return collateral"
            )
            assert tx_view_token_rec[tx_view_asset_key] == token_amount, "Incorrect token amount"

    def _total_return_collateral_raw(
        self,
        temp_template: str,
        cluster: clusterlib.ClusterLib,
        payment_addrs: list[clusterlib.AddressRecord],
        use_return_collateral: bool,
        use_total_collateral: bool,
    ) -> None:
        """Check total and return collateral using `transaction build-raw`."""
        payment_addr = payment_addrs[0]
        dst_addr = payment_addrs[1]

        plutus_op = spend_raw_v2.PLUTUS_OP_ALWAYS_FAILS

        # For mypy
        assert plutus_op.execution_cost
        assert plutus_op.datum_file
        assert plutus_op.redeemer_cbor_file

        redeem_cost = plutus_common.compute_cost(
            execution_cost=plutus_op.execution_cost,
            protocol_params=cluster.g_query.get_protocol_params(),
        )

        amount = 2_000_000
        amount_for_collateral = (
            redeem_cost.collateral * 4 if use_return_collateral else redeem_cost.collateral
        )
        return_collateral_amount = amount_for_collateral - redeem_cost.collateral

        # Fund the script address and create a UTxO for collateral
        script_utxos, collateral_utxos, *__ = spend_raw_v2._fund_script(
            temp_template=temp_template,
            cluster=cluster,
            payment_addr=payment_addr,
            dst_addr=dst_addr,
            plutus_op=plutus_op,
            amount=amount,
            redeem_cost=redeem_cost,
            collateral_amount=amount_for_collateral,
        )

        dst_init_balance = cluster.g_query.get_address_balance(dst_addr.address)

        # Try to spend the locked UTxO
        plutus_txins = [
            clusterlib.ScriptTxIn(
                txins=script_utxos,
                script_file=plutus_op.script_file,
                collaterals=collateral_utxos,
                execution_units=(
                    plutus_op.execution_cost.per_time,
                    plutus_op.execution_cost.per_space,
                ),
                redeemer_cbor_file=plutus_op.redeemer_cbor_file,
                datum_file=plutus_op.datum_file,
            )
        ]

        tx_files_redeem = clusterlib.TxFiles(
            signing_key_files=[dst_addr.skey_file],
        )
        txouts_redeem = [
            clusterlib.TxOut(address=dst_addr.address, amount=amount),
        ]

        txouts_return_collateral = [
            clusterlib.TxOut(
                address=dst_addr.address,
                amount=return_collateral_amount,
            ),
        ]

        tx_output_redeem = plutus_common.run_with_script_invalid_arg_check(
            func=lambda: cluster.g_transaction.build_raw_tx_bare(
                out_file=f"{temp_template}_step2_tx.body",
                txouts=txouts_redeem,
                tx_files=tx_files_redeem,
                fee=redeem_cost.fee + spend_raw_v2.FEE_REDEEM_TXSIZE,
                script_txins=plutus_txins,
                script_valid=False,
                return_collateral_txouts=txouts_return_collateral if use_return_collateral else (),
                total_collateral_amount=redeem_cost.collateral if use_total_collateral else None,
            )
        )
        tx_signed_redeem = cluster.g_transaction.sign_tx(
            tx_body_file=tx_output_redeem.out_file,
            signing_key_files=tx_files_redeem.signing_key_files,
            tx_name=f"{temp_template}_step2",
        )

        plutus_common.run_with_invalid_script_check(
            func=lambda: cluster.g_transaction.submit_tx_bare(tx_file=tx_signed_redeem)
        )

        # Check that the collateral UTxO was spent
        try:
            clusterlib_utils.check_txins_spent(cluster_obj=cluster, txins=collateral_utxos)
        except AssertionError:
            issues.consensus_973.finish_test()

        try:
            cluster.g_transaction.submit_tx_bare(tx_file=tx_signed_redeem)
        except clusterlib.CLIError as exc:
            str_exc = str(exc)
            if (
                VERSIONS.transaction_era >= VERSIONS.CONWAY_FIRST
                and "(DeserialiseFailure" in str_exc
            ):
                issues.ledger_4198.finish_test()
            # Check if resubmitting failed because an input UTxO was already spent
            if not helpers.is_inputs_spent_err(str_exc):
                raise
        else:
            pytest.fail("Transaction was not submitted successfully")

        # Check that the right amount of collateral was spent
        dst_balance = cluster.g_query.get_address_balance(dst_addr.address)
        assert dst_balance == dst_init_balance - redeem_cost.collateral, (
            f"The collateral amount charged was wrong `{collateral_utxos[0].address}`"
        )

        if use_return_collateral:
            txid_redeem = cluster.g_transaction.get_txid(tx_body_file=tx_output_redeem.out_file)
            return_col_utxos = cluster.g_query.get_utxo(
                txin=f"{txid_redeem}#{tx_output_redeem.txouts_count}"
            )
            assert return_col_utxos, "Return collateral UTxO was NOT created"
            assert (
                clusterlib.calculate_utxos_balance(utxos=return_col_utxos)
                == return_collateral_amount
            ), f"Incorrect balance for collateral return address `{dst_addr.address}`"

        # Check "transaction view"
        tx_view.check_tx_view(cluster_obj=cluster, tx_raw_output=tx_output_redeem)

    def _collateral_with_tokens_raw(
        self,
        temp_template: str,
        cluster: clusterlib.ClusterLib,
        payment_addrs: list[clusterlib.AddressRecord],
    ) -> None:
        """Check explicitly returned native tokens using `transaction build-raw`."""
        payment_addr = payment_addrs[0]
        dst_addr = payment_addrs[1]

        plutus_op = spend_raw_v2.PLUTUS_OP_ALWAYS_FAILS

        # For mypy
        assert plutus_op.execution_cost
        assert plutus_op.datum_file
        assert plutus_op.redeemer_cbor_file

        redeem_cost = plutus_common.compute_cost(
            execution_cost=plutus_op.execution_cost,
            protocol_params=cluster.g_query.get_protocol_params(),
        )

        amount = 2_000_000
        token_amount = 100

        amount_for_collateral = redeem_cost.collateral * 4
        return_collateral_amount = amount_for_collateral - redeem_cost.collateral

        # Create the token
        token_rand = clusterlib.get_rand_str(5)
        token = clusterlib_utils.new_tokens(
            *[f"qacoin{token_rand}".encode().hex()],
            cluster_obj=cluster,
            temp_template=f"{temp_template}_{token_rand}",
            token_mint_addr=payment_addr,
            issuer_addr=payment_addr,
            amount=token_amount,
        )
        tokens_rec = [clusterlib_utils.Token(coin=token[0].token, amount=token[0].amount)]

        # Fund the script address and create a UTxO for collateral
        script_utxos, collateral_utxos, *__ = spend_raw_v2._fund_script(
            temp_template=temp_template,
            cluster=cluster,
            payment_addr=payment_addr,
            dst_addr=dst_addr,
            plutus_op=plutus_op,
            amount=amount,
            redeem_cost=redeem_cost,
            collateral_amount=amount_for_collateral,
            tokens_collateral=tokens_rec,
        )

        # Spend the "locked" UTxO
        plutus_txins = [
            clusterlib.ScriptTxIn(
                txins=script_utxos,
                script_file=plutus_op.script_file,
                collaterals=collateral_utxos,
                execution_units=(
                    plutus_op.execution_cost.per_time,
                    plutus_op.execution_cost.per_space,
                ),
                redeemer_cbor_file=plutus_op.redeemer_cbor_file,
                datum_file=plutus_op.datum_file,
            )
        ]

        tx_files_redeem = clusterlib.TxFiles(
            signing_key_files=[dst_addr.skey_file],
        )
        txouts_redeem = [
            clusterlib.TxOut(address=dst_addr.address, amount=amount),
        ]

        txouts_return_collateral = [
            clusterlib.TxOut(
                address=dst_addr.address,
                amount=amount_for_collateral - redeem_cost.collateral,
            ),
            clusterlib.TxOut(
                address=dst_addr.address, amount=token_amount, coin=tokens_rec[0].coin
            ),
        ]

        tx_output_redeem = plutus_common.run_with_script_invalid_arg_check(
            func=lambda: cluster.g_transaction.build_raw_tx_bare(
                out_file=f"{temp_template}_step2_tx.body",
                txouts=txouts_redeem,
                tx_files=tx_files_redeem,
                fee=redeem_cost.fee + spend_raw_v2.FEE_REDEEM_TXSIZE,
                script_txins=plutus_txins,
                script_valid=False,
                return_collateral_txouts=txouts_return_collateral,
                total_collateral_amount=redeem_cost.collateral,
                join_txouts=False,
            )
        )
        tx_signed_redeem = cluster.g_transaction.sign_tx(
            tx_body_file=tx_output_redeem.out_file,
            signing_key_files=tx_files_redeem.signing_key_files,
            tx_name=f"{temp_template}_step2",
        )

        plutus_common.run_with_invalid_script_check(
            func=lambda: cluster.g_transaction.submit_tx_bare(tx_file=tx_signed_redeem)
        )

        # Check that the collateral UTxO was spent
        try:
            clusterlib_utils.check_txins_spent(cluster_obj=cluster, txins=collateral_utxos)
        except AssertionError:
            issues.consensus_973.finish_test()

        try:
            cluster.g_transaction.submit_tx_bare(tx_file=tx_signed_redeem)
        except clusterlib.CLIError as exc:
            str_exc = str(exc)
            if (
                VERSIONS.transaction_era >= VERSIONS.CONWAY_FIRST
                and "(DeserialiseFailure" in str_exc
            ):
                issues.ledger_4198.finish_test()
            # Check if resubmitting failed because an input UTxO was already spent
            if not helpers.is_inputs_spent_err(str_exc):
                raise
        else:
            pytest.fail("Transaction was not submitted successfully")

        # Check that the right amount of collateral was spent and that the tokens were returned
        txid_redeem = cluster.g_transaction.get_txid(tx_body_file=tx_output_redeem.out_file)
        return_col_utxos = cluster.g_query.get_utxo(
            txin=f"{txid_redeem}#{tx_output_redeem.txouts_count}"
        )
        assert return_col_utxos, "Return collateral UTxO was NOT created"

        assert (
            clusterlib.calculate_utxos_balance(utxos=return_col_utxos) == return_collateral_amount
        ), f"Incorrect balance for collateral return address `{dst_addr.address}`"

        assert (
            clusterlib.calculate_utxos_balance(utxos=return_col_utxos, coin=tokens_rec[0].coin)
            == tokens_rec[0].amount
        ), f"Incorrect token balance for collateral return address `{dst_addr.address}`"

        # Check "transaction view"
        tx_view_out = tx_view.check_tx_view(cluster_obj=cluster, tx_raw_output=tx_output_redeem)
        if tx_view_out:
            policyid, asset_name = token[0].token.split(".")
            tx_view_policy_key = f"policy {policyid}"
            tx_view_token_rec = tx_view_out["return collateral"]["amount"][tx_view_policy_key]
            tx_view_asset_key = next(iter(tx_view_token_rec))
            assert asset_name in tx_view_asset_key, (
                "Token is missing from tx view return collateral"
            )
            assert tx_view_token_rec[tx_view_asset_key] == token_amount, "Incorrect token amount"
