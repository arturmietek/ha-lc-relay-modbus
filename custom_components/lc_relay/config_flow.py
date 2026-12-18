"""Config flow for the LC Technology relay board."""

from __future__ import annotations

from collections.abc import Mapping
import logging
import os
from typing import Any

from modbus_connection import ModbusError
import voluptuous as vol

from homeassistant.components.modbus import async_get_temporary_unit
from homeassistant.components.modbus.connection import async_get_connection_info
from homeassistant.config_entries import (
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlowWithReload,
)
from homeassistant.const import CONF_DEVICE, CONF_HOST, CONF_PORT, CONF_TYPE
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.selector import (
    NumberSelector,
    NumberSelectorConfig,
    NumberSelectorMode,
    SelectOptionDict,
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
    SerialPortSelector,
    TextSelector,
)

from .board import BAUD_RATES, MAX_CHANNELS, LcRelayBoard
from .const import (
    CONF_BAUDRATE,
    CONF_CHANNELS,
    CONF_PARITY,
    CONF_SCAN_INTERVAL,
    CONF_STOPBITS,
    CONF_UNIT_ID,
    DEFAULT_BAUDRATE,
    DEFAULT_CHANNELS,
    DEFAULT_PARITY,
    DEFAULT_PORT,
    DEFAULT_SCAN_INTERVAL,
    DEFAULT_STOPBITS,
    DEFAULT_UNIT_ID,
    DOMAIN,
    MAX_SCAN_INTERVAL,
    MIN_SCAN_INTERVAL,
    PARITIES,
    TYPE_SERIAL,
    TYPE_TCP,
)
from .helpers import async_migrate_unique_id, board_unique_id, modbus_params

_LOGGER = logging.getLogger(__name__)


def _box(minimum: int, maximum: int, unit: str | None = None) -> vol.All:
    """An integer input box with bounds."""
    config = NumberSelectorConfig(
        min=minimum, max=maximum, step=1, mode=NumberSelectorMode.BOX
    )
    if unit is not None:
        config["unit_of_measurement"] = unit
    return vol.All(NumberSelector(config), vol.Coerce(int))


def _choice(options: list[str], key: str | None = None) -> SelectSelector:
    """A dropdown over fixed values."""
    config = SelectSelectorConfig(options=options, mode=SelectSelectorMode.DROPDOWN)
    if key is not None:
        config["translation_key"] = key
    return SelectSelector(config)


CHANNELS_SELECTOR = vol.All(
    NumberSelector(
        NumberSelectorConfig(
            min=1, max=MAX_CHANNELS, step=1, mode=NumberSelectorMode.SLIDER
        )
    ),
    vol.Coerce(int),
)

UNIT_ID_SELECTOR = _box(1, 255)
"""The board takes any address its manual allows, 1..255."""

BOARD_FIELDS = {
    vol.Required(CONF_UNIT_ID, default=DEFAULT_UNIT_ID): UNIT_ID_SELECTOR,
    vol.Required(CONF_CHANNELS, default=DEFAULT_CHANNELS): CHANNELS_SELECTOR,
}

STEP_TCP_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_HOST): TextSelector(),
        vol.Required(CONF_PORT, default=DEFAULT_PORT): _box(1, 65535),
        **BOARD_FIELDS,
    }
)

SERIAL_LINE_FIELDS = {
    # Only the rates the board can be set to.
    vol.Required(CONF_BAUDRATE, default=str(DEFAULT_BAUDRATE)): vol.All(
        _choice([str(rate) for rate in BAUD_RATES.values()]), vol.Coerce(int)
    ),
    vol.Required(CONF_PARITY, default=DEFAULT_PARITY): _choice(
        list(PARITIES), CONF_PARITY
    ),
    vol.Required(CONF_STOPBITS, default=str(DEFAULT_STOPBITS)): vol.All(
        _choice(["1", "2"]), vol.Coerce(int)
    ),
}

STEP_SERIAL_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_DEVICE): SerialPortSelector(),
        **SERIAL_LINE_FIELDS,
        **BOARD_FIELDS,
    }
)

STEP_OPEN_PORT_SCHEMA = vol.Schema({**SERIAL_LINE_FIELDS, **BOARD_FIELDS})
"""A port picked from the open links: its path is fixed, not asked again."""


