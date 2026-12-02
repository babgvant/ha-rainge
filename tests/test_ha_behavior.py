"""Integration policy tests with explicit HA doubles for non-HA environments.

These exercise our code, not HA's scheduler, entity registry, or reauth engine.
"""

import importlib
import importlib.util
import sys
import types
from dataclasses import dataclass
from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest

from custom_components.rainforest_eagle_local.api import (
    EagleAuthenticationError,
    EagleConnectionError,
    EagleLocalApi,
    MeterReading,
)

from .test_api import DEVICE_LIST, QUERY, FakeResponse, FakeSession

PACKAGE = "custom_components.rainforest_eagle_local"


@pytest.fixture
def ha(monkeypatch):
    """Install minimal doubles only for the duration of each policy test."""

    def module(name, **attrs):
        obj = types.ModuleType(name)
        obj.__dict__.update(attrs)
        monkeypatch.setitem(sys.modules, name, obj)
        return obj

    class Generic:
        def __class_getitem__(cls, item):
            return cls

    class UpdateFailed(Exception):
        pass

    class AuthFailed(Exception):
        pass

    class Coordinator(Generic):
        def __init__(self, hass, logger, **kwargs):
            self.__dict__.update(kwargs)
            self.last_update_success = True
            self.data = None
            self.config_entry.async_on_unload(self.async_shutdown)

        async def async_config_entry_first_refresh(self):
            self.data = await self._async_update_data()

        async def async_shutdown(self):
            pass

    class CoordinatorEntity(Generic):
        def __init__(self, coordinator):
            self.coordinator = coordinator

        @property
        def available(self):
            return self.coordinator.last_update_success

    @dataclass(frozen=True, kw_only=True)
    class Description:
        key: str
        translation_key: str | None = None
        device_class: str | None = None
        state_class: str | None = None
        native_unit_of_measurement: str | None = None

    module("homeassistant")
    module("homeassistant.config_entries", ConfigEntry=Generic)
    module("homeassistant.core", HomeAssistant=Generic)
    module(
        "homeassistant.exceptions",
        ConfigEntryAuthFailed=AuthFailed,
        ConfigEntryNotReady=UpdateFailed,
    )
    units = {
        "UnitOfElectricCurrent": ("AMPERE", "A"),
        "UnitOfElectricPotential": ("VOLT", "V"),
        "UnitOfEnergy": ("KILO_WATT_HOUR", "kWh"),
        "UnitOfFrequency": ("HERTZ", "Hz"),
        "UnitOfPower": ("KILO_WATT", "kW"),
    }
    module(
        "homeassistant.const",
        CONF_HOST="host",
        **{
            name: types.SimpleNamespace(**{key: value})
            for name, (key, value) in units.items()
        },
    )
    module("homeassistant.helpers")
    module(
        "homeassistant.helpers.update_coordinator",
        DataUpdateCoordinator=Coordinator,
        CoordinatorEntity=CoordinatorEntity,
        UpdateFailed=UpdateFailed,
    )
    registry = module(
        "homeassistant.helpers.device_registry",
        DeviceInfo=dict,
        async_get=Mock(return_value=Mock()),
    )
    session = FakeSession([])
    sessions = module(
        "homeassistant.helpers.aiohttp_client",
        async_get_clientsession=Mock(return_value=session),
    )
    module("homeassistant.helpers.entity_platform", AddConfigEntryEntitiesCallback=Mock)
    module("homeassistant.components")
    classes = {
        key: key
        for key in ("POWER", "ENERGY", "VOLTAGE", "CURRENT", "FREQUENCY", "TIMESTAMP")
    }
    module(
        "homeassistant.components.sensor",
        SensorEntity=type("SensorEntity", (), {}),
        SensorEntityDescription=Description,
        SensorDeviceClass=types.SimpleNamespace(**classes),
        SensorStateClass=types.SimpleNamespace(
            MEASUREMENT="measurement", TOTAL_INCREASING="total_increasing"
        ),
    )
    module(
        "homeassistant.components.diagnostics",
        async_redact_data=lambda data, keys: {
            key: "**REDACTED**" if key in keys else val for key, val in data.items()
        },
    )
    coordinator = importlib.import_module(f"{PACKAGE}.coordinator")
    sensor = importlib.import_module(f"{PACKAGE}.sensor")
    diagnostics = importlib.import_module(f"{PACKAGE}.diagnostics")
    spec = importlib.util.spec_from_file_location(
        f"{PACKAGE}.integration_test",
        Path(coordinator.__file__).with_name("__init__.py"),
    )
    spec.submodule_search_locations = None
    integration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(integration)
    entry = Mock(
        data={"host": "host", "cloud_id": "id", "install_code": "secret"},
        options={},
        entry_id="entry",
    )
    hass = Mock()
    hass.config_entries.async_forward_entry_setups = AsyncMock()
    hass.config_entries.async_unload_platforms = AsyncMock(return_value=True)
    hass.config_entries.async_reload = AsyncMock()
    yield types.SimpleNamespace(
        coordinator=coordinator,
        sensor=sensor,
        entry=entry,
        diagnostics=diagnostics,
        hass=hass,
        session=session,
        integration=integration,
        registry=registry,
        sessions=sessions,
        UpdateFailed=UpdateFailed,
        AuthFailed=AuthFailed,
    )
    for name in ("coordinator", "sensor", "diagnostics"):
        sys.modules.pop(f"{PACKAGE}.{name}", None)


