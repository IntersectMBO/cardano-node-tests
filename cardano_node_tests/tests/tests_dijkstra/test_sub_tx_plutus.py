"""Plutus execution and sponsorship in independently signed children."""

import dataclasses
import datetime
import functools
import json
import pathlib as pl

import allure
import cbor2
import pytest
import pytest_subtests
from cardano_clusterlib import clusterlib

from cardano_node_tests.cluster_management import cluster_management
from cardano_node_tests.cluster_management import resources_management
from cardano_node_tests.tests import addrs_common
from cardano_node_tests.tests import common
from cardano_node_tests.tests import markers
from cardano_node_tests.tests import plutus_common
from cardano_node_tests.tests.tests_dijkstra import account_utils
from cardano_node_tests.tests.tests_dijkstra import sub_tx_utils
from cardano_node_tests.utils import cluster_nodes
from cardano_node_tests.utils import clusterlib_utils
from cardano_node_tests.utils import dbsync_utils
from cardano_node_tests.utils import governance_utils
from cardano_node_tests.utils import helpers
from cardano_node_tests.utils import node_consistency


@pytest.fixture
def cluster_plutus(
    cluster_manager: cluster_management.ClusterManager,
) -> clusterlib.ClusterLib:
    """Protect script execution parameters and require child construction support."""
    if not clusterlib_utils.cli_has("dijkstra sub-transaction"):
        pytest.skip("The CLI does not support sub-transactions")
    return cluster_manager.get(use_resources=[cluster_management.Resources.PLUTUS])


@pytest.fixture
def payment_addrs(
    cluster_manager: cluster_management.ClusterManager,
    cluster_plutus: clusterlib.ClusterLib,
) -> list[clusterlib.AddressRecord]:
    """Cache user, sponsor, collateral owner, and recipient with modest funding."""
    return addrs_common.get_payment_addrs(
        name_template=common.get_test_id(cluster_plutus),
        cluster_manager=cluster_manager,
        cluster_obj=cluster_plutus,
        num=4,
        fund_idx=[0, 1, 2],
        amount=5_000_000,
        min_amount=4_000_000,
        caching_key=helpers.get_current_line_str(),
    )


@pytest.fixture
def cluster_collateral(
    cluster_manager: cluster_management.ClusterManager,
) -> tuple[clusterlib.ClusterLib, list[str]]:
    """Reserve stable Plutus parameters and an active pool for block inclusion."""
    submit_cmd = common.require_test_app("cardano-n2n-submit")
    pools = cluster_management.Resources.ALL_POOLS
    cluster = cluster_manager.get(
        lock_resources=[cluster_management.Resources.TREASURY],
        use_resources=[
            cluster_management.Resources.PLUTUS,
            resources_management.OneOf(resources=pools),
        ],
    )
    pool = cluster_manager.get_used_resources(from_set=pools)[0]
    ports = cluster_nodes.get_cluster_type().cluster_scripts.get_instance_ports(
        instance_num=cluster_manager.cluster_instance_num
    )
    port = ports.node_ports[int(pool.removeprefix("node-pool"))].node
    return cluster, [*submit_cmd, "--peer", f"127.0.0.1:{port}"]


