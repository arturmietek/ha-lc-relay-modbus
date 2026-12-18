"""Tests for the config and options flows."""

from __future__ import annotations

from unittest.mock import patch

from modbus_connection import ModbusSerialParams, ModbusTimeoutError
from modbus_connection.mock import MockModbusConnection, MockModbusUnit
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from homeassistant.components.modbus.connection import (
    DATA_MODBUS_CONNECTIONS,
    _async_acquire,
)
from homeassistant.config_entries import SOURCE_USER
from homeassistant.const import CONF_DEVICE, CONF_HOST, CONF_PORT, CONF_TYPE
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr, entity_registry as er

from .conftest import ENTRY_DATA, HOST, PORT, UNIT_ID
from custom_components.lc_relay.const import (
    CONF_BAUDRATE,
    CONF_CHANNELS,
    CONF_PARITY,
    CONF_SCAN_INTERVAL,
    CONF_STOPBITS,
    CONF_UNIT_ID,
    DOMAIN,
)

TCP_INPUT = {CONF_HOST: HOST, CONF_PORT: PORT, CONF_UNIT_ID: UNIT_ID, CONF_CHANNELS: 1}

SERIAL_PORT = "/dev/serial/by-id/usb-1a86_USB_Single_Serial-if00"
SERIAL_INPUT = {
    CONF_DEVICE: SERIAL_PORT,
    CONF_BAUDRATE: "9600",
    CONF_PARITY: "none",
    CONF_STOPBITS: "1",
    CONF_UNIT_ID: UNIT_ID,
    CONF_CHANNELS: 2,
}
LINE_AND_BOARD = {k: v for k, v in SERIAL_INPUT.items() if k != CONF_DEVICE}


async def _start(hass: HomeAssistant, link: str) -> dict:
    """Open the flow and pick the link type from the menu."""
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}
    )
    assert result["type"] is FlowResultType.MENU
    assert link in result["menu_options"]
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"next_step_id": link}
    )
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == link
    return result


async def test_menu_without_open_links(hass: HomeAssistant) -> None:
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}
    )
    assert result["menu_options"] == ["tcp", "serial"]


async def test_tcp_flow_creates_entry(
    hass: HomeAssistant, unit: MockModbusUnit
) -> None:
    result = await _start(hass, "tcp")
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], TCP_INPUT
    )

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == "LC Relay 50"
    assert result["data"] == {CONF_TYPE: "tcp", **TCP_INPUT}
    assert result["result"].unique_id == f"tcp:{HOST}:{PORT}:{UNIT_ID}"
    # Probe and setup read the full 8-wide blocks, even for a 1-channel board.
    bit_reads = {
        (e.register_type, e.address, e.count)
        for e in unit.read_events
        if e.register_type in ("coil", "discrete")
    }
    assert bit_reads == {("coil", 0, 8), ("discrete", 0, 8)}


async def test_serial_flow_creates_entry(
    hass: HomeAssistant, unit: MockModbusUnit
) -> None:
    result = await _start(hass, "serial")
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], SERIAL_INPUT
    )

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"] == {
        CONF_TYPE: "serial",
        **SERIAL_INPUT,
        CONF_BAUDRATE: 9600,
        CONF_STOPBITS: 1,
    }
    assert result["result"].unique_id == f"serial:{SERIAL_PORT}:{UNIT_ID}"
    (shared,) = hass.data[DATA_MODBUS_CONNECTIONS].values()
    assert shared.params == ModbusSerialParams(
        device=SERIAL_PORT, baudrate=9600, parity="N", stopbits=1
    )


async def test_serial_settings_must_match_the_port_holder(
    hass: HomeAssistant, unit: MockModbusUnit
) -> None:
    """Another integration holds the port at 19200: the real broker refuses."""
    _async_acquire(
        hass, ModbusSerialParams(device=SERIAL_PORT, baudrate=19200), "other", 1
    )
    result = await _start(hass, "serial")
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], SERIAL_INPUT
    )
    assert result["errors"] == {"base": "link_conflict"}

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {**SERIAL_INPUT, CONF_BAUDRATE: "19200"}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY


@pytest.mark.parametrize(
    ("field", "value"), [(CONF_BAUDRATE, "115200"), (CONF_PARITY, "N")]
)
async def test_serial_rejects_unsupported_settings(
    hass: HomeAssistant, unit: MockModbusUnit, field: str, value: str
) -> None:
    result = await _start(hass, "serial")
    with pytest.raises(Exception):  # noqa: B017 - schema rejects it
        await hass.config_entries.flow.async_configure(
            result["flow_id"], {**SERIAL_INPUT, field: value}
        )


async def test_probe_releases_the_connection(
    hass: HomeAssistant, unit: MockModbusUnit
) -> None:
    result = await _start(hass, "tcp")
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], TCP_INPUT
    )

    # The flow's own hold is gone; only the new entry holds the link.
    (shared,) = hass.data[DATA_MODBUS_CONNECTIONS].values()
    assert shared.transient == 0
    assert shared.units == {result["result"].entry_id: {UNIT_ID}}


async def test_cannot_connect_then_recovers(
    hass: HomeAssistant, unit: MockModbusUnit
) -> None:
    unit.fail_requests(ModbusTimeoutError("no answer"))
    result = await _start(hass, "tcp")
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], TCP_INPUT
    )

    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "cannot_connect"}

    unit.fail_requests(None)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], TCP_INPUT
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY


async def test_link_conflict_from_broker(hass: HomeAssistant) -> None:
    with patch(
        "custom_components.lc_relay.config_flow.async_get_temporary_unit",
        side_effect=HomeAssistantError("different link settings"),
    ):
        result = await _start(hass, "tcp")
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], TCP_INPUT
        )
    assert result["errors"] == {"base": "link_conflict"}


async def test_already_configured(
    hass: HomeAssistant, entry: MockConfigEntry, unit: MockModbusUnit
) -> None:
    result = await _start(hass, "tcp")
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {**TCP_INPUT, CONF_HOST: HOST.upper()}
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"


async def test_same_gateway_other_unit_is_a_new_board(
    hass: HomeAssistant, entry: MockConfigEntry, connection: MockModbusConnection
) -> None:
    connection.for_unit(51)
    result = await _start(hass, "tcp")
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {**TCP_INPUT, CONF_UNIT_ID: 51}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY


@pytest.mark.parametrize("channels", [0, 9])
async def test_channels_out_of_range_rejected(
    hass: HomeAssistant, unit: MockModbusUnit, channels: int
) -> None:
    result = await _start(hass, "tcp")
    with pytest.raises(Exception):  # noqa: B017 - schema rejects it
        await hass.config_entries.flow.async_configure(
            result["flow_id"], {**TCP_INPUT, CONF_CHANNELS: channels}
        )


def _suggested(result: dict) -> dict:
    return {
        key.schema: key.description["suggested_value"]
        for key in result["data_schema"].schema
        if key.description and "suggested_value" in key.description
    }


async def _set_options(
    hass: HomeAssistant, entry: MockConfigEntry, unit_id: int, interval: int = 2
) -> dict:
    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {CONF_UNIT_ID: unit_id, CONF_SCAN_INTERVAL: interval}
    )
    await hass.async_block_till_done()
    return result


async def test_options_flow(hass: HomeAssistant, loaded_entry: MockConfigEntry) -> None:
    """Unit ID and interval; the channel count is not offered."""
    result = await hass.config_entries.options.async_init(loaded_entry.entry_id)
    assert result["type"] is FlowResultType.FORM
    assert _suggested(result) == {CONF_UNIT_ID: UNIT_ID, CONF_SCAN_INTERVAL: 2}

    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {CONF_UNIT_ID: UNIT_ID, CONF_SCAN_INTERVAL: 5}
    )
    await hass.async_block_till_done()

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert loaded_entry.options == {CONF_SCAN_INTERVAL: 5}
    assert loaded_entry.data == ENTRY_DATA
    assert loaded_entry.runtime_data.update_interval.total_seconds() == 5


