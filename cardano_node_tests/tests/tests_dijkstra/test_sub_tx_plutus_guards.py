"""Plutus V4 guard policies and script contexts in nested transactions."""

import dataclasses
import datetime
import functools
import json
import pathlib as pl
import typing as tp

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
from cardano_node_tests.utils import clusterlib_utils
from cardano_node_tests.utils import dbsync_utils
from cardano_node_tests.utils import governance_utils
from cardano_node_tests.utils import helpers
from cardano_node_tests.utils import node_consistency

# These fixtures and their Plutus Data layouts come from PlutusScripts/Guard
# in plutus-scripts-e2e. All four envelopes use Plutus Core 1.1.0.
SETTLEMENT_GUARD = plutus_common.SCRIPTS_V4_DIR / "settlementGuardScript_V4_110.plutus"
CONTEXT_SCRIPT = plutus_common.SCRIPTS_V4_DIR / "checkContextScript_V4_110.plutus"
REDEEMER_GUARD = plutus_common.SCRIPTS_V4_DIR / "guardRedeemerScript_V4_110.plutus"
GUARDED_SPEND = plutus_common.SCRIPTS_V4_DIR / "requireGuardSpendScript_V4_110.plutus"

EXECUTION_UNITS = (200_000_000, 700_000)
FEE = 700_000

pytestmark = [markers.SKIPIF_PLUTUSV4_UNUSABLE, pytest.mark.plutus]


@pytest.fixture
def cluster_plutus(cluster_manager: cluster_management.ClusterManager) -> clusterlib.ClusterLib:
    """Use a cluster with raw parent guard construction and stable Plutus parameters."""
    if not clusterlib_utils.cli_has("dijkstra transaction build-raw --guard-script-file"):
        pytest.skip("The Dijkstra CLI does not support Plutus guards in parent transactions")
    return cluster_manager.get(use_resources=[cluster_management.Resources.PLUTUS])


@pytest.fixture
def participants(
    cluster_manager: cluster_management.ClusterManager, cluster_plutus: clusterlib.ClusterLib
) -> list[clusterlib.AddressRecord]:
    """Cache two child owners, two assemblers, a collateral owner and a recipient."""
    return addrs_common.get_payment_addrs(
        name_template=common.get_test_id(cluster_plutus),
        cluster_manager=cluster_manager,
        cluster_obj=cluster_plutus,
        num=6,
        fund_idx=list(range(6)),
        amount=20_000_000,
        min_amount=10_000_000,
        caching_key=helpers.get_current_line_str(),
    )


def _constr(index: int, *fields: tp.Any) -> cbor2.CBORTag:
    """Encode the small Plutus Data constructors used by the guard fixtures."""
    tag = 121 + index if index < 7 else 1280 + index - 7
    return cbor2.CBORTag(tag, tuple(fields))


def _input_ref(utxo: clusterlib.UTXOData) -> tuple[bytes, int]:
    """Encode a Plutus V4 output reference."""
    return bytes.fromhex(utxo.utxo_hash), utxo.utxo_ix


def _cli_ref(utxo: clusterlib.UTXOData) -> str:
    return f"{utxo.utxo_hash}#{utxo.utxo_ix}"


def _key_address(
    cluster: clusterlib.ClusterLib, owner: clusterlib.AddressRecord
) -> list[cbor2.CBORTag]:
    """Encode the full V4 address for a payment-only key address."""
    key_hash = cluster.g_address.get_payment_vkey_hash(payment_vkey_file=owner.vkey_file)
    return [_constr(0, bytes.fromhex(key_hash)), _constr(1)]


def _ada_output(address: list[cbor2.CBORTag], amount: int) -> list[tp.Any]:
    """Encode an ADA-only V4 output with no datum or reference script."""
    return [address, {b"": {b"": amount}}, _constr(0), _constr(1)]


def _build_child(
    cluster: clusterlib.ClusterLib,
    name: str,
    owner: clusterlib.AddressRecord,
    txin: clusterlib.UTXOData,
    txouts: list[clusterlib.TxOut],
    *,
    guards: tuple[clusterlib.TxGuard, ...] = (),
    requirement: clusterlib.RequiredTopLevelGuard | None = None,
    script_txins: tuple[clusterlib.ScriptTxIn, ...] = (),
    reference_inputs: tuple[clusterlib.UTXOData, ...] = (),
    current_treasury_value: int | None = None,
    treasury_donation: int | None = None,
) -> sub_tx_utils.SignedChild:
    """Build and independently sign a child with optional local and enclosing guards."""
    output = cluster.g_sub_transaction.build_raw_tx_bare(
        out_file=f"{name}.body",
        txins=[txin],
        txouts=txouts,
        guards=list(guards),
        top_level_guards=[requirement] if requirement else [],
        script_txins=list(script_txins),
        readonly_reference_txins=list(reference_inputs),
        current_treasury_value=current_treasury_value,
        treasury_donation=treasury_donation,
    )
    signed = cluster.g_sub_transaction.sign_tx(
        sub_tx_file=output.out_file, tx_name=name, signing_key_files=[owner.skey_file]
    )
    return sub_tx_utils.SignedChild(
        output=output,
        signed_file=signed,
        txid=cluster.g_sub_transaction.get_txid(signed_sub_tx_file=signed),
    )


def _build_parent(
    cluster: clusterlib.ClusterLib,
    name: str,
    sponsor: clusterlib.AddressRecord,
    sponsor_input: clusterlib.UTXOData,
    collateral_owner: clusterlib.AddressRecord,
    collateral: clusterlib.UTXOData,
    children: list[sub_tx_utils.SignedChild],
    *,
    guard_script: pl.Path,
    redeemer: tp.Any,
    treasury_donation: int = 0,
    validity_bounds: tuple[int, int] | None = None,
    required_guard: clusterlib.RequiredTopLevelGuard | None = None,
    guard_reference: clusterlib.UTXOData | None = None,
    fee_lovelace: int = FEE,
) -> tuple[clusterlib.TxRawOutput, pl.Path]:
    """Assemble via the CLI guard interface and sign with the sponsor and collateral keys."""
    body = pl.Path(f"{name}.body")
    redeemer_file = pl.Path(f"{name}_guard.cbor")
    redeemer_file.write_bytes(cbor2.dumps(redeemer))
    change = clusterlib.TxOut(
        address=sponsor.address, amount=sponsor_input.amount - fee_lovelace - treasury_donation
    )
    tx_files = clusterlib.TxFiles(signing_key_files=[sponsor.skey_file, collateral_owner.skey_file])
    cluster.create_pparams_file()
    guard_args = (
        [
            "--guard-tx-in-reference",
            _cli_ref(guard_reference),
            "--guard-plutus-script-v4",
            "--guard-script-hash",
            cluster.g_transaction.get_policyid(script_file=guard_script),
        ]
        if guard_reference
        else ["--guard-script-file", str(guard_script)]
    )
    # The CLI supports parent guards before clusterlib's transaction builder does.
    args = [
        "transaction",
        "build-raw",
        "--tx-in",
        _cli_ref(sponsor_input),
        "--tx-in-collateral",
        _cli_ref(collateral),
        "--tx-out",
        f"{change.address}+{change.amount}",
        "--fee",
        str(fee_lovelace),
        *guard_args,
        "--guard-redeemer-cbor-file",
        str(redeemer_file),
        "--guard-execution-units",
        str(EXECUTION_UNITS),
        "--protocol-params-file",
        str(cluster.pparams_file),
        "--out-file",
        str(body),
    ]
    if treasury_donation:
        args.extend(["--treasury-donation", str(treasury_donation)])
    if validity_bounds:
        lower, upper = validity_bounds
        args.extend(["--invalid-before", str(lower), "--invalid-hereafter", str(upper)])
    for child in children:
        args.extend(["--signed-sub-tx-file", str(child.signed_file)])
    cluster.cli(args)
    if required_guard:
        # The CLI only exposes required-guard construction on the child builder.
        seed = cluster.g_sub_transaction.build_raw_tx_bare(
            out_file=f"{name}_requirement_seed.body",
            txins=[sponsor_input],
            txouts=[change],
            top_level_guards=[required_guard],
        )
        seed_fields = clusterlib_utils.load_envelope_cbor(envelope_file=seed.out_file)[0]
        body = sub_tx_utils.append_body_field(
            tx_file=body,
            out_file=pl.Path(f"{name}_with_requirement.body"),
            key=24,
            value=seed_fields[24],
        )
    signed = cluster.g_transaction.sign_tx(
        tx_body_file=body, tx_name=name, signing_key_files=tx_files.signing_key_files
    )
    output = clusterlib.TxRawOutput(
        txins=[sponsor_input],
        txouts=[change],
        txouts_count=1,
        tx_files=tx_files,
        out_file=body,
        fee=fee_lovelace,
        build_args=args,
        era=cluster.era_in_use,
        collateral_txins=[collateral],
        signed_sub_tx_files=[child.signed_file for child in children],
        combined_reference_txins=[guard_reference] if guard_reference else (),
        treasury_donation=treasury_donation or None,
        invalid_before=validity_bounds[0] if validity_bounds else None,
        invalid_hereafter=validity_bounds[1] if validity_bounds else None,
    )
    parent_cbor = json.loads(signed.read_text(encoding="utf-8"))["cborHex"]
    for child in children:
        assert json.loads(child.signed_file.read_text(encoding="utf-8"))["cborHex"] in parent_cbor
    return output, signed


def _check_rejected(
    cluster: clusterlib.ClusterLib,
    parent: clusterlib.TxRawOutput,
    signed: pl.Path,
    children: list[sub_tx_utils.SignedChild],
    unspent: list[clusterlib.UTXOData],
    *,
    script_info: str,
) -> None:
    """Require the script's phase-2 failure and no attributable UTxO effects."""
    with pytest.raises(clusterlib.CLIError) as excinfo:
        cluster.g_transaction.submit_tx_bare(tx_file=signed)
    error = str(excinfo.value)
    # Node 11.3.0 reports the explicit script failure and purpose, but omits traceError logs.
    with common.allow_unstable_error_messages():
        assert "ValidationTagMismatch" in error and "Caused by: error" in error, error
        assert f"ScriptInfo: {script_info}" in error, error

    assert sorted(cluster.g_query.get_utxo(utxo=unspent)) == sorted(unspent)
    assert not cluster.g_query.get_utxo(tx_raw_output=parent)
    assert not cluster.g_query.get_utxo(
        txin=[f"{child.txid}#{ix}" for child in children for ix in range(child.output.txouts_count)]
    )