async def async_probe(hass: HomeAssistant, data: Mapping[str, Any]) -> str | None:
    """Read the board once; return an error key, or None if it answered."""
    try:
        async with async_get_temporary_unit(
            hass, modbus_params(data), data[CONF_UNIT_ID]
        ) as unit:
            await LcRelayBoard(unit).async_read_state()
    except ModbusError as err:
        _LOGGER.debug("Probe of %s failed: %s", board_unique_id(data), err)
        return "cannot_connect"
    except HomeAssistantError as err:
        # The broker refuses a link already open with other settings.
        _LOGGER.debug("Probe of %s refused: %s", board_unique_id(data), err)
        return "link_conflict"
    return None


CONF_LINK = "link"
STEP_EXISTING = "existing"
STEP_OPEN_PORT = "open_port"


def _open_links(hass: HomeAssistant) -> dict[str, dict[str, Any]]:
    """Links the Modbus broker already holds, as form prefills keyed by endpoint.

    Only the endpoint is public: a serial link's baud rate and framing still
    have to be entered, and the broker refuses them if they differ.
    """
    links: dict[str, dict[str, Any]] = {}
    for info in async_get_connection_info(hass):
        match info.endpoint:
            case ("tcp", host, port):
                links[f"tcp:{host}:{port}"] = {
                    CONF_TYPE: TYPE_TCP,
                    CONF_HOST: host,
                    CONF_PORT: port,
                }
            case ("serial", device):
                links[f"serial:{device}"] = {
                    CONF_TYPE: TYPE_SERIAL,
                    CONF_DEVICE: device,
                }
    return links


def _link_label(hass: HomeAssistant, key: str) -> str:
    """The endpoint, followed by the entries using it."""
    users = sorted(
        entry.title
        for info in async_get_connection_info(hass)
        if ":".join(str(part) for part in info.endpoint) == key
        for entry_id in info.units
        if (entry := hass.config_entries.async_get_entry(entry_id)) is not None
    )
    return f"{key} ({', '.join(users)})" if users else key


def _as_form_values(values: Mapping[str, Any]) -> dict[str, Any]:
    """Values to refill the form with; dropdowns take their options as text."""
    return {
        key: str(value) if key in (CONF_BAUDRATE, CONF_STOPBITS) else value
        for key, value in values.items()
    }


def _open_port_path(open_ports: list[str], device: str) -> str:
    """The path an already open link uses for the same port, else ``device``.

    The broker tells ports apart by their path verbatim, so a
    ``/dev/serial/by-id`` link and ``/dev/ttyUSB0`` would open the one
    adapter twice and collide on the bus. Runs in the executor: it
    resolves symlinks on disk.
    """
    target = os.path.realpath(device)
    for path in open_ports:
        if os.path.realpath(path) == target:
            return path
    return device


def default_title(data: Mapping[str, Any]) -> str:
    """The title an entry gets unless the user renames it."""
    return f"LC Relay {data[CONF_UNIT_ID]}"


