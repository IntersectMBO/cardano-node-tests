"""Tests for protocol state and protocol parameters."""

import json
import logging

import allure
import pytest
from cardano_clusterlib import clusterlib

from cardano_node_tests.tests import common
from cardano_node_tests.tests import issues
from cardano_node_tests.tests import markers
from cardano_node_tests.utils import helpers
from cardano_node_tests.utils.versions import VERSIONS

LOGGER = logging.getLogger(__name__)


PROTOCOL_STATE_KEYS = frozenset(
    (
        "candidateNonce",
        "epochNonce",
        "evolvingNonce",
        "labNonce",
        "lastEpochBlockNonce",
        "lastSlot",
        "oCertCounters",
    )
)
PROTOCOL_PARAM_KEYS = frozenset(
    (
        "collateralPercentage",
        "committeeMaxTermLength",
        "committeeMinSize",
        "costModels",
        "dRepActivity",
        "dRepDeposit",
        "dRepVotingThresholds",
        "executionUnitPrices",
        "govActionDeposit",
        "govActionLifetime",
        "maxBlockBodySize",
        "maxBlockExecutionUnits",
        "maxBlockHeaderSize",
        "maxCollateralInputs",
        "maxTxExecutionUnits",
        "maxTxSize",
        "maxValueSize",
        "minFeeRefScriptCostPerByte",
        "minPoolCost",
        "monetaryExpansion",
        "poolPledgeInfluence",
        "poolRetireMaxEpoch",
        "poolVotingThresholds",
        "protocolVersion",
        "stakeAddressDeposit",
        "stakePoolDeposit",
        "stakePoolTargetNum",
        "treasuryCut",
        "txFeeFixed",
        "txFeePerByte",
        "utxoCostPerByte",
    )
)
# Protocol params that were added in the Dijkstra era
DIJKSTRA_PROTOCOL_PARAM_KEYS = frozenset(
    (
        "leiosAnnouncementPeriodLength",
        "leiosCommitteeSize",
        "leiosDiffusionPeriodLength",
        "leiosQuorumStakeThreshold",
        "leiosVotePeriodLength",
        "maxEndorserBlockExecutionUnits",
        "maxEndorserBlockReferencesSize",
        "maxEndorserBlockTxsSize",
        "maxPledgeLeverage",
        "maxRefScriptSizePerBlock",
        "maxRefScriptSizePerEndorserBlock",
        "maxRefScriptSizePerTx",
        "minPoolMargin",
        "perasBootstrapRound",
        "perasCertBoost",
        "perasHealingFactor",
        "perasMinCandidateBlockAge",
        "perasQuorumThresholdSafetyMargin",
        "perasTargetCommitteeSize",
        "refInputsCostPerDatumByte",
        "refScriptCostMultiplier",
        "refScriptCostStride",
    )
)


@markers.SKIPIF_WRONG_ERA
class TestProtocol:
    """Basic tests for protocol."""

    @allure.link(helpers.get_vcs_link())
    @pytest.mark.smoke
    @pytest.mark.testnets
    def test_protocol_state_keys(self, cluster: clusterlib.ClusterLib):
        """Check output of `query protocol-state`.

        Test that protocol state query returns expected JSON structure with all required keys.

        * Execute `cardano-cli query protocol-state` command
        * Save raw output to file for debugging
        * Parse output as JSON
        * Check that output contains exactly the expected protocol state keys:
          candidateNonce, epochNonce, evolvingNonce, labNonce, lastEpochBlockNonce, lastSlot,
          oCertCounters
        * Verify no extra or missing keys in protocol state output
        """
        temp_template = common.get_test_id(cluster)

        # The query dumps CBOR instead of JSON in some circumstances. We'll save the output
        # for later.
        protocol_state_raw = cluster.g_query.query_cli(["protocol-state"])

        with open(f"{temp_template}_protocol_state.out", "w", encoding="utf-8") as fp_out:
            fp_out.write(protocol_state_raw)

        try:
            protocol_state: dict = json.loads(protocol_state_raw)
        except json.decoder.JSONDecodeError:
            issues.node_3859.finish_test()
            raise

        assert set(protocol_state) == PROTOCOL_STATE_KEYS

    @allure.link(helpers.get_vcs_link())
    @pytest.mark.smoke
    @pytest.mark.testnets
    def test_protocol_state_outfile(self, cluster: clusterlib.ClusterLib):
        """Check output file produced by `query protocol-state`.

        Test that protocol state can be written to stdout and contains expected keys.

        * Execute `cardano-cli query protocol-state --out-file /dev/stdout` command
        * Parse stdout output as JSON
        * Check that output contains exactly the expected protocol state keys
        * Verify no extra or missing keys in protocol state output
        """
        common.get_test_id(cluster)
        try:
            protocol_state: dict = json.loads(
                cluster.g_query.query_cli(["protocol-state", "--out-file", "/dev/stdout"])
            )
        except UnicodeDecodeError as err:
            if "invalid start byte" in str(err):
                issues.node_2461.finish_test()
            raise
        assert set(protocol_state) == PROTOCOL_STATE_KEYS

    @allure.link(helpers.get_vcs_link())
    @pytest.mark.smoke
    @pytest.mark.testnets
    def test_protocol_params(self, cluster: clusterlib.ClusterLib):
        """Check output of `query protocol-parameters`.

        Test that protocol parameters query returns expected JSON structure with all required keys.

        * Execute `cardano-cli query protocol-parameters` command
        * Check that output contains all expected Conway era protocol parameter keys including:
          collateralPercentage, dRepDeposit, govActionDeposit, maxBlockBodySize, maxTxSize,
          minPoolCost, stakeAddressDeposit, stakePoolDeposit, txFeeFixed, txFeePerByte,
          utxoCostPerByte, and other protocol parameters
        * In Dijkstra+ eras, check that output contains also the new Dijkstra protocol parameter
          keys, e.g. the Leios, Peras, reference input cost, and reference script cost ones
        * Require exactly one of the current and legacy multi-asset reference input cost keys
          in Dijkstra+
        * Verify no extra or missing keys in protocol parameters output
        """
        common.get_test_id(cluster)
        protocol_params = cluster.g_query.get_protocol_params()
        actual_keys = set(protocol_params)

        expected_keys = PROTOCOL_PARAM_KEYS
        if VERSIONS.cluster_era >= VERSIONS.DIJKSTRA_FIRST:
            # Ledger PR #6263 replaced the per-policy parameter with a per-byte one.
            multi_asset_cost_keys = actual_keys & {
                "refInputsCostPerMultiAssetByte",
                "refInputsCostPerMultiAssetPolicy",
            }
            assert len(multi_asset_cost_keys) == 1, (
                "Expected one multi-asset reference input cost key, "
                f"found {sorted(multi_asset_cost_keys)}"
            )
            expected_keys = expected_keys.union(DIJKSTRA_PROTOCOL_PARAM_KEYS, multi_asset_cost_keys)

        assert actual_keys == expected_keys