def _check_confirmed(
    cluster: clusterlib.ClusterLib,
    parent: clusterlib.TxRawOutput,
    signed: pl.Path,
    children: list[sub_tx_utils.SignedChild],
    *,
    spent: list[clusterlib.UTXOData],
    unspent: list[clusterlib.UTXOData],
) -> None:
    """Confirm ledger effects and check the parent fee and outputs in db-sync."""
    cluster.g_transaction.submit_tx(tx_file=signed, txins=parent.txins)
    assert not cluster.g_query.get_utxo(utxo=[*parent.txins, *spent])
    assert sorted(cluster.g_query.get_utxo(utxo=unspent)) == sorted(unspent)
    for child in children:
        sub_tx_utils.check_child_outputs(cluster=cluster, child=child)
    assert sorted(
        (u.address, u.amount, u.coin) for u in cluster.g_query.get_utxo(tx_raw_output=parent)
    ) == sorted((o.address, o.amount, o.coin) for o in parent.txouts)
    node_consistency.check_tx_on_all_nodes(cluster_obj=cluster, tx_raw_output=parent)
    if db_tx := dbsync_utils.get_tx(cluster_obj=cluster, tx_raw_output=parent):
        assert db_tx.fee == parent.fee
        assert sorted((u.address, u.amount, u.coin) for u in db_tx.txouts) == sorted(
            (o.address, o.amount, o.coin) for o in parent.txouts
        )


