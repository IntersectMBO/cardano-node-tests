#!/usr/bin/env python3
"""Cleanup a testnet with the help of testing artifacts.

* Withdraw rewards
* Deregister stake addresses
* Retire DReps
* Return funds to faucet
"""

import argparse
import logging
import os
import pathlib as pl
import sys

from cardano_clusterlib import clusterlib

from cardano_node_tests.utils import cluster_nodes
from cardano_node_tests.utils import helpers
from cardano_node_tests.utils import testnet_cleanup

LOGGER = logging.getLogger(__name__)


def get_args() -> argparse.Namespace:
    """Get command line arguments."""
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n", maxsplit=1)[0])
    parser.add_argument(
        "-a",
        "--artifacts-base-dir",
        required=True,
        type=helpers.check_dir_arg,
        help="Path to a directory with testing artifacts.",
    )
    parser.add_argument(
        "-f",
        "--address",
        help="Faucet address.",
    )
    parser.add_argument(
        "-s",
        "--skey-file",
        type=helpers.check_file_arg,
        help="Path to faucet skey file.",
    )
    parser.add_argument(
        "--scan-addresses",
        action="store_true",
        help="Scan payment addresses for funds missing from submitted artifacts (slow).",
    )
    return parser.parse_args()


def main() -> int:
    logging.basicConfig(format="%(asctime)s %(levelname)s: %(message)s", level=logging.INFO)
    args = get_args()

    socket_env = os.environ.get("CARDANO_NODE_SOCKET_PATH")
    if not socket_env:
        LOGGER.error("The `CARDANO_NODE_SOCKET_PATH` environment variable is not set.")
        return 1
    if bool(args.address) != bool(args.skey_file):
        LOGGER.error(
            "Both address and skey file must be provided, or neither of them should be provided."
        )
        return 1
    if not (args.address or testnet_cleanup.is_framework_testnet()):
        LOGGER.error(
            "The address and skey file must be provided when running with non-framework testnet."
        )
        return 1

    cluster_type = cluster_nodes.get_cluster_type()
    if not args.address and cluster_type.is_testnet:
        cluster_obj = cluster_type.get_cluster_obj()
    else:
        cluster_obj = clusterlib.ClusterLib(state_dir=pl.Path(socket_env).parent)
    testnet_cleanup.cleanup(
        cluster_obj=cluster_obj,
        location=args.artifacts_base_dir,
        faucet_address=args.address,
        faucet_skey_file=args.skey_file,
        scan_addresses=args.scan_addresses,
    )

    return 0


if __name__ == "__main__":
    sys.exit(main())
