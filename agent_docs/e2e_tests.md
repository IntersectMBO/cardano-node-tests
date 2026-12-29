# Writing and Changing E2E Tests

This document applies only to E2E functional tests under `cardano_node_tests/tests/`. Unit tests for the framework itself live under `framework_tests/` and are plain pytest tests.

Never add unit tests for code under `cardano_node_tests/tests/`, including test-specific helpers and fixtures. Validate changes to that code through E2E functional tests instead.

The guidelines apply to writing new tests and also to larger changes of existing tests (refactoring, extending, moving tests or fixtures). When changing an existing test, bring the parts you touch in line with these guidelines, but don't rewrite unrelated code just to comply.

Organize tests in classes that group related functionality.

## Code Readability

- Separate logical steps and sections with blank lines, including within a larger section when moving from preparation to an operation or its assertions. Favor readable groups over dense blocks of consecutive statements.
- Add brief comments before the main operations or sections of a multi-step test, such as setup, transaction construction and signing, submission, and state verification. Describe the purpose or expected behavior rather than narrating every statement.
- Keep each section comment with the code it introduces, with a blank line before the comment to separate it from the preceding step. Add comments for non-obvious protocol details or assertion assumptions where needed; avoid redundant line-by-line commentary.
- Use descriptive test docstrings. Do not include internal test-plan scenario IDs as if they were official identifiers.

## Artifact Naming

`temp_template` is often used as the base of artifact file names. Ensure every generated artifact has a unique file name so that later operations do not overwrite earlier artifacts. When creating files in a loop, include the iteration index or another unique suffix in the name passed to the helper, e.g. `name_template=f"{temp_template}_{i}"`. Use distinct suffixes for separate operations that generate the same kind of artifact, even outside loops.

## Resource Management

Tests run in parallel on shared cluster instances. Every test must declare the shared resources it changes or depends on - also when it only reads them (e.g. queries or delegates to a cluster pool). The plain `cluster` fixture declares none. Before writing a test, open `agent_docs/resource_management.md` and follow the instructions.

## Fixture Caching

Cache expensive fixture resources (addresses, keys, scripts) to avoid recreation on every test. Open `agent_docs/fixtures_caching.md` and follow the instructions.

## E2E Tests with Expensive Setup

Reuse expensive setups (governance actions, etc.) across multiple scenarios using pytest-subtests. Open `agent_docs/subtests.md` and follow the instructions.

## db-sync Checks

When test results (transactions, registrations, governance actions) can be verified in db-sync, open `agent_docs/dbsync.md` and follow the instructions.

## Pytest Markers

Place test-specific markers directly on individual tests, not at module or class level. A marker is test-specific if it may not apply to future tests added to the same class or module. For example, `plutus` can apply to all tests in `tests_plutus_v3/`, but `long`, `smoke`, and `order` cannot be assumed to apply to every future test. Applying these markers directly to tests from the start avoids having to remember to review and reorganize inherited markers whenever a new test is added.

Mark tests based on where they can run and how long they take:

- `@pytest.mark.testnets` - add when the test can run on public testnets like Preview. The test cannot depend on crossing an epoch boundary - waiting for the next epoch would take too long there.
- `@pytest.mark.long` - add when the test runs for a long time even on local testnets, typically because it crosses several epoch boundaries.
- `@pytest.mark.smoke` - add when the test finishes under 1 minute. Smoke tests are selected for quick regression and upgrade testing runs, so unmarked fast tests silently drop out of those runs.
- `@pytest.mark.order(5)` - add when the test runs much longer than the rest (e.g. an hour or more on `leios_fast`). Long tests are started in collection order, so such a test that is collected late can finish long after all the other tests and prolong the whole run. The long tests that need to start in the first wave use `order(5)` to `order(7)`, lower values first.
- `@pytest.mark.order(-10)` (or another negative value) - add when the test needs to run at the end of the run, e.g. because it checks state accumulated by other tests (db-sync tables) or because a wait at its start becomes a no-op once the cluster instance is old enough. Add a comment explaining why the test is ordered.

