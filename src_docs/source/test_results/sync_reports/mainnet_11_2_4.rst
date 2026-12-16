Mainnet Sync Report - 11.2.4
============================

This report compares a full Cardano mainnet sync from genesis on
``cardano-node`` 11.2.4 with the :doc:`archived 11.1.1 benchmark <mainnet_11_1_1>`.
The 11.1.1 run is a historical proxy for the 11.1.3 mainnet-ready release.
The proxy predates 11.1.3's ledger and Plutus updates and its refreshed
mainnet peer snapshot. No 11.1.3 run was measured for this comparison.

**Summary**

* **Sync takes 4 h 22 min longer on the same chain (+14.2%).** The reported
  whole sync takes 5 h 45 min longer (+18.7%), with 8.78 million more slots.
* **Slow block delivery from a peer likely drove the Alonzo delay.** Alonzo
  accounts for about 80% of the matched-range delay. Throughput tripled
  immediately after the node logged ``PeerStarvedUs`` and moved the current
  supplier to the back of the fetch queue.
* **Peak memory and CPU time are lower over the same chain.** Peak resident
  set size (RSS) falls 17.7%, peak garbage collector (GC) live data falls
  26.7%, and aggregate CPU time falls 14.8%. Early-chain RSS is higher.
* **The runs use different sync modes.** 11.1.1 used Praos mode and 11.2.4
  used Genesis mode. The snapshot policy, peer snapshot, kernel, and
  dependencies also changed. The results describe the two tested setups.


Key Metrics
-----------

.. list-table::
   :header-rows: 1
   :widths: 46 18 18 18

   * - Metric
     - 11.1.1
     - 11.2.4
     - Change
   * - Reported sync time, each to its own tip
     - 110,606 s
     - 131,295 s
     - +18.7%
   * - Time from the first block to the 11.1.1 endpoint
     - 110,667 s
     - 126,401 s
     - +14.2%
   * - Last slot
     - 197,064,367
     - 205,841,900
     - +8,777,533
   * - Chain size, decimal GB
     - 237.21
     - 241.49
     - +1.8%
   * - Peak RSS, whole sync
     - 21.16 GiB
     - 18.77 GiB
     - -11.3%
   * - Mean RSS, whole sync
     - 15.67 GiB
     - 13.89 GiB
     - -11.3%
   * - Peak RSS, shared range
     - 21.16 GiB
     - 17.41 GiB
     - -17.7%
   * - Peak GC live data, whole sync
     - 15.94 GiB
     - 12.33 GiB
     - -22.7%
   * - Peak GC live data, shared range
     - 15.94 GiB
     - 11.68 GiB
     - -26.7%
   * - CPU time, whole sync
     - 173,467 s
     - 154,306 s
     - -11.0%
   * - CPU time, shared range
     - 173,467 s
     - 147,722 s
     - -14.8%
   * - Mean CPU utilization, whole sync
     - 156.7%
     - 117.5%
     - -39.2 pp

The shared range ends at slot 197,064,367. CPU utilization is expressed as a
percentage of one core. Changes use unrounded values, and ``pp`` means
percentage points.


Sync Performance
----------------

.. list-table:: Sync duration per era, seconds
   :header-rows: 1
   :widths: 44 18 18 20

   * - Era
     - 11.1.1
     - 11.2.4
     - Change
   * - Byron
     - 4,701
     - 4,639
     - -1.3%
   * - Shelley
     - 1,057
     - 1,089
     - +3.0%
   * - Allegra
     - 805
     - 784
     - -2.6%
   * - Mary
     - 3,292
     - 3,061
     - -7.0%
   * - Alonzo
     - 20,901
     - 33,507
     - +60.3%
   * - Babbage
     - 44,224
     - 45,114
     - +2.0%
   * - Conway, full recorded range
     - 35,626
     - 43,101
     - +21.0%
   * - Conway, complete epochs 507-652
     - 35,423
     - 38,056
     - +7.4%

The older harness omitted about 61 seconds between the first block and its
reported timing boundary. The Byron totals therefore use different startup
boundaries. The matched-endpoint comparison starts at the first logged
extension at slot 0 for both runs.

.. figure:: images/11.2.4/time_per_era_11_2_4.png
   :alt: Stacked sync duration per era for node 11.1.1 and 11.2.4
   :width: 100%

   Alonzo accounts for most of the delay on the shared chain. The Conway
   bars include different amounts of chain.

