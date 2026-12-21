"""The node BLS (Leios voting) keys, shared by the BLS tests.

Holds what the key files look like, what the ledger reports for a registered key, and
the two facts that follow from the key being registered on chain - how long it stays
honoured, and when the Leios committee starts holding it.

The scheme is BLS12-381 in its minimal signature size variant. Verification keys in G2
are 96 bytes compressed or 192 bytes uncompressed. CIP-0164 Appendix B describes the
compressed on-chain encodings::

    leios_bls_verification_key = bytes .size 96
    leios_bls_signature        = bytes .size 48
    leios_bls_pop              = bytes .size 48

The signing key is a 32 byte scalar. It never goes on chain, so the CIP says nothing
about it.
"""

import dataclasses
import math
import pathlib as pl

from cardano_clusterlib import clusterlib

from cardano_node_tests.tests import issues
from cardano_node_tests.utils import clusterlib_utils
from cardano_node_tests.utils import helpers
from cardano_node_tests.utils import node_consistency

# Verification key and proof of possession sizes in pool registration certificates,
# in bytes. cardano-base #708 switched both from compressed to uncompressed encoding.
KEY_PROOF_LENGTHS = ((96, 48), (192, 96))

# Dijkstra POOLUPDATE applies re-registrations after SNAP (cardano-ledger #6310).
# The second boundary records the update in mark, and the third seats that snapshot.
BLS_UPDATE_MARK_EPOCHS = 2
BLS_ACTIVATION_EPOCHS = BLS_UPDATE_MARK_EPOCHS + 1


@dataclasses.dataclass(frozen=True)
class KeySpec:
    """Expected properties of a generated BLS key."""

    envelope_type: str
    envelope_desc: str
    bech32_prefix: str
    # Supported sizes of the raw key material, in bytes
    key_lengths: tuple[int, ...]


VKEY_SPEC = KeySpec(
    envelope_type="BlsVerificationKey_bls12-381-BLS-Signature-Minimal-Signature-Size",
    envelope_desc="BLS12-381 verification key",
    bech32_prefix="bls_vk1",
    key_lengths=(96, 192),
)
SKEY_SPEC = KeySpec(
    envelope_type="BlsSigningKey_bls12-381-BLS-Signature-Minimal-Signature-Size",
    envelope_desc="BLS12-381 signing key",
    bech32_prefix="bls_sk1",
    key_lengths=(32,),
)


def _get_envelope_spec(*, envelope: dict[str, str], spec: KeySpec) -> KeySpec:
    """Return the expected spec, allowing the legacy CLI type spelling typo."""
    legacy_type = spec.envelope_type.replace("Minimal", "Mininimal")
    if envelope["type"] == legacy_type:
        spec = dataclasses.replace(spec, envelope_type=legacy_type)
    return spec


def check_envelope_key(*, key_file: pl.Path, spec: KeySpec) -> bytes:
    """Check that the file is a BLS key text envelope of the expected kind.

    Accepts both ``Minimal`` and legacy ``Mininimal`` type spellings, as
    experimental CLI builds cannot be distinguished by version alone.

    Args:
        key_file: A path to the key file.
        spec: The expected properties of the key.

    Returns:
        bytes: The raw key material.
    """
    envelope = clusterlib_utils.load_envelope(envelope_file=key_file)
    expected_spec = _get_envelope_spec(envelope=envelope, spec=spec)
    assert envelope["type"] == expected_spec.envelope_type, envelope
    assert envelope["description"] == expected_spec.envelope_desc, envelope

    key: bytes = clusterlib_utils.decode_envelope_cbor(envelope=envelope)
    assert len(key) in expected_spec.key_lengths, f"Unexpected key length: {len(key)}"

    return key


def check_bech32_key(*, key_file: pl.Path, spec: KeySpec) -> bytes:
    """Check that the file is a bech32 encoded BLS key of the expected kind.

    Args:
        key_file: A path to the key file.
        spec: The expected properties of the key.

    Returns:
        bytes: The raw key material.
    """
    key_bech32 = key_file.read_text().strip()
    assert key_bech32.startswith(spec.bech32_prefix), key_bech32

    key = bytes.fromhex(helpers.decode_bech32(bech32=key_bech32))
    assert len(key) in spec.key_lengths, f"Unexpected key length: {len(key)}"

    return key


def get_vkey_hex(*, vkey_file: pl.Path) -> str:
    """Return the raw BLS verification key of a key file, hex encoded.

    The ledger reports a registered key as hex, while the key file stores it CBOR-wrapped
    inside a text envelope. Keep the key's compressed or uncompressed encoding. Check
    the envelope so that a signing key passed here by mistake is rejected.

    Args:
        vkey_file: A path to the BLS verification key file.

    Returns:
        str: The hex encoded verification key.
    """
    return check_envelope_key(key_file=vkey_file, spec=VKEY_SPEC).hex()