class TestSubTransactionSponsorship:
    """Check fee and collateral sponsorship for child-only Plutus execution."""

    @allure.link(helpers.get_vcs_link())
    @markers.SKIPIF_PLUTUSV4_UNUSABLE
    @pytest.mark.plutus
    @pytest.mark.testnets
    @pytest.mark.smoke
    @pytest.mark.dbsync
    @pytest.mark.parametrize("script_fails", (False, True), ids=("passing", "failing"))
    def test_script_sponsorship(
        self,
        cluster_plutus: clusterlib.ClusterLib,
        payment_addrs: list[clusterlib.AddressRecord],
        subtests: pytest_subtests.SubTests,
        script_fails: bool,
    ):
        """Sponsor a child contract action without parent redeemers or user collateral.

        Lock a user-funded output at a V4 script, then independently sign its
        child spend. Reject missing and insufficient sponsor collateral without
        changing owned state. Settle a passing action with collateral untouched,
        or reject a failing action without ordinary or collateral effects.
        Dijkstra tooling currently cannot submit a phase-2-invalid declaration.
        """
        cluster = cluster_plutus
        temp_template = common.get_test_id(cluster)
        user, sponsor, collateral_owner, recipient = payment_addrs
        script_file = (
            plutus_common.ALWAYS_FAILS_PLUTUS_V4
            if script_fails
            else plutus_common.ALWAYS_SUCCEEDS_PLUTUS_V4
        )
        script_address = cluster.g_address.gen_payment_addr(
            addr_name=f"{temp_template}_script", payment_script_file=script_file
        )
        fee_lovelace = 500_000
        action_lovelace = 2_000_000
        collateral_lovelace = 1_000_000

        # Lock only the user's action value; the sponsor owns all fee/collateral inputs.
        funding = cluster.g_transaction.send_tx(
            src_address=user.address,
            tx_name=f"{temp_template}_lock",
            txouts=[
                clusterlib.TxOut(
                    address=script_address,
                    amount=action_lovelace,
                    inline_datum_value="42",
                )
            ],
            tx_files=clusterlib.TxFiles(signing_key_files=[user.skey_file]),
        )
        script_inputs = clusterlib.filter_utxos(
            cluster.g_query.get_utxo(tx_raw_output=funding), address=script_address
        )
        assert len(script_inputs) == 1
        sponsor_inputs = cluster.g_query.get_utxo(address=sponsor.address)
        collateral_inputs = cluster.g_query.get_utxo(address=collateral_owner.address)
        sponsor_lovelace = clusterlib.calculate_utxos_balance(sponsor_inputs)
        collateral_balance_lovelace = clusterlib.calculate_utxos_balance(collateral_inputs)

        # The child contains the only execution and no collateral fields.
        child = cluster.g_sub_transaction.build_raw_tx_bare(
            out_file=f"{temp_template}_child.body",
            txouts=[clusterlib.TxOut(address=recipient.address, amount=action_lovelace)],
            script_txins=[
                clusterlib.ScriptTxIn(
                    txins=script_inputs,
                    script_file=script_file,
                    inline_datum_present=True,
                    redeemer_value="0",
                    execution_units=(1_000_000, 10_000),
                )
            ],
        )
        child_signed = cluster.g_sub_transaction.sign_tx(
            sub_tx_file=child.out_file,
            tx_name=f"{temp_template}_child",
            signing_key_files=[user.skey_file],
        )
        child_bytes = child_signed.read_bytes()
        child_id = cluster.g_sub_transaction.get_txid(signed_sub_tx_file=child_signed)
        addresses = [a.address for a in payment_addrs]
        state_before = cluster.g_query.get_utxo(address=addresses)

        # Explicit parent outputs prevent balancing from hiding intentional invalidity.
        for name, total_lovelace in (
            ("missing", 0),
            ("insufficient", 1),
            ("valid", collateral_lovelace),
        ):
            output = cluster.g_transaction.build_raw_tx(
                src_address=sponsor.address,
                tx_name=f"{temp_template}_{name}_parent",
                txins=sponsor_inputs,
                txouts=[
                    clusterlib.TxOut(
                        address=sponsor.address, amount=sponsor_lovelace - fee_lovelace
                    )
                ],
                fee=fee_lovelace,
                collateral_txins=collateral_inputs if total_lovelace else [],
                total_collateral_amount=total_lovelace or None,
                return_collateral_txouts=[
                    clusterlib.TxOut(
                        address=collateral_owner.address,
                        amount=collateral_balance_lovelace - total_lovelace,
                    )
                ]
                if total_lovelace
                else [],
                sub_transaction_files=[child_signed],
            )
            signed = cluster.g_transaction.sign_tx(
                tx_body_file=output.out_file,
                signing_key_files=[sponsor.skey_file, collateral_owner.skey_file],
                tx_name=f"{temp_template}_{name}_parent",
            )
            assert json.loads(child_bytes)["cborHex"] in json.loads(signed.read_text())["cborHex"]

            if name != "valid":
                with subtests.test(collateral=name):
                    with pytest.raises(clusterlib.CLIError) as excinfo:
                        cluster.g_transaction.submit_tx_bare(tx_file=signed)
                    exc_value = str(excinfo.value)
                    with common.allow_unstable_error_messages():
                        assert (
                            "NoCollateralInputs" in exc_value
                            or "InsufficientCollateral" in exc_value
                        ), exc_value

                assert cluster.g_query.get_utxo(address=addresses) == state_before
                assert cluster.g_query.get_utxo(utxo=script_inputs) == script_inputs
                assert not cluster.g_query.get_utxo(txin=f"{child_id}#0")
                assert not cluster.g_query.get_utxo(tx_raw_output=output)
                continue

            if script_fails:
                # Local submission protects the sponsor from an unexpectedly failing action.
                with pytest.raises(clusterlib.CLIError) as excinfo:
                    cluster.g_transaction.submit_tx_bare(tx_file=signed)
                exc_value = str(excinfo.value)
                with common.allow_unstable_error_messages():
                    assert "ValidationTagMismatch" in exc_value, exc_value
                    assert "The PlutusV4 script failed" in exc_value, exc_value

                assert cluster.g_query.get_utxo(address=addresses) == state_before
                assert cluster.g_query.get_utxo(utxo=script_inputs) == script_inputs
                assert not cluster.g_query.get_utxo(txin=f"{child_id}#0")
                assert not cluster.g_query.get_utxo(tx_raw_output=output)
            else:
                # Only the sponsor pays the fee; successful execution leaves collateral alone.
                cluster.g_transaction.submit_tx(tx_file=signed, txins=sponsor_inputs)
                assert not cluster.g_query.get_utxo(utxo=[*script_inputs, *sponsor_inputs])
                assert cluster.g_query.get_utxo(utxo=collateral_inputs) == collateral_inputs
                assert [
                    (u.address, u.amount) for u in cluster.g_query.get_utxo(txin=f"{child_id}#0")
                ] == [(recipient.address, action_lovelace)]
                assert [
                    (u.address, u.amount) for u in cluster.g_query.get_utxo(tx_raw_output=output)
                ] == [(sponsor.address, sponsor_lovelace - fee_lovelace)]
                node_consistency.check_tx_on_all_nodes(cluster_obj=cluster, tx_raw_output=output)
                dbsync_utils.check_tx(cluster_obj=cluster, tx_raw_output=output)

        assert child_signed.read_bytes() == child_bytes

    @allure.link(helpers.get_vcs_link())
    @markers.SKIPIF_ON_TESTNET
    @markers.SKIPIF_PLUTUSV4_UNUSABLE
    @pytest.mark.usefixtures("require_sub_cli", "require_direct_deposit")
    @pytest.mark.plutus
    @pytest.mark.dbsync
    @pytest.mark.parametrize("failing_first", (True, False), ids=("first", "last"))
    def test_child_failure_returns_sponsor_collateral(
        self,
        cluster_collateral: tuple[clusterlib.ClusterLib, list[str]],
        cluster_manager: cluster_management.ClusterManager,
        request: pytest.FixtureRequest,
        failing_first: bool,
    ):
        """Return excess sponsor collateral when a child fails in an included batch.

        Prepare a passing child that credits a registered account and a failing
        sibling. Try each child order with a certificate, information action
        and donation in the parent. Verify local rejection, then submit to a
        block producer and check its collateral and ordinary state effects.
        The donation accumulator is not exposed by the node query.
        """
        cluster, submit_cmd = cluster_collateral
        peer_timeout_sec = 120
        epoch_start_sec = 5
        # Allow the peer exchange and block inclusion before the treasury can change.
        epoch_stop_sec = common.get_epoch_stop_sec_buffer(cluster_obj=cluster) - peer_timeout_sec
        if cluster.epoch_length_sec + epoch_stop_sec <= epoch_start_sec:
            pytest.skip("The epoch is too short for peer submission with a treasury declaration")

        name = common.get_test_id(cluster)
        first, second, collateral_owner = addrs_common.get_payment_addrs(
            name_template=name,
            cluster_manager=cluster_manager,
            cluster_obj=cluster,
            num=3,
            amount=15_000_000,
            min_amount=10_000_000,
            caching_key=helpers.get_current_line_str(),
        )
        action_deposit = cluster.g_query.get_gov_action_deposit()
        sponsor = addrs_common.get_payment_addr(
            name_template=f"{name}_sponsor",
            cluster_manager=cluster_manager,
            cluster_obj=cluster,
            amount=action_deposit + 15_000_000,
            min_amount=action_deposit + 10_000_000,
            caching_key=helpers.get_current_line_str(),
        )
        account = account_utils.register_key_account(cluster, sponsor, f"{name}_account")
        deposit = cluster.g_query.get_address_deposit()
        request.addfinalizer(
            functools.partial(
                clusterlib_utils.deregister_stake_address,
                cluster_obj=cluster,
                pool_user=clusterlib.PoolUser(payment=sponsor, stake=account),
                name_template=f"{name}_cleanup",
                deposit_amt=deposit,
            )
        )
        pending = cluster.g_stake_address.gen_stake_addr_and_keys(name=f"{name}_pending")
        registration = cluster.g_stake_address.gen_stake_addr_registration_cert(
            addr_name=f"{name}_register", stake_vkey_file=pending.vkey_file, deposit_amt=deposit
        )
        anchor = governance_utils.get_default_anchor_data()
        proposal = cluster.g_governance.action.create_info(
            action_name=name,
            deposit_amt=action_deposit,
            anchor_url=anchor.url,
            anchor_data_hash=anchor.hash,
            deposit_return_stake_vkey_file=account.vkey_file,
        )
        redeemer = plutus_common.REDEEMER_42_CBOR
        scripts = (plutus_common.ALWAYS_SUCCEEDS_PLUTUS_V4, plutus_common.ALWAYS_FAILS_PLUTUS_V4)

        # Both child actions have original script and independently signed payment inputs.
        addresses = [
            cluster.g_address.gen_payment_addr(
                addr_name=f"{name}_script_{ix}", payment_script_file=script
            )
            for ix, script in enumerate(scripts)
        ]
        funding = cluster.g_transaction.send_tx(
            src_address=first.address,
            tx_name=f"{name}_lock",
            tx_files=clusterlib.TxFiles(signing_key_files=[first.skey_file]),
            txouts=[
                clusterlib.TxOut(address=address, amount=2_000_000, inline_datum_value="42")
                for address in addresses
            ],
        )
        locked = cluster.g_query.get_utxo(tx_raw_output=funding, coins=[clusterlib.DEFAULT_COIN])
        script_inputs = [next(u for u in locked if u.address == address) for address in addresses]
        child_payers = (first, second)
        child_inputs = [
            cluster.g_query.get_utxo_with_highest_amount(a.address) for a in child_payers
        ]
        children = [
            account_utils.build_child_payment(
                cluster,
                name=f"{name}_child_{ix}",
                payer=payer,
                txin=txin,
                deposits={account.address: 100_000} if ix == 0 else None,
                script_spend=clusterlib.ScriptTxIn(
                    txins=[script_in],
                    script_file=script,
                    inline_datum_present=True,
                    redeemer_cbor_file=redeemer,
                    execution_units=(1_000_000, 10_000),
                ),
            )
            for ix, (payer, txin, script_in, script) in enumerate(
                zip(child_payers, child_inputs, script_inputs, scripts, strict=True)
            )
        ]
        if failing_first:
            children.reverse()

        fee = 500_000
        sponsor_input = cluster.g_query.get_utxo_with_highest_amount(sponsor.address)
        collateral = cluster.g_query.get_utxo_with_highest_amount(collateral_owner.address)
        collateral_percent = cluster.g_query.get_protocol_params()["collateralPercentage"]
        charged = (fee * collateral_percent + 99) // 100
        returned = collateral.amount - charged
        donation = 1_000
        clusterlib_utils.wait_for_epoch_interval(
            cluster_obj=cluster, start=epoch_start_sec, stop=epoch_stop_sec
        )
        treasury = cluster.g_query.get_treasury()
        output = cluster.g_transaction.build_raw_tx(
            src_address=sponsor.address,
            tx_name=f"{name}_parent",
            txins=[sponsor_input],
            txouts=[
                clusterlib.TxOut(
                    address=sponsor.address,
                    amount=sponsor_input.amount - fee - deposit - action_deposit - donation,
                )
            ],
            tx_files=clusterlib.TxFiles(
                certificate_files=[registration], proposal_files=[proposal.action_file]
            ),
            fee=fee,
            treasury_donation=donation,
            current_treasury_value=treasury,
            collateral_txins=[collateral],
            total_collateral_amount=charged,
            return_collateral_txouts=[
                clusterlib.TxOut(address=collateral_owner.address, amount=returned)
            ],
            sub_transaction_files=[child.signed_file for child in children],
        )
        signed = cluster.g_transaction.sign_tx(
            tx_body_file=output.out_file,
            tx_name=f"{name}_signed",
            signing_key_files=[sponsor.skey_file, collateral_owner.skey_file, pending.skey_file],
        )

        # Local submission rejects the script failure without applying even the collateral.
        account_utils.reject_payment(
            cluster,
            output,
            signed,
            errors=("ValidationTagMismatch",),
            accounts=(account.address, pending.address),
            children=tuple(children),
        )
        txid = cluster.g_transaction.get_txid(tx_file=signed)
        assert not cluster.g_query.get_utxo(txin=f"{txid}#{output.txouts_count}")

        # A pool can include the failing batch. Require confirmation of its exact return.
        response = json.loads(
            helpers.run_command(
                [
                    *submit_cmd,
                    "--timeout-secs",
                    str(peer_timeout_sec),
                    "--network-magic",
                    str(cluster.network_magic),
                    "--tx-file",
                    signed,
                ]
            )
        )
        assert response == {"tx_id": txid, "status": "acknowledged"}, response
        clusterlib_utils.check_txins_spent(cluster_obj=cluster, txins=[collateral])
        assert [
            (u.address, u.amount, u.coin)
            for u in cluster.g_query.get_utxo(txin=f"{txid}#{output.txouts_count}")
        ] == [(collateral_owner.address, returned, clusterlib.DEFAULT_COIN)]

        ordinary_inputs = [sponsor_input, *child_inputs, *script_inputs]
        assert sorted(cluster.g_query.get_utxo(utxo=ordinary_inputs)) == sorted(ordinary_inputs)
        assert not cluster.g_query.get_utxo(txin=[f"{txid}#0", *(f"{c.txid}#0" for c in children)])
        assert account_utils.balance(cluster, account.address) == 0
        assert not cluster.g_query.get_stake_addr_info(pending.address)
        assert not governance_utils.lookup_proposal(
            gov_state=cluster.g_query.get_gov_state(), action_txid=txid, action_ix=0
        )
        if db_tx := dbsync_utils.get_tx(cluster_obj=cluster, tx_raw_output=output):
            assert db_tx.fee == charged