async def make_coordinator(ha):
    api = EagleLocalApi(
        FakeSession([FakeResponse(DEVICE_LIST), FakeResponse(QUERY)]),
        "host",
        "id",
        "secret",
    )
    meter = (await api.async_get_devices())[0]
    result = ha.coordinator.EagleCoordinator(ha.hass, ha.entry, api, meter)
    await result.async_config_entry_first_refresh()
    return result


async def test_bounded_backoff_manual_refresh_and_recovery(ha, monkeypatch, caplog):
    now = [1000.0]
    monkeypatch.setattr(ha.coordinator, "monotonic", lambda: now[0])
    monkeypatch.setattr(ha.coordinator, "uniform", lambda low, high: high)
    coordinator = await make_coordinator(ha)
    original = coordinator.data
    coordinator.api.async_get_meter_data = AsyncMock(
        side_effect=EagleConnectionError("TCP failure", category="tcp")
    )
    expected = [20, 40, 80, 160, 300, 300, 300]
    for number, delay in enumerate(expected, 1):
        with pytest.raises(ha.UpdateFailed):
            await coordinator._async_update_data()
        assert coordinator.update_interval == timedelta(seconds=delay)
        assert coordinator.consecutive_failures == number
        # Even repeated manual requests produce no extra network work.
        for _ in range(5):
            await coordinator.async_request_refresh()
            with pytest.raises(ha.UpdateFailed):
                await coordinator._async_update_data()
        assert coordinator.api.async_get_meter_data.await_count == number
        assert coordinator.data is original
        now[0] += delay
    coordinator.api.async_get_meter_data.side_effect = None
    coordinator.api.async_get_meter_data.return_value = (
        original.meter,
        original.readings,
    )
    with caplog.at_level("INFO"):
        recovered = await coordinator._async_update_data()
    assert recovered == original
    assert coordinator.update_interval == timedelta(seconds=10)
    assert coordinator.consecutive_failures == 0
    assert coordinator.communication_diagnostics()["outage_seconds"] is None
    assert coordinator.last_outage_duration == sum(expected)
    assert "recovered" in caplog.text


