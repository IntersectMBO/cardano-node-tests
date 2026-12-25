# Running Leios Tests

The Leios testrun exercises the experimental Leios feature of `cardano-node` on the
experimental Dijkstra era. It is a regular regression run with a different setup, plus the
dedicated Leios tests in `cardano_node_tests/tests/tests_dijkstra/test_leios_blocks.py`.

## The Leios Setup

The Leios preset lives in [`runner/env_leios`](https://github.com/IntersectMBO/cardano-node-tests/blob/master/runner/env_leios):

| Variable              | Value                                  | Why                                                     |
| --------------------- | -------------------------------------- | ------------------------------------------------------- |
| `TESTNET_VARIANT`     | `leios_fast`                           | Starts in Dijkstra, block rate slow enough to see EBs.  |
| `PROTOCOL_VERSION`    | `12`                                   | Dijkstra protocol version.                              |
| `ENABLE_TX_FIREHOSE`  | `true`                                 | Tx load generator, needed to fill the mempool.          |
| `TX_TPS`              | `15`                                   | Tx rate ceiling of the load generator.                  |
| `SESSION_TIMEOUT`     | `8h`                                   | Pytest session timeout for the full regression run.     |

`cardano-node` defaults to `master`. The `tx-firehose` load generator is built separately
and still defaults to `leios-main`.

## Running in CI

Workflow [`04 Regression tests with Leios`](https://github.com/IntersectMBO/cardano-node-tests/actions/workflows/regression-leios.yaml)
triggered manually from the `Actions` tab (`Run workflow`) or with `gh`:

```sh
gh workflow run "04 Regression tests with Leios" --ref master
```

To fit into the 6h GitHub job limit, the CI run is limited to smoke, Leios and
`tests_dijkstra` tests. Local runs run the full suite.

Inputs:

| Input                       | Default            | Description                                            |
| --------------------------- | ------------------ | ------------------------------------------------------ |
| `node_rev`                  | `master`           | `cardano-node` revision.                               |
| `cli_rev`                   | (empty)            | `cardano-cli` revision, optional.                      |
| `allow_unstable_error_msgs` | `false`            | Let tests pass with unstable error messages.           |

## Running Locally

### Full Leios Regression Run

Run the commands below from the repo root.

Inside a container. Preferred, as no local Nix is needed.

```sh
./runner/runc.sh --env-file=runner/env_leios -- ./runner/regression.sh
```

Or directly on the host. Local Nix is needed.

```sh
./runner/load-gh-env.sh runner/env_leios ./runner/regression.sh
```

Pass `VAR=VALUE` arguments before `./runner/regression.sh` to override preset values
such as `TX_TPS` and `SESSION_TIMEOUT`, or to select a different node revision:

```sh
./runner/runc.sh --env-file=runner/env_leios -- TX_TPS=10 ./runner/regression.sh
./runner/load-gh-env.sh runner/env_leios NODE_REV=my-leios-branch SESSION_TIMEOUT=10h \
  ./runner/regression.sh
```

Results land in `run_workdir`.

## Analyzing Failures

### Locally

In AI agent:

```text
/analyze-failures
```

### In CI

On a failed testrun the workflow runs the analysis automatically and surfaces it in

* the **run summary** of the workflow run, and a foldable `Preliminary failure analysis`
  group in the log of the `Read failure analysis into env` step,
* `failure_analysis.md` in the `testrun-files` artifact.