class TestSubTransactionPhaseOne:
    """Check observable phase-one rejection around child Plutus execution."""

    @allure.link(helpers.get_vcs_link())
    @markers.SKIPIF_ON_TESTNET
    @markers.SKIPIF_PLUTUSV4_UNUSABLE
    @pytest.mark.plutus
    @pytest.mark.smoke
    @pytest.mark.dbsync
    @pytest.mark.parametrize("spender_level", ("parent", "child"))
    def test_script_validity_forecast_horizon(
        self,
        cluster_plutus: clusterlib.ClusterLib,
        payment_addrs: list[clusterlib.AddressRecord],
        spender_level: str,
    ):
        """Reject a script context with a live interval extending past the available forecast.

        Put the distant end slot in the executing component. The current slot
        is inside the declared interval, but Plutus time translation cannot
        build its context. Confirm an otherwise identical open-ended control
        and check that the rejected attempt made no ordinary or collateral changes.
        """
        common.skip_unless_local_fast()
        cluster = cluster_plutus
        name = common.get_test_id(cluster)
        user, sponsor, collateral_owner, recipient = payment_addrs
        script = plutus_common.ALWAYS_SUCCEEDS_PLUTUS_V4
        address = cluster.g_address.gen_payment_addr(
            addr_name=f"{name}_script", payment_script_file=script
        )
        setup = cluster.g_transaction.send_tx(
            src_address=user.address,
            tx_name=f"{name}_lock",
            tx_files=clusterlib.TxFiles(signing_key_files=[user.skey_file]),
            txouts=[clusterlib.TxOut(address=address, amount=1_500_000, inline_datum_value="42")],
        )
        (locked,) = clusterlib.filter_utxos(
            cluster.g_query.get_utxo(tx_raw_output=setup), address=address
        )
        user_in, sponsor_in, collateral = [
            cluster.g_query.get_utxo_with_highest_amount(a.address)
            for a in (user, sponsor, collateral_owner)
        ]
        future_seconds = 24 * 60 * 60
        future_time = datetime.datetime.now(tz=datetime.UTC) + datetime.timedelta(
            seconds=future_seconds
        )
        try:
            cluster.g_query.get_slot_number(future_time)
        except clusterlib.CLIError as exc:
            if "PastHorizon" not in str(exc):
                raise
        else:
            pytest.skip("The node can already translate a timestamp a day ahead")
        distant_slot = cluster.g_query.get_slot_no() + int(future_seconds / cluster.slot_length)
        spend = clusterlib.ScriptTxIn(
            txins=[locked],
            script_file=script,
            inline_datum_present=True,
            redeemer_value="0",
            execution_units=(1_000_000, 10_000),
        )
        in_child = spender_level == "child"
        unlocked = clusterlib.TxOut(address=recipient.address, amount=locked.amount)
        for variant, end in (("beyond_forecast", distant_slot), ("open_ended", None)):
            child_out = cluster.g_sub_transaction.build_raw_tx_bare(
                out_file=f"{name}_{variant}_child.body",
                txins=[user_in],
                txouts=[clusterlib.TxOut(address=user.address, amount=user_in.amount)]
                + ([unlocked] if in_child else []),
                script_txins=[spend] if in_child else [],
                invalid_hereafter=end if in_child else None,
            )
            child_file = cluster.g_sub_transaction.sign_tx(
                sub_tx_file=child_out.out_file,
                tx_name=f"{name}_{variant}_child",
                signing_key_files=[user.skey_file],
            )
            child = sub_tx_utils.SignedChild(
                output=child_out,
                signed_file=child_file,
                txid=cluster.g_sub_transaction.get_txid(signed_sub_tx_file=child_file),
            )
            parent = cluster.g_transaction.build_raw_tx(
                src_address=sponsor.address,
                tx_name=f"{name}_{variant}_parent",
                txins=[sponsor_in],
                txouts=[
                    clusterlib.TxOut(address=sponsor.address, amount=sponsor_in.amount - 500_000)
                ]
                + ([] if in_child else [unlocked]),
                script_txins=[] if in_child else [spend],
                collateral_txins=[collateral],
                invalid_hereafter=None if in_child else end,
                sub_transaction_files=[child.signed_file],
                fee=500_000,
            )
            signed = cluster.g_transaction.sign_tx(
                tx_body_file=parent.out_file,
                tx_name=f"{name}_{variant}_parent",
                signing_key_files=[sponsor.skey_file, collateral_owner.skey_file],
            )
            if end is not None:
                account_utils.reject_payment(
                    cluster,
                    parent,
                    signed,
                    errors=("TimeTranslationPastHorizon",),
                    accounts=(),
                    children=(child,),
                )
            else:
                account_utils.submit_payment(cluster, parent, signed, children=(child,))
                node_consistency.check_tx_on_all_nodes(cluster_obj=cluster, tx_raw_output=parent)
                if db_tx := dbsync_utils.get_tx(cluster_obj=cluster, tx_raw_output=parent):
                    assert db_tx.fee == parent.fee

    @allure.link(helpers.get_vcs_link())
    @markers.SKIPIF_PLUTUSV4_UNUSABLE
    @pytest.mark.plutus
    @pytest.mark.testnets
    @pytest.mark.smoke
    def test_phase_one_with_child_script(
        self,
        cluster_plutus: clusterlib.ClusterLib,
        payment_addrs: list[clusterlib.AddressRecord],
        subtests: pytest_subtests.SubTests,
    ):
        """Reject missing authorization around a child that would fail evaluation.

        Place an unauthorized payment before/after the script child, then omit
        parent authorization instead. Check the intended phase-one error and
        unchanged script, payment, fee and collateral inputs. With authorization
        repaired the control reaches a real V4 evaluation failure. This does
        not prove evaluator invocation order without supported node telemetry.
        """
        cluster = cluster_plutus
        temp_template = common.get_test_id(cluster)
        user, sponsor, collateral, recipient = payment_addrs
        script_file = plutus_common.ALWAYS_FAILS_PLUTUS_V4
        script_address = cluster.g_address.gen_payment_addr(
            addr_name=f"{temp_template}_script", payment_script_file=script_file
        )

        # The script is known to fail if evaluation is reached.
        funding = cluster.g_transaction.send_tx(
            src_address=user.address,
            tx_name=f"{temp_template}_lock",
            txouts=[
                clusterlib.TxOut(address=script_address, amount=2_000_000, inline_datum_value="42")
            ],
            tx_files=clusterlib.TxFiles(signing_key_files=[user.skey_file]),
        )
        script_inputs = clusterlib.filter_utxos(
            cluster.g_query.get_utxo(tx_raw_output=funding), address=script_address
        )
        script_output = cluster.g_sub_transaction.build_raw_tx_bare(
            out_file=f"{temp_template}_script_child.body",
            txouts=[clusterlib.TxOut(address=recipient.address, amount=2_000_000)],
            script_txins=[
                clusterlib.ScriptTxIn(
                    txins=script_inputs,
                    script_file=script_file,
                    inline_datum_present=True,
                    redeemer_value="0",
                    execution_units=(1_000_000, 10_000),
                )
            ],
        )
        script_signed = cluster.g_sub_transaction.sign_tx(
            sub_tx_file=script_output.out_file, tx_name=f"{temp_template}_script_child"
        )
        script_id = cluster.g_sub_transaction.get_txid(signed_sub_tx_file=script_signed)
        user_inputs = cluster.g_query.get_utxo(address=user.address)
        sponsor_inputs = cluster.g_query.get_utxo(address=sponsor.address)
        collateral_inputs = cluster.g_query.get_utxo(address=collateral.address)
        sponsor_lovelace = clusterlib.calculate_utxos_balance(sponsor_inputs)
        missing_child = sub_tx_utils.build_child(
            cluster=cluster,
            name=f"{temp_template}_missing_child",
            txins=user_inputs,
            txouts=[
                clusterlib.TxOut(
                    address=user.address, amount=clusterlib.calculate_utxos_balance(user_inputs)
                )
            ],
            signing_keys=[],
        )
        before = cluster.g_query.get_utxo(address=[a.address for a in payment_addrs])

        for failure in ("first_child", "last_child", "parent", "evaluation_control"):
            children = [script_signed]
            if failure in ("first_child", "last_child"):
                children.append(missing_child.signed_file)
                if failure == "first_child":
                    children.reverse()

            output = cluster.g_transaction.build_raw_tx(
                src_address=sponsor.address,
                tx_name=f"{temp_template}_{failure}",
                txins=sponsor_inputs,
                txouts=[
                    clusterlib.TxOut(address=sponsor.address, amount=sponsor_lovelace - 500_000)
                ],
                collateral_txins=collateral_inputs,
                sub_transaction_files=children,
                fee=500_000,
            )
            signed = cluster.g_transaction.sign_tx(
                tx_body_file=output.out_file,
                tx_name=f"{temp_template}_{failure}",
                signing_key_files=[collateral.skey_file]
                if failure == "parent"
                else [sponsor.skey_file, collateral.skey_file],
            )
            expected = (
                "ValidationTagMismatch"
                if failure == "evaluation_control"
                else "MissingVKeyWitnessesUTXOW"
            )
            with subtests.test(failure=failure):
                with pytest.raises(clusterlib.CLIError) as excinfo:
                    cluster.g_transaction.submit_tx_bare(tx_file=signed)
                exc_value = str(excinfo.value)
                with common.allow_unstable_error_messages():
                    assert expected in exc_value, exc_value
                    if failure == "evaluation_control":
                        assert "The PlutusV4 script failed" in exc_value, exc_value

            assert cluster.g_query.get_utxo(address=[a.address for a in payment_addrs]) == before
            assert cluster.g_query.get_utxo(utxo=script_inputs) == script_inputs
            assert not cluster.g_query.get_utxo(tx_raw_output=output)
            assert not cluster.g_query.get_utxo(txin=[f"{script_id}#0", f"{missing_child.txid}#0"])

    @allure.link(helpers.get_vcs_link())
    @markers.SKIPIF_PLUTUSV4_UNUSABLE
    @pytest.mark.plutus
    @pytest.mark.testnets
    @pytest.mark.smoke
    @pytest.mark.dbsync
    def test_child_payload_faults_are_atomic(
        self,
        cluster_plutus: clusterlib.ClusterLib,
        payment_addrs: list[clusterlib.AddressRecord],
        request: pytest.FixtureRequest,
        subtests: pytest_subtests.SubTests,
    ):
        """Do not apply a sibling registration when a child's payload fails phase one.

        Prepare a passing script child with its own redeemer, integrity hash and
        metadata. Change one payload relationship at a time before signing.
        Assert the specific rejection and unchanged registration, ordinary inputs
        and collateral. A fully consistent child and the original sibling settle.
        """
        cluster = cluster_plutus
        name = common.get_test_id(cluster)
        user, sponsor, collateral_owner, recipient = payment_addrs
        script = plutus_common.ALWAYS_SUCCEEDS_PLUTUS_V4
        address = cluster.g_address.gen_payment_addr(
            addr_name=f"{name}_script", payment_script_file=script
        )
        setup = cluster.g_transaction.send_tx(
            src_address=user.address,
            tx_name=f"{name}_fund",
            tx_files=clusterlib.TxFiles(signing_key_files=[user.skey_file]),
            txouts=[clusterlib.TxOut(address=address, amount=1_500_000, inline_datum_value="42")],
        )
        script_inputs = clusterlib.filter_utxos(
            cluster.g_query.get_utxo(tx_raw_output=setup), address=address
        )
        (locked,) = script_inputs
        user_in, sponsor_in, collateral = [
            cluster.g_query.get_utxo_with_highest_amount(a.address)
            for a in (user, sponsor, collateral_owner)
        ]
        deposit = cluster.g_query.get_address_deposit()
        stake = cluster.g_stake_address.gen_stake_addr_and_keys(name=f"{name}_stake")
        cert = cluster.g_stake_address.gen_stake_addr_registration_cert(
            addr_name=f"{name}_register", stake_vkey_file=stake.vkey_file, deposit_amt=deposit
        )
        request.addfinalizer(
            functools.partial(
                clusterlib_utils.deregister_stake_address,
                cluster_obj=cluster,
                pool_user=clusterlib.PoolUser(payment=sponsor, stake=stake),
                name_template=f"{name}_cleanup",
                deposit_amt=deposit,
            )
        )
        registration = sub_tx_utils.build_child(
            cluster=cluster,
            name=f"{name}_registration",
            txins=[user_in],
            txouts=[clusterlib.TxOut(address=user.address, amount=user_in.amount - deposit)],
            signing_keys=[user.skey_file, stake.skey_file],
            tx_files=clusterlib.TxFiles(certificate_files=[cert]),
        )
        metadata = pl.Path(f"{name}_metadata.cbor")
        metadata.write_bytes(cbor2.dumps({42: "child metadata"}))
        good = cluster.g_sub_transaction.build_raw_tx_bare(
            out_file=f"{name}_original.body",
            txouts=[clusterlib.TxOut(address=recipient.address, amount=locked.amount)],
            tx_files=clusterlib.TxFiles(metadata_cbor_files=[metadata]),
            script_txins=[
                clusterlib.ScriptTxIn(
                    txins=script_inputs,
                    script_file=script,
                    inline_datum_present=True,
                    redeemer_value="0",
                    execution_units=(1_000_000, 10_000),
                )
            ],
        )
        fields, witnesses, _ = clusterlib_utils.load_envelope_cbor(envelope_file=good.out_file)
        assert 7 in fields and 11 in fields and 5 in witnesses
        without_redeemer = sub_tx_utils.replace_witnesses(
            tx_file=good.out_file,
            out_file=pl.Path(f"{name}_no_redeemer.body"),
            witnesses={key: val for key, val in witnesses.items() if key != 5},
        )
        bad_hashes = [
            sub_tx_utils.replace_body_field(
                tx_file=good.out_file,
                out_file=pl.Path(f"{name}_wrong_{suffix}.body"),
                key=key,
                value_cbor=cbor2.dumps(bytes(32)),
            )
            for suffix, key in (("metadata", 7), ("integrity", 11))
        ]

        for variant, body, error in (
            ("metadata", bad_hashes[0], "SubConflictingMetadataHash"),
            ("redeemer", without_redeemer, "SubMissingRedeemers"),
            ("integrity", bad_hashes[1], "SubScriptIntegrityHashMismatch"),
            ("consistent", good.out_file, ""),
        ):
            with subtests.test(variant=variant):
                child_file = cluster.g_sub_transaction.sign_tx(
                    sub_tx_file=body, tx_name=f"{name}_{variant}_child"
                )
                child = sub_tx_utils.SignedChild(
                    output=good,
                    signed_file=child_file,
                    txid=cluster.g_sub_transaction.get_txid(signed_sub_tx_file=child_file),
                )
                children = (registration, child)
                output, signed = sub_tx_utils.build_parent(
                    cluster=cluster,
                    name=f"{name}_{variant}_parent",
                    sponsor=sponsor,
                    txins=[sponsor_in],
                    txouts=[
                        clusterlib.TxOut(
                            address=sponsor.address, amount=sponsor_in.amount - 500_000
                        )
                    ],
                    children=list(children),
                    collateral_inputs=[collateral],
                    signing_keys=[sponsor.skey_file, collateral_owner.skey_file],
                )
                if error:
                    account_utils.reject_payment(
                        cluster,
                        output,
                        signed,
                        errors=(error,),
                        accounts=(stake.address,),
                        children=children,
                    )
                else:
                    account_utils.submit_payment(cluster, output, signed, children=children)
                    assert (
                        cluster.g_query.get_stake_addr_info(stake.address).registration_deposit
                        == deposit
                    )
                    node_consistency.check_tx_on_all_nodes(
                        cluster_obj=cluster, tx_raw_output=output
                    )
                    if db_tx := dbsync_utils.get_tx(cluster_obj=cluster, tx_raw_output=output):
                        assert db_tx.fee == output.fee


