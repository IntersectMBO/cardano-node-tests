Testnet Bootstrap
=================

Configuration
-------------

* Copy and rename this directory, for example to `preview_bootstrap`.
* Visit <https://book.world.dev.cardano.org/environments.html>
  and download the genesis and configuration files.
* Replace the empty placeholder files in this directory with the downloaded files, preserving the original file names.
* Ensure that `config-relay1.json` references the correct genesis file names (these typically differ from the downloaded names).

Prerequisites
-------------

Use the DevOps Nix shell, or put prebuilt Cardano binaries and PostgreSQL
tools on `PATH`.

Faucet
------

* If you already have a testnet address, create `shelley/faucet.addr` with the address,
  and add `shelley/faucet.vkey` and `shelley/faucet.skey` with the corresponding keys.
* **Or** run the `faucet_setup.sh` script. Export `TESTNET_NAME` and optionally `APIKEY` before running it.

Running the Node
----------------

* Run the `run_relay1.sh` script.
* Wait until the node is fully synced (you can monitor progress from another terminal).

Running db-sync
---------------

* From the bootstrap directory, set the node socket and PostgreSQL connection settings:

    ```sh
    export CARDANO_NODE_SOCKET_PATH="$PWD/relay1.socket"
    export PGHOST=localhost PGPORT=5432 PGUSER=postgres
    ```

* For a fresh sync, start PostgreSQL and create the database and `pgpass`:

    ```sh
    mkdir -p ~/tmp
    /path/to/cardano-node-tests-repo/scripts/postgres-start.sh ~/tmp/postgres-for-testnet/
    ./postgres-setup.sh
    ```

  If you already have a synced PostgreSQL database and matching `db-sync/` state, start that database and skip `postgres-setup.sh`.

* Start db-sync **only after the node is fully synced**:

    ```sh
    ./run_dbsync.sh
    ```

* Wait until db-sync has fully synced, then stop db-sync to keep its `db-sync/`
  state consistent with the database dump. While PostgreSQL is still running,
  save the dump beside `pgpass` and `relay1-db/`:

    ```sh
    (umask 077; PGPASSFILE="$PWD/pgpass" pg_dump --format=custom --dbname=dbsync0 \
      --file=dbsync.dump.tmp && mv dbsync.dump.tmp dbsync.dump)
    ```

  You can now stop PostgreSQL (`pg_ctl -D ~/tmp/postgres-for-testnet/data -m fast stop`)
  and the relay. To migrate an existing bootstrap
  that used a separate PostgreSQL server, dump `dbsync0` from that server using
  its connection settings. The first line of the bootstrap `pgpass` must use
  `localhost:5432:dbsync0:postgres:` followed by the password (the template uses `secret`).

Running Tests
-------------

Run from the `cardano-node-tests` repository. Set `DBSYNC_REV` to a version
compatible with the saved db-sync state, or omit it for node-only testing:

```sh
BOOTSTRAP_DIR="$PWD/preview_bootstrap" DBSYNC_REV=13.8.0.0 ./runner/regression.sh
./runner/runc.sh -- BOOTSTRAP_DIR="$PWD/preview_bootstrap" DBSYNC_REV=13.8.0.0 ./runner/regression.sh
```

For a bootstrap directory outside the repository, mount it with
`--extra-mount=HOST_PATH:CONTAINER_PATH:ro` and set `BOOTSTRAP_DIR` to the
container path. The bootstrap directory can be read-only.

Both runs start their own PostgreSQL on `localhost` and restore `dbsync.dump`
before starting the relay. No separately running PostgreSQL server is needed.
If port `5432` is in use, pass `PGPORT` with a free port and use the same port
in the bootstrap `pgpass`. Use a PostgreSQL version that can read the dump:
the same major version as `pg_dump`, or a newer one.
