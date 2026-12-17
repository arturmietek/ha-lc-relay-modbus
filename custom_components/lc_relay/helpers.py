"""Link parameters from config entry data, and moving an entry between them."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from modbus_connection import ModbusSerialParams, ModbusTcpParams

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_DEVICE, CONF_HOST, CONF_PORT, CONF_TYPE
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import device_registry as dr, entity_registry as er

from .const import (
    CONF_BAUDRATE,
    CONF_PARITY,
    CONF_STOPBITS,
    CONF_UNIT_ID,
    DEFAULT_BAUDRATE,
    DEFAULT_PARITY,
    DEFAULT_STOPBITS,
    DOMAIN,
    PARITIES,
    TYPE_SERIAL,
    TYPE_TCP,
)


def modbus_params(data: Mapping[str, Any]) -> ModbusTcpParams | ModbusSerialParams:
    """Build the link the board is reached over.

    Every integration on one serial port has to ask for identical settings:
    the broker shares one connection per port and refuses a mismatch.
    """
    if data.get(CONF_TYPE, TYPE_TCP) == TYPE_SERIAL:
        return ModbusSerialParams(
            device=data[CONF_DEVICE],
            baudrate=data.get(CONF_BAUDRATE, DEFAULT_BAUDRATE),
            parity=PARITIES[data.get(CONF_PARITY, DEFAULT_PARITY)],
            stopbits=data.get(CONF_STOPBITS, DEFAULT_STOPBITS),
        )
    return ModbusTcpParams(host=data[CONF_HOST], port=data[CONF_PORT])


def board_unique_id(data: Mapping[str, Any]) -> str:
    """One board per unit id on one link, e.g. ``tcp:192.168.100.16:502:50``."""
    endpoint = ":".join(str(part) for part in modbus_params(data).endpoint)
    return f"{endpoint}:{data[CONF_UNIT_ID]}"


@callback
def async_migrate_unique_id(
    hass: HomeAssistant, entry: ConfigEntry, unique_id: str
) -> None:
    """Re-key the entry's device and entities from its unique ID to a new one.

    Entity unique IDs are ``<entry unique id>_<key>`` and the device is
    identified by the entry unique ID, so both follow the entry when the
    board moves to another address.
    """
    old = entry.unique_id
    if old is None or old == unique_id:
        return
    entities = er.async_get(hass)
    for entity in er.async_entries_for_config_entry(entities, entry.entry_id):
        if entity.unique_id.startswith(f"{old}_"):
            entities.async_update_entity(
                entity.entity_id,
                new_unique_id=unique_id + entity.unique_id.removeprefix(old),
            )
    devices = dr.async_get(hass)
    if device := devices.async_get_device_by_identifier((DOMAIN, old), entry.entry_id):
        devices.async_update_device(device.id, new_identifiers={(DOMAIN, unique_id)})