class TestSubTransactionDatums:
    """Keep required spending datums local despite batch-wide script supply."""

    @allure.link(helpers.get_vcs_link())
    @markers.SKIPIF_PLUTUSV4_UNUSABLE
    @pytest.mark.plutus
    @pytest.mark.testnets
    @pytest.mark.smoke
    @pytest.mark.dbsync
    def test_child_spending_datum_does_not_authorize_parent_supplement(
        self, cluster_plutus: clusterlib.ClusterLib, payment_addrs: list[clusterlib.AddressRecord]
    ):
        """A child spending input does not justify an otherwise unrelated parent datum.

        Fund a hash-locked V4 input and supply its datum in the spending child.
        A duplicate datum in the parent is rejected when it only relates to the
        child's spending input. Preserve the signed child and confirm it with
        the same parent datum justified by an explicitly matching output.
        """
        cluster = cluster_plutus
        name = common.get_test_id(cluster)
        user, sponsor, collateral_owner, recipient = payment_addrs
        script = plutus_common.ALWAYS_SUCCEEDS_PLUTUS_V4
        address = cluster.g_address.gen_payment_addr(
            addr_name=f"{name}_script", payment_script_file=script
        )
        setup = cluster.g_transaction.send_tx(
            src_address=user.address,
            tx_name=f"{name}_lock",
            tx_files=clusterlib.TxFiles(signing_key_files=[user.skey_file]),
            txouts=[clusterlib.TxOut(address=address, amount=1_500_000, datum_hash_value="42")],
        )
        (locked,) = clusterlib.filter_utxos(
            cluster.g_query.get_utxo(tx_raw_output=setup), address=address
        )
        sponsor_input, collateral = [
            cluster.g_query.get_utxo_with_highest_amount(a.address)
            for a in (sponsor, collateral_owner)
        ]
        child_out = cluster.g_sub_transaction.build_raw_tx_bare(
            out_file=f"{name}_child.body",
            txouts=[clusterlib.TxOut(address=recipient.address, amount=locked.amount)],
            script_txins=[
                clusterlib.ScriptTxIn(
                    txins=[locked],
                    script_file=script,
                    datum_value="42",
                    redeemer_value="0",
                    execution_units=(1_000_000, 10_000),
                )
            ],
        )
        child_file = cluster.g_sub_transaction.sign_tx(
            sub_tx_file=child_out.out_file, tx_name=f"{name}_child"
        )
        child = sub_tx_utils.SignedChild(
            output=child_out,
            signed_file=child_file,
            txid=cluster.g_sub_transaction.get_txid(signed_sub_tx_file=child_file),
        )
        fee = 500_000
        parent = cluster.g_transaction.build_raw_tx(
            src_address=sponsor.address,
            tx_name=f"{name}_parent",
            txins=[sponsor_input],
            txouts=[
                clusterlib.TxOut(
                    address=recipient.address,
                    amount=sponsor_input.amount - fee,
                    datum_embed_value="42",
                )
            ],
            collateral_txins=[collateral],
            sub_transaction_files=[child.signed_file],
            fee=fee,
        )
        body = sub_tx_utils.remove_output_datum_hash(
            tx_file=parent.out_file, out_file=pl.Path(f"{name}_without_parent_hash.body")
        )
        keys = [sponsor.skey_file, collateral_owner.skey_file]
        rejected = cluster.g_transaction.sign_tx(
            tx_body_file=body, tx_name=f"{name}_rejected", signing_key_files=keys
        )
        account_utils.reject_payment(
            cluster,
            dataclasses.replace(parent, out_file=body),
            rejected,
            errors=("NotAllowedSupplementalDatums",),
            accounts=(),
            children=(child,),
        )
        signed = cluster.g_transaction.sign_tx(
            tx_body_file=parent.out_file, tx_name=f"{name}_accepted", signing_key_files=keys
        )
        account_utils.submit_payment(cluster, parent, signed, children=(child,))
        node_consistency.check_tx_on_all_nodes(cluster_obj=cluster, tx_raw_output=parent)
        if db_tx := dbsync_utils.get_tx(cluster_obj=cluster, tx_raw_output=parent):
            assert db_tx.fee == fee

    @allure.link(helpers.get_vcs_link())
    @markers.SKIPIF_PLUTUSV4_UNUSABLE
    @pytest.mark.plutus
    @pytest.mark.testnets
    @pytest.mark.smoke
    @pytest.mark.dbsync
    @pytest.mark.parametrize("spender_level", ("child", "parent"))
    def test_required_datum_scope(
        self,
        cluster_plutus: clusterlib.ClusterLib,
        payment_addrs: list[clusterlib.AddressRecord],
        subtests: pytest_subtests.SubTests,
        spender_level: str,
    ):
        """Reject remote-only spending datums, then settle with the local datum.

        Lock an output with a datum hash. Supply its datum only in another
        component, attached to that component's output so it is not unrelated
        supplemental data. Exercise child spending with parent/sibling supply
        and parent spending with child supply. Missing required local data must
        leave all owned inputs and collateral unchanged. The local control
        confirms the same hash-locked input and exact child/parent payments.
        """
        cluster = cluster_plutus
        temp_template = common.get_test_id(cluster)
        user, sponsor, collateral, recipient = payment_addrs
        script_file = plutus_common.ALWAYS_SUCCEEDS_PLUTUS_V4
        script_address = cluster.g_address.gen_payment_addr(
            addr_name=f"{temp_template}_script", payment_script_file=script_file
        )

        # The spent output really has a hash, not an inline datum.
        funding = cluster.g_transaction.send_tx(
            src_address=user.address,
            tx_name=f"{temp_template}_lock",
            txouts=[
                clusterlib.TxOut(address=script_address, amount=2_000_000, datum_hash_value="42")
            ],
            tx_files=clusterlib.TxFiles(signing_key_files=[user.skey_file]),
        )
        script_inputs = clusterlib.filter_utxos(
            cluster.g_query.get_utxo(tx_raw_output=funding), address=script_address
        )
        assert len(script_inputs) == 1 and script_inputs[0].datum_hash
        assert not script_inputs[0].inline_datum
        user_inputs = cluster.g_query.get_utxo(address=user.address)
        sponsor_inputs = cluster.g_query.get_utxo(address=sponsor.address)
        collateral_inputs = cluster.g_query.get_utxo(address=collateral.address)
        user_lovelace = clusterlib.calculate_utxos_balance(user_inputs)
        sponsor_lovelace = clusterlib.calculate_utxos_balance(sponsor_inputs)
        addresses = [a.address for a in payment_addrs]
        before = cluster.g_query.get_utxo(address=addresses)
        locations = (
            ("parent", "sibling", "local") if spender_level == "child" else ("child", "local")
        )

        for location in locations:
            name = f"{temp_template}_{location}"

            # Inline witness mode omits datum bytes deliberately, without changing the
            # hash-locked UTxO. This is only a raw-builder device for the negative cases.
            script_input = clusterlib.ScriptTxIn(
                txins=script_inputs,
                script_file=script_file,
                datum_value="42" if location == "local" else "",
                inline_datum_present=location != "local",
                redeemer_value="0",
                execution_units=(1_000_000, 10_000),
            )
            supplier = sub_tx_utils.build_child(
                cluster=cluster,
                name=f"{name}_supplier",
                txins=user_inputs,
                txouts=[
                    clusterlib.TxOut(
                        address=user.address,
                        amount=user_lovelace,
                        datum_embed_value="42" if location in ("sibling", "child") else "",
                    )
                ],
                signing_keys=[user.skey_file],
            )
            children = [supplier.signed_file]
            child_ids = [supplier.txid]
            script_child = None
            if spender_level == "child":
                script_child_output = cluster.g_sub_transaction.build_raw_tx_bare(
                    out_file=f"{name}_spender.body",
                    txouts=[clusterlib.TxOut(address=recipient.address, amount=2_000_000)],
                    script_txins=[script_input],
                )
                signed = cluster.g_sub_transaction.sign_tx(
                    sub_tx_file=script_child_output.out_file, tx_name=f"{name}_spender"
                )
                script_child = sub_tx_utils.SignedChild(
                    output=script_child_output,
                    signed_file=signed,
                    txid=cluster.g_sub_transaction.get_txid(signed_sub_tx_file=signed),
                )
                children.insert(0, signed)
                child_ids.append(script_child.txid)

            # The parent/sibling datum is also related to an output at its own level.
            parent_txouts = [
                clusterlib.TxOut(
                    address=sponsor.address,
                    amount=sponsor_lovelace - 500_000,
                    datum_embed_value="42" if location == "parent" else "",
                )
            ]
            if spender_level == "parent":
                parent_txouts.append(clusterlib.TxOut(address=recipient.address, amount=2_000_000))
            output = cluster.g_transaction.build_raw_tx(
                src_address=sponsor.address,
                tx_name=f"{name}_parent",
                txins=sponsor_inputs,
                txouts=parent_txouts,
                script_txins=[script_input] if spender_level == "parent" else [],
                collateral_txins=collateral_inputs,
                sub_transaction_files=children,
                fee=500_000,
            )
            signed_parent = cluster.g_transaction.sign_tx(
                tx_body_file=output.out_file,
                tx_name=f"{name}_parent",
                signing_key_files=[sponsor.skey_file, collateral.skey_file],
            )
            if location != "local":
                with subtests.test(datum_location=location):
                    with pytest.raises(clusterlib.CLIError) as excinfo:
                        cluster.g_transaction.submit_tx_bare(tx_file=signed_parent)
                    exc_value = str(excinfo.value)
                    with common.allow_unstable_error_messages():
                        assert "MissingRequiredDatums" in exc_value, exc_value

                assert cluster.g_query.get_utxo(address=addresses) == before
                assert cluster.g_query.get_utxo(utxo=script_inputs) == script_inputs
                assert not cluster.g_query.get_utxo(tx_raw_output=output)
                assert not cluster.g_query.get_utxo(txin=[f"{txid}#0" for txid in child_ids])
                continue

            # The same action succeeds once the required datum is local to its spender.
            cluster.g_transaction.submit_tx(tx_file=signed_parent, txins=sponsor_inputs)
            assert not cluster.g_query.get_utxo(
                utxo=[*script_inputs, *user_inputs, *sponsor_inputs]
            )
            assert cluster.g_query.get_utxo(utxo=collateral_inputs) == collateral_inputs
            sub_tx_utils.check_child_outputs(cluster=cluster, child=supplier)
            if script_child:
                sub_tx_utils.check_child_outputs(cluster=cluster, child=script_child)
            assert sorted(
                (u.address, u.amount) for u in cluster.g_query.get_utxo(tx_raw_output=output)
            ) == sorted((o.address, o.amount) for o in parent_txouts)
            node_consistency.check_tx_on_all_nodes(cluster_obj=cluster, tx_raw_output=output)
            dbsync_utils.check_tx(cluster_obj=cluster, tx_raw_output=output)
