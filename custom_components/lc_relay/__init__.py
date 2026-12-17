"""Shenzhen LC Technology Modbus relay boards."""

from __future__ import annotations

from datetime import timedelta

import voluptuous as vol

from homeassistant.components.modbus import async_get_unit
from homeassistant.components.switch import DOMAIN as SWITCH_DOMAIN
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.service import async_register_platform_entity_service
from homeassistant.helpers.typing import ConfigType

from .board import FLASH_STEP, MAX_FLASH_DELAY, LcRelayBoard
from .const import (
    ATTR_DURATION,
    CONF_SCAN_INTERVAL,
    CONF_UNIT_ID,
    DEFAULT_SCAN_INTERVAL,
    DOMAIN,
    SERVICE_PULSE,
)
from .coordinator import LcRelayConfigEntry, LcRelayCoordinator
from .helpers import modbus_params

PLATFORMS: list[Platform] = [Platform.BINARY_SENSOR, Platform.SENSOR, Platform.SWITCH]

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Register the pulse service."""
    async_register_platform_entity_service(
        hass,
        DOMAIN,
        SERVICE_PULSE,
        entity_domain=SWITCH_DOMAIN,
        schema={
            vol.Required(ATTR_DURATION): vol.All(
                vol.Coerce(float), vol.Range(min=FLASH_STEP, max=MAX_FLASH_DELAY)
            )
        },
        func="async_pulse",
    )
    return True


async def async_setup_entry(hass: HomeAssistant, entry: LcRelayConfigEntry) -> bool:
    """Set up a relay board from a config entry."""
    unit = async_get_unit(
        hass, entry, modbus_params(entry.data), entry.data[CONF_UNIT_ID]
    )
    interval = entry.options.get(CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL)
    coordinator = LcRelayCoordinator(
        hass, entry, LcRelayBoard(unit), timedelta(seconds=interval)
    )
    await coordinator.async_config_entry_first_refresh()
    entry.runtime_data = coordinator

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: LcRelayConfigEntry) -> bool:
    """Unload a config entry; the shared connection is released by the broker."""
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
