# Proximity unlock — the door node

Status: **PoC, model B, ytterdörren.**

How a phone that walks up to the door can open it, without replacing the locks
and without trusting an unauthenticated beacon.

---

## 1. Decision record

### What we are building

A small BLE node (ESP32-C3 SuperMini) next to each door. The node holds its own
key and hands out a **signed offer**. The phone signs a **challenge** built from
that offer, and the relay verifies both signatures plus policy before it calls
`lock.unlock` on the existing Nimly lock.

The node has **no network connection**. It cannot open anything, and it cannot
be reached from outside the door. It can only say: *"I am this door, this is a
fresh nonce, and (if fitted) someone is standing here."*

### What we rejected, and why

| Option | Why not |
|---|---|
| **UWB / Aliro lock (model A)** | Passive, hands-free, cryptographically proven distance. But it requires replacing the lock with an Aliro-certified unit in **euro profile**, which does not exist yet (Aqara U400 and Ultraloq Bolt Mission are deadbolt format). The locks were just installed. |
| **iBeacon-only trigger** | A beacon is a static string in the clear. It can be cloned for €10, and iOS throttles background ranging to roughly once a minute — it fails both the security test and the "works every time" test. |
| **BLE scanning for phone MAC** | iOS randomises its address every ~15 minutes. Identity requires the IRK, which is a per-phone extraction chore. |
| **Home Key on the existing lock** | Nimly has no NFC secure-element path, and Home Key needs a certified lock. |

### The threat model

The attack this design is **for** is the transparent relay: an accomplice near
your phone forwards the door's challenge to it, and the answer back to the door,
so the door opens while you are somewhere else.

What stops it:

1. The phone's signature is bound to a **fresh node nonce** and a **monotonic
   counter**, so nothing can be recorded and replayed.
2. The relay requires the phone to be **on the home network** (the existing
   WiFi evidence). A relayed unlock from town fails that check.
3. Optional **local presence** (mmWave) means a piece of electronics at the door
   is not enough — a body has to be there too.

What it does **not** stop: someone standing next to you while you are home.
Neither does Tesla's. A door that opens for you opens for whoever is behind you.

---

## 2. Architecture

```
   ┌──────────────┐    BLE (bonded)     ┌────────────────┐
   │  door node   │◄───────────────────►│  Hemnyckel app │
   │  ESP32-C3    │  HELLO / OFFER      │  (Secure       │
   │  no network  │                     │   Enclave)     │
   └──────────────┘                     └───────┬────────┘
                                                │ HTTPS, LAN
                                                ▼
                                       ┌────────────────┐
                                       │     relay      │
                                       │  verify + policy│
                                       └───────┬────────┘
                                               │ lock.unlock
                                               ▼
                                          Nimly (ZHA)
```

Three parties, three keys:

- **Node key** — proves the offer came from that door. Pinned by the phone at
  pairing, and registered with the relay.
- **Device key** — per phone, in the Secure Enclave. Proves who is asking.
- **Relay** — the only component that may call the lock. It is the policy point.

---

## 3. Protocol v1

All integers little-endian. Both signatures are **ECDSA P-256 over the 32-byte
SHA-256 digest** — prehashed, never over the message itself. Getting that wrong
is the single easiest way to make a correct-looking protocol verify nothing.

`door_id` is derived, never stored by hand:

```
door_id = SHA256("hemnyckel-door:" + lock_entity_id)[0..8]
```

This follows the existing rule that **a door is its lock entity**, not a
re-mintable id.

### 3.1 HELLO — phone → node (write)

```
u8    version        = 1
u8    device_id_len  (1..32)
u8[]  device_id
u8[16] client_nonce
```

### 3.2 OFFER — node → phone (notify)

```
u8    version        = 1
u8[8] door_id
u32   counter
u8[8] node_epoch
u8[16] node_nonce
u8    presence       0 = no, 1 = yes, 0xFF = unknown
u32   uptime_ms
u8    sig_len
u8[]  node_sig       ECDSA P-256, DER
```

`node_sig` covers:

```
SHA256("HKN1-offer" ‖ door_id ‖ counter ‖ node_epoch ‖ node_nonce ‖ presence)
```

