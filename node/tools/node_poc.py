#!/usr/bin/env python3
"""Hemnyckel door node — PoC client.

Three things in one file, because P1/P2 need them together:

  ./node_poc.py selftest
  ./node_poc.py scan
  ./node_poc.py run --address <BLE-ADDR> --node-pubkey <HEX> [--key device.pem]

`selftest` proves the protocol logic with no hardware at all: it mints a node
key, builds and signs an offer, parses it back, then plays the phone and signs
the unlock payload. Use it in CI and before flashing anything.

`run` talks to a real node over BLE (needs `bleak` and a working adapter) and
prints the JSON body the relay will receive.

Signatures are ECDSA P-256 over the 32-byte SHA-256 digest — *prehashed*, not
over the message. Both sides must agree on that or nothing verifies.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import sys
from dataclasses import dataclass

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import Prehashed
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

SERVICE_UUID = "48454d4e-594b-4c4b-8000-000000000001"
HELLO_UUID = "48454d4e-594b-4c4b-8000-000000000002"
OFFER_UUID = "48454d4e-594b-4c4b-8000-000000000003"

PROTO_VERSION = 1


# --------------------------------------------------------------------------
# protocol
# --------------------------------------------------------------------------


def door_id_for(lock_entity_id: str) -> bytes:
    return hashlib.sha256(("hemnyckel-door:" + lock_entity_id).encode()).digest()[:8]


def offer_digest(door_id: bytes, counter: int, epoch: bytes, nonce: bytes, presence: int) -> bytes:
    msg = (
        b"HKN1-offer"
        + door_id
        + counter.to_bytes(4, "little")
        + epoch
        + nonce
        + bytes([presence])
    )
    return hashlib.sha256(msg).digest()


def unlock_digest(
    door_id: bytes,
    counter: int,
    epoch: bytes,
    node_nonce: bytes,
    client_nonce: bytes,
    device_id: bytes,
) -> bytes:
    msg = (
        b"HKN1-unlock"
        + door_id
        + counter.to_bytes(4, "little")
        + epoch
        + node_nonce
        + client_nonce
        + device_id
    )
    return hashlib.sha256(msg).digest()


def hello_frame(device_id: bytes, client_nonce: bytes) -> bytes:
    if not 1 <= len(device_id) <= 32:
        raise ValueError("device_id must be 1..32 bytes")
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
        if len(blob) < 43 or blob[0] != PROTO_VERSION:
            raise ValueError(f"bad offer frame ({len(blob)} bytes)")
        sig_len = blob[42]
        if len(blob) != 43 + sig_len:
            raise ValueError("offer length does not match sig_len")
        return cls(
            door_id=blob[1:9],
            counter=int.from_bytes(blob[9:13], "little"),
            epoch=blob[13:21],
            node_nonce=blob[21:37],
            presence=blob[37],
            uptime_ms=int.from_bytes(blob[38:42], "little"),
            signature=blob[43 : 43 + sig_len],
        )

    def verify(self, node_pub: ec.EllipticCurvePublicKey) -> None:
        digest = offer_digest(
            self.door_id, self.counter, self.epoch, self.node_nonce, self.presence
        )
        node_pub.verify(self.signature, digest, ec.ECDSA(Prehashed(hashes.SHA256())))

    def payload(self, device_id: bytes, client_nonce: bytes, device_key: ec.EllipticCurvePrivateKey) -> dict:
        digest = unlock_digest(
            self.door_id,
            self.counter,
            self.epoch,
            self.node_nonce,
            client_nonce,
            device_id,
        )
        sig = device_key.sign(digest, ec.ECDSA(Prehashed(hashes.SHA256())))
        return {
            "device_id": device_id.decode(),
            "counter": self.counter,
            "node_epoch": self.epoch.hex(),
            "node_nonce": self.node_nonce.hex(),
            "client_nonce": client_nonce.hex(),
            "presence": {0: False, 1: True}.get(self.presence, None),
            "node_sig": self.signature.hex(),
            "sig": sig.hex(),
        }


# --------------------------------------------------------------------------
# keys
# --------------------------------------------------------------------------


def load_or_create_device_key(path: str) -> ec.EllipticCurvePrivateKey:
    if os.path.exists(path):
        with open(path, "rb") as fh:
            return serialization.load_pem_private_key(fh.read(), password=None)
    key = ec.generate_private_key(ec.SECP256R1())
    pem = key.private_bytes(
        Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
    )
    with open(path, "wb") as fh:
        fh.write(pem)
    os.chmod(path, 0o600)
    print(f"[key] wrote a new device key to {path}", file=sys.stderr)
    return key


def pub_from_hex(raw_hex: str) -> ec.EllipticCurvePublicKey:
    return ec.EllipticCurvePublicKey.from_encoded_point(
        ec.SECP256R1(), bytes.fromhex(raw_hex)
    )


# --------------------------------------------------------------------------
# selftest
# --------------------------------------------------------------------------


def selftest() -> int:
    node_key = ec.generate_private_key(ec.SECP256R1())
    device_key = ec.generate_private_key(ec.SECP256R1())

    door_id = door_id_for("lock.ytterdorren")
    epoch = os.urandom(8)
    node_nonce = os.urandom(16)
    counter = 7
    presence = 0xFF

    digest = offer_digest(door_id, counter, epoch, node_nonce, presence)
    sig = node_key.sign(digest, ec.ECDSA(Prehashed(hashes.SHA256())))

    blob = (
        bytes([PROTO_VERSION])
        + door_id
        + counter.to_bytes(4, "little")
        + epoch
        + node_nonce
        + bytes([presence])
        + (1234).to_bytes(4, "little")
        + bytes([len(sig)])
        + sig
    )

    offer = Offer.parse(blob)
    offer.verify(node_key.public_key())

    client_nonce = os.urandom(16)
    body = offer.payload(b"poc-device", client_nonce, device_key)

    # the relay side: verify the device signature over the same digest
    udigest = unlock_digest(
        door_id, counter, epoch, node_nonce, client_nonce, b"poc-device"
    )
    device_key.public_key().verify(
        bytes.fromhex(body["sig"]), udigest, ec.ECDSA(Prehashed(hashes.SHA256()))
    )

    assert body["presence"] is None, "0xFF must decode as unknown, not false"

    print("selftest: PASS")
    print(json.dumps(body, indent=2))
    return 0


# --------------------------------------------------------------------------
# BLE
# --------------------------------------------------------------------------


async def scan() -> int:
    from bleak import BleakScanner

    print("scanning for Hemnyckel nodes (5 s)...")
    found = await BleakScanner.discover(timeout=5.0, return_adv=True)
    hits = 0
    for addr, (dev, adv) in found.items():
        if SERVICE_UUID.lower() in [str(u).lower() for u in (adv.service_uuids or [])]:
            hits += 1
            print(f"  {addr}  {dev.name or '?'}  rssi={adv.rssi}")
    if not hits:
        print("  (none — is the node powered and advertising?)")
    return 0 if hits else 1


async def run(
    address: str,
    node_pubkey: str,
    key_path: str,
    relay: str | None = None,
    token: str | None = None,
    door: str = "front",
) -> int:
    from bleak import BleakClient

    node_pub = pub_from_hex(node_pubkey)
    device_key = load_or_create_device_key(key_path)
    device_id = os.environ.get("HEMNYCKEL_DEVICE_ID", "poc-device").encode()
    client_nonce = os.urandom(16)

    offer_future: asyncio.Future = asyncio.get_event_loop().create_future()

    def on_offer(_char, data: bytearray) -> None:
        if not offer_future.done():
            offer_future.set_result(bytes(data))

    async with BleakClient(address) as client:
        print(f"[ble] connected to {address}", file=sys.stderr)
        await client.start_notify(OFFER_UUID, on_offer)
        await client.write_gatt_char(
            HELLO_UUID, hello_frame(device_id, client_nonce), response=True
        )
        blob = await asyncio.wait_for(offer_future, timeout=10.0)

    offer = Offer.parse(blob)
    offer.verify(node_pub)
    print(
        f"[offer] counter={offer.counter} presence={offer.presence:#04x} "
        f"uptime={offer.uptime_ms} ms",
        file=sys.stderr,
    )

    body = offer.payload(device_id, client_nonce, device_key)
    body["attest"] = None  # App Attest lands in P5
    body["door"] = door

    if relay and token:
        answer = post_json(
            f"{relay.rstrip('/')}/api/proximity/unlock", token, body
        )
        print(json.dumps(answer, indent=2))
    else:
        print(json.dumps(body, indent=2))
    return 0


def post_json(url: str, token: str, payload: dict) -> dict:
    """POST with a bearer token, returning the JSON body or an error detail."""
    import urllib.error
    import urllib.request

    request = urllib.request.Request(
        url,
        data=json.dumps(payload).encode(),
        method="POST",
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {token}",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=20) as response:
            return json.loads(response.read() or b"{}")
    except urllib.error.HTTPError as err:
        try:
            detail = json.loads(err.read() or b"{}")
        except ValueError:
            detail = {}
        return {"status": err.code, "detail": detail.get("detail")}


# --------------------------------------------------------------------------


def main() -> int:
    ap = argparse.ArgumentParser(description="Hemnyckel door node PoC client")
    sub = ap.add_subparsers(dest="cmd", required=True)

    sub.add_parser("selftest", help="verify the protocol with no hardware")
    sub.add_parser("scan", help="look for nodes")

    r = sub.add_parser("run", help="talk to a real node")
    r.add_argument("--address", required=True)
    r.add_argument("--node-pubkey", required=True, help="65-byte uncompressed point, hex")
    r.add_argument("--key", default="device.pem")
    r.add_argument("--relay", help="relay base URL, e.g. http://172.16.110.119:8099")
    r.add_argument("--token", help="this device's bearer token (from /api/pair)")
    r.add_argument("--door", default="front", help="relay door id")

    args = ap.parse_args()

    if args.cmd == "selftest":
        return selftest()
    if args.cmd == "scan":
        return asyncio.run(scan())
    return asyncio.run(
        run(args.address, args.node_pubkey, args.key, args.relay, args.token, args.door)
    )


if __name__ == "__main__":
    sys.exit(main())
