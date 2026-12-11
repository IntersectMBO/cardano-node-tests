# cardano-node-tests

[![Ruff](https://img.shields.io/endpoint?url=https://raw.githubusercontent.com/astral-sh/ruff/main/assets/badge/v2.json)](https://github.com/astral-sh/ruff)

> **System and end-to-end (E2E) tests for cardano-node.**

📘 Check the [documentation site](https://tests.cardano.intersectmbo.org) for full usage guides, setup instructions, and details.

---

## 🚀 Running Tests with GitHub Actions

Run tests easily using GitHub Actions:

1. **Fork** this repository.

2. Enable GitHub Actions in your fork:

   * Go to `Settings` ➝ `Actions` ➝ `General` ➝ `Actions permissions`
   * Check ✅ `Allow all actions and reusable workflows`

3. Navigate to the `Actions` tab, then choose:

   * `01 Regression tests`, or
   * `02 Regression tests with db-sync`, or
   * `03 Upgrade tests`

4. Click `Run workflow` to start testing.

---

## 🖥️ Running Tests Locally

The preferred way is via `runner/runc.sh`, which builds a container image and runs tests inside it using **podman** or **docker**. If the host has `/nix`, it is bind-mounted into an Alpine container; otherwise a self-contained NixOS container is used — **no local Nix installation required**.

```sh
./runner/runc.sh ./runner/regression.sh
```

Run with clock skew on one pool node:

```sh
./runner/runc.sh -- TIME_DRIFT_POOL=1 TIME_DRIFT_SPEC='+0 x1.008' ./runner/regression.sh
```

Run a specific test:

```sh
./runner/runc.sh -- TEST_THREADS=0 CLUSTERS_COUNT=1 PYTEST_ARGS="-k test_minting_one_token" ./runner/regression.sh
```

Run the upgrade test suite with an environment file:

```sh
./runner/runc.sh --env-file=runner/env_nightly_upgrade -- CI_BYRON_CLUSTER=false ./runner/node_upgrade.sh
```

A specific Linux distro can be selected (Ubuntu, Debian, Linux Mint, or NixOS):

```sh
./runner/runc.sh --ubuntu-container=24.04 -- ./runner/regression.sh
```

Use `--no-nix` to run in Alpine without mounting `/nix`, or combine it with
an explicit Ubuntu, Debian, or Mint image. Supply prebuilt binaries via `NODE_TAR_URL` or `.bin`:

```sh
./runner/runc.sh --no-nix -- NODE_TAR_URL="file://$PWD/node.tar.gz" ./runner/regression.sh
```

> ℹ️ Run `./runner/runc.sh` without arguments to see all available options.

Alternatively, run regression tests directly on the host:

```sh
./runner/regression.sh
```

Without Nix, put `jq`, Python 3.13 or later (with `venv`), `uv`, `curl` and `xz` on `PATH`.
Supply the Cardano binaries with `NODE_TAR_URL` or `.bin`.
Source builds still require Nix. For db-sync without Nix, set `DBSYNC_REV` and
use a release tarball (`DBSYNC_TAR_URL`) or prebuilt binaries in `.bin`.
PostgreSQL is included in the container images; for a host run, put its server
and client tools on `PATH`. Public-testnet db-sync runs with `BOOTSTRAP_DIR`
reuse the PostgreSQL instance prepared during bootstrap.

On compatible Linux environments, including Alpine, test setup installs
`cardano-n2n-submit` from PyPI. With a manual `uv sync`, select it using
`--extra n2n-submit`.

To run the upgrade test suite directly (requires Nix):

```sh
./runner/load-gh-env.sh runner/env_nightly_upgrade CI_BYRON_CLUSTER=false ./runner/node_upgrade.sh
```

### Analyzing Failures

In AI agent, `/analyze-failures [run_dir]` triages a finished run (`run_workdir` by default, also artifacts downloaded from a CI run) and answers where a run's logs and artifacts live.

---

## 🧪 Running Individual Tests with Custom Binaries

1. Create the `.bin` directory in the repo root and add your custom `cardano-cli` /
   `cardano-node` / `cardano-db-sync` binaries there.

   > ⚠️ When running in a container via `runner/runc.sh`, `.bin` entries
   > must be statically linked binaries, or - for containers that bind-mount the
   > host `/nix` store (the default when the host has `/nix`) - symlinks pointing
   > directly into `/nix` or binaries whose dynamic dependencies all live under
   > `/nix`. A NixOS container has its own `/nix` store, so only statically linked
   > binaries work there. With `--no-nix`, copy regular binaries compatible with
   > the selected image into `.bin`; they must not reference `/nix`. The launcher
   > uses `file` and `readelf` on the host to check them. If `.bin` itself points
   > outside the repository, mount its target at the same path with `--extra-mount`.

2. Run a specific test:

   ```sh
   ./runner/runc.sh -- TEST_THREADS=0 CLUSTERS_COUNT=1 PYTEST_ARGS="-k 'test_minting_and_burning_sign[asset_name-build_raw-submit_cli]'" ./runner/regression.sh
   ```

3. Clean up by removing binaries from `.bin` after tests complete.

> ℹ️ **Pro Tip:** Enable full CLI command logging:
>
> ```sh
> PYTEST_ARGS="... --log-level=debug" ./runner/regression.sh
> ```

---

## 🔁 Persistent Local Testnet for Repeated Testing

For workflows requiring repeated test runs on a persistent testnet cluster:

1. Start a Nix shell:

   ```sh
   nix flake update --accept-flake-config --override-input cardano-node github:IntersectMBO/cardano-node/master
   nix develop --accept-flake-config
   ```

2. Set up the local test environment:

   ```sh
   make test-env
   ```

3. Activate the environment:

   ```sh
   source ./dev_workdir/activate
   ```

4. Launch the local testnet cluster:

   ```sh
   ./dev_workdir/local_fast/start-cluster
   ```

5. Run your tests:

   ```sh
   pytest -s -k test_minting_one_token cardano_node_tests/tests/tests_plutus
   pytest -s --log-level=debug -k test_minting_one_token cardano_node_tests/tests/tests_plutus
   ```

6. Stop the testnet cluster:

   ```sh
   ./dev_workdir/local_fast/stop-cluster
   ```

> ℹ️ **Pro Tip:** Next time, you can omit step 2 if the environment is already set up.

---

## ⚙️ Test Configuration Variables

You can fine-tune test runs using these environment variables:

| Variable                        | Description                                         |
| ------------------------------- | --------------------------------------------------- |
| `BOOTSTRAP_DIR`                 | Bootstrap testnet directory.                        |
| `CLUSTERS_COUNT`                | Number of clusters to launch (default: 9).          |
| `COMMAND_ERA`                   | CLI command target era.                             |
| `KEEP_CLUSTERS_RUNNING`         | Don't shut down clusters after tests.               |
| `MARKEXPR`                      | Marker expression for pytest filtering.             |
| `MAX_TESTS_PER_CLUSTER`         | Max tests per cluster (default: 8).                 |
| `NUM_POOLS`                     | Number of stake pools (default: 3).                 |
| `PORTS_BASE`                    | Starting port number for cluster services.          |
| `SCHEDULING_LOG`                | Path to scheduler log output.                       |
| `TESTNET_VARIANT`               | Name of the testnet variant to use.                 |
| `UTXO_BACKEND`                  | Backend type: `mem`, `disk`, `disklmdb` or `empty`. |
| `MIXED_UTXO_BACKENDS`           | List of UTXO backends for mixed setup.              |
| `ENABLE_TX_GENERATOR`           | Enable tx-generator (default: `false`).             |
| `ENABLE_TX_CENTRIFUGE`          | Enable tx-centrifuge (default: `false`).            |
| `ENABLE_TX_FIREHOSE`            | Enable tx-firehose (default: `false`).              |
| `PROTOCOL_VERSION`              | Cardano protocol version to use (default: `11`).    |
| `USE_GENESIS_MODE`              | Switch to using `GenesisMode` (default: `false`).   |
| `ALLOW_UNSTABLE_ERROR_MESSAGES` | Allow tests to pass with unstable error messages.   |

### Additional for `regression.sh`

| Variable              | Description                                              |
| --------------------- | -------------------------------------------------------- |
| `CARDANO_CLI_REV`     | `cardano-cli` version.                                   |
| `CI_BYRON_CLUSTER`    | Run cluster from Byron ➝ Conway (slow start).            |
| `DBSYNC_REV`          | `cardano-db-sync` version.                               |
| `NODE_REV`            | `cardano-node` version (default: `master`).              |
| `NODE_TAR_URL`        | URL of a `cardano-node` release tarball.                 |
| `TX_CENTRIFUGE_REV`   | `tx-centrifuge` version (default: `bench/leios-11.0.1`). |
| `TX_FIREHOSE_REV`     | `tx-firehose` version (default: `leios-main`).           |
| `PYTEST_ARGS`         | Extra options passed to pytest.                          |
| `TEST_THREADS`        | Number of pytest workers (default: `20`).                |
| `MONITOR_INTERVAL`    | Resource snapshot interval in seconds (default: `60`).   |
| `ENABLE_TCACHE_STATS` | Upload testrun stats to the tcache (default: `true`).    |
| `TESTRUN_NAME`        | Name the run and mark its stats upload as a release.     |
| `TIME_DRIFT_POOL`     | Pool (1-3) for libfaketime clock skew; unset = off.      |
| `TIME_DRIFT_SPEC`     | libfaketime `FAKETIME` string, e.g. `+0 x1.008`.         |
| `LIBFAKETIME_PATH`    | Override path to `libfaketimeMT.so.1`.                   |

### 💡 Usage Examples

Run with 6 pools and mixed networking:

```sh
NUM_POOLS=6 ./runner/regression.sh
```

Run selective tests with filtering:

```sh
TEST_THREADS=15 PYTEST_ARGS="-k 'test_stake_pool_low_cost or test_reward_amount'" MARKEXPR="not long" ./runner/regression.sh
```

Run on preview testnet with specific node revision:

```sh
NODE_REV=10.6.3 BOOTSTRAP_DIR=~/tmp/preview_config/ ./runner/regression.sh
```

Test a release artifact inside Ubuntu (use the tarball for your architecture):

```sh
./runner/runc.sh --ubuntu-container=24.04 -- \
  NODE_TAR_URL=https://github.com/IntersectMBO/cardano-node/releases/download/11.1.3/cardano-node-11.1.3-linux-amd64.tar.gz \
  ./runner/regression.sh
```

For a smoke run without Nix on Ubuntu, Linux Mint, and Debian with separate artifacts per distro:

```sh
./scripts/test_release_assets.sh \
  --url=https://github.com/IntersectMBO/cardano-node/releases/download/11.1.3/cardano-node-11.1.3-linux-amd64.tar.gz \
  --artifacts-dir=./release-artifacts
```

Repeat `--env-file=PATH` to pass environment files to each run.

`NODE_TAR_URL` takes precedence over `NODE_REV`. `.bin` can supply other tools, but
cannot contain executables named `cardano-node`, `cardano-cli`, `cardano-submit-api`,
or `bech32`.
`CARDANO_CLI_REV` can still override the bundled CLI.

For a GitHub draft release, download the asset while signed in and set
`NODE_TAR_URL=file:///absolute/path/to/cardano-node-linux-amd64.tar.gz`.
Keep the tarball outside `run_workdir`. If using `runc.sh`, use a path visible inside the container.
`test_release_assets.sh` accepts the same file URL and mounts the tarball read-only for each run.

> ℹ️ **Pro Tip:** Prefix any direct `regression.sh` command with `./runner/runc.sh --` to run it in a container.

---

## 💻 Local Development for Test Authors

While the setup described in [Persistent Local Testnet for Repeated Testing](#-persistent-local-testnet-for-repeated-testing) is sufficient for most test development, test authors may require a more customizable environment, such as editable installs, different testnet variants, or multiple testnet cluster instances.

> Install [Nix](https://github.com/input-output-hk/cardano-node-wiki/wiki/building-the-node-using-nix) and [uv](https://docs.astral.sh/uv/getting-started/installation/) before proceeding.

### Set Up Python Environment

```sh
make install
```

### Activate Dev Environment

```sh
cd ../cardano-node
git checkout <tag>
cd ../cardano-node-tests
make update-node-bins repo=../cardano-node
source .source.dev
```

### Validate Dev Environment

```sh
make check-dev-env
```

### Start Development Testnet Cluster

```sh
make cluster-scripts
make start-cluster
```

The default cluster variant is `local_fast`. Override with `TESTNET_VARIANT=<variant>`, e.g. `make cluster-scripts TESTNET_VARIANT=local_slow`.

Keys and configs are stored under `/var/tmp/cardonnay-of-$USER/state-cluster0`.

### Run Individual Tests

```sh
pytest -k "test_missing_tx_out or test_multiple_same_txins" cardano_node_tests
pytest -m smoke cardano_node_tests/tests/test_cli.py
```

### Run Linters

```sh
make lint
```

> ℹ️ **Pro Tip:** Run `make init-lint` to initialize linters and activate Git hooks.

### Reinstall `cardano-clusterlib` in Editable Mode

```sh
make reinstall-editable repo=../cardano-clusterlib-py
```

> ⚠️ After each dependencies update, repeat the step above to retain dev mode.

### Update uv Lockfile

This step is required after modifying dependencies in `pyproject.toml`.

```sh
make update-uv-lock
```

### Build and Deploy Documentation

```sh
make doc
```

---

## 🤝 Contributing

* Follow the [Google Python Style Guide](https://google.github.io/styleguide/pyguide.html).
* See [CONTRIBUTING.md](https://github.com/IntersectMBO/cardano-node-tests/blob/master/CONTRIBUTING.md) for full guidelines.
