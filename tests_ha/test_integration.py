"""BetterJet against real Home Assistant, with only the BLE layer faked.

Covers what the stub suite cannot: the real entity platforms, the real device
registry, entity-id renames, flow step ids and the services description file.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

try:
    from pytest_homeassistant.common import MockConfigEntry
except ImportError:  # Home Assistant 2026.10 and older harness
    from pytest_homeassistant_custom_component.common import MockConfigEntry

from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import CONF_ADDRESS
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.entity import Entity
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import service as service_helper
from homeassistant.loader import async_get_integration

from custom_components.bedjet.const import DOMAIN
from custom_components.bedjet.pybedjet.codec import decode_frame

ADDRESS = "FC:F5:C4:20:1A:92"
# 20-byte standby notify frame captured from a real unit (see tests/conftest.py).
STANDBY_FRAME = bytes.fromhex("01561b0100000032500000000014500000310012")


class FakeBedJet:
    """Stands in for pybedjet.BedJet: no BLE, but the surface entities use."""

    def __init__(self, ble_device, advertisement, **kwargs) -> None:
        self.address = ADDRESS
        self.state = decode_frame(STANDBY_FRAME, None)
        self.available = True
        self.connected = True
        self.hold_connection = True
        self.scanner_source = "AA:BB:CC:DD:EE:FF"
        self.reconnect_attempt = 0
        self.via_preferred_proxy = None
        self.callbacks: list = []
        self.started = False
        self.stop_calls = 0
        self.release_calls = 0
        self.m1_name = self.m2_name = self.m3_name = None

    def register_callback(self, callback):
        self.callbacks.append(callback)
        return lambda: self.callbacks.remove(callback)

    async def start(self) -> None:
        self.started = True

    async def stop(self) -> None:
        self.stop_calls += 1

    async def release_for_shutdown(self) -> None:
        self.release_calls += 1

    def set_ble_device_and_advertisement_data(self, *args, **kwargs) -> None:
        pass


@pytest.fixture
async def setup_entry(hass: HomeAssistant):
    """Set the config entry up through real Home Assistant; return (entry, device)."""
    hass.config.components.update({"bluetooth", "bluetooth_adapters"})
    entry = MockConfigEntry(
        domain=DOMAIN, unique_id=ADDRESS, title="BedJet", data={CONF_ADDRESS: ADDRESS}
    )
    entry.add_to_hass(hass)
    service_info = SimpleNamespace(
        device=MagicMock(), advertisement=MagicMock(), source="AA:BB:CC:DD:EE:FF"
    )
    manager = MagicMock()
    manager.async_current_allocations.return_value = []
    with (
        patch("custom_components.bedjet.BedJet", FakeBedJet),
        patch(
            "custom_components.bedjet.bluetooth.async_last_service_info",
            return_value=service_info,
        ),
        patch(
            "custom_components.bedjet.bluetooth.async_register_callback",
            return_value=lambda: None,
        ),
        patch("custom_components.bedjet.sensor.get_manager", return_value=manager),
        patch("custom_components.bedjet.coordinator.get_manager", return_value=manager),
        patch(
            "custom_components.bedjet.coordinator.async_scanner_by_source",
            return_value=None,
        ),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        # The device streams frames once linked; entities hold no values until
        # the first one arrives.
        entry.runtime_data.async_set_updated_data(entry.runtime_data.device.state)
        await hass.async_block_till_done()
        yield entry, entry.runtime_data.device


async def test_setup_creates_entities_and_device(hass: HomeAssistant, setup_entry) -> None:
    entry, device = setup_entry
    assert entry.state is ConfigEntryState.LOADED
    assert device.started

    ent_reg = er.async_get(hass)
    domains = {e.domain for e in er.async_entries_for_config_entry(ent_reg, entry.entry_id)}
    assert domains == {
        "binary_sensor", "button", "climate", "fan", "number", "sensor", "switch"
    }

    dev_reg = dr.async_get(hass)
    device_entries = dr.async_entries_for_config_entry(dev_reg, entry.entry_id)
    assert len(device_entries) == 1
    device_entry = device_entries[0]
    assert (dr.CONNECTION_BLUETOOTH, ADDRESS) in device_entry.connections
    assert device_entry.manufacturer == "BedJet"
    assert device_entry.model == "BedJet 3"
    assert device_entry.name == "BedJet"

    climate = hass.states.get("climate.bedjet")
    assert climate is not None
    assert climate.state != "unavailable"
    assert climate.attributes["current_temperature"] is not None
    assert climate.attributes["temperature"] == 40.0


async def test_climate_temperature_members_follow_core(hass, setup_entry) -> None:
    """The climate entity uses the native_ names where this core has them."""
    from homeassistant.components.climate import ClimateEntity

    from custom_components.bedjet import climate as bedjet_climate

    assert bedjet_climate._NATIVE_TEMPERATURES == hasattr(
        ClimateEntity, "native_temperature_unit"
    )


async def test_entity_id_change_keeps_entities_and_link(
    hass: HomeAssistant, setup_entry, caplog
) -> None:
    entry, device = setup_entry
    ent_reg = er.async_get(hass)
    connection = ent_reg.async_get_entity_id("sensor", DOMAIN, f"{ADDRESS}_connection")
    assert connection is not None
    climate_id = ent_reg.async_get_entity_id("climate", DOMAIN, ADDRESS)

    def _entity(entity_id):
        for platform in hass.data["entity_platform"][DOMAIN]:
            if entity_id in platform.entities:
                return platform.entities[entity_id]
        return None

    in_place = hasattr(Entity, "async_entity_id_changed")  # Home Assistant 2026.11+
    before = {old: _entity(old) for old in (connection, climate_id)}

    for old_id, new_id in (
        (connection, "sensor.renamed_connection"),
        (climate_id, "climate.renamed_bedjet"),
    ):
        assert hass.states.get(old_id) is not None
        ent_reg.async_update_entity(old_id, new_entity_id=new_id)
        await hass.async_block_till_done()
        assert hass.states.get(old_id) is None
        assert hass.states.get(new_id) is not None
        assert _entity(old_id) is None
        if in_place:
            # Same object, not removed and re-added.
            assert _entity(new_id) is before[old_id]

    # The held BLE link is never touched by a rename.
    assert device.stop_calls == 0
    assert device.release_calls == 0
    assert device.connected
    assert entry.state is ConfigEntryState.LOADED

    # A frame pushed after the rename still reaches the renamed entities.
    for callback in list(device.callbacks):
        callback(device)
    await hass.async_block_till_done()
    assert hass.states.get("climate.renamed_bedjet").state != "unavailable"
    assert hass.states.get("sensor.renamed_connection") is not None


async def test_entity_classes_do_not_require_readd(hass, setup_entry) -> None:
    try:
        from homeassistant.helpers.entity import _entity_class_requires_readd
    except ImportError:
        pytest.skip("entity_id changes in place need Home Assistant 2026.11")

    ent_reg = er.async_get(hass)
    checked = 0
    for platform in hass.data["entity_platform"][DOMAIN]:
        for entity in platform.entities.values():
            assert not _entity_class_requires_readd(type(entity)), type(entity)
            checked += 1
    assert checked >= 8
    assert ent_reg is not None


async def test_unload_stops_device_once(hass: HomeAssistant, setup_entry) -> None:
    entry, device = setup_entry
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.NOT_LOADED
    assert device.stop_calls == 1


async def test_release_link_service_is_described(hass: HomeAssistant, setup_entry) -> None:
    """services.yaml loads (it was missing from the 1.8.3 install)."""
    assert hass.services.has_service(DOMAIN, "release_link")
    integration = await async_get_integration(hass, DOMAIN)
    # Core's own loader: it logs "Failed to load services.yaml" when missing.
    services = await hass.async_add_executor_job(
        service_helper._load_services_file, integration
    )
    assert "resume_after" in services["release_link"]["fields"]


async def test_options_flow_shows_form_with_step_id(hass: HomeAssistant, setup_entry) -> None:
    entry, _device = setup_entry
    with patch(
        "custom_components.bedjet.config_flow.async_current_scanners", return_value=[]
    ):
        result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["type"] == "form"
    assert result["step_id"] == "init"


async def test_user_flow_shows_form_with_step_id(hass: HomeAssistant) -> None:
    hass.config.components.update({"bluetooth", "bluetooth_adapters"})
    info = SimpleNamespace(
        address=ADDRESS,
        name="BEDJET",
        service_uuids=[],
        device=MagicMock(),
        advertisement=MagicMock(),
        source="AA:BB:CC:DD:EE:FF",
    )
    with patch(
        "custom_components.bedjet.config_flow.async_discovered_service_info",
        return_value=[info],
    ):
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": "user"}
        )
    assert result["type"] == "form"
    assert result["step_id"] == "user"