The counter increments on **every** offer and is persisted in NVS. `node_epoch`
is a random value generated once per node and persisted; it makes counters
unique even if NVS is wiped.

`presence = 0xFF` is deliberate: no sensor means *unknown*, not *absent*. It
matches the project's existing rule that silence is never a "no".

### 3.3 Unlock request — phone → relay

```
POST /proximity/unlock
{
  "door":         "lock.ytterdorren",
  "device_id":    "...",
  "counter":      12,
  "node_epoch":   "<hex>",
  "node_nonce":   "<hex>",
  "client_nonce": "<hex>",
  "presence":     true,
  "node_sig":     "<hex>",
  "sig":          "<hex>",
  "attest":       "<base64>",
  "attest_key_id":"..."
}
```

The phone signs:

```
SHA256("HKN1-unlock" ‖ door_id ‖ counter ‖ node_epoch ‖ node_nonce ‖ client_nonce ‖ device_id)
```

### 3.4 Relay checks, in order

1. `device_id` is known and **active**.
2. The device is allowed on **this door**.
3. `sig` verifies against the device's registered public key.
4. `node_sig` verifies against the node's registered public key, and
   `door_id` matches the door in the request.
5. **App Attest** assertion is valid and bound to this device.
6. `(door_id, node_epoch, counter)` is **not** in the replay cache (TTL 10 min).
7. `presence != false`.
8. The person's presence is confirmed **home**: WiFi evidence from the relay,
   or a fresh geofence report.
9. Inside the allowed time window.
10. Rate limit: max one unlock per 30 s per device per door.

Then: `lock.unlock`, journal the event with `source: "proximity"`,
auto-relock after 15 s, notify.

### 3.5 Response

```
200 { "ok": true }
403 { "reason": "not_home" | "replay" | "attest" | "policy" | "rate" }
```

The reason string is logged, never shown to a passer-by.

---

## 4. Node firmware

- **Board:** ESP32-C3 SuperMini (BLE 5.0, 400 KB SRAM, 4 MB flash).
- **Stack:** NimBLE. One service, two characteristics.
- **Link security:** the BLE link is **not** encrypted, on purpose. Everything the
  node sends is public (a nonce and a signature); the phone authenticates the
  node by **pinning its public key**, not by pairing. Bonding can be added later
  without changing the protocol.
- **No WiFi.** Deliberate: no attack surface, no provisioning, no radio
  coexistence.

### GATT

| Characteristic | UUID suffix | Direction |
|---|---|---|
| HELLO | `...0002` | write |
| OFFER | `...0003` | notify |

Service UUID: `48454d4e-594b-4c4b-8000-000000000001` ("HEMN…").

MTU is negotiated to ≥ 185 (iOS) so the offer fits in one notification.

### Key material

- PoC: P-256 key generated on first boot, DER in NVS.
- Production: Secure Boot v2 + flash encryption, key generated after enabling
  them; optionally the DS peripheral.

### Counter

Incremented and **written before the offer is signed**, so one counter can
never be handed out twice. On boot the stored value is advanced by 16 before
use: a board that was cut mid-offer — or flashed with an older firmware that
only flushed every 16th counter — must not re-offer a counter the relay has
already seen. The relay's replay cache is keyed on the counter, so a repeat is
refused with `replay` and the door stays shut.

---

## 5. iOS app responsibilities

- Keep a bonded BLE link to each provisioned node; reconnect in the background
  (`bluetooth-central` background mode, `willRestoreState`).
- Verify `node_sig` against the pinned key **and** that `counter` is greater than
  the last seen value for that node.
- Sign with `SecureEnclave.P256.Signing.PrivateKey`, produce an App Attest
  assertion, POST to the relay.
- Never unlock on its own — it asks, the relay decides.

If the relay is unreachable, nothing happens. That is correct.

---

## 6. Failure modes