async def test_early_ha_timer_does_not_double_backoff(ha, monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(ha.coordinator, "monotonic", lambda: now[0])
    monkeypatch.setattr(ha.coordinator, "uniform", lambda low, high: high)
    coordinator = await make_coordinator(ha)
    coordinator.api.async_get_meter_data = AsyncMock(
        side_effect=EagleConnectionError("down")
    )
    with pytest.raises(ha.UpdateFailed):
        await coordinator._async_update_data()
    now[0] += 19.5
    with pytest.raises(ha.UpdateFailed):
        await coordinator._async_update_data()
    assert coordinator.api.async_get_meter_data.await_count == 2


async def test_jitter_bounds_and_configured_interval(ha, monkeypatch):
    ha.entry.options = {"update_interval": 30}
    coordinator = await make_coordinator(ha)
    monkeypatch.setattr(ha.coordinator, "uniform", lambda low, high: low)
    coordinator.api.async_get_meter_data = AsyncMock(
        side_effect=EagleConnectionError("down")
    )
    with pytest.raises(ha.UpdateFailed):
        await coordinator._async_update_data()
    assert coordinator.update_interval == timedelta(seconds=30)
    assert coordinator.normal_interval == timedelta(seconds=30)


async def test_auth_stops_transient_retry_policy(ha):
    coordinator = await make_coordinator(ha)
    coordinator.api.async_get_meter_data = AsyncMock(
        side_effect=EagleAuthenticationError("secret rejected")
    )
    with pytest.raises(ha.AuthFailed, match="authentication failed"):
        await coordinator._async_update_data()
    assert coordinator.consecutive_failures == 0
    assert coordinator.update_interval == timedelta(seconds=10)


@pytest.mark.parametrize(
    "value,unit",
    [
        ("bad", "kWh"),
        (Decimal("NaN"), "kWh"),
        (Decimal("Infinity"), "kWh"),
        (Decimal(-1), "kWh"),
        (Decimal(12), "MWh"),
    ],
)
async def test_invalid_energy_is_unavailable(ha, value, unit):
    coordinator = await make_coordinator(ha)
    description = ha.sensor.SENSORS[1]
    coordinator.data.readings[description.key] = MeterReading(value, unit)
    sensor = ha.sensor.EagleReadingSensor(coordinator, description)
    assert not sensor.available
    assert sensor.native_value is None


async def test_availability_ids_and_cumulative_energy_continuity(ha):
    coordinator = await make_coordinator(ha)
    energy = ha.sensor.EagleReadingSensor(coordinator, ha.sensor.SENSORS[1])
    imported = ha.sensor.EagleDirectionalPowerSensor(coordinator, "import")
    exported = ha.sensor.EagleDirectionalPowerSensor(coordinator, "export")
    assert energy._attr_unique_id == "0x001350050047376f_currentsummationdelivered"
    assert energy.native_value == Decimal("1234.500")
    assert energy._attr_state_class == "total_increasing"
    assert imported.native_value == 0
    assert exported.native_value == Decimal("1.250")
    coordinator.last_update_success = False
    assert not energy.available and not imported.available and not exported.available
    coordinator.last_update_success = True
    assert energy.available
    coordinator.data.readings[energy.entity_description.key] = MeterReading(
        Decimal(1234501), "Wh"
    )
    assert energy.native_value == Decimal("1234.501")
    coordinator.data.readings.pop(ha.sensor.POWER_KEY)
    assert not imported.available and imported.native_value is None
    assert not exported.available and exported.native_value is None
    assert energy.available


async def test_diagnostics_redact_credentials_and_report_outage(ha):
    ha.entry.runtime_data = await make_coordinator(ha)
    result = await ha.diagnostics.async_get_config_entry_diagnostics(ha.hass, ha.entry)
    assert result["configuration"]["cloud_id"] == "***"
    assert "secret" not in str(result)
    assert result["communication"]["consecutive_failed_updates"] == 0
    assert result["communication"]["last_request_seconds"] >= 0


async def test_setup_unload_and_reload_keep_shared_session(ha):
    for _ in range(2):
        callbacks = []
        ha.entry.async_on_unload.side_effect = callbacks.append
        ha.session.responses.extend([FakeResponse(DEVICE_LIST), FakeResponse(QUERY)])
        assert await ha.integration.async_setup_entry(ha.hass, ha.entry)
        api = ha.entry.runtime_data.api
        assert api._session is ha.session
        assert len(ha.session.calls) in (2, 4)
        assert await ha.integration.async_unload_entry(ha.hass, ha.entry)
        # HA executes registered async unload callbacks after platform unload.
        for callback in callbacks[:2]:
            await callback()
        assert api._closed
        assert not api._request_lock.locked()
    await ha.integration._async_reload_entry(ha.hass, ha.entry)
    ha.hass.config_entries.async_reload.assert_awaited_once_with("entry")
    assert not hasattr(ha.session, "close")
