Sync Tests
==========

The sync tests evaluate the performance of syncing the Cardano mainnet from genesis. These tests focus on:

- **Sync time** – how long it takes to fully sync a node
- **Sync speed** – the rate at which blockchain data is processed in each epoch and each era
- **Node resource usage** – including CPU and memory utilization

The source code for these tests is available in the `cardano-sync-tests <https://github.com/IntersectMBO/cardano-sync-tests>`__ repository.

Results for each `cardano-node` release are linked from the corresponding report in
:doc:`tag_tests`.


Sync Reports
------------

.. toctree::
   :maxdepth: 4

   sync_reports/mainnet_11_2_4.rst
   sync_reports/mainnet_11_2_1.rst
   sync_reports/mainnet_11_2_0_fix.rst
   sync_reports/mainnet_11_2_0.rst
   sync_reports/mainnet_11_1_1.rst
