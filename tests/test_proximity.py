"""Unit tests for the door-node protocol — no Home Assistant needed.

The vectors here are the contract between three implementations: the firmware in
``node/``, the PoC client in ``node/tools/`` and the integration. A digest that
changes byte order, or a signature taken over the message instead of the
prehashed digest, fails here rather than at a door.
"""

from __future__ import annotations

import importlib.util
import pathlib
import sys
import unittest

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import Prehashed

PROTOCOL_PATH = (
    pathlib.Path(__file__).resolve().parents[1]
    / "custom_components"
    / "hemnyckel"
    / "proximity_protocol.py"
)
spec = importlib.util.spec_from_file_location("hemnyckel_proximity_protocol", PROTOCOL_PATH)
assert spec is not None and spec.loader is not None
protocol = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = protocol  # dataclasses needs the module registered
spec.loader.exec_module(protocol)

LOCK_ENTITY = "lock.ytterdorren"
DOOR_ID = bytes.fromhex("ed506b18f77420db")
EPOCH = bytes.fromhex("0011223344556677")
NODE_NONCE = bytes.fromhex("8899aabbccddeeff8899aabbccddeeff")
CLIENT_NONCE = bytes.fromhex("0102030405060708090a0b0c0d0e0f10")


def _public_hex(key: ec.EllipticCurvePrivateKey) -> str:
    return key.public_key().public_bytes(
        encoding=serialization.Encoding.X962,
        format=serialization.PublicFormat.UncompressedPoint,
    ).hex()


def _signed_offer(key: ec.EllipticCurvePrivateKey, *, counter: int = 7, presence: int = 0xFF):
    digest = protocol.offer_digest(DOOR_ID, counter, EPOCH, NODE_NONCE, presence)
    signature = key.sign(digest, ec.ECDSA(Prehashed(hashes.SHA256())))
    return protocol.build_offer(DOOR_ID, counter, EPOCH, NODE_NONCE, presence, 1234, signature)


class DoorIdTest(unittest.TestCase):
    def test_door_id_is_derived_from_the_lock_entity(self) -> None:
        self.assertEqual(protocol.door_id_for(LOCK_ENTITY), DOOR_ID)

    def test_door_id_differs_per_door(self) -> None:
        self.assertNotEqual(
            protocol.door_id_for("lock.ytterdorren"),
            protocol.door_id_for("lock.kallardorren"),
        )


class DigestVectorTest(unittest.TestCase):
    """Hardcoded vectors: little-endian counter, presence as one byte."""

    def test_offer_digest(self) -> None:
        self.assertEqual(
            protocol.offer_digest(DOOR_ID, 7, EPOCH, NODE_NONCE, 0xFF).hex(),
            "6e6c52f94dfba4621417ddb9cff2b7188d231d6403ef749ec3155f660b6ae925",
        )

    def test_unlock_digest(self) -> None:
        self.assertEqual(
            protocol.unlock_digest(
                DOOR_ID, 7, EPOCH, NODE_NONCE, CLIENT_NONCE, b"poc-device"
            ).hex(),
            "e8db5c4d1f3a3ba9fc448e59b57011a7a970cb8713aa0d4b459c528aafd83707",
        )


class HelloFrameTest(unittest.TestCase):
    def test_layout(self) -> None:
        frame = protocol.hello_frame(b"poc-device", CLIENT_NONCE)
        self.assertEqual(frame[0], protocol.PROTO_VERSION)
        self.assertEqual(frame[1], len(b"poc-device"))
        self.assertEqual(frame[2:12], b"poc-device")
        self.assertEqual(frame[12:], CLIENT_NONCE)

    def test_rejects_bad_sizes(self) -> None:
        with self.assertRaises(ValueError):
            protocol.hello_frame(b"", CLIENT_NONCE)
        with self.assertRaises(ValueError):
            protocol.hello_frame(b"x" * 33, CLIENT_NONCE)
        with self.assertRaises(ValueError):
            protocol.hello_frame(b"device", b"short")


class OfferFrameTest(unittest.TestCase):
    def setUp(self) -> None:
        self.key = ec.generate_private_key(ec.SECP256R1())
        self.pubkey = _public_hex(self.key)

    def test_roundtrip(self) -> None:
        offer = protocol.Offer.parse(_signed_offer(self.key))
        self.assertEqual(offer.door_id, DOOR_ID)
        self.assertEqual(offer.counter, 7)
        self.assertEqual(offer.epoch, EPOCH)
        self.assertEqual(offer.node_nonce, NODE_NONCE)
        self.assertEqual(offer.presence, 0xFF)
        self.assertEqual(offer.uptime_ms, 1234)

    def test_signature_verifies_over_the_prehashed_digest(self) -> None:
        offer = protocol.Offer.parse(_signed_offer(self.key))
        self.assertTrue(offer.verify(self.pubkey))

    def test_a_tampered_counter_does_not_verify(self) -> None:
        blob = bytearray(_signed_offer(self.key, counter=7))
        blob[9] = 8  # counter 7 -> 8
        with self.assertRaises(Exception):
            protocol.Offer.parse(bytes(blob)).verify(self.pubkey)

    def test_unknown_presence_is_unknown_not_false(self) -> None:
        offer = protocol.Offer.parse(_signed_offer(self.key))
        self.assertEqual(
            offer.as_response(signature_valid=True)["presence"], "unknown"
        )

    def test_absent_presence_reads_as_no(self) -> None:
        offer = protocol.Offer.parse(_signed_offer(self.key, presence=0))
        self.assertEqual(offer.as_response(signature_valid=True)["presence"], "no")

    def test_rejects_a_bad_frame(self) -> None:
        with self.assertRaises(ValueError):
            protocol.Offer.parse(b"\x01\x02")
        blob = bytearray(_signed_offer(self.key))
        blob[42] = 99  # sig_len no longer matches the frame
        with self.assertRaises(ValueError):
            protocol.Offer.parse(bytes(blob))


if __name__ == "__main__":
    unittest.main()