async def test_options_move_to_a_new_unit_id(
    hass: HomeAssistant,
    loaded_entry: MockConfigEntry,
    connection: MockModbusConnection,
    entity_registry: er.EntityRegistry,
    device_registry: dr.DeviceRegistry,
) -> None:
    """Readdressed board: same device, same entities, new unique IDs."""
    old_id = loaded_entry.unique_id
    device = device_registry.async_get_device_by_identifier(
        (DOMAIN, old_id), loaded_entry.entry_id
    )
    device_registry.async_update_device(device.id, name_by_user="Przekaźniki garaż")
    entity_ids = {
        e.entity_id
        for e in er.async_entries_for_config_entry(
            entity_registry, loaded_entry.entry_id
        )
    }
    # Unit 50 has relay 1 on; the board at 51 has it off.
    connection.for_unit(51).coil[0] = [False] * 8

    result = await _set_options(hass, loaded_entry, 51)

    assert result["type"] is FlowResultType.CREATE_ENTRY
    new_id = f"tcp:{HOST}:{PORT}:51"
    assert loaded_entry.unique_id == new_id
    assert loaded_entry.data == {**ENTRY_DATA, CONF_UNIT_ID: 51}
    assert loaded_entry.title == "LC Relay 51"

    entities = er.async_entries_for_config_entry(entity_registry, loaded_entry.entry_id)
    assert {e.entity_id for e in entities} == entity_ids
    assert all(e.unique_id.startswith(f"{new_id}_") for e in entities)
    moved = device_registry.async_get_device_by_identifier(
        (DOMAIN, new_id), loaded_entry.entry_id
    )
    assert moved.id == device.id
    assert moved.name_by_user == "Przekaźniki garaż"
    # Reloaded onto the new unit.
    assert hass.states.get("switch.lc_relay_50_relay_1").state == "off"
    assert hass.states.get("sensor.lc_relay_50_modbus_address").state == "51"
    (shared,) = hass.data[DATA_MODBUS_CONNECTIONS].values()
    assert shared.units == {loaded_entry.entry_id: {51}}


async def test_options_move_keeps_a_custom_title(
    hass: HomeAssistant, loaded_entry: MockConfigEntry, connection: MockModbusConnection
) -> None:
    hass.config_entries.async_update_entry(loaded_entry, title="Przekaźniki")
    connection.for_unit(51)
    await _set_options(hass, loaded_entry, 51)
    assert loaded_entry.title == "Przekaźniki"
    assert loaded_entry.data[CONF_UNIT_ID] == 51


async def test_options_move_and_interval_together(
    hass: HomeAssistant, loaded_entry: MockConfigEntry, connection: MockModbusConnection
) -> None:
    connection.for_unit(51)
    await _set_options(hass, loaded_entry, 51, interval=5)
    assert loaded_entry.data[CONF_UNIT_ID] == 51
    assert loaded_entry.options == {CONF_SCAN_INTERVAL: 5}
    assert loaded_entry.runtime_data.update_interval.total_seconds() == 5
    (shared,) = hass.data[DATA_MODBUS_CONNECTIONS].values()
    assert shared.units == {loaded_entry.entry_id: {51}}


async def test_options_unit_id_of_another_entry(
    hass: HomeAssistant, loaded_entry: MockConfigEntry
) -> None:
    MockConfigEntry(
        domain=DOMAIN,
        data={**ENTRY_DATA, CONF_UNIT_ID: 51},
        unique_id=f"tcp:{HOST}:{PORT}:51",
    ).add_to_hass(hass)
    result = await _set_options(hass, loaded_entry, 51)
    assert result["errors"] == {"base": "already_configured"}
    assert loaded_entry.data[CONF_UNIT_ID] == UNIT_ID


async def test_options_silent_unit_id_changes_nothing(
    hass: HomeAssistant,
    loaded_entry: MockConfigEntry,
    connection: MockModbusConnection,
    entity_registry: er.EntityRegistry,
) -> None:
    """Nothing answers at the new address: show the error, keep the entry."""
    connection.for_unit(51).fail_requests(ModbusTimeoutError("no answer"))
    result = await _set_options(hass, loaded_entry, 51, interval=5)

    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "cannot_connect"}
    assert _suggested(result) == {CONF_UNIT_ID: 51, CONF_SCAN_INTERVAL: 5}
    assert loaded_entry.unique_id == f"tcp:{HOST}:{PORT}:{UNIT_ID}"
    assert loaded_entry.options == {}
    assert all(
        e.unique_id.startswith(f"tcp:{HOST}:{PORT}:{UNIT_ID}_")
        for e in er.async_entries_for_config_entry(
            entity_registry, loaded_entry.entry_id
        )
    )


