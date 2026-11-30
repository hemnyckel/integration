# Door node (PoC)

The ESP32-C3 that stands next to a door and hands out signed offers. The phone
signs a challenge built from the offer; the relay verifies and unlocks. The node
has no network and cannot open anything.

Full protocol and rationale: [`../docs/proximity.md`](../docs/proximity.md).

## Build

```sh
pio run
```

## Flash

```sh
pio run -t upload
pio device monitor
```

The board is a native-USB device (`303a:1001`). On this machine that means the
USB has to be attached to the VM first:

```sh
pve-usb list
pve-usb attach esp-native
# ... flash ...
pve-usb detach usb0
```

If `/dev/ttyACM0` exists but `lsusb` doesn't show `303a:1001`, the node is stale
and the board has dropped off the bus — replug it.

## Provision

On boot the node prints a block you paste into the relay's node registry:

```
---- provision ----
  name       HK-1f2a
  door_id    ...
  epoch      ...
  counter    0
  pubkey     04...
--------------------
```

`pubkey` is what the phone pins and the relay stores. `door_id` is
`SHA256("hemnyckel-door:" + lock_entity_id)[0..8]` — it is derived from the lock
entity, not chosen.

Press `i` over serial to print the block again.

## Test without the door

```sh
python3 tools/node_poc.py selftest     # crypto only, no hardware
python3 tools/node_poc.py scan         # is the node advertising?
python3 tools/node_poc.py run --address <BLE-ADDR> --node-pubkey <HEX>
```

`run` prints the exact JSON the relay will receive, so P1/P2 can be finished
before the relay endpoint exists.

## One board per door

The door is chosen at build time:

```sh
pio run -e esp32-c3-supermini   # default: lock.ytterdorren
```

For the cellar door, override the entity:

```ini
build_flags =
    ...
    -DHEMNYCKEL_LOCK_ENTITY=\"lock.kallardorren\"
```

## Updating without a cable

Hold **BOOT** for five seconds while the node is running. It stops
advertising, joins the network in `src/secrets.h`, and runs ArduinoOTA for ten
minutes — then restarts on its own. The button must be pressed while the node
is up; holding it at power-on is the ROM's download mode, which is a different
thing entirely.

```sh
pio run -e ota -t upload
```

The radio is shared, so BLE is paused for the whole window: no phone can unlock
while the node is updating. That is the point.

## Not production yet

The PoC generates its key on first boot and keeps it unencrypted in NVS. Before
the node goes on a door for real: Secure Boot v2 + flash encryption, key
generated after them, and a move to ESP-IDF (the Arduino core is a PoC shortcut,
not a home for security-sensitive firmware).