**Alonzo: a peer-dependent block-fetch bottleneck is the most likely
explanation.** Epochs 302-345 (slots 45.10-64.11 million) took 14,039 seconds
in 11.1.1 and 27,039 seconds in 11.2.4 (+92.6%). The rest of the era was
5.7% faster in 11.2.4. In the slow window, CPU utilization fell from 154%
to 73% of one core, and aggregate CPU time fell from 21,611 to 19,725
seconds.

At 06:27:36 UTC on December 15, 2026, 11.2.4 logged ``PeerStarvedUs`` near
slot 63.49 million. Genesis mode emits this event when it detects
chain-selection starvation after the grace period, then moves the current
supplier to the back of the fetch queue. In the five-minute windows on
either side, throughput rose from 532 to 1,670 slots/s and CPU utilization
rose from 59% to 126%, while RSS stayed at 12.16 GiB. The traces do not show
whether one peer supplied the entire slow window or why delivery was slow.
The grace timer can restart when a new request starts with no blocks in
flight, so a slow but responsive supplier can delay progress without
triggering frequent starvation events.

**Estimated sync time at the faster Alonzo pace.** If the 5.7% time saving
outside the slow window had held across all of Alonzo, 11.2.4 would have
spent about 19,710 seconds in that era instead of 33,507. Keeping every
other era unchanged, the estimated whole sync is 117,498 seconds
(32 h 38 min), about 3 h 50 min shorter than the observed run. At the
11.1.1 endpoint, the estimate is 112,603 seconds (31 h 17 min), about
32 min longer (+1.7%) than 11.1.1. This is an extrapolation from the
observed faster epochs.

**Babbage and Conway.** Babbage finished within 2.0% of the 11.1.1 result
and remained well below the 61,644 seconds measured in
:doc:`11.2.0 <mainnet_11_2_0>`. The recurring epoch 493 spike was shorter
(1,743 to 1,621 seconds). Conway's shared complete epochs span slots
133,660,800 through 196,732,799. Across that range, 11.2.4 took 7.4% longer
and used 7.7% less CPU time than 11.1.1. The same epochs took 33,492 seconds
in :doc:`11.2.1 <mainnet_11_2_1>` and 32,371 seconds in 11.2.3.

.. figure:: images/11.2.4/duration_per_epoch_11_2_4.png
   :alt: Sync duration per epoch for node 11.1.1 and 11.2.4
   :width: 100%

   The largest sustained gap is in Alonzo. The isolated spike at epoch 493
   appears in both runs.


Memory and CPU
--------------

Peak RSS before slot 10 million increased from 2.13 to 5.33 GiB. The RSS
curves cross near slot 52 million, after which 11.2.4 generally uses less.
In the 120-130 million-slot band, peak RSS fell from 21.16 to 15.74 GiB.
The 11.2.4 peak at slot 200.07 million is outside the shared range.

Over the full sync, the peak runtime system (RTS) heap fell from 21.07 to
18.65 GiB, mean heap fell from 15.59 to 13.78 GiB, and the 99th-percentile
heap fell from 20.34 to 18.65 GiB. The heap decreased 90 times in 11.1.1 and
twice in 11.2.4. The share of heap samples above 20 GiB fell from 3.5% to
zero. The lower peak GC live data over shared slots shows a reduction in
live data as well as in heap capacity.

.. figure:: images/11.2.4/rss_consumption_11_2_4.png
   :alt: RSS by slot for node 11.1.1 and 11.2.4
   :width: 100%

   11.2.4 uses more memory early and stays below 11.1.1 for most of the
   shared chain.

Whole-sync allocations fell from 285.95 to 271.46 TB (decimal), and major
collections fell from 1,940 to 1,418. GC CPU time nevertheless rose from
20,291 to 26,211 seconds, while aggregate CPU time fell. Lower aggregate
CPU time therefore does not imply less time spent collecting garbage.

.. figure:: images/11.2.4/cpu_consumption_smoothed_11_2_4.png
   :alt: Mean CPU utilization per million-slot band for node 11.1.1 and 11.2.4
   :width: 100%

   11.2.4 generally uses less CPU on the shared chain. Its deepest utilization
   drop lines up with the Alonzo slowdown.


Configuration and Run Environment
---------------------------------

Both nodes started from an empty database on the same host class (32 CPU
cores, 134 GB RAM). The builds used GHC 9.6.7 and the same default RTS
options. The genesis and checkpoint hashes, V2InMemory LedgerDB backend,
100,000-entry query batch size, configured peer targets, and peer sharing
match. The 11.1.1 build's defaults match 11.2.4's explicit block-fetch
concurrency (1 bulk, 1 deadline) and ChainSync idle timeout (3,373 seconds).