def get_bls_pub_key(*, bls_key_state: dict | None) -> str | None:
    """Return the hex encoded BLS verification key of a key state record.

    Both the ``spsBlsKey`` of a pool and the ``key`` of a Leios committee seat are a key
    with its registration epoch, and either can be missing - a pool doesn't have to have
    a BLS key. The ledger reports ``bksKey`` as hex directly or as a record containing
    ``blsPubKey`` on older branches.

    Args:
        bls_key_state: A BLS key state record, or `None` when there is none.

    Returns:
        str | None: The hex encoded verification key, or `None` when there is no key.
    """
    key = (bls_key_state or {}).get("bksKey")
    if isinstance(key, str):
        return key
    return (key or {}).get("blsPubKey")


def get_pool_state_bls_key(*, pool_params: dict) -> dict | None:
    """Read the BLS key and registration epoch from CLI pool-state parameters.

    The CLI can emit ``key`` and ``registeredIn``. Normalize those fields to the
    ledger-state names used by the BLS checks.

    Args:
        pool_params: Pool parameters returned by ``query pool-state``.

    Returns:
        The BLS key state in ledger format, or ``None`` if there is no key.
    """
    bls_key = helpers.get_pool_param("spsBlsKey", pool_params=pool_params)
    if bls_key is not None and "key" in bls_key:
        return {"bksKey": bls_key["key"], "bksRegisteredIn": bls_key["registeredIn"]}
    return bls_key


def get_registered_bls_key(*, cluster_obj: clusterlib.ClusterLib, pool_id: str) -> dict:
    """Return the BLS key state the ledger holds for a pool.

    Args:
        cluster_obj: An instance of `clusterlib.ClusterLib`.
        pool_id: An ID of the stake pool (Bech32-encoded or hex-encoded).

    Returns:
        dict: The key and its registration epoch in ledger format, or an empty dict
            when the pool has no registered BLS key.
    """
    pool_params = cluster_obj.g_query.get_pool_state(stake_pool_id=pool_id).pool_params
    return get_pool_state_bls_key(pool_params=pool_params) or {}


def get_max_key_age(*, cluster_obj: clusterlib.ClusterLib) -> int:
    """Return the BLS key lifetime in epochs, as the ledger derives it from genesis.

    Args:
        cluster_obj: An instance of `clusterlib.ClusterLib`.

    Returns:
        int: The number of epochs a registered BLS key is honoured for.
    """
    genesis = cluster_obj.genesis
    kes_lifetime = int(genesis["maxKESEvolutions"]) * int(genesis["slotsPerKESPeriod"])
    return math.ceil(kes_lifetime / int(genesis["epochLength"])) + 2


def reregister_cluster_pool(
    *,
    cluster_obj: clusterlib.ClusterLib,
    pool_rec: dict,
    pool_name: str,
    pool_id: str,
    bls_skey_file: pl.Path,
    tx_name: str,
    allow_xfail: bool = True,
) -> None:
    """Re-register a cluster pool with a new BLS key, keeping everything else as it is.

    Xfails, unless disabled by `allow_xfail`, on a cluster instance whose pools came from
    the genesis: the ledger records no occurrence of their VRF key hash, so the Dijkstra
    `POOL` rule rejects the update with `VRFKeyHashAlreadyRegistered` even though the VRF
    key does not change. Once the ledger populates the map on genesis injection, the
    rejection stops and the tests run.

    Args:
        cluster_obj: An instance of `clusterlib.ClusterLib`.
        pool_rec: The addresses and keys of the pool, from the cluster manager cache.
        pool_name: A name of the pool, e.g. ``node-pool1``.
        pool_id: An ID of the stake pool (Bech32-encoded or hex-encoded).
        bls_skey_file: A path to the BLS signing key file to register.
        tx_name: A name of the transaction.
        allow_xfail: Whether to xfail on the known `VRFKeyHashAlreadyRegistered` ledger
            issue instead of failing (optional, default True).
    """
    pool_data = clusterlib_utils.load_registered_pool_data(
        cluster_obj=cluster_obj, pool_name=f"rereg_{pool_name}", pool_id=pool_id
    )

    try:
        __, tx_raw_reg = clusterlib_utils.reregister_cluster_pool(
            cluster_obj=cluster_obj,
            name_template=tx_name,
            pool_data=pool_data,
            pool_rec=pool_rec,
            bls_skey_file=bls_skey_file,
        )
        node_consistency.check_tx_on_all_nodes(cluster_obj=cluster_obj, tx_raw_output=tx_raw_reg)
    except clusterlib.CLIError as excinfo:
        if not (allow_xfail and "VRFKeyHashAlreadyRegistered" in str(excinfo)):
            raise
        issues.ledger_6102.finish_test()