@pytest.mark.usefixtures("require_sub_cli")
class TestPlutusSubTransactionGuards:
    """Exercise signed settlement terms and transaction-local V4 guards."""

    @allure.link(helpers.get_vcs_link())
    @pytest.mark.testnets
    @pytest.mark.smoke
    @pytest.mark.dbsync
    def test_shared_script_checks_child_key_guard(
        self, cluster_plutus: clusterlib.ClusterLib, participants: list[clusterlib.AddressRecord]
    ):
        """Check child key authorization when the parent supplies the spending script.

        The parent references the script and is always signed by the key the
        validator requires. Reject a child lacking the key guard declaration
        and a child declaring it without a local signature. Confirm only when
        the child declares the guard and carries the matching witness.
        """
        cluster = cluster_plutus
        name = common.get_test_id(cluster)
        owner, _, sponsor, _, collateral_owner, recipient = participants
        script_address = cluster.g_address.gen_payment_addr(
            addr_name=f"{name}_script", payment_script_file=CONTEXT_SCRIPT
        )
        reference_out = clusterlib.TxOut(
            address=recipient.address, amount=3_000_000, reference_script_file=CONTEXT_SCRIPT
        )
        reference_minimum = cluster.g_transaction.calculate_min_req_utxo(
            txouts=[reference_out]
        ).value
        funding = cluster.g_transaction.send_tx(
            src_address=owner.address,
            tx_name=f"{name}_fund",
            tx_files=clusterlib.TxFiles(signing_key_files=[owner.skey_file]),
            txouts=[
                clusterlib.TxOut(address=script_address, amount=3_000_000, inline_datum_value="42"),
                dataclasses.replace(reference_out, amount=reference_minimum),
            ],
        )
        funded = cluster.g_query.get_utxo(tx_raw_output=funding)
        (locked,) = clusterlib.filter_utxos(funded, address=script_address)
        (reference,) = [u for u in funded if u.reference_script]
        sponsor_input = cluster.g_query.get_utxo_with_highest_amount(sponsor.address)
        collateral = cluster.g_query.get_utxo_with_highest_amount(collateral_owner.address)

        # The spending script checks the actual declaration in its own guard list.
        key_hash = cluster.g_address.get_payment_vkey_hash(payment_vkey_file=sponsor.vkey_file)
        redeemer = pl.Path(f"{name}_spend.cbor")
        redeemer.write_bytes(
            cbor2.dumps(
                _constr(
                    0, _constr(1), [_constr(7, _constr(0, bytes.fromhex(key_hash)), _constr(1))]
                )
            )
        )
        spend = clusterlib.ScriptTxIn(
            txins=[locked],
            script_file=CONTEXT_SCRIPT,
            inline_datum_present=True,
            redeemer_cbor_file=redeemer,
            execution_units=EXECUTION_UNITS,
        )
        children = {}
        for declared in (False, True):
            output = cluster.g_sub_transaction.build_raw_tx_bare(
                out_file=f"{name}_{declared}_child_seed.body",
                txouts=[clusterlib.TxOut(address=recipient.address, amount=locked.amount)],
                script_txins=[spend],
                guards=[clusterlib.TxGuard(verification_key_file=sponsor.vkey_file)]
                if declared
                else [],
            )
            # Keep the child redeemer, but supply the program only from the parent reference.
            _, witnesses, _ = clusterlib_utils.load_envelope_cbor(envelope_file=output.out_file)
            assert witnesses.pop(8), "Expected a Plutus V4 script witness in the seed"
            body = sub_tx_utils.replace_witnesses(
                tx_file=output.out_file,
                out_file=pl.Path(f"{name}_{declared}_child.body"),
                witnesses=witnesses,
            )
            children[declared] = (output, body)

        for label in ("no_guard", "parent_signature", "local_signature"):
            output, body = children[label != "no_guard"]
            child_file = cluster.g_sub_transaction.sign_tx(
                sub_tx_file=body,
                tx_name=f"{name}_{label}_child",
                signing_key_files=[sponsor.skey_file] if label == "local_signature" else [],
            )
            child = sub_tx_utils.SignedChild(
                output=output,
                signed_file=child_file,
                txid=cluster.g_sub_transaction.get_txid(signed_sub_tx_file=child_file),
            )
            parent, signed = sub_tx_utils.build_parent(
                cluster=cluster,
                name=f"{name}_{label}_parent",
                sponsor=sponsor,
                txins=[sponsor_input],
                txouts=[
                    clusterlib.TxOut(address=sponsor.address, amount=sponsor_input.amount - FEE)
                ],
                children=[child],
                fee_lovelace=FEE,
                reference_inputs=[reference],
                collateral_inputs=[collateral],
                signing_keys=[sponsor.skey_file, collateral_owner.skey_file],
            )
            if label == "no_guard":
                _check_rejected(
                    cluster,
                    parent,
                    signed,
                    [child],
                    [locked, sponsor_input, collateral, reference],
                    script_info="SpendingScript",
                )
            elif label == "parent_signature":
                account_utils.reject_payment(
                    cluster,
                    parent,
                    signed,
                    errors=("SubMissingVKeyWitnessesUTXOW",),
                    accounts=(),
                    children=(child,),
                )
                assert cluster.g_query.get_utxo(utxo=[reference]) == [reference]
            else:
                _check_confirmed(
                    cluster,
                    parent,
                    signed,
                    [child],
                    spent=[locked],
                    unspent=[collateral, reference],
                )

    @allure.link(helpers.get_vcs_link())
    @pytest.mark.testnets
    @pytest.mark.smoke
    @pytest.mark.dbsync
    def test_ordinary_mint_contexts_are_local(
        self, cluster_plutus: clusterlib.ClusterLib, participants: list[clusterlib.AddressRecord]
    ):
        """Check that the same V4 policy sees independent parent and child mint maps.

        Mint different tokens under one policy at the two levels. Each
        execution verifies its own mint and requires that the other's token
        is absent. Reject a parent that expects the child's token in its local
        map, then confirm the unchanged child and both token outputs.
        """
        cluster = cluster_plutus
        name = common.get_test_id(cluster)
        owner, _, sponsor, _, collateral_owner, recipient = participants
        owner_input, sponsor_input, collateral = [
            cluster.g_query.get_utxo_with_highest_amount(a.address)
            for a in (owner, sponsor, collateral_owner)
        ]
        policy = cluster.g_transaction.get_policyid(script_file=CONTEXT_SCRIPT)
        policy_data = bytes.fromhex(policy)
        child_token, parent_token = b"child", b"parent"

        def _mint(
            label: str, token: bytes, other: bytes, remote: int
        ) -> tuple[clusterlib.TxOut, clusterlib.Mint]:
            redeemer = pl.Path(f"{name}_{label}.cbor")
            redeemer.write_bytes(
                cbor2.dumps(
                    _constr(
                        0,
                        _constr(0),
                        [
                            _constr(6, policy_data, token, 1),
                            _constr(6, policy_data, other, remote),
                        ],
                    )
                )
            )
            asset = clusterlib.TxOut(
                address=recipient.address, amount=1, coin=f"{policy}.{token.hex()}"
            )
            return asset, clusterlib.Mint(
                txouts=[asset],
                script_file=CONTEXT_SCRIPT,
                redeemer_cbor_file=redeemer,
                execution_units=EXECUTION_UNITS,
            )

        child_token_out, child_mint = _mint("child", child_token, parent_token, 0)
        child = sub_tx_utils.build_child(
            cluster=cluster,
            name=f"{name}_child",
            txins=[owner_input],
            txouts=[
                clusterlib.TxOut(address=owner.address, amount=owner_input.amount - 2_000_000),
                clusterlib.TxOut(address=recipient.address, amount=2_000_000),
                child_token_out,
            ],
            signing_keys=[owner.skey_file],
            mint=[child_mint],
        )
        fee = 1_000_000
        for variant, remote in (("remote", 1), ("local", 0)):
            parent_token_out, parent_mint = _mint(variant, parent_token, child_token, remote)
            parent = cluster.g_transaction.build_raw_tx(
                src_address=sponsor.address,
                tx_name=f"{name}_{variant}",
                txins=[sponsor_input],
                txouts=[
                    clusterlib.TxOut(
                        address=sponsor.address, amount=sponsor_input.amount - fee - 2_000_000
                    ),
                    clusterlib.TxOut(address=recipient.address, amount=2_000_000),
                    parent_token_out,
                ],
                sub_transaction_files=[child.signed_file],
                collateral_txins=[collateral],
                mint=[parent_mint],
                fee=fee,
            )
            signed = cluster.g_transaction.sign_tx(
                tx_body_file=parent.out_file,
                tx_name=f"{name}_{variant}_signed",
                signing_key_files=[sponsor.skey_file, collateral_owner.skey_file],
            )
            if remote:
                _check_rejected(
                    cluster,
                    parent,
                    signed,
                    [child],
                    [owner_input, sponsor_input, collateral],
                    script_info="MintingScript",
                )
            else:
                _check_confirmed(
                    cluster, parent, signed, [child], spent=[owner_input], unspent=[collateral]
                )

    @allure.link(helpers.get_vcs_link())
    @pytest.mark.testnets
    @pytest.mark.smoke
    @pytest.mark.dbsync
    def test_required_guard_needs_parent_entry_and_redeemer(
        self, cluster_plutus: clusterlib.ClusterLib, participants: list[clusterlib.AddressRecord]
    ):
        """Require the parent guard entry and redeemer even if the child uses the same script.

        Independently sign a child with both a local guard and a requirement
        for the same enclosing guard. Reject a wrapper with no parent guard
        and one with no parent redeemer. Also reject a signed child that
        declares the same Plutus requirement by hash without its argument.
        Confirm the complete parent and child.
        """
        cluster = cluster_plutus
        name = common.get_test_id(cluster)
        owner, _, sponsor, _, collateral_owner, _ = participants
        owner_input, sponsor_input, collateral = [
            cluster.g_query.get_utxo_with_highest_amount(a.address)
            for a in (owner, sponsor, collateral_owner)
        ]
        child = _build_child(
            cluster,
            f"{name}_child",
            owner,
            owner_input,
            [clusterlib.TxOut(address=owner.address, amount=owner_input.amount)],
            guards=(
                clusterlib.TxGuard(
                    script_file=REDEEMER_GUARD, redeemer_value="42", execution_units=EXECUTION_UNITS
                ),
            ),
            requirement=clusterlib.RequiredTopLevelGuard(
                script_file=REDEEMER_GUARD, datum_value="17"
            ),
        )
        change = clusterlib.TxOut(address=sponsor.address, amount=sponsor_input.amount - FEE)
        keys = [sponsor.skey_file, collateral_owner.skey_file]
        no_guard, no_guard_signed = sub_tx_utils.build_parent(
            cluster=cluster,
            name=f"{name}_no_enclosing_guard",
            sponsor=sponsor,
            txins=[sponsor_input],
            txouts=[change],
            children=[child],
            collateral_inputs=[collateral],
            fee_lovelace=FEE,
            signing_keys=keys,
        )
        good, good_signed = _build_parent(
            cluster,
            f"{name}_good",
            sponsor,
            sponsor_input,
            collateral_owner,
            collateral,
            [child],
            guard_script=REDEEMER_GUARD,
            redeemer=42,
        )
        witnesses = clusterlib_utils.load_envelope_cbor(envelope_file=good.out_file)[1]
        assert witnesses.pop(5)
        # Drop only the parent's redeemer; keep the child and guard entry intact.
        without_redeemer = sub_tx_utils.replace_witnesses(
            tx_file=good.out_file,
            out_file=pl.Path(f"{name}_no_parent_redeemer.body"),
            witnesses=witnesses,
        )
        without_redeemer_signed = cluster.g_transaction.sign_tx(
            tx_body_file=without_redeemer,
            tx_name=f"{name}_no_parent_redeemer",
            signing_key_files=keys,
        )

        # A hash-only requirement can be built without identifying the script language.
        # Once the enclosing guard supplies the program, the ledger requires the datum.
        hash_only = _build_child(
            cluster,
            f"{name}_hash_only_child",
            owner,
            owner_input,
            child.output.txouts,
            requirement=clusterlib.RequiredTopLevelGuard(
                script_hash=cluster.g_transaction.get_policyid(script_file=REDEEMER_GUARD)
            ),
        )
        no_argument, no_argument_signed = _build_parent(
            cluster,
            f"{name}_no_argument",
            sponsor,
            sponsor_input,
            collateral_owner,
            collateral,
            [hash_only],
            guard_script=REDEEMER_GUARD,
            redeemer=42,
        )
        for parent, signed, enclosed, expected in (
            (no_guard, no_guard_signed, child, "MissingRequiredGuards"),
            (
                dataclasses.replace(good, out_file=without_redeemer),
                without_redeemer_signed,
                child,
                "MissingRedeemers",
            ),
            (no_argument, no_argument_signed, hash_only, "MalformedGuardDatums"),
        ):
            with pytest.raises(clusterlib.CLIError) as excinfo:
                cluster.g_transaction.submit_tx_bare(tx_file=signed)
            error = str(excinfo.value)
            with common.allow_unstable_error_messages():
                assert expected in error, error

            inputs = [owner_input, sponsor_input, collateral]
            assert sorted(cluster.g_query.get_utxo(utxo=inputs)) == sorted(inputs)
            assert not cluster.g_query.get_utxo(tx_raw_output=parent)
            assert not cluster.g_query.get_utxo(txin=f"{enclosed.txid}#0")

        _check_confirmed(
            cluster, good, good_signed, [child], spent=[owner_input], unspent=[collateral]
        )

    @allure.link(helpers.get_vcs_link())
    @pytest.mark.testnets
    @pytest.mark.smoke
    @pytest.mark.dbsync
    @pytest.mark.parametrize("by_reference", (False, True), ids=("witness", "reference"))
    def test_ordinary_spending_datum_contexts_are_local(
        self,
        cluster_plutus: clusterlib.ClusterLib,
        participants: list[clusterlib.AddressRecord],
        by_reference: bool,
    ):
        """Check the datum maps of ordinary parent and child spending scripts.

        Fund two distinct hash-locked inputs and include a sibling with a
        supplemental datum. Each spending purpose checks its own datum and
        requires both remote hashes to be absent. Reject a child expecting
        the parent's datum, then confirm both correct executions in one batch.
        Exercise both witness-carried and reference-backed spending scripts.
        """
        cluster = cluster_plutus
        name = common.get_test_id(cluster)
        owner, sibling_owner, sponsor, ref_owner, collateral_owner, recipient = participants
        reference = None
        if by_reference:
            account_utils.require_cli_flag("--spending-tx-in-reference", child=True)
            template = clusterlib.TxOut(
                address=recipient.address, amount=3_000_000, reference_script_file=CONTEXT_SCRIPT
            )
            minimum = cluster.g_transaction.calculate_min_req_utxo(txouts=[template]).value
            setup = cluster.g_transaction.send_tx(
                src_address=ref_owner.address,
                tx_name=f"{name}_reference",
                tx_files=clusterlib.TxFiles(signing_key_files=[ref_owner.skey_file]),
                txouts=[dataclasses.replace(template, amount=minimum)],
            )
            (reference,) = [
                u for u in cluster.g_query.get_utxo(tx_raw_output=setup) if u.reference_script
            ]

        address = cluster.g_address.gen_payment_addr(
            addr_name=f"{name}_script", payment_script_file=CONTEXT_SCRIPT
        )
        funding = cluster.g_transaction.send_tx(
            src_address=owner.address,
            tx_name=f"{name}_lock",
            tx_files=clusterlib.TxFiles(signing_key_files=[owner.skey_file]),
            txouts=[
                clusterlib.TxOut(address=address, amount=2_000_000, datum_hash_value=str(value))
                for value in (17, 23)
            ],
        )
        child_locked, parent_locked = sorted(
            clusterlib.filter_utxos(
                cluster.g_query.get_utxo(tx_raw_output=funding), address=address
            )
        )
        child_in, sibling_in, sponsor_in, collateral = [
            cluster.g_query.get_utxo_with_highest_amount(a.address)
            for a in (owner, sibling_owner, sponsor, collateral_owner)
        ]

        # Keep the datum-bearing output out of the cached funding addresses.
        sibling_recipient = cluster.g_address.gen_payment_addr_and_keys(
            name=f"{name}_sibling_recipient"
        )
        sibling = sub_tx_utils.build_child(
            cluster=cluster,
            name=f"{name}_sibling",
            txins=[sibling_in],
            txouts=[
                clusterlib.TxOut(
                    address=sibling_recipient.address,
                    amount=sibling_in.amount,
                    datum_embed_value="47",
                )
            ],
            signing_keys=[sibling_owner.skey_file],
        )
        sibling_fields = clusterlib_utils.load_envelope_cbor(envelope_file=sibling.signed_file)[0]
        sibling_hash = sibling_fields[1][0][2]
        if isinstance(sibling_hash, list):
            _, sibling_hash = sibling_hash
        fee = FEE
        unspent = [collateral, reference] if reference else [collateral]

        def _spend(
            label: str,
            locked: clusterlib.UTXOData,
            other: clusterlib.UTXOData,
            value: int,
            expected_remote: cbor2.CBORTag,
            expected_index: cbor2.CBORTag,
        ) -> clusterlib.ScriptTxIn:
            local = [
                _constr(0, expected_index),
                _constr(2, [_input_ref(reference)] if reference else []),
                _constr(4, bytes.fromhex(locked.datum_hash), _constr(0, value)),
                _constr(4, bytes.fromhex(other.datum_hash), expected_remote),
                _constr(4, sibling_hash, _constr(1)),
                _constr(8, _constr(0, value)),
            ]
            redeemer = pl.Path(f"{name}_{label}.cbor")
            redeemer.write_bytes(cbor2.dumps(_constr(0, _constr(1), local)))
            return clusterlib.ScriptTxIn(
                txins=[locked],
                script_file="" if reference else CONTEXT_SCRIPT,
                reference_txin=reference,
                reference_type=clusterlib.ScriptTypes.PLUTUS_V4 if reference else "",
                datum_value=str(value),
                redeemer_cbor_file=redeemer,
                execution_units=EXECUTION_UNITS,
            )

        parent_spend = _spend("parent", parent_locked, child_locked, 23, _constr(1), _constr(1))
        for variant, expected_remote in (("remote", _constr(0, 23)), ("local", _constr(1))):
            child = _build_child(
                cluster,
                f"{name}_{variant}_child",
                owner,
                child_in,
                [
                    clusterlib.TxOut(
                        address=owner.address, amount=child_in.amount + child_locked.amount
                    )
                ],
                script_txins=(
                    _spend(
                        variant, child_locked, parent_locked, 17, expected_remote, _constr(0, 0)
                    ),
                ),
            )
            children = [child, sibling]
            output = cluster.g_transaction.build_raw_tx(
                src_address=sponsor.address,
                tx_name=f"{name}_{variant}_parent",
                txins=[sponsor_in],
                txouts=[
                    clusterlib.TxOut(
                        address=sponsor.address,
                        amount=sponsor_in.amount + parent_locked.amount - fee,
                    )
                ],
                script_txins=[parent_spend],
                collateral_txins=[collateral],
                sub_transaction_files=[c.signed_file for c in children],
                fee=fee,
            )
            signed = cluster.g_transaction.sign_tx(
                tx_body_file=output.out_file,
                tx_name=f"{name}_{variant}_signed",
                signing_key_files=[sponsor.skey_file, collateral_owner.skey_file],
            )
            if variant == "remote":
                _check_rejected(
                    cluster,
                    output,
                    signed,
                    children,
                    [child_in, sibling_in, sponsor_in, child_locked, parent_locked, *unspent],
                    script_info="SpendingScript",
                )
            else:
                _check_confirmed(
                    cluster,
                    output,
                    signed,
                    children,
                    spent=[child_in, sibling_in, child_locked, parent_locked],
                    unspent=unspent,
                )

    @allure.link(helpers.get_vcs_link())
    @pytest.mark.testnets
    @pytest.mark.smoke
    @pytest.mark.dbsync
    @pytest.mark.parametrize("reference_mint", (False, True), ids=("witness", "reference"))
    def test_guard_sees_separate_mints_and_burns(
        self,
        cluster_plutus: clusterlib.ClusterLib,
        participants: list[clusterlib.AddressRecord],
        subtests: pytest_subtests.SubTests,
        reference_mint: bool,
    ):
        """Check child-local mint quantities and nonzero batch aggregates at zero net mint.

        Fund an input with the asset, then have one child mint and the other
        burn the same quantity. Each execution checks its signed local
        quantity. The guard checks the positive mint and burn totals separately,
        rejecting a zero expectation for either before confirming both children.
        """
        cluster = cluster_plutus
        name = common.get_test_id(cluster)
        minter, burner, sponsor, ref_funder, collateral_owner, recipient = participants
        policy = cluster.g_transaction.get_policyid(script_file=CONTEXT_SCRIPT)
        token = b"ref" if reference_mint else b"witness"
        coin = f"{policy}.{token.hex()}"
        policy_bytes = bytes.fromhex(policy)
        amount = 7
        collateral = cluster.g_query.get_utxo_with_highest_amount(collateral_owner.address)

        def _mint_redeemer(
            label: str, quantity: int, reference_inputs: list[clusterlib.UTXOData]
        ) -> pl.Path:
            path = pl.Path(f"{name}_{label}.cbor")
            local = [
                _constr(6, policy_bytes, token, quantity),
                _constr(2, [_input_ref(u) for u in reference_inputs]),
            ]
            path.write_bytes(cbor2.dumps(_constr(0, _constr(0), local)))
            return path

        minted = clusterlib.TxOut(address=burner.address, amount=amount, coin=coin)
        reference = clusterlib.TxOut(
            address=recipient.address, amount=0, reference_script_file=CONTEXT_SCRIPT
        )
        funding = cluster.g_transaction.send_tx(
            src_address=minter.address,
            tx_name=f"{name}_fund",
            tx_files=clusterlib.TxFiles(
                signing_key_files=[minter.skey_file, collateral_owner.skey_file]
            ),
            txouts=[
                clusterlib.TxOut(address=burner.address, amount=3_000_000),
                minted,
            ],
            mint=[
                clusterlib.Mint(
                    txouts=[minted],
                    script_file=CONTEXT_SCRIPT,
                    redeemer_cbor_file=_mint_redeemer("fund", amount, []),
                    execution_units=EXECUTION_UNITS,
                    collaterals=[collateral],
                )
            ],
        )
        funded = cluster.g_query.get_utxo(tx_raw_output=funding)
        burn_inputs = clusterlib.filter_utxos(funded, address=burner.address)
        references = []
        if reference_mint:
            min_lovelace = cluster.g_transaction.calculate_min_req_utxo(
                txouts=[dataclasses.replace(reference, amount=3_000_000)]
            ).value
            ref_funding = cluster.g_transaction.send_tx(
                src_address=ref_funder.address,
                tx_name=f"{name}_reference",
                tx_files=clusterlib.TxFiles(signing_key_files=[ref_funder.skey_file]),
                txouts=[dataclasses.replace(reference, amount=min_lovelace)],
            )
            references = [
                u for u in cluster.g_query.get_utxo(tx_raw_output=ref_funding) if u.reference_script
            ]
            assert len(references) == 1
        minter_in = cluster.g_query.get_utxo_with_highest_amount(minter.address)
        sponsor_in = cluster.g_query.get_utxo_with_highest_amount(sponsor.address)

        children = []
        for label, owner, inputs, recipient_address, quantity in (
            ("mint", minter, [minter_in], recipient.address, amount),
            ("burn", burner, burn_inputs, burner.address, -amount),
        ):
            asset = clusterlib.TxOut(address=recipient_address, amount=quantity, coin=coin)
            txouts = [
                clusterlib.TxOut(
                    address=recipient_address, amount=clusterlib.calculate_utxos_balance(inputs)
                )
            ]
            if quantity > 0:
                txouts.append(asset)
            children.append(
                sub_tx_utils.build_child(
                    cluster=cluster,
                    name=f"{name}_{label}",
                    txins=inputs,
                    txouts=txouts,
                    signing_keys=[owner.skey_file],
                    mint=[
                        clusterlib.Mint(
                            txouts=[asset],
                            policyid=policy,
                            script_file="" if references else CONTEXT_SCRIPT,
                            reference_txin=references[0] if references else None,
                            reference_type=clusterlib.ScriptTypes.PLUTUS_V4 if references else "",
                            redeemer_cbor_file=_mint_redeemer(label, quantity, references),
                            execution_units=EXECUTION_UNITS,
                        )
                    ],
                )
            )

        for variant, expected_mint, expected_burn in (
            ("missing_mint", 0, amount),
            ("missing_burn", amount, 0),
            ("both_totals", amount, amount),
        ):
            with subtests.test(variant=variant):
                check = _constr(5, policy_bytes, token, expected_mint, expected_burn)
                output, signed = _build_parent(
                    cluster,
                    f"{name}_{variant}",
                    sponsor,
                    sponsor_in,
                    collateral_owner,
                    collateral,
                    children,
                    guard_script=CONTEXT_SCRIPT,
                    guard_reference=references[0] if references else None,
                    fee_lovelace=1_000_000,
                    redeemer=_constr(
                        0, _constr(7, 0, [check]), [_constr(6, policy_bytes, token, 0)]
                    ),
                )
                if variant == "both_totals":
                    _check_confirmed(
                        cluster,
                        output,
                        signed,
                        children,
                        spent=[minter_in, *burn_inputs],
                        unspent=[collateral, *references],
                    )
                else:
                    _check_rejected(
                        cluster,
                        output,
                        signed,
                        children,
                        [minter_in, *burn_inputs, sponsor_in, collateral, *references],
                        script_info="GuardingScript 0 (Just",
                    )

    @allure.link(helpers.get_vcs_link())
    @pytest.mark.testnets
    @pytest.mark.smoke
    @pytest.mark.dbsync
    def test_guard_reads_parent_origin_argument(
        self,
        cluster_plutus: clusterlib.ClusterLib,
        participants: list[clusterlib.AddressRecord],
    ):
        """Check that the guard can distinguish a parent argument from child arguments.

        A child contributes one argument and the parent guard demands a
        different argument originating from the parent ID. With only the
        child's argument, the guard rejects the batch. Confirm the same child
        after including the matching parent requirement.
        """
        cluster = cluster_plutus
        name = common.get_test_id(cluster)
        owner, _, sponsor, _, collateral_owner, _ = participants
        owner_input, sponsor_input, collateral = [
            cluster.g_query.get_utxo_with_highest_amount(a.address)
            for a in (owner, sponsor, collateral_owner)
        ]
        child = _build_child(
            cluster,
            f"{name}_child",
            owner,
            owner_input,
            [clusterlib.TxOut(address=owner.address, amount=owner_input.amount)],
            requirement=clusterlib.RequiredTopLevelGuard(
                script_file=CONTEXT_SCRIPT, datum_value="31"
            ),
        )
        batch_checks = [
            _constr(1, {bytes.fromhex(child.txid): 31}),
            _constr(9, _constr(0, 47)),
        ]
        redeemer = _constr(0, _constr(7, 0, batch_checks), [])
        rejected, rejected_signed = _build_parent(
            cluster,
            f"{name}_without_parent_argument",
            sponsor,
            sponsor_input,
            collateral_owner,
            collateral,
            [child],
            guard_script=CONTEXT_SCRIPT,
            redeemer=redeemer,
        )
        _check_rejected(
            cluster,
            rejected,
            rejected_signed,
            [child],
            [owner_input, sponsor_input, collateral],
            script_info="GuardingScript 0 (Just",
        )
        output, signed = _build_parent(
            cluster,
            f"{name}_with_parent_argument",
            sponsor,
            sponsor_input,
            collateral_owner,
            collateral,
            [child],
            guard_script=CONTEXT_SCRIPT,
            redeemer=redeemer,
            required_guard=clusterlib.RequiredTopLevelGuard(
                script_file=CONTEXT_SCRIPT, datum_value="47"
            ),
        )
        _check_confirmed(
            cluster, output, signed, [child], spent=[owner_input], unspent=[collateral]
        )

    @allure.link(helpers.get_vcs_link())
    @markers.SKIPIF_ON_TESTNET
    @pytest.mark.smoke
    @pytest.mark.dbsync
    def test_guard_sees_validity_intersection(
        self,
        cluster_plutus: clusterlib.ClusterLib,
        participants: list[clusterlib.AddressRecord],
        subtests: pytest_subtests.SubTests,
    ):
        """Check that the parent guard sees the applicable bounds from different levels.

        Build three distinct live intervals. Assert the parent's own interval
        and the batch intersection in POSIX milliseconds. Reject an expectation
        that widens either end by one slot, then settle the unchanged children
        with the exact intersection.
        """
        common.skip_unless_local_fast()
        cluster = cluster_plutus
        name = common.get_test_id(cluster)
        first, second, sponsor, _, collateral_owner, _ = participants
        first_in, second_in, sponsor_in, collateral = [
            cluster.g_query.get_utxo_with_highest_amount(owner.address)
            for owner in (first, second, sponsor, collateral_owner)
        ]

        # Whole seconds fall on slot boundaries on local_fast. Let the node
        # account for earlier eras, then use the current slot length for nearby bounds.
        slot_ms = round(cluster.slot_length * 1_000)
        now = datetime.datetime.now(tz=datetime.UTC).replace(microsecond=0)
        slot = cluster.g_query.get_slot_number(now)
        slot_start_ms = int(now.timestamp()) * 1_000

        def _range(lower: int, upper: int) -> list[cbor2.CBORTag]:
            return [
                _constr(0, slot_start_ms + (bound - slot) * slot_ms) for bound in (lower, upper)
            ]

        window = 20_000 // slot_ms
        parent_bounds = (max(0, slot - 1), slot + 2 * window)
        children = [
            sub_tx_utils.build_child(
                cluster=cluster,
                name=f"{name}_child_{ix}",
                txins=[txin],
                txouts=[clusterlib.TxOut(address=owner.address, amount=txin.amount)],
                signing_keys=[owner.skey_file],
                invalid_before=max(0, slot - 2 - ix),
                invalid_hereafter=slot + (3 - 2 * ix) * window,
            )
            for ix, (owner, txin) in enumerate(((first, first_in), (second, second_in)))
        ]
        lower, upper = parent_bounds[0], slot + window
        local_checks = [_constr(9, _range(*parent_bounds))]

        # Mempool validation is based on the chain tip, which can lag behind wall time.
        cluster.wait_for_slot(slot=lower)

        for variant, batch_range in (
            ("early_start", _range(lower - 1, upper)),
            ("late_end", _range(lower, upper + 1)),
            ("intersection", _range(lower, upper)),
        ):
            with subtests.test(variant=variant):
                parent, signed = _build_parent(
                    cluster,
                    f"{name}_{variant}",
                    sponsor,
                    sponsor_in,
                    collateral_owner,
                    collateral,
                    children,
                    guard_script=CONTEXT_SCRIPT,
                    redeemer=_constr(0, _constr(7, 0, [_constr(7, batch_range)]), local_checks),
                    validity_bounds=parent_bounds,
                )
                if variant == "intersection":
                    _check_confirmed(
                        cluster,
                        parent,
                        signed,
                        children,
                        spent=[first_in, second_in],
                        unspent=[collateral],
                    )
                else:
                    _check_rejected(
                        cluster,
                        parent,
                        signed,
                        children,
                        [first_in, second_in, sponsor_in, collateral],
                        script_info="GuardingScript 0 (Just",
                    )

    @allure.link(helpers.get_vcs_link())
    @pytest.mark.testnets
    @pytest.mark.smoke
    @pytest.mark.dbsync
    def test_signed_settlement_terms(
        self,
        cluster_plutus: clusterlib.ClusterLib,
        participants: list[clusterlib.AddressRecord],
        subtests: pytest_subtests.SubTests,
    ):
        """Enforce the signed counterparty, payout and permitted inputs at settlement.

        Prepare a signed child once and reuse it in balanced batches. Reject a
        different counterparty input, a redirected payout and an extra funded
        contribution. A second assembler can then settle the permitted batch.
        """
        cluster = cluster_plutus
        name = common.get_test_id(cluster)
        offerer, counterparty, assembler, other_assembler, collateral_owner, recipient = (
            participants
        )
        offer_in, counterparty_in, assembler_in, other_in, collateral, extra_in = [
            cluster.g_query.get_utxo_with_highest_amount(owner.address) for owner in participants
        ]
        payout = 2_000_000

        # The offerer signs the exact payout, the counterparty's original input,
        # and both eligible assemblers' fee inputs.
        terms = pl.Path(f"{name}_terms.cbor")
        terms.write_bytes(
            cbor2.dumps(
                _constr(
                    0,
                    2,
                    [_input_ref(counterparty_in)],
                    [_input_ref(u) for u in (offer_in, counterparty_in, assembler_in, other_in)],
                    [_constr(0, _key_address(cluster, recipient), b"", b"", payout)],
                )
            )
        )
        offer = _build_child(
            cluster,
            f"{name}_offer",
            offerer,
            offer_in,
            [clusterlib.TxOut(address=offerer.address, amount=offer_in.amount)],
            requirement=clusterlib.RequiredTopLevelGuard(
                script_file=SETTLEMENT_GUARD, datum_cbor_file=terms
            ),
        )
        offer_bytes = offer.signed_file.read_bytes()
        counter = _build_child(
            cluster,
            f"{name}_counter",
            counterparty,
            counterparty_in,
            [
                clusterlib.TxOut(address=recipient.address, amount=payout),
                clusterlib.TxOut(
                    address=counterparty.address, amount=counterparty_in.amount - payout
                ),
            ],
        )
        replacement = _build_child(
            cluster,
            f"{name}_replacement",
            other_assembler,
            other_in,
            [
                clusterlib.TxOut(address=recipient.address, amount=payout),
                clusterlib.TxOut(address=other_assembler.address, amount=other_in.amount - payout),
            ],
        )
        redirected = _build_child(
            cluster,
            f"{name}_redirected",
            counterparty,
            counterparty_in,
            [
                clusterlib.TxOut(address=assembler.address, amount=payout),
                clusterlib.TxOut(
                    address=counterparty.address, amount=counterparty_in.amount - payout
                ),
            ],
        )
        # This contribution is independently funded and does not change the required payout.
        extra = _build_child(
            cluster,
            f"{name}_extra",
            recipient,
            extra_in,
            [clusterlib.TxOut(address=other_assembler.address, amount=extra_in.amount)],
        )
        unspent = [offer_in, counterparty_in, assembler_in, other_in, collateral, extra_in]

        # Each candidate has exact balance and valid signatures; only the terms differ.
        for variant, children in (
            ("replacement", [offer, replacement]),
            ("redirected", [offer, redirected]),
            ("extra", [offer, counter, extra]),
        ):
            with subtests.test(variant=variant):
                parent, signed = _build_parent(
                    cluster,
                    f"{name}_{variant}_parent",
                    assembler,
                    assembler_in,
                    collateral_owner,
                    collateral,
                    children,
                    guard_script=SETTLEMENT_GUARD,
                    redeemer=_constr(0),
                )
                _check_rejected(
                    cluster, parent, signed, children, unspent, script_info="GuardingScript 0 (Just"
                )

        children = [offer, counter]
        parent, signed = _build_parent(
            cluster,
            f"{name}_settlement",
            other_assembler,
            other_in,
            collateral_owner,
            collateral,
            children,
            guard_script=SETTLEMENT_GUARD,
            redeemer=_constr(0),
        )
        _check_confirmed(
            cluster,
            parent,
            signed,
            children,
            spent=[offer_in, counterparty_in],
            unspent=[assembler_in, collateral, extra_in],
        )
        assert offer.signed_file.read_bytes() == offer_bytes

    @allure.link(helpers.get_vcs_link())
    @pytest.mark.testnets
    @pytest.mark.smoke
    @pytest.mark.dbsync
    @pytest.mark.parametrize("by_reference", (False, True), ids=("witness", "reference"))
    def test_spending_requires_local_guard(
        self,
        cluster_plutus: clusterlib.ClusterLib,
        participants: list[clusterlib.AddressRecord],
        subtests: pytest_subtests.SubTests,
        by_reference: bool,
    ):
        """Check that the spending and guarding scripts enforce their separate conditions.

        Lock an output with the required guard hash. Reject spending with the
        guard only in the parent and with the wrong child guard redeemer.
        Settle with independent, correct guard executions at both levels.
        Supply the guard through local script witnesses or an original reference.
        """
        cluster = cluster_plutus
        name = common.get_test_id(cluster)
        owner, ref_owner, sponsor, _, collateral_owner, recipient = participants
        script_address = cluster.g_address.gen_payment_addr(
            addr_name=f"{name}_script", payment_script_file=GUARDED_SPEND
        )
        guard_hash = cluster.g_transaction.get_policyid(script_file=REDEEMER_GUARD)
        reference = None
        if by_reference:
            account_utils.require_cli_flag("--guard-tx-in-reference")
            template = clusterlib.TxOut(
                address=recipient.address, amount=3_000_000, reference_script_file=REDEEMER_GUARD
            )
            minimum = cluster.g_transaction.calculate_min_req_utxo(txouts=[template]).value
            setup = cluster.g_transaction.send_tx(
                src_address=ref_owner.address,
                tx_name=f"{name}_reference",
                tx_files=clusterlib.TxFiles(signing_key_files=[ref_owner.skey_file]),
                txouts=[dataclasses.replace(template, amount=minimum)],
            )
            (reference,) = [
                u for u in cluster.g_query.get_utxo(tx_raw_output=setup) if u.reference_script
            ]

        datum = pl.Path(f"{name}_guard_hash.cbor")
        datum.write_bytes(cbor2.dumps(bytes.fromhex(guard_hash)))
        funding = cluster.g_transaction.send_tx(
            src_address=owner.address,
            tx_name=f"{name}_lock",
            tx_files=clusterlib.TxFiles(signing_key_files=[owner.skey_file]),
            txouts=[
                clusterlib.TxOut(
                    address=script_address, amount=3_000_000, inline_datum_cbor_file=datum
                )
            ],
        )
        (locked,) = clusterlib.filter_utxos(
            cluster.g_query.get_utxo(tx_raw_output=funding), address=script_address
        )
        owner_in, sponsor_in, collateral = [
            cluster.g_query.get_utxo_with_highest_amount(a.address)
            for a in (owner, sponsor, collateral_owner)
        ]
        outputs = [
            clusterlib.TxOut(address=owner.address, amount=owner_in.amount),
            clusterlib.TxOut(address=recipient.address, amount=locked.amount),
        ]
        spend = clusterlib.ScriptTxIn(
            txins=[locked],
            script_file=GUARDED_SPEND,
            inline_datum_present=True,
            redeemer_value="0",
            execution_units=EXECUTION_UNITS,
        )
        unspent = [collateral, reference] if reference else [collateral]

        for variant, redeemer, script_info in (
            ("parent_only", None, "SpendingScript"),
            ("wrong_redeemer", 43, "GuardingScript 0 Nothing"),
            ("both_levels", 42, ""),
        ):
            with subtests.test(variant=variant):
                guards = (
                    (
                        clusterlib.TxGuard(
                            script_file="" if reference else REDEEMER_GUARD,
                            script_hash=guard_hash if reference else "",
                            redeemer_value=str(redeemer),
                            execution_units=EXECUTION_UNITS,
                        ),
                    )
                    if redeemer is not None
                    else ()
                )
                child = _build_child(
                    cluster,
                    f"{name}_{variant}_child",
                    owner,
                    owner_in,
                    outputs,
                    guards=guards,
                    script_txins=(spend,),
                    reference_inputs=(reference,) if reference else (),
                )
                parent, signed = _build_parent(
                    cluster,
                    f"{name}_{variant}_parent",
                    sponsor,
                    sponsor_in,
                    collateral_owner,
                    collateral,
                    [child],
                    guard_script=REDEEMER_GUARD,
                    guard_reference=reference,
                    redeemer=42,
                )
                if script_info:
                    _check_rejected(
                        cluster,
                        parent,
                        signed,
                        [child],
                        [owner_in, locked, sponsor_in, *unspent],
                        script_info=script_info,
                    )
                else:
                    _check_confirmed(
                        cluster,
                        parent,
                        signed,
                        [child],
                        spent=[owner_in, locked],
                        unspent=unspent,
                    )

    @allure.link(helpers.get_vcs_link())
    @pytest.mark.testnets
    @pytest.mark.smoke
    @pytest.mark.dbsync
    def test_local_and_enclosing_guard_contexts(
        self,
        cluster_plutus: clusterlib.ClusterLib,
        participants: list[clusterlib.AddressRecord],
        subtests: pytest_subtests.SubTests,
    ):
        """Check child spending, child guarding and parent guarding with one V4 script.

        Check the child's local inputs, reference inputs, outputs, inline datum
        and index, plus the key/native guards preceding the V4 guard. The
        parent checks ordered IDs, aggregate inputs, references and outputs,
        and the distinct signed arguments associated with each child ID.
        Reject swapped arguments and a moved child, then settle the same
        executing child at its original index with a replacement sibling and
        a different sponsor. The replacement executes its own guard at index
        zero even though the first child's guard is at index two.
        """
        cluster = cluster_plutus
        name = common.get_test_id(cluster)
        first, second, sponsor, other_sponsor, collateral_owner, recipient = participants

        # Create a unique script-controlled input. The reference stays unspent in every case.
        script_address = cluster.g_address.gen_payment_addr(
            addr_name=f"{name}_context", payment_script_file=CONTEXT_SCRIPT
        )
        funding = cluster.g_transaction.send_tx(
            src_address=first.address,
            tx_name=f"{name}_lock",
            tx_files=clusterlib.TxFiles(signing_key_files=[first.skey_file]),
            txouts=[
                clusterlib.TxOut(address=script_address, amount=3_000_000, inline_datum_value="17")
            ],
        )
        (locked,) = clusterlib.filter_utxos(
            cluster.g_query.get_utxo(tx_raw_output=funding), address=script_address
        )
        first_in, second_in, sponsor_in, other_in, collateral, reference = [
            cluster.g_query.get_utxo_with_highest_amount(owner.address) for owner in participants
        ]
        first_amount = first_in.amount + locked.amount
        first_output = _ada_output(_key_address(cluster, first), first_amount)
        second_output = _ada_output(_key_address(cluster, second), second_in.amount)
        first_refs = sorted([_input_ref(first_in), _input_ref(locked)])
        key_hash = cluster.g_address.get_payment_vkey_hash(payment_vkey_file=first.vkey_file)
        native_guard = pl.Path(f"{name}_native.json")
        native_guard.write_text(json.dumps({"type": "sig", "keyHash": key_hash}), encoding="utf-8")
        native_hash = cluster.g_transaction.get_policyid(script_file=native_guard)
        local_checks = [
            _constr(0, _constr(0, 0)),  # Child index 0.
            _constr(1, first_refs),
            _constr(2, [_input_ref(reference)]),
            _constr(3, [first_output]),
            _constr(7, _constr(0, bytes.fromhex(key_hash)), _constr(1)),
            _constr(7, _constr(1, bytes.fromhex(native_hash)), _constr(1)),
        ]
        spending_redeemer = pl.Path(f"{name}_spending.cbor")
        spending_redeemer.write_bytes(
            cbor2.dumps(_constr(0, _constr(1), [*local_checks, _constr(8, _constr(0, 17))]))
        )
        local_guard_redeemer = pl.Path(f"{name}_local_guard.cbor")
        local_guard_redeemer.write_bytes(cbor2.dumps(_constr(0, _constr(6, 2), local_checks)))

        first_child = _build_child(
            cluster,
            f"{name}_first",
            first,
            first_in,
            [clusterlib.TxOut(address=first.address, amount=first_amount)],
            reference_inputs=(reference,),
            script_txins=(
                clusterlib.ScriptTxIn(
                    txins=[locked],
                    script_file=CONTEXT_SCRIPT,
                    inline_datum_present=True,
                    redeemer_cbor_file=spending_redeemer,
                    execution_units=EXECUTION_UNITS,
                ),
            ),
            guards=(
                clusterlib.TxGuard(verification_key_file=first.vkey_file),
                clusterlib.TxGuard(script_file=native_guard),
                clusterlib.TxGuard(
                    script_file=CONTEXT_SCRIPT,
                    redeemer_cbor_file=local_guard_redeemer,
                    execution_units=EXECUTION_UNITS,
                ),
            ),
            requirement=clusterlib.RequiredTopLevelGuard(
                script_file=CONTEXT_SCRIPT, datum_value="31"
            ),
        )
        second_child = _build_child(
            cluster,
            f"{name}_second",
            second,
            second_in,
            [clusterlib.TxOut(address=second.address, amount=second_in.amount)],
            requirement=clusterlib.RequiredTopLevelGuard(
                script_file=CONTEXT_SCRIPT, datum_value="47"
            ),
        )
        replacement_redeemer = pl.Path(f"{name}_replacement_guard.cbor")
        replacement_redeemer.write_bytes(
            cbor2.dumps(
                _constr(
                    0,
                    _constr(6, 0),
                    [_constr(0, _constr(0, 1)), _constr(1, [_input_ref(second_in)])],
                )
            )
        )
        replacement_child = _build_child(
            cluster,
            f"{name}_replacement",
            second,
            second_in,
            [clusterlib.TxOut(address=recipient.address, amount=second_in.amount)],
            guards=(
                clusterlib.TxGuard(
                    script_file=CONTEXT_SCRIPT,
                    redeemer_cbor_file=replacement_redeemer,
                    execution_units=EXECUTION_UNITS,
                ),
            ),
            requirement=clusterlib.RequiredTopLevelGuard(
                script_file=CONTEXT_SCRIPT, datum_value="47"
            ),
        )
        assert replacement_child.txid != second_child.txid
        replacement_output = _ada_output(_key_address(cluster, recipient), second_in.amount)
        first_child_bytes = first_child.signed_file.read_bytes()

        # Keep the script-bearing child unchanged. The parent always expects the actual
        # order, so only the child's local index expectation is wrong when moved.
        refs_by_child = (first_refs, [_input_ref(second_in)])
        fee = 900_000
        for variant, order, arguments, fee_payer, fee_input, script_info in (
            ("swapped_arguments", (0, 1), (47, 31), sponsor, sponsor_in, "GuardingScript 0 (Just"),
            ("moved_child", (1, 0), (31, 47), sponsor, sponsor_in, "SpendingScript"),
            ("settled", (0, 1), (31, 47), other_sponsor, other_in, ""),
        ):
            with subtests.test(variant=variant):
                sibling = second_child if script_info else replacement_child
                sibling_output = second_output if script_info else replacement_output
                signed_children = (first_child, sibling)
                child_ids = [bytes.fromhex(child.txid) for child in signed_children]
                outputs_by_child = (first_output, sibling_output)
                children = [signed_children[ix] for ix in order]
                local_input = _input_ref(fee_input)
                local_output = _ada_output(_key_address(cluster, fee_payer), fee_input.amount - fee)
                batch_checks = [
                    _constr(0, [child_ids[ix] for ix in order]),
                    _constr(1, dict(zip(child_ids, arguments, strict=True))),
                    _constr(2, [ref for ix in order for ref in refs_by_child[ix]] + [local_input]),
                    _constr(3, [_input_ref(reference)]),
                    _constr(4, [outputs_by_child[ix] for ix in order] + [local_output]),
                ]
                parent, signed = _build_parent(
                    cluster,
                    f"{name}_{variant}_parent",
                    fee_payer,
                    fee_input,
                    collateral_owner,
                    collateral,
                    children,
                    guard_script=CONTEXT_SCRIPT,
                    fee_lovelace=fee,
                    redeemer=_constr(
                        0,
                        _constr(7, 0, batch_checks),
                        [
                            _constr(0, _constr(1)),  # No child index at the parent level.
                            _constr(1, [local_input]),
                            _constr(2, []),
                            _constr(3, [local_output]),
                        ],
                    ),
                )
                if script_info:
                    _check_rejected(
                        cluster,
                        parent,
                        signed,
                        children,
                        [first_in, second_in, locked, reference, sponsor_in, other_in, collateral],
                        script_info=script_info,
                    )
                else:
                    _check_confirmed(
                        cluster,
                        parent,
                        signed,
                        children,
                        spent=[first_in, second_in, locked],
                        unspent=[sponsor_in, reference, collateral],
                    )
                    assert first_child.signed_file.read_bytes() == first_child_bytes
                    assert not cluster.g_query.get_utxo(txin=f"{second_child.txid}#0")


