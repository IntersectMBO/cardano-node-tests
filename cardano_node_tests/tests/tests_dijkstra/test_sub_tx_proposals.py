"""V4 proposing witnesses in Dijkstra sub-transactions."""

import dataclasses
import json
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
from cardano_node_tests.utils import dbsync_utils
from cardano_node_tests.utils import governance_utils
from cardano_node_tests.utils import helpers
from cardano_node_tests.utils import node_consistency

CONTEXT_SCRIPT = plutus_common.SCRIPTS_V4_DIR / "checkContextScript_V4_110.plutus"

pytestmark = [
    markers.SKIPIF_ON_TESTNET,
    markers.SKIPIF_PLUTUSV4_UNUSABLE,
    pytest.mark.usefixtures("require_sub_cli"),
    pytest.mark.plutus,
]


@pytest.fixture
def cluster_proposing(
    cluster_manager: cluster_management.ClusterManager, tmp_path_factory: pytest.TempPathFactory
) -> tuple[clusterlib.ClusterLib, str]:
    """Set the proposing script as constitution guardrails in a disposable cluster."""
    common.skip_unless_local_fast()
    account_utils.require_cli_flag("--proposal-tx-in-reference", child=True)
    script_hash = (
        helpers.run_command(
            ["cardano-cli", "dijkstra", "transaction", "policyid", "--script-file", CONTEXT_SCRIPT]
        )
        .decode()
        .strip()
    )
    scripts = tmp_path_factory.mktemp("proposing") / "scripts"
    cluster_nodes.get_cluster_type().cluster_scripts.copy_scripts_files(destdir=scripts)
    genesis = scripts / "genesis.conway.spec.json"
    config = json.loads(genesis.read_text(encoding="utf-8"))
    config["constitution"]["script"] = script_hash
    helpers.write_json(out_file=genesis, content=config)
    cluster = cluster_manager.get(
        lock_resources=[cluster_management.Resources.CLUSTER],
        cleanup=True,
        scriptsdir=scripts,
    )
    return cluster, script_hash


