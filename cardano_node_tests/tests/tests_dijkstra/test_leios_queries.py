"""Tests for the user-facing Leios committee query, without compatibility workarounds."""

import json
import re

import allure
import pytest
from cardano_clusterlib import clusterlib

from cardano_node_tests.cluster_management import cluster_management
from cardano_node_tests.tests import common
from cardano_node_tests.tests import issues
from cardano_node_tests.utils import clusterlib_utils
from cardano_node_tests.utils import helpers
from cardano_node_tests.utils.versions import VERSIONS

pytestmark = [
    pytest.mark.leios,
    pytest.mark.skipif(
        VERSIONS.cluster_era < VERSIONS.DIJKSTRA_FIRST,
        reason="Leios committees are available only in Dijkstra+ eras",
    ),
]


@pytest.fixture
def cluster_leios_query(
    cluster_manager: cluster_management.ClusterManager,
) -> clusterlib.ClusterLib:
    """Use all pools and require the raw committee query."""
    cluster = cluster_manager.get(use_resources=cluster_management.Resources.ALL_POOLS)
    common.get_test_id(cluster)

    query_help = cluster.cli(["query", "--help"]).stdout.decode("utf-8")
    if not re.search(r"(?m)^\s+leios-committee\s", query_help):
        pytest.skip("The CLI does not support query leios-committee")
    return cluster


def _query_committee(cluster: clusterlib.ClusterLib, committee_name: str) -> list[dict]:
    """Return seats from the raw query without enriching them."""
    result = json.loads(cluster.g_query.query_cli(["leios-committee"]))
    committee = result[committee_name]
    if committee is None and committee_name == "futureLeiosCommittee":
        pytest.skip(f"{committee_name} is not available yet")
    assert isinstance(committee, list) and all(isinstance(s, dict) for s in committee), (
        f"Unexpected Leios committee format: {committee}"
    )
    return committee


class TestLeiosQueries:
    """Tests for committee membership reported by the CLI."""

    @allure.link(helpers.get_vcs_link())
    @pytest.mark.parametrize(
        ("committee_name", "snapshot_name"),
        (("currentLeiosCommittee", "pstakeSet"), ("futureLeiosCommittee", "pstakeMark")),
        ids=("currentLeiosCommittee", "futureLeiosCommittee"),
    )
    @pytest.mark.testnets
    @pytest.mark.smoke
    def test_leios_committee_pool_ids(
        self, cluster_leios_query: clusterlib.ClusterLib, committee_name: str, snapshot_name: str
    ):
        """Check raw pool IDs and verify the full committee on smaller networks."""
        cluster = cluster_leios_query
        # As in the stake snapshot test, avoid dumping the ledger state of a large network.
        check_snapshot = len(cluster.g_query.get_stake_pools()) <= 200
        if check_snapshot:
            clusterlib_utils.wait_for_epoch_interval(
                cluster_obj=cluster,
                start=0,
                stop=common.get_epoch_stop_sec_buffer(cluster_obj=cluster),
            )

        committee = _query_committee(cluster, committee_name)
        pool_ids = []
        for seat in committee:
            pool_id = seat.get("poolId")
            if pool_id in (None, "", "0" * 56):
                issues.ledger_6245.finish_test()
            assert isinstance(pool_id, str) and re.fullmatch(r"[0-9a-f]{56}", pool_id), (
                f"Malformed pool ID in {committee_name}: {seat}"
            )
            pool_ids.append(pool_id)
        assert len(set(pool_ids)) == len(pool_ids), (
            f"Duplicate pool IDs in {committee_name}: {pool_ids}"
        )

        if not check_snapshot:
            if not committee:
                pytest.skip(f"{committee_name} has no seats to check")
            return

        ledger_state = clusterlib_utils.get_ledger_state(cluster_obj=cluster)
        snapshot = ledger_state["stateBefore"]["esSnapshots"][snapshot_name]
        seat_count = len(snapshot["leiosCommittee"])
        assert len(committee) == seat_count, (
            f"Wrong seat count in {committee_name}: got {len(committee)}, "
            f"expected {seat_count} from {snapshot_name}"
        )
        if not seat_count:
            pytest.skip(f"{snapshot_name} has no Leios seats to check")

        # Only pools with delegators in this snapshot enter the committee's stake distribution.
        pools = snapshot["snapShot"]["stakePoolsSnapShot"]
        ranks = sorted(
            (-pool["stake"], pool_id)
            for pool_id, pool in pools.items()
            if pool["numDelegators"] > 0
        )
        expected = [pool_id for _, pool_id in ranks[:seat_count]]
        assert pool_ids == expected, (
            f"Wrong seat order in {committee_name}: got {pool_ids}, expected {expected}"
        )