@pytest.mark.usefixtures("require_sub_cli")
class TestPlutusSubTransactionTreasury:
    """Check the batch treasury information seen by a V4 top-level guard."""

    @pytest.fixture
    def cluster_plutus(
        self, cluster_manager: cluster_management.ClusterManager
    ) -> clusterlib.ClusterLib:
        """Lock the treasury while using stable V4 execution parameters."""
        for flag in ("--guard-script-file", "--treasury-donation"):
            if not clusterlib_utils.cli_has(f"dijkstra transaction build-raw {flag}"):
                pytest.skip(f"The Dijkstra parent builder does not support {flag}")
        return cluster_manager.get(
            lock_resources=[cluster_management.Resources.TREASURY],
            use_resources=[cluster_management.Resources.PLUTUS],
        )

    @allure.link(helpers.get_vcs_link())
    @pytest.mark.testnets
    @pytest.mark.smoke
    @pytest.mark.dbsync
    def test_guard_sees_aggregate_treasury(
        self,
        cluster_plutus: clusterlib.ClusterLib,
        participants: list[clusterlib.AddressRecord],
        subtests: pytest_subtests.SubTests,
    ):
        """Read a child-only treasury declaration and sum all three donations.

        Check that the guard rejects an incorrect treasury expectation and an
        incorrect donation total, then confirm the same signed children and
        check the exact per-level outputs and untouched collateral.
        """
        cluster = cluster_plutus
        name = common.get_test_id(cluster)
        first, second, sponsor, _, collateral_owner, _ = participants
        first_in, second_in, sponsor_in, collateral = [
            cluster.g_query.get_utxo_with_highest_amount(owner.address)
            for owner in (first, second, sponsor, collateral_owner)
        ]
        clusterlib_utils.wait_for_epoch_interval(
            cluster_obj=cluster, start=5, stop=common.get_epoch_stop_sec_buffer(cluster_obj=cluster)
        )
        treasury = cluster.g_query.get_treasury()
        parent_donation = 3_000
        donations = [1_000, 2_000]

        # A declaration comes only from the first child, but all levels contribute donations.
        children = [
            _build_child(
                cluster,
                f"{name}_child_{ix}",
                owner,
                txin,
                [clusterlib.TxOut(address=owner.address, amount=txin.amount - donations[ix])],
                current_treasury_value=treasury if ix == 0 else None,
                treasury_donation=donations[ix],
            )
            for ix, (owner, txin) in enumerate(((first, first_in), (second, second_in)))
        ]
        total = sum(donations) + parent_donation
        for variant, expected_treasury, expected_total in (
            ("wrong_declaration", treasury + 1, total),
            ("wrong_donation_sum", treasury, sum(donations)),
            ("correct", treasury, total),
        ):
            with subtests.test(variant=variant):
                parent, signed = _build_parent(
                    cluster,
                    f"{name}_{variant}",
                    sponsor,
                    sponsor_in,
                    collateral_owner,
                    collateral,
                    children,
                    guard_script=CONTEXT_SCRIPT,
                    redeemer=_constr(
                        0,
                        _constr(7, 0, [_constr(8, _constr(0, expected_treasury), expected_total)]),
                        [],
                    ),
                    treasury_donation=parent_donation,
                )
                if variant == "correct":
                    _check_confirmed(
                        cluster,
                        parent,
                        signed,
                        children,
                        spent=[first_in, second_in],
                        unspent=[collateral],
                    )
                else:
                    _check_rejected(
                        cluster,
                        parent,
                        signed,
                        children,
                        [first_in, second_in, sponsor_in, collateral],
                        script_info="GuardingScript 0 (Just",
                    )