class LcRelayConfigFlow(ConfigFlow, domain=DOMAIN):
    """Set up one relay board."""

    VERSION = 1

    def __init__(self) -> None:
        """Start without a link picked."""
        self._prefill: dict[str, Any] = {}

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask how the board is reached."""
        options = [TYPE_TCP, TYPE_SERIAL]
        if _open_links(self.hass):
            options.insert(0, STEP_EXISTING)
        return self.async_show_menu(step_id="user", menu_options=options)

    async def async_step_existing(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Pick a link another integration already opened."""
        links = _open_links(self.hass)
        if user_input is not None and (link := links.get(user_input[CONF_LINK])):
            self._prefill = {k: v for k, v in link.items() if k != CONF_TYPE}
            if link[CONF_TYPE] == TYPE_SERIAL:
                return await self.async_step_open_port()
            return await self.async_step_tcp()
        return self.async_show_form(
            step_id=STEP_EXISTING,
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_LINK): SelectSelector(
                        SelectSelectorConfig(
                            options=[
                                SelectOptionDict(
                                    value=key, label=_link_label(self.hass, key)
                                )
                                for key in links
                            ],
                            mode=SelectSelectorMode.LIST,
                        )
                    )
                }
            ),
        )

    async def async_step_tcp(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """A board behind a Modbus TCP gateway."""
        return await self._async_step_link(TYPE_TCP, STEP_TCP_SCHEMA, user_input)

    async def async_step_serial(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """A board on an RS-485 serial port."""
        return await self._async_step_link(TYPE_SERIAL, STEP_SERIAL_SCHEMA, user_input)

    async def async_step_open_port(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """A board on a serial port another integration already opened.

        The path is the open link's own, so the broker shares that one
        connection; only the line settings and the board are asked.
        """
        device = self._prefill[CONF_DEVICE]
        return await self._async_step_link(
            TYPE_SERIAL,
            STEP_OPEN_PORT_SCHEMA,
            user_input,
            step_id=STEP_OPEN_PORT,
            fixed={CONF_DEVICE: device},
            placeholders={"device": device},
        )

    async def _async_step_link(
        self,
        link_type: str,
        schema: vol.Schema,
        user_input: dict[str, Any] | None,
        *,
        step_id: str | None = None,
        fixed: dict[str, Any] | None = None,
        placeholders: dict[str, str] | None = None,
    ) -> ConfigFlowResult:
        """Ask for the link and the board, then probe it."""
        errors: dict[str, str] = {}
        if user_input is not None:
            data = {CONF_TYPE: link_type, **user_input, **(fixed or {})}
            if link_type == TYPE_SERIAL and not fixed:
                open_ports = [
                    link[CONF_DEVICE]
                    for link in _open_links(self.hass).values()
                    if link[CONF_TYPE] == TYPE_SERIAL
                ]
                data[CONF_DEVICE] = await self.hass.async_add_executor_job(
                    _open_port_path, open_ports, data[CONF_DEVICE]
                )
            await self.async_set_unique_id(board_unique_id(data))
            self._abort_if_unique_id_configured()
            if (error := await async_probe(self.hass, data)) is None:
                return self.async_create_entry(title=default_title(data), data=data)
            errors["base"] = error
        suggested = user_input or ({} if fixed else self._prefill)
        return self.async_show_form(
            step_id=step_id or link_type,
            data_schema=self.add_suggested_values_to_schema(
                schema, _as_form_values(suggested)
            ),
            errors=errors,
            description_placeholders=placeholders,
        )

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> LcRelayOptionsFlow:
        """Return the options flow."""
        return LcRelayOptionsFlow()


class LcRelayOptionsFlow(OptionsFlowWithReload):
    """Change the unit ID and the poll interval.

    The channel count is fixed by the hardware; a wrong one is fixed by
    removing and adding the board again.
    """

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Show the options; a new unit ID is probed before it is taken."""
        entry = self.config_entry
        errors: dict[str, str] = {}
        if user_input is not None:
            unit_id = user_input[CONF_UNIT_ID]
            moved = unit_id != entry.data[CONF_UNIT_ID]
            if moved and (error := await self._async_move(unit_id)):
                errors["base"] = error
            if not errors:
                options = {CONF_SCAN_INTERVAL: user_input[CONF_SCAN_INTERVAL]}
                if moved and options == dict(entry.options):
                    # Only changed options trigger the automatic reload.
                    self.hass.config_entries.async_schedule_reload(entry.entry_id)
                return self.async_create_entry(data=options)
        return self.async_show_form(
            step_id="init",
            data_schema=self.add_suggested_values_to_schema(
                vol.Schema(
                    {
                        vol.Required(CONF_UNIT_ID): UNIT_ID_SELECTOR,
                        vol.Required(CONF_SCAN_INTERVAL): _box(
                            MIN_SCAN_INTERVAL, MAX_SCAN_INTERVAL, "s"
                        ),
                    }
                ),
                user_input
                or {
                    CONF_UNIT_ID: entry.data[CONF_UNIT_ID],
                    CONF_SCAN_INTERVAL: entry.options.get(
                        CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL
                    ),
                },
            ),
            errors=errors,
        )

    async def _async_move(self, unit_id: int) -> str | None:
        """Point the entry at a readdressed board; return an error key.

        Nothing is written to the board. The device and its entities stay:
        their unique IDs move with the entry, so names, areas and automations
        carry over.
        """
        entry = self.config_entry
        data = {**entry.data, CONF_UNIT_ID: unit_id}
        unique_id = board_unique_id(data)
        if self.hass.config_entries.async_entry_for_domain_unique_id(DOMAIN, unique_id):
            return "already_configured"
        if error := await async_probe(self.hass, data):
            return error
        async_migrate_unique_id(self.hass, entry, unique_id)
        # Keep a title the user chose; follow the address otherwise.
        title = (
            default_title(data)
            if entry.title == default_title(entry.data)
            else entry.title
        )
        self.hass.config_entries.async_update_entry(
            entry, unique_id=unique_id, title=title, data=data
        )
        return None
