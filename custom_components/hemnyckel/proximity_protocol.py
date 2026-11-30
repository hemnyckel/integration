"""Protocol v1 for the door node — pure functions, no Home Assistant.

Kept separate from ``proximity.py`` so the wire format can be tested without an
HA install. The firmware in ``node/`` implements exactly this, and
``docs/proximity.md`` is the reference both are written against.

Signatures are ECDSA P-256 over the 32-byte SHA-256 digest — prehashed. Signing
the message instead of the digest is the single easiest way to make a
correct-looking protocol verify nothing.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from typing import Any

NODE_SERVICE_UUID = "48454d4e-594b-4c4b-8000-000000000001"
HELLO_UUID = "48454d4e-594b-4c4b-8000-000000000002"
OFFER_UUID = "48454d4e-594b-4c4b-8000-000000000003"

PROTO_VERSION = 1
PRESENCE_UNKNOWN = 0xFF
PRESENCE_LABELS = {0: "no", 1: "yes"}

OFFER_HEADER_LEN = 43


def door_id_for(lock_entity_id: str) -> bytes:
    """A door's identity is derived from its lock entity, never invented."""
    return hashlib.sha256(f"hemnyckel-door:{lock_entity_id}".encode()).digest()[:8]


def offer_digest(
    door_id: bytes, counter: int, epoch: bytes, nonce: bytes, presence: int
) -> bytes:
    """What the node signs."""
    return hashlib.sha256(
        b"HKN1-offer"
        + door_id
        + counter.to_bytes(4, "little")
        + epoch
        + nonce
        + bytes([presence])
    ).digest()


def unlock_digest(
    door_id: bytes,
    counter: int,
    epoch: bytes,
    node_nonce: bytes,
    client_nonce: bytes,
    device_id: bytes,
) -> bytes:
    """What the phone signs, built from a node's offer."""
    return hashlib.sha256(
        b"HKN1-unlock"
        + door_id
        + counter.to_bytes(4, "little")
        + epoch
        + node_nonce
        + client_nonce
        + device_id
    ).digest()


def hello_frame(device_id: bytes, client_nonce: bytes) -> bytes:
    if not 1 <= len(device_id) <= 32:
        raise ValueError("device_id must be 1..32 bytes")
    if len(client_nonce) != 16:
        raise ValueError("client_nonce must be 16 bytes")
    return bytes([PROTO_VERSION, len(device_id)]) + device_id + client_nonce


@dataclass
class Offer:
    door_id: bytes
    counter: int
    epoch: bytes
    node_nonce: bytes
    presence: int
    uptime_ms: int
    signature: bytes

    @classmethod
    def parse(cls, blob: bytes) -> "Offer":
        if len(blob) < OFFER_HEADER_LEN or blob[0] != PROTO_VERSION:
            raise ValueError(f"not an offer frame ({len(blob)} bytes)")
        sig_len = blob[42]
        if len(blob) != OFFER_HEADER_LEN + sig_len:
            raise ValueError("offer length does not match sig_len")
        return cls(
            door_id=blob[1:9],
            counter=int.from_bytes(blob[9:13], "little"),
            epoch=blob[13:21],
            node_nonce=blob[21:37],
            presence=blob[37],
            uptime_ms=int.from_bytes(blob[38:42], "little"),
            signature=blob[43:],
        )

    def digest(self) -> bytes:
        return offer_digest(
            self.door_id, self.counter, self.epoch, self.node_nonce, self.presence
        )

    def verify(self, node_pubkey_hex: str) -> bool:
        """ECDSA P-256 over the prehashed digest. Raises when it does not hold."""
        from cryptography.hazmat.primitives import hashes
        from cryptography.hazmat.primitives.asymmetric import ec
        from cryptography.hazmat.primitives.asymmetric.utils import Prehashed

        key = ec.EllipticCurvePublicKey.from_encoded_point(
            ec.SECP256R1(), bytes.fromhex(node_pubkey_hex)
        )
        key.verify(self.signature, self.digest(), ec.ECDSA(Prehashed(hashes.SHA256())))
        return True

    def as_response(self, *, signature_valid: bool | None) -> dict[str, Any]:
        return {
            "door_id": self.door_id.hex(),
            "counter": self.counter,
            "node_epoch": self.epoch.hex(),
            "node_nonce": self.node_nonce.hex(),
            "presence": PRESENCE_LABELS.get(self.presence, "unknown"),
            "uptime_ms": self.uptime_ms,
            "signature_valid": signature_valid,
        }


def build_offer(
    door_id: bytes,
    counter: int,
    epoch: bytes,
    node_nonce: bytes,
    presence: int,
    uptime_ms: int,
    signature: bytes,
) -> bytes:
    """Byte-for-byte what the firmware emits. Used by the tests and the PoC."""
    return (
        bytes([PROTO_VERSION])
        + door_id
        + counter.to_bytes(4, "little")
        + epoch
        + node_nonce
        + bytes([presence])
        + uptime_ms.to_bytes(4, "little")
        + bytes([len(signature)])
        + signature
    )