@pytest.mark.usefixtures("require_sub_cli")
class TestPlutusSubTransactionAccountPurposes:
    """Keep distinct script purposes in a child that drains and closes an account."""

    @pytest.fixture
    def cluster_plutus(
        self, cluster_manager: cluster_management.ClusterManager
    ) -> clusterlib.ClusterLib:
        """Lock the script account credential and use stable Plutus parameters."""
        account_utils.require_cli_flag("--direct-deposit")
        return cluster_manager.get(
            lock_resources=[helpers.checksum(CONTEXT_SCRIPT)],
            use_resources=[cluster_management.Resources.PLUTUS],
        )

    @allure.link(helpers.get_vcs_link())
    @markers.SKIPIF_ON_TESTNET
    @pytest.mark.dbsync
    @pytest.mark.parametrize("by_reference", (False, True), ids=("witness", "reference"))
    def test_child_vote_is_visible_to_enclosing_guard(
        self,
        cluster_plutus: clusterlib.ClusterLib,
        cluster_manager: cluster_management.ClusterManager,
        participants: list[clusterlib.AddressRecord],
        request: pytest.FixtureRequest,
        by_reference: bool,
    ):
        """Check child-local and enclosing aggregate views of a V4 script vote.

        Put a script DRep's vote only in the independently signed child. The
        voting script verifies that local vote; the enclosing guard verifies
        the aggregate sees it but the parent's ordinary vote map does not.
        Reject a wrong aggregate expectation before confirming the exact vote.
        """
        cluster = cluster_plutus
        name = common.get_test_id(cluster)
        voter, ref_owner, sponsor, _, collateral_owner, _ = participants
        collateral = cluster.g_query.get_utxo_with_highest_amount(collateral_owner.address)
        signer_keys = [sponsor.skey_file, collateral_owner.skey_file]
        action_deposit = cluster.g_query.get_gov_action_deposit()
        proposer = addrs_common.get_payment_addr(
            name_template=f"{name}_proposer",
            cluster_manager=cluster_manager,
            cluster_obj=cluster,
            amount=action_deposit + 15_000_000,
            min_amount=action_deposit + 10_000_000,
            caching_key=helpers.get_current_line_str(),
        )
        return_address = account_utils.register_key_account(cluster, proposer, f"{name}_return")
        anchor = governance_utils.get_default_anchor_data()
        action = cluster.g_governance.action.create_info(
            action_name=name,
            deposit_amt=action_deposit,
            anchor_url=anchor.url,
            anchor_data_hash=anchor.hash,
            deposit_return_stake_vkey_file=return_address.vkey_file,
        )
        proposal = cluster.g_transaction.send_tx(
            src_address=proposer.address,
            tx_name=f"{name}_propose",
            tx_files=clusterlib.TxFiles(
                proposal_files=[action.action_file], signing_key_files=[proposer.skey_file]
            ),
            deposit=action_deposit,
        )
        proposal_id = cluster.g_transaction.get_txid(tx_body_file=proposal.out_file)
        script_hash = cluster.g_transaction.get_policyid(script_file=CONTEXT_SCRIPT)
        drep = governance_utils.get_script_drep_reg_record(
            cluster_obj=cluster, name_template=f"{name}_drep", script_hash=script_hash
        )
        cert_redeemer = pl.Path(f"{name}_cert.cbor")
        cert_redeemer.write_bytes(cbor2.dumps(_constr(0, _constr(3), [])))
        retirement = cluster.g_governance.drep.gen_retirement_cert(
            cert_name=f"{name}_retire", deposit_amt=drep.deposit, drep_script_hash=script_hash
        )

        def _certify(label: str, certificate: pl.Path, amount: int) -> None:
            cluster.g_transaction.send_tx(
                src_address=sponsor.address,
                tx_name=f"{name}_{label}",
                tx_files=clusterlib.TxFiles(signing_key_files=signer_keys),
                complex_certs=[
                    clusterlib.ComplexCert(
                        certificate_file=certificate,
                        script_file=CONTEXT_SCRIPT,
                        execution_units=EXECUTION_UNITS,
                        redeemer_cbor_file=cert_redeemer,
                        collaterals=[collateral],
                    )
                ],
                deposit=amount,
                fee=FEE,
            )

        _certify("register", drep.registration_cert, drep.deposit)
        request.addfinalizer(functools.partial(_certify, "retire", retirement, -drep.deposit))
        reference = None
        if by_reference:
            account_utils.require_cli_flag("--vote-tx-in-reference", child=True)
            template = clusterlib.TxOut(
                address=ref_owner.address, amount=3_000_000, reference_script_file=CONTEXT_SCRIPT
            )
            minimum = cluster.g_transaction.calculate_min_req_utxo(txouts=[template]).value
            setup = cluster.g_transaction.send_tx(
                src_address=ref_owner.address,
                tx_name=f"{name}_reference",
                tx_files=clusterlib.TxFiles(signing_key_files=[ref_owner.skey_file]),
                txouts=[dataclasses.replace(template, amount=minimum)],
            )
            (reference,) = [
                u for u in cluster.g_query.get_utxo(tx_raw_output=setup) if u.reference_script
            ]

        vote = cluster.g_governance.vote.create_drep(
            vote_name=name,
            action_txid=proposal_id,
            action_ix=0,
            vote=clusterlib.Votes.YES,
            drep_script_hash=script_hash,
        )
        voter_data = _constr(1, _constr(1, bytes.fromhex(script_hash)))
        action_data = (bytes.fromhex(proposal_id), 0)
        yes = _constr(0, _constr(1))
        child_redeemer = pl.Path(f"{name}_vote.cbor")
        child_redeemer.write_bytes(
            cbor2.dumps(
                _constr(
                    0,
                    _constr(4),
                    [
                        _constr(5, voter_data, action_data, yes),
                        _constr(2, [_input_ref(reference)] if reference else []),
                    ],
                )
            )
        )
        sponsor_in = cluster.g_query.get_utxo_with_highest_amount(sponsor.address)
        voter_in = cluster.g_query.get_utxo_with_highest_amount(voter.address)
        output = cluster.g_sub_transaction.build_raw_tx_bare(
            out_file=f"{name}_child.body",
            txins=[voter_in],
            txouts=[clusterlib.TxOut(address=voter.address, amount=voter_in.amount)],
            script_votes=[
                clusterlib.ScriptVote(
                    vote_file=vote.vote_file,
                    script_file="" if reference else CONTEXT_SCRIPT,
                    reference_txin=reference,
                    reference_type=clusterlib.ScriptTypes.PLUTUS_V4 if reference else "",
                    redeemer_cbor_file=child_redeemer,
                    execution_units=EXECUTION_UNITS,
                )
            ],
        )
        child_file = cluster.g_sub_transaction.sign_tx(
            sub_tx_file=output.out_file,
            tx_name=f"{name}_child",
            signing_key_files=[voter.skey_file],
        )
        child = sub_tx_utils.SignedChild(
            output=output,
            signed_file=child_file,
            txid=cluster.g_sub_transaction.get_txid(signed_sub_tx_file=child_file),
        )

        def _votes() -> dict[str, str]:
            state = governance_utils.lookup_proposal(
                gov_state=cluster.g_query.get_gov_state(), action_txid=proposal_id, action_ix=0
            )
            assert state, f"Missing proposal {proposal_id}#0"
            return tp.cast("dict[str, str]", state["dRepVotes"])

        assert not _votes()
        unspent = [collateral, reference] if reference else [collateral]
        for variant, expected in (("absent", _constr(1)), ("present", yes)):
            parent, signed = _build_parent(
                cluster,
                f"{name}_{variant}",
                sponsor,
                sponsor_in,
                collateral_owner,
                collateral,
                [child],
                guard_script=CONTEXT_SCRIPT,
                guard_reference=reference,
                fee_lovelace=1_000_000,
                redeemer=_constr(
                    0,
                    _constr(7, 0, [_constr(6, voter_data, action_data, expected)]),
                    [_constr(5, voter_data, action_data, _constr(1))],
                ),
            )
            if variant == "absent":
                _check_rejected(
                    cluster,
                    parent,
                    signed,
                    [child],
                    [voter_in, sponsor_in, *unspent],
                    script_info="GuardingScript 0 (Just",
                )
                assert not _votes()
            else:
                _check_confirmed(
                    cluster, parent, signed, [child], spent=[voter_in], unspent=unspent
                )
                assert _votes() == {f"scriptHash-{script_hash}": "VoteYes"}

    @allure.link(helpers.get_vcs_link())
    @pytest.mark.testnets
    @pytest.mark.smoke
    @pytest.mark.dbsync
    @pytest.mark.parametrize("by_reference", (False, True), ids=("witness", "reference"))
    def test_child_script_withdrawal_and_certificate(
        self,
        cluster_plutus: clusterlib.ClusterLib,
        participants: list[clusterlib.AddressRecord],
        request: pytest.FixtureRequest,
        by_reference: bool,
    ):
        """Use separate V4 redeemers for withdrawal and deregistration in one child.

        Fund a script-backed account and have the child drain its balance
        and refund the registration deposit. The same script checks both
        purposes and its child index. Swapping the redeemers fails phase two
        locally without changing the account, inputs or collateral.
        """
        cluster = cluster_plutus
        name = common.get_test_id(cluster)
        owner, ref_owner, sponsor, _, collateral_owner, _ = participants
        collateral = cluster.g_query.get_utxo_with_highest_amount(collateral_owner.address)
        account = cluster.g_stake_address.gen_stake_addr(
            addr_name=f"{name}_account", stake_script_file=CONTEXT_SCRIPT
        )
        deposit = cluster.g_query.get_address_deposit()
        registration = cluster.g_stake_address.gen_stake_addr_registration_cert(
            addr_name=f"{name}_register", stake_script_file=CONTEXT_SCRIPT, deposit_amt=deposit
        )
        deregistration = cluster.g_stake_address.gen_stake_addr_deregistration_cert(
            addr_name=f"{name}_deregister", stake_script_file=CONTEXT_SCRIPT, deposit_amt=deposit
        )
        reference = None
        if by_reference:
            for flag in ("--certificate-tx-in-reference", "--withdrawal-tx-in-reference"):
                account_utils.require_cli_flag(flag, child=True)
            template = clusterlib.TxOut(
                address=ref_owner.address, amount=3_000_000, reference_script_file=CONTEXT_SCRIPT
            )
            minimum = cluster.g_transaction.calculate_min_req_utxo(txouts=[template]).value
            setup = cluster.g_transaction.send_tx(
                src_address=ref_owner.address,
                tx_name=f"{name}_reference",
                tx_files=clusterlib.TxFiles(signing_key_files=[ref_owner.skey_file]),
                txouts=[dataclasses.replace(template, amount=minimum)],
            )
            (reference,) = [
                u for u in cluster.g_query.get_utxo(tx_raw_output=setup) if u.reference_script
            ]

        def _redeemer(label: str, purpose: int, *, child: bool) -> pl.Path:
            index = _constr(0, 0) if child else _constr(1)
            local = [_constr(0, index)]
            if child:
                local.append(_constr(2, [_input_ref(reference)] if reference else []))
            path = pl.Path(f"{name}_{label}.cbor")
            path.write_bytes(cbor2.dumps(_constr(0, _constr(purpose), local)))
            return path

        parent_cert = _redeemer("parent_cert", 3, child=False)
        parent_withdrawal = _redeemer("parent_withdraw", 2, child=False)
        payer_keys = [sponsor.skey_file, collateral_owner.skey_file]
        cluster.g_transaction.send_tx(
            src_address=sponsor.address,
            tx_name=f"{name}_register",
            tx_files=clusterlib.TxFiles(signing_key_files=payer_keys),
            complex_certs=[
                clusterlib.ComplexCert(
                    certificate_file=registration,
                    script_file=CONTEXT_SCRIPT,
                    collaterals=[collateral],
                    redeemer_cbor_file=parent_cert,
                    execution_units=EXECUTION_UNITS,
                )
            ],
            deposit=deposit,
            fee=FEE,
        )

        def _cleanup() -> None:
            info = cluster.g_query.get_stake_addr_info(account)
            if not info:
                return
            withdrawals = []
            if info.reward_account_balance:
                withdrawals = [
                    clusterlib.ScriptWithdrawal(
                        txout=clusterlib.TxOut(address=account, amount=info.reward_account_balance),
                        script_file=CONTEXT_SCRIPT,
                        collaterals=[collateral],
                        redeemer_cbor_file=parent_withdrawal,
                        execution_units=EXECUTION_UNITS,
                    )
                ]
            cluster.g_transaction.send_tx(
                src_address=sponsor.address,
                tx_name=f"{name}_cleanup",
                tx_files=clusterlib.TxFiles(signing_key_files=payer_keys),
                complex_certs=[
                    clusterlib.ComplexCert(
                        certificate_file=deregistration,
                        script_file=CONTEXT_SCRIPT,
                        collaterals=[collateral],
                        redeemer_cbor_file=parent_cert,
                        execution_units=EXECUTION_UNITS,
                    )
                ],
                script_withdrawals=withdrawals,
                deposit=-deposit,
                fee=FEE,
            )

        request.addfinalizer(_cleanup)
        balance = 400_000
        account_utils.deposit_to_account(
            cluster, sponsor, name=f"{name}_balance", address=account, amount=balance
        )
        before = cluster.g_query.get_stake_addr_info(account)
        assert before.reward_account_balance == balance
        owner_in = cluster.g_query.get_utxo_with_highest_amount(owner.address)
        sponsor_in = cluster.g_query.get_utxo_with_highest_amount(sponsor.address)
        cert_redeemer = _redeemer("child_cert", 3, child=True)
        withdrawal_redeemer = _redeemer("child_withdraw", 2, child=True)

        for variant, cert_data, withdrawal_data in (
            ("swapped", withdrawal_redeemer, cert_redeemer),
            ("authorized", cert_redeemer, withdrawal_redeemer),
        ):
            cert = clusterlib.ComplexCert(
                certificate_file=deregistration,
                script_file="" if reference else CONTEXT_SCRIPT,
                reference_txin=reference,
                reference_type=clusterlib.ScriptTypes.PLUTUS_V4 if reference else "",
                execution_units=EXECUTION_UNITS,
                redeemer_cbor_file=cert_data,
            )
            withdrawal = clusterlib.ScriptWithdrawal(
                txout=clusterlib.TxOut(address=account, amount=balance),
                script_file=cert.script_file,
                reference_txin=cert.reference_txin,
                reference_type=cert.reference_type,
                execution_units=EXECUTION_UNITS,
                redeemer_cbor_file=withdrawal_data,
            )
            child_out = cluster.g_sub_transaction.build_raw_tx_bare(
                out_file=f"{name}_{variant}_child.body",
                txins=[owner_in],
                txouts=[
                    clusterlib.TxOut(
                        address=owner.address, amount=owner_in.amount + deposit + balance
                    )
                ],
                complex_certs=[cert],
                script_withdrawals=[withdrawal],
            )
            child_signed = cluster.g_sub_transaction.sign_tx(
                sub_tx_file=child_out.out_file,
                tx_name=f"{name}_{variant}_child",
                signing_key_files=[owner.skey_file],
            )
            child = sub_tx_utils.SignedChild(
                output=child_out,
                signed_file=child_signed,
                txid=cluster.g_sub_transaction.get_txid(signed_sub_tx_file=child_signed),
            )
            parent, signed = sub_tx_utils.build_parent(
                cluster=cluster,
                name=f"{name}_{variant}_parent",
                sponsor=sponsor,
                txins=[sponsor_in],
                txouts=[clusterlib.TxOut(address=sponsor.address, amount=sponsor_in.amount - FEE)],
                children=[child],
                fee_lovelace=FEE,
                collateral_inputs=[collateral],
                signing_keys=payer_keys,
            )
            unspent = [collateral, reference] if reference else [collateral]
            if variant == "swapped":
                account_utils.reject_payment(
                    cluster,
                    parent,
                    signed,
                    errors=("ValidationTagMismatch",),
                    accounts=(account,),
                    children=(child,),
                )
                assert cluster.g_query.get_stake_addr_info(account) == before
                assert sorted(cluster.g_query.get_utxo(utxo=unspent)) == sorted(unspent)
            else:
                _check_confirmed(
                    cluster, parent, signed, [child], spent=[owner_in], unspent=unspent
                )
                assert not cluster.g_query.get_stake_addr_info(account)