The full list of markers is in `pyproject.toml`. For db-sync related markers, see `agent_docs/dbsync.md`. The `xdist_group` marker is described in `agent_docs/subtests.md`. The `xdist_split` marker spreads tests that lock the same scarce cluster resource across xdist workers, so that workers don't stall waiting for the cluster manager. Use the keys from `markers.XdSplits`: `heavy` for tests that lock a lot of cluster resources (e.g. use `cluster_singleton`), `governance` for tests that lock the governance setup. The marker is orthogonal to `long` - a test can be heavy and fast, or long and light. Never combine `xdist_split` with `cluster_manager.get(mark=...)`, as they work against each other (see `agent_docs/subtests.md`).

## Version and Feature Checks

Gate on node or CLI versions (`VERSIONS.node`, `VERSIONS.cli`) only for released builds. Experimental branches (e.g. the Leios prototype) ship forks whose reported version follows the fork point, not the feature set. When a test must handle both the old and the new behavior of a CLI command, detect the feature from `<command> --help` output or from the shape of the returned data instead (see `_has_old_ping_iface` in `cardano_node_tests/tests/test_cli.py`).

## Error Message Assertions

Use `common.allow_unstable_error_messages()` for node/CLI error-message assertions that can vary between versions, rather than `pytest.raises(..., match=...)`. Keep the exception check strict and guard only the message assertions:

```python
with pytest.raises(clusterlib.CLIError) as excinfo:
    cluster.g_transaction.submit_tx_bare(tx_file=signed)
exc_value = str(excinfo.value)
with common.allow_unstable_error_messages():
    assert "BadInputsUTxO" in exc_value, exc_value

assert cluster.g_query.get_utxo(utxo=inputs) == inputs_before
```

- By default, message mismatches still fail. With `ALLOW_UNSTABLE_ERROR_MESSAGES=1`, the context manager logs and suppresses `AssertionError` within its block. Other exceptions are not suppressed.
- Keep the operation, `pytest.raises`, and state or behavior assertions outside the context manager. Never weaken the requirement that the operation must fail with the expected exception type.
- Include the full error message as the assertion's diagnostic value. Use substring checks for literal messages or `re.search` when a regular expression is needed.
- When supported versions use different wording for the same error, check the newest wording first and keep the older wording as fallbacks in the same assertion.
- Comment each new wording with the first version that emits it. If the reported version is unchanged across builds, include the introducing commit or dependency version.
- Guard related message checks, such as Plutus failure or budget diagnostics, too. In subtests, keep exception capture and guarded message assertions within the same `subtests.test(...)` block.
- Do not use this helper for stable framework-owned error messages in unit tests. Those should retain strict `pytest.raises(..., match=...)` checks.

## Epoch Waits

Epoch length differs between testnets - some local testnet variants (e.g. `leios_fast`) have epochs several times longer than the default `local_fast` ones. A test that waits for epochs must not take too long on any of them:

- Call `common.skip_on_long_epochs(cluster_obj=cluster, epochs=N)` at the start of the test body, before any real work. `N` is the worst-case number of epochs the test waits for. The test is skipped when `N` times the epoch length exceeds `common.MAX_EPOCHS_WAIT_SEC` (the value differs between local and real testnets).
- When only part of the test needs the epoch waits (e.g. a final check after the next epoch), guard that part with `if common.is_epochs_wait_ok(cluster_obj=cluster, epochs=N):` instead of skipping the whole test.
- Pass `max_wait_sec` to either helper only for selected tests where a longer runtime is tolerated. It overrides the default limit on both local and real testnets.
- If the epoch waits happen in a test-specific fixture, call the helper in that fixture, so the skip happens before the waiting. Waits proportional to blocks can be converted to epochs using `activeSlotsCoeff * epoch_length` blocks per epoch.
- Cluster fixtures that start a cluster instance from custom startup scripts (custom `scriptsdir`) must call `common.skip_unless_local_fast()` before `cluster_manager.get()`. Tests using such fixtures run only with the known `local_fast` epoch length, so they don't need `skip_on_long_epochs`. The exception are tests that need a different testnet variant (e.g. `leios_fast` for observing Leios EBs). Their fixtures check the generated genesis for what the test needs instead, and the tests keep `skip_on_long_epochs`.

Counting the worst-case `N`:

- `cluster.wait_for_new_epoch(new_epochs=k)` and `cluster.wait_for_epoch(epoch_no=current + k)` count as `k`. Loops that wait for an epoch in each iteration count once per iteration.
- `clusterlib_utils.wait_for_epoch_interval()` waits only when the current time is already past `stop`. A wide window (e.g. `start=5, stop=common.get_epoch_stop_sec_buffer(cluster_obj=cluster)`) costs at most `start` plus the buffer (under a minute on `local_fast`, ~4 minutes on `leios_fast`) and counts as 0. A narrow window near the end of an epoch (e.g. `common.get_epoch_start_sec_ledger_state(cluster_obj=cluster)` to `common.EPOCH_STOP_SEC_LEDGER_STATE`) counts as 1.
- Include epoch waits in helper functions the test calls (governance ratification and enactment, waiting for rewards, etc.), in test-specific fixtures and in finalizers. Values derived from genesis (e.g. `cluster.conway_genesis["govActionLifetime"]`) or from the current cluster state (e.g. `clusterlib_utils.get_epochs_to_rewards()`) can be used directly.

## Node Restarts

Use `cluster_nodes.restart_all_nodes()` on local testnets, even when a config change only affects
one node. Ouroboros Network's peer reconnection timings are tuned for mainnet-like epochs and
security parameter `k` (`securityParam` in the Shelley genesis). On a testnet with short epochs and
small `k`, restarting just one node can leave it unable to reconnect.

- Use `cluster_singleton` or a custom fixture that locks `Resources.CLUSTER`. A restart affects
  the whole instance. See [Resource Management](resource_management.md).
- For tests that specifically exercise partial outages or reconnection, use `mainnet_fast` and
  skip on other variants with `"mainnet_fast" not in configuration.TESTNET_VARIANT`. Some Leios
  recovery tests also allow `leios_fast` so they can restart a subset while keeping the firehose
  submission node online. See [`test_leios_storage.py`](../cardano_node_tests/tests/tests_dijkstra/test_leios_storage.py).

### Transaction Submission Delay

New node-to-node transaction submission sessions wait before requesting transactions from peers.
The node's `TxSubmissionInitDelay` defaults to 60 seconds. A restart recreates peer sessions, so
the delay applies again. Nodes can answer `query tip`, accept transactions on their local sockets,
and exchange blocks while peer transaction relay is still waiting.

- Keep the `restart_all_nodes()` default (`configuration.TX_SUBMISSION_DELAY`, 60 seconds) if the
  next operation submits a transaction that needs to reach a block producer. To overlap that
  delay with block or epoch waits, use a shorter restart delay, set a `time.monotonic()` deadline
  after the restart, and sleep only for the remaining time. Blocks and epoch boundaries can
  arrive before relay is ready.
- A shorter delay such as `delay=5` is fine for tests that only need local queries or that poll
  for chain or protocol recovery with a bounded timeout. Use the condition the test actually needs.
- If firehose was active, `restart_all_nodes()` stops it before restarting the nodes and resumes
  it after waiting at least `configuration.TX_SUBMISSION_DELAY`. It still honors a longer `delay`.

## Summary Checklist

When writing a new E2E test, or making larger changes to an existing one, ensure:

- [ ] Test is in a class grouping related functionality
- [ ] `@allure.link(helpers.get_vcs_link())` decorator is present
- [ ] Test has comprehensive docstring with steps and expectations
- [ ] Type hints are included for all parameters
- [ ] Every shared resource the test changes or depends on is locked or used (see `agent_docs/resource_management.md`)
- [ ] `common.get_test_id(cluster)` is used for unique naming
- [ ] Artifact file names derived from `temp_template` are unique, including within loops
- [ ] Appropriate pytest markers are set (see Pytest Markers above)
- [ ] Version-dependent node/CLI message assertions use `common.allow_unstable_error_messages()` without weakening exception or state checks
- [ ] Tests that wait for epochs call `common.skip_on_long_epochs` (see Epoch Waits above)
- [ ] Node restarts follow the [Node Restarts](#node-restarts) guidance
- [ ] db-sync checks are added where results are verifiable in db-sync (see `agent_docs/dbsync.md`)
- [ ] Code follows Google Python Style Guide
- [ ] Linters pass