| Failure | Result |
|---|---|
| Phone battery dead | No unlock. Fingerprint or code, as today. |
| Relay down | No unlock (fail closed). |
| Node dead | No unlock. |
| Zigbee down | No unlock, notification. |
| Node key extracted | Attacker can mint offers, but still needs a device key and a phone on the home network. Revoke and re-provision. |
| Phone lost | Revoke that device key; everyone else unaffected. |
| Signal cloned | Nothing to clone — both signatures are fresh per offer. |
| Relay from another city | Phone is not on the home network → refused. |

---

## 7. Latency budget

| Step | Typical |
|---|---|
| BLE reconnect (bonded, advertising) | 0.3–1.5 s |
| HELLO → OFFER | ~60 ms |
| ECDSA sign (Secure Enclave) | ~20 ms |
| POST to relay over LAN | ~10 ms |
| Policy + journal | ~5 ms |
| Zigbee unlock | 1–3 s |
| **Total from "arrived"** | **2–5 s** |

Keeping the BLE link warm while in the door zone removes the first second.

---

## 8. Hardware and install (ytterdörren)

The PoC door is the **back door** ("Baksidan"): it faces the lawn and the fence,
away from the street, so unauthorised approach is easier to spot than at the
cellar door.

| Item | Note |
|---|---|
| ESP32-C3 SuperMini | One per door; spares exist |
| 5 V supply | Proper supply, short cable, 100 µF across the rail |
| Enclosure | Plastic, not metal; antenna end toward the approach |
| LD2410 mmWave | Optional; gives `presence` a real value |

Install on the **inside** of the door, not outdoors.

---

## 9. PoC plan

| Phase | Deliverable | Done when |
|---|---|---|
| **P0** | Firmware boots | Serial prints `door_id`, node public key, epoch, counter |
| **P1** | Client fetches an offer | `tools/node_poc.py` connects, sends HELLO, verifies `node_sig` |
| **P2** | Client signs | Client signs the payload; a local verifier accepts it |
| **P3** | Relay endpoint | `/proximity/unlock` verifies both signatures + replay; **no unlock yet** | ✅ built (relay 0.10.22), verifies and answers `dry_run` |
| **P4** | Real unlock | The back door opens; dry-run first with the door open |
| **P5** | iOS app | Background reconnect, App Attest, same flow |

P0–P2 need no changes to the relay or the app. P3 is the first relay work.

### Proving the chain without the phone

The PoC client can stand in for the app end to end: it fetches an offer over
BLE, signs it with a P-256 key, and posts to the relay.

```sh
# register the node (owner token) and this client's key (device token)
curl -X PUT -H "Authorization: Bearer $OWNER" \
     -d '{"name":"HK-ed50","pubkey":"04…"}' http://relay:8099/api/nodes/front
curl -X PUT -H "Authorization: Bearer $DEVICE" \
     -d '{"pubkey":"04…"}' http://relay:8099/api/device/key

# fetch, sign, post — the relay answers dry_run until proximity_enabled is on
python3 node/tools/node_poc.py run \
  --address <BLE-ADDR> --node-pubkey <NODE-PUBKEY> \
  --relay http://relay:8099 --token "$DEVICE" --door front
```

`node_poc.py selftest` proves the same crypto with no hardware at all.

### Checking a node from Home Assistant

An ESPHome Bluetooth proxy with `bluetooth_proxy: active: true` can act as the
BLE central, so a node can be exercised long before the phone app exists. Two
services do it:

| Service | What it does |
|---|---|
| `hemnyckel.proximity_nodes` | Lists door nodes advertising within range of a proxy |
| `hemnyckel.proximity_offer` | HELLO/OFFER over the proxy, parses the offer and verifies the signature |

`proximity_offer` returns `signature_valid: true` when the node's public key is
passed, and unlocks nothing. This doubles as a permanent node health check: a
door node that stops answering is a door node that will not open.

This is a PoC path, not the production one — in normal operation the phone talks
to the node **directly**. Routing through HA would add one to three seconds and
put HA in the unlock path.

---

## 10. Open questions

- mmWave on the entrance, or only on the cellar door?
- What if the phone is at the door but the person is not (phone left on a shelf)?
- Two family members arriving together — one unlock, two journal entries?
- Should the node also expose signal strength for diagnostics?
- Do we want model C (Live Activity + one tap) as the default, with model B as an
  opt-in per door?