async def test_existing_link_prefills_tcp(
    hass: HomeAssistant, loaded_entry: MockConfigEntry, connection: MockModbusConnection
) -> None:
    """A second board on the gateway the first one already holds."""
    connection.for_unit(51)
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}
    )
    assert result["menu_options"] == ["existing", "tcp", "serial"]

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"next_step_id": "existing"}
    )
    options = result["data_schema"].schema["link"].config["options"]
    assert options == [
        {"value": f"tcp:{HOST}:{PORT}", "label": f"tcp:{HOST}:{PORT} (LC Relay 50)"}
    ]

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"link": f"tcp:{HOST}:{PORT}"}
    )
    assert result["step_id"] == "tcp"
    suggested = {
        key.schema: key.description["suggested_value"]
        for key in result["data_schema"].schema
        if key.description and "suggested_value" in key.description
    }
    assert suggested == {CONF_HOST: HOST, CONF_PORT: PORT}

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {**TCP_INPUT, CONF_UNIT_ID: 51}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    (shared,) = hass.data[DATA_MODBUS_CONNECTIONS].values()
    assert sorted(unit_id for held in shared.units.values() for unit_id in held) == [
        UNIT_ID,
        51,
    ]


async def test_existing_serial_link_fixes_the_port(
    hass: HomeAssistant, unit: MockModbusUnit
) -> None:
    """A port another integration (e.g. an energy meter) already holds.

    The path is taken over verbatim and not asked again, so the broker can
    only share that one connection.
    """
    _async_acquire(hass, ModbusSerialParams(device=SERIAL_PORT), "other", 1)
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"next_step_id": "existing"}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"link": f"serial:{SERIAL_PORT}"}
    )
    assert result["step_id"] == "open_port"
    assert result["description_placeholders"] == {"device": SERIAL_PORT}
    assert CONF_DEVICE not in result["data_schema"].schema

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], LINE_AND_BOARD
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"] == {
        CONF_TYPE: "serial",
        **SERIAL_INPUT,
        CONF_BAUDRATE: 9600,
        CONF_STOPBITS: 1,
    }
    (shared,) = hass.data[DATA_MODBUS_CONNECTIONS].values()
    assert shared.units == {"other": {1}, result["result"].entry_id: {UNIT_ID}}


async def test_existing_serial_link_retries_keep_the_port(
    hass: HomeAssistant, unit: MockModbusUnit
) -> None:
    _async_acquire(hass, ModbusSerialParams(device=SERIAL_PORT), "other", 1)
    unit.fail_requests(ModbusTimeoutError("no answer"))
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"next_step_id": "existing"}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"link": f"serial:{SERIAL_PORT}"}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], LINE_AND_BOARD
    )
    assert result["step_id"] == "open_port"
    assert result["errors"] == {"base": "cannot_connect"}
    assert _suggested(result)[CONF_BAUDRATE] == "9600"

    unit.fail_requests(None)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], LINE_AND_BOARD
    )
    assert result["data"][CONF_DEVICE] == SERIAL_PORT


async def test_by_id_path_joins_the_open_link(
    hass: HomeAssistant, unit: MockModbusUnit, tmp_path
) -> None:
    """Meters hold /dev/ttyUSB0; picking its by-id alias must not open it twice."""
    port = tmp_path / "ttyUSB0"
    port.touch()
    alias = tmp_path / "usb-FTDI_FT232R_USB_UART-if00-port0"
    alias.symlink_to(port)
    _async_acquire(hass, ModbusSerialParams(device=str(port)), "meters", 2)

    result = await _start(hass, "serial")
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {**SERIAL_INPUT, CONF_DEVICE: str(alias)}
    )

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_DEVICE] == str(port)
    assert result["result"].unique_id == f"serial:{port}:{UNIT_ID}"
    (shared,) = hass.data[DATA_MODBUS_CONNECTIONS].values()
    assert shared.units == {"meters": {2}, result["result"].entry_id: {UNIT_ID}}


async def test_form_refills_dropdowns_as_text_after_an_error(
    hass: HomeAssistant, unit: MockModbusUnit
) -> None:
    """The dropdowns reject a number, so a retry must not get one back."""
    unit.fail_requests(ModbusTimeoutError("no answer"))
    result = await _start(hass, "serial")
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], SERIAL_INPUT
    )
    assert result["errors"] == {"base": "cannot_connect"}
    suggested = _suggested(result)
    assert suggested[CONF_BAUDRATE] == "9600"
    assert suggested[CONF_STOPBITS] == "1"

    unit.fail_requests(None)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {**suggested}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