.. list-table::
   :header-rows: 1
   :widths: 42 29 29

   * - Setting or observation
     - 11.1.1
     - 11.2.4
   * - Sync mode
     - Praos
     - Genesis
   * - Ledger peer snapshot slot
     - 185,831,188
     - 200,803,835
   * - Configured snapshot interval
     - 4,320 slots
     - 86,400 slots
   * - Snapshot delay range
     - 300-600 s
     - 300-3,600 s
   * - Completed snapshot writes
     - 183
     - 207
   * - Median interval between completed writes
     - 603 s
     - 630 s
   * - Linux kernel
     - 6.18.34
     - 6.18.59
   * - ``cardano-cli`` version
     - 11.2.3.0
     - 11.7.0.0

Snapshot offset (zero), rate limit (600 seconds), and retention (two disk
snapshots) match. 11.2.4 enabled ChainSync jumping, limit on patience, limit
on eagerness and density checks, a 10-second block-fetch grace period, and
a historicity cutoff. It also disabled bootstrap peers at startup as
required by Genesis mode. The resolved builds moved from consensus 4.2.1.0
to 5.5.0.0, networking 1.2.0.0 to 2.1.1.0, and Plutus 1.65.0.0 to
1.71.0.0, alongside changes to diffusion, mux, and ledger packages.

A separate 11.1.1 run used a different topology and an 86,400-slot
snapshot interval with zero delay. At the primary baseline's endpoint,
11.2.4 took 28.7% longer than that run, used 3.0% more CPU time, and
peaked 8.6% lower on RSS. This comparison illustrates how much the
baseline setup can affect the result. The primary 11.1.1 host monitor
recorded no swap use, and its kernel check found no out-of-memory events.
The 11.2.4 archive lacks the equivalent host monitor and kernel check.


Compared With 11.2.3
--------------------

The 11.2.3 and 11.2.4 runs matched on the recorded Genesis mode settings,
snapshot policy, peer snapshot, and host kernel. 11.2.4 took 11.9% longer
overall, or about 10.9% longer to the 11.2.3 endpoint. Peak RSS rose from
16.78 to 18.77 GiB (+11.8%), and peak GC live data rose from 11.35 to
12.33 GiB (+8.6%); both increases hold through the earlier endpoint.
Shared complete Conway epochs 507-668 took 17.8% longer and used 27.8%
more CPU time. Waiting for blocks alone does not explain that extra CPU
work. In Alonzo, the earlier slow window at epochs 318-333 improved, but
delays on either side more than offset that gain.

11.2.4 retains much of the reduction in peak memory documented in the
11.2.1 report, while giving back some of that improvement. The matched
Conway slowdown merits a repeat with controlled upstream peers. A local
replay of the same chain range could help distinguish fetch behavior from
validation and storage costs.


Methodology and Sources
-----------------------

The primary runs took place on September 4-5, 2026 (11.1.1,
``c2ebdc87dfe07706a83e52f219e712c60d1b0a56``), and December 14-16, 2026
(11.2.4, ``206291115de9cc2c6661827e60748468062f421b``). The supplementary
11.2.3 run was on November 20-21, 2026
(``2d0649f2bd8146f5b042416cc6198eb528ba846b``). The result JSONs are
``cardano-node-11.1.1.json``, ``cardano-node-11.2.4.json``, and
``cardano-node-11.2.3.json``. Corresponding ``node_sync.log`` and
``sync_markers_mainnet.json`` artifacts establish the measurement windows.

RSS and heap statistics use 108,428 and 129,428 nonzero, tip-associated
samples for 11.1.1 and 11.2.4, respectively. Means are sample-weighted.
GC live data and cumulative counters use the full resource logs, ending at
the last sample before each completion marker (108,429 and 129,429 samples).
Counter totals subtract the first reading from the last; CPU ticks are
centiseconds. The matched time and CPU checks use the first logged tip at
or above the baseline endpoint in 11.2.4. Shared memory statistics filter
samples by the baseline endpoint. Epoch comparisons exclude partial
endpoints. Snapshot counts include completed writes only.

The figures use the static graph script in
`cardano-sync-tests <https://github.com/IntersectMBO/cardano-sync-tests>`__.
The smoothed CPU figure uses one-million-slot bands with at least 20
samples, retaining genuine zero-load readings. To reproduce the figures
from the two primary JSON files, run:

.. code-block:: sh

   python -m sync_tests.scripts.sync_static_graphs --mode node \
       -i cardano-node-11.1.1.json cardano-node-11.2.4.json \
       --labels 11.1.1 11.2.4 -o graphs-11.2.4
