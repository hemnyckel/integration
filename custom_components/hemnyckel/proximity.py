"""Door-node proximity — the BLE exchange, and the services around it.

The node next to a door is a BLE peripheral with no network of its own. It hands
out a signed, single-use *offer* (a counter, a nonce and — if it has a sensor —
whether a body is standing there). The phone turns that into an unlock request
which the relay verifies.

This module does **not** unlock anything. It performs the same exchange from
Home Assistant, through an ESPHome Bluetooth proxy, so a node can be checked
and its signature verified without a phone in hand:

    service: hemnyckel.proximity_offer
    response:
      counter: 12
      presence: unknown
      signature_valid: true

The wire format lives in ``proximity_protocol.py``; ``docs/proximity.md`` is the
reference both the firmware and this module are written against.
"""

from __future__ import annotations

import asyncio
import logging
import os
from typing import Any

import voluptuous as vol

from homeassistant.core import HomeAssistant, ServiceCall, SupportsResponse
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import config_validation as cv

from .const import DOMAIN
from .proximity_protocol import (
    HELLO_UUID,
    NODE_SERVICE_UUID,
    OFFER_UUID,
    Offer,
    hello_frame,
)

_LOGGER = logging.getLogger(__name__)

SERVICE_PROXIMITY_OFFER = "proximity_offer"
SERVICE_PROXIMITY_NODES = "proximity_nodes"

OFFER_SCHEMA = vol.Schema(
    {
        vol.Optional("address"): cv.string,
        vol.Optional("node_pubkey"): cv.string,
        vol.Optional("device_id", default="ha-proximity"): cv.string,
    }
)

NODES_SCHEMA = vol.Schema({})


# --- Discovery ---------------------------------------------------------------


def _advertises_node(service_uuids: list[str] | None) -> bool:
    return any(str(uuid).lower() == NODE_SERVICE_UUID for uuid in service_uuids or [])


def _nodes(hass: HomeAssistant) -> list[Any]:
    from homeassistant.components import bluetooth

    return [
        info
        for info in bluetooth.async_discovered_service_info(hass, connectable=True)
        if _advertises_node(info.service_uuids)
    ]


def _find_node(hass: HomeAssistant, address: str | None) -> Any:
    from homeassistant.components import bluetooth

    if address:
        device = bluetooth.async_ble_device_from_address(
            hass, address.upper(), connectable=True
        )
        if device is None:
            raise ServiceValidationError(f"{address} is not in range of a proxy")
        return device

    found = _nodes(hass)
    if not found:
        raise ServiceValidationError(
            "no door node is advertising within range of a Bluetooth proxy"
        )
    if len(found) > 1:
        names = ", ".join(f"{i.name or '?'} ({i.address})" for i in found)
        raise ServiceValidationError(f"more than one node in range: {names}")
    return found[0].device


# --- The exchange ------------------------------------------------------------


async def async_fetch_offer(
    hass: HomeAssistant,
    *,
    address: str | None = None,
    node_pubkey: str | None = None,
    device_id: str = "ha-proximity",
) -> dict[str, Any]:
    """Connect through a Bluetooth proxy, do HELLO/OFFER, verify the offer."""
    # The client class was renamed in bleak-retry-connector 4.x (HA 2026.x);
    # older installs still ship the previous name.
    try:
        from bleak_retry_connector import BleakClientWithServiceCache as _BleClient
    except ImportError:  # pragma: no cover - older bleak-retry-connector
        from bleak_retry_connector import BleakClientWithServiceInfo as _BleClient
    from bleak_retry_connector import establish_connection

    device = _find_node(hass, address)
    client_nonce = os.urandom(16)
    frame = hello_frame(device_id.encode(), client_nonce)

    loop = asyncio.get_running_loop()
    received: asyncio.Future[bytes] = loop.create_future()

    def _on_offer(_characteristic: Any, data: bytearray) -> None:
        if not received.done():
            received.set_result(bytes(data))

    try:
        client = await establish_connection(
            _BleClient,
            device,
            device.name or "hemnyckel-node",
            max_attempts=3,
        )
    except Exception as err:  # noqa: BLE001 - surface the reason to the caller
        raise ServiceValidationError(
            f"could not connect to {device.address} through a proxy: {err}"
        ) from err

    try:
        await client.start_notify(OFFER_UUID, _on_offer)
        await client.write_gatt_char(HELLO_UUID, frame, response=True)
        blob = await asyncio.wait_for(received, timeout=10)
    except TimeoutError as err:
        raise ServiceValidationError("the node accepted HELLO but sent no offer") from err
    except Exception as err:  # noqa: BLE001 - surface the reason to the caller
        raise ServiceValidationError(f"the exchange failed: {err}") from err
    finally:
        try:
            await client.disconnect()
        except Exception:  # noqa: BLE001 - a failed disconnect is not the result
            _LOGGER.debug("hemnyckel: disconnect after offer failed", exc_info=True)

    offer = Offer.parse(blob)

    signature_valid: bool | None = None
    if node_pubkey:
        try:
            signature_valid = offer.verify(node_pubkey)
        except Exception as err:  # noqa: BLE001 - an invalid signature is a result
            _LOGGER.warning("hemnyckel: node offer did not verify: %s", err)
            signature_valid = False

    result = offer.as_response(signature_valid=signature_valid)
    result.update(
        {
            "address": str(device.address),
            "name": device.name,
            "client_nonce": client_nonce.hex(),
            "offer": blob.hex(),
        }
    )
    return result


# --- Service registration ----------------------------------------------------


async def _handle_proximity_offer(call: ServiceCall) -> dict[str, Any]:
    return await async_fetch_offer(
        call.hass,
        address=call.data.get("address"),
        node_pubkey=call.data.get("node_pubkey"),
        device_id=call.data["device_id"],
    )


async def _handle_proximity_nodes(call: ServiceCall) -> dict[str, Any]:
    return {
        "nodes": [
            {
                "address": str(info.device.address),
                "name": info.name,
                "rssi": info.rssi,
                "source": info.source,
            }
            for info in _nodes(call.hass)
        ]
    }


async def async_setup_services(hass: HomeAssistant) -> None:
    """Idempotent: both async_setup and a config-entry reload may call this."""
    if hass.services.has_service(DOMAIN, SERVICE_PROXIMITY_OFFER):
        return

    hass.services.async_register(
        DOMAIN,
        SERVICE_PROXIMITY_OFFER,
        _handle_proximity_offer,
        schema=OFFER_SCHEMA,
        supports_response=SupportsResponse.ONLY,
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_PROXIMITY_NODES,
        _handle_proximity_nodes,
        schema=NODES_SCHEMA,
        supports_response=SupportsResponse.ONLY,
    )