class TestSubTransactionProposalScript:
    """Validate a guardrail proposal authorized in an independently signed child."""

    @allure.link(helpers.get_vcs_link())
    @pytest.mark.dbsync
    def test_child_proposing_script(
        self,
        cluster_proposing: tuple[clusterlib.ClusterLib, str],
        cluster_manager: cluster_management.ClusterManager,
        subtests: pytest_subtests.SubTests,
    ):
        """Check child proposing redeemers with local script bytes and a reference script.

        Prepare a test-owned proposal return account and an existing guardrail
        reference. For each witness path, reject a redeemer for the wrong
        purpose, then confirm the child with the correct proposing expectation
        and verify its local proposal ID, deposit and exact outputs.
        """
        cluster, script_hash = cluster_proposing
        name = common.get_test_id(cluster)
        params = cluster.g_query.get_protocol_params()
        deposit = params["govActionDeposit"]
        proposer = addrs_common.get_payment_addr(
            name_template=f"{name}_proposer",
            cluster_manager=cluster_manager,
            cluster_obj=cluster,
            amount=2 * deposit + 20_000_000,
        )
        sponsor, collateral_owner, ref_owner = addrs_common.get_payment_addrs(
            name_template=name,
            cluster_manager=cluster_manager,
            cluster_obj=cluster,
            num=3,
            fund_idx=[0, 1],
            amount=30_000_000,
        )
        return_account = account_utils.register_key_account(cluster, sponsor, f"{name}_return")
        ref_out = clusterlib.TxOut(
            address=ref_owner.address, amount=3_000_000, reference_script_file=CONTEXT_SCRIPT
        )
        ref_minimum = cluster.g_transaction.calculate_min_req_utxo(txouts=[ref_out]).value
        funding = cluster.g_transaction.send_tx(
            src_address=sponsor.address,
            tx_name=f"{name}_reference",
            tx_files=clusterlib.TxFiles(signing_key_files=[sponsor.skey_file]),
            txouts=[dataclasses.replace(ref_out, amount=ref_minimum)],
        )
        (reference,) = [
            u for u in cluster.g_query.get_utxo(tx_raw_output=funding) if u.reference_script
        ]
        collateral = cluster.g_query.get_utxo_with_highest_amount(collateral_owner.address)
        keys = [sponsor.skey_file, collateral_owner.skey_file]
        anchor = governance_utils.get_default_anchor_data()
        fee = 700_000
        for label, script_reference in (("witness", None), ("reference", reference)):
            with subtests.test(path=label):
                proposed = cluster.g_governance.action.create_pparams_update(
                    action_name=f"{name}_{label}",
                    deposit_amt=deposit,
                    anchor_url=anchor.url,
                    anchor_data_hash=anchor.hash,
                    deposit_return_stake_vkey_file=return_account.vkey_file,
                    cli_args=[
                        "--constitution-script-hash",
                        script_hash,
                        "--max-tx-size",
                        str(params["maxTxSize"] + 1),
                    ],
                )
                proposer_in = cluster.g_query.get_utxo_with_highest_amount(proposer.address)
                sponsor_in = cluster.g_query.get_utxo_with_highest_amount(sponsor.address)
                for variant, purpose in (("wrong_purpose", 4), ("proposing", 5)):
                    redeemer = pl.Path(f"{name}_{label}_{variant}.cbor")
                    ref_expectation = (
                        [(bytes.fromhex(reference.utxo_hash), reference.utxo_ix)]
                        if script_reference
                        else []
                    )
                    redeemer.write_bytes(
                        cbor2.dumps(
                            cbor2.CBORTag(
                                121,
                                (
                                    cbor2.CBORTag(121 + purpose, ()),
                                    [
                                        cbor2.CBORTag(121, (cbor2.CBORTag(121, (0,)),)),
                                        cbor2.CBORTag(123, (ref_expectation,)),
                                    ],
                                ),
                            )
                        )
                    )
                    child_output = cluster.g_sub_transaction.build_raw_tx_bare(
                        out_file=f"{name}_{label}_{variant}_child.body",
                        txins=[proposer_in],
                        txouts=[
                            clusterlib.TxOut(
                                address=proposer.address, amount=proposer_in.amount - deposit
                            )
                        ],
                        complex_proposals=[
                            clusterlib.ComplexProposal(
                                proposal_file=proposed.action_file,
                                script_file="" if script_reference else CONTEXT_SCRIPT,
                                reference_txin=script_reference,
                                reference_type=clusterlib.ScriptTypes.PLUTUS_V4
                                if script_reference
                                else "",
                                redeemer_cbor_file=redeemer,
                                execution_units=(200_000_000, 700_000),
                            )
                        ],
                    )
                    child_file = cluster.g_sub_transaction.sign_tx(
                        sub_tx_file=child_output.out_file,
                        tx_name=f"{name}_{label}_{variant}_child",
                        signing_key_files=[proposer.skey_file],
                    )
                    child = sub_tx_utils.SignedChild(
                        output=child_output,
                        signed_file=child_file,
                        txid=cluster.g_sub_transaction.get_txid(signed_sub_tx_file=child_file),
                    )
                    output, signed = sub_tx_utils.build_parent(
                        cluster=cluster,
                        name=f"{name}_{label}_{variant}_parent",
                        sponsor=sponsor,
                        txins=[sponsor_in],
                        txouts=[
                            clusterlib.TxOut(
                                address=sponsor.address, amount=sponsor_in.amount - fee
                            )
                        ],
                        children=[child],
                        fee_lovelace=fee,
                        collateral_inputs=[collateral],
                        signing_keys=keys,
                    )
                    if variant == "wrong_purpose":
                        account_utils.reject_payment(
                            cluster,
                            output,
                            signed,
                            errors=("ValidationTagMismatch",),
                            accounts=(return_account.address,),
                            children=(child,),
                        )
                        assert not governance_utils.lookup_proposal(
                            gov_state=cluster.g_query.get_gov_state(),
                            action_txid=child.txid,
                            action_ix=0,
                        )
                    else:
                        account_utils.submit_payment(cluster, output, signed, children=(child,))
                        action = governance_utils.lookup_proposal(
                            gov_state=cluster.g_query.get_gov_state(),
                            action_txid=child.txid,
                            action_ix=0,
                        )
                        assert action["proposalProcedure"]["deposit"] == deposit
                        assert action["actionId"] == {"txId": child.txid, "govActionIx": 0}
                        node_consistency.check_tx_on_all_nodes(
                            cluster_obj=cluster, tx_raw_output=output
                        )
                        if db_tx := dbsync_utils.get_tx(cluster_obj=cluster, tx_raw_output=output):
                            assert db_tx.fee == fee

                assert cluster.g_query.get_utxo(utxo=[reference]) == [reference]
