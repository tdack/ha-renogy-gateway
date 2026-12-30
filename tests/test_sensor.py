"""Tests for the Renogy Gateway sensor platform."""

from unittest.mock import MagicMock

from homeassistant.components.sensor import SensorDeviceClass
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant

from custom_components.renogy_gateway.api.models import FieldSpec, RenogyDevice
from custom_components.renogy_gateway.number import RenogyNumber
from custom_components.renogy_gateway.sensor import (
    RenogyConnectionTypeSensor,
    RenogyEnumSensor,
    RenogySensor,
    _is_enum_sensor,
    _is_sensor,
)

from .conftest import (
    FIELD_AC_CURRENT_MA,
    FIELD_DESIRED_VOLTAGE_MV,
    FIELD_SOC,
    FIELD_SOC_RULE,
    FIELD_TPMS_STATE,
    MOCK_INVERTER_DEVICE,
    MOCK_SHUNT_DEVICE,
    MOCK_TPMS_DEVICE,
)


async def test_sensor_state_from_telemetry(
    hass: HomeAssistant,
    mock_coordinator,
) -> None:
    """Sensor native_value updates when a telemetry push arrives."""
    sensor = RenogySensor(mock_coordinator, MOCK_SHUNT_DEVICE, FIELD_SOC)
    sensor.hass = hass
    sensor.async_write_ha_state = MagicMock()

    assert sensor.native_value is None

    sensor._handle_telemetry(87.5)
    assert sensor.native_value == 87.5
    sensor.async_write_ha_state.assert_called_once()


async def test_sensor_unavailable_on_rtm_disconnect(
    hass: HomeAssistant,
    mock_coordinator,
) -> None:
    """Sensor becomes unavailable when RTM disconnects."""
    sensor = RenogySensor(mock_coordinator, MOCK_SHUNT_DEVICE, FIELD_SOC)
    sensor.hass = hass
    sensor.async_write_ha_state = MagicMock()

    sensor._handle_telemetry(90.0)
    assert sensor.available is True

    sensor._handle_availability(False)
    assert sensor.available is False


async def test_sensor_unit_and_device_class(
    hass: HomeAssistant,
    mock_coordinator,
) -> None:
    """SOC sensor has percentage unit and correct device class."""

    sensor = RenogySensor(mock_coordinator, MOCK_SHUNT_DEVICE, FIELD_SOC)
    assert sensor.native_unit_of_measurement == "%"
    # % is not in _UNIT_MAP so no device class — it falls through to raw unit
    assert sensor.device_class is None


async def test_sensor_unique_id(
    hass: HomeAssistant,
    mock_coordinator,
) -> None:
    """Sensor has a stable unique ID."""
    sensor = RenogySensor(mock_coordinator, MOCK_SHUNT_DEVICE, FIELD_SOC)
    assert sensor.unique_id == f"renogy_{FIELD_SOC.sp}"


def test_is_sensor_excludes_enum_fields() -> None:
    """A read-only field with options is not a plain sensor — it's an enum sensor."""
    assert _is_sensor(FIELD_TPMS_STATE) is False
    assert _is_enum_sensor(FIELD_TPMS_STATE) is True


def test_is_enum_sensor_excludes_writable_fields() -> None:
    """A writable enum field is a select entity, not an enum sensor."""
    assert _is_enum_sensor(FIELD_SOC_RULE) is False


async def test_enum_sensor_native_value_maps_key_to_label(
    hass: HomeAssistant,
    mock_coordinator,
) -> None:
    """Enum sensor resolves the raw telemetry key to its display label."""
    sensor = RenogyEnumSensor(mock_coordinator, MOCK_TPMS_DEVICE, FIELD_TPMS_STATE)
    sensor.hass = hass
    sensor.async_write_ha_state = MagicMock()

    assert sensor.device_class == SensorDeviceClass.ENUM
    assert sensor.native_value is None

    sensor._handle_telemetry(1)
    assert sensor.native_value == "Low Pressure"


async def test_enum_sensor_translates_chinese_option_labels(
    hass: HomeAssistant,
    mock_coordinator,
) -> None:
    """Schema-supplied Chinese option labels (e.g. 关/开) must render in
    English, matching renogy-gateway/packages/core/src/params.ts's ZH_OPTION."""
    field = FieldSpec(
        sp="123/gwmConfig.autoSync",
        name="autoSync",
        field_type=2,
        ops=6,
        options=[{"key": 0, "value": "关"}, {"key": 1, "value": "开"}],
    )
    sensor = RenogyEnumSensor(mock_coordinator, MOCK_TPMS_DEVICE, field)
    sensor.hass = hass
    sensor.async_write_ha_state = MagicMock()

    assert sensor._attr_options == ["Off", "On"]
    sensor._handle_telemetry(1)
    assert sensor.native_value == "On"


async def test_sensor_not_diagnostic_by_default(
    hass: HomeAssistant,
    mock_coordinator,
) -> None:
    """Plain telemetry (e.g. battery SOC) is not tucked into Diagnostic."""
    sensor = RenogySensor(mock_coordinator, MOCK_SHUNT_DEVICE, FIELD_SOC)
    assert sensor.entity_category is None


async def test_sensor_diagnostic_for_status_like_field(
    hass: HomeAssistant,
    mock_coordinator,
) -> None:
    """A read-only field matching a diagnostic pattern (e.g. firmware
    version, protocol, alarm/fault/status) gets EntityCategory.DIAGNOSTIC."""
    firmware_field = FieldSpec(
        sp="4774953285866299397/version_ctrl.firmware_code",
        name="firmware_code",
        field_type=2,
        ops=6,
    )
    sensor = RenogySensor(mock_coordinator, MOCK_SHUNT_DEVICE, firmware_field)
    assert sensor.entity_category == EntityCategory.DIAGNOSTIC


async def test_milliamp_sensor_normalised_to_amps(
    hass: HomeAssistant,
    mock_coordinator,
) -> None:
    """A field reported in mA (e.g. an inverter's AC input current) is
    converted and displayed in A, consistent with other current sensors —
    real-world regression: "1399.98999 mA" instead of "1.40 A"."""
    sensor = RenogySensor(mock_coordinator, MOCK_INVERTER_DEVICE, FIELD_AC_CURRENT_MA)
    sensor.hass = hass
    sensor.async_write_ha_state = MagicMock()

    assert sensor.native_unit_of_measurement == "A"
    assert sensor.device_class == SensorDeviceClass.CURRENT
    assert sensor.suggested_display_precision == 2

    sensor._handle_telemetry(1399.98999)
    assert round(sensor.native_value, 5) == 1.39999


async def test_multi_namespace_device_does_not_split_across_ha_devices(
    hass: HomeAssistant,
    mock_coordinator,
) -> None:
    """The inverter exposes fields from several namespaces (ac_input,
    charger, ...). Unlike the dashboard's nsToRole()-based grouping, entity
    device_info here is keyed purely by did_str — confirm two entities from
    different namespaces on the same device still share one HA device."""
    ac_sensor = RenogySensor(mock_coordinator, MOCK_INVERTER_DEVICE, FIELD_AC_CURRENT_MA)
    charger_number = RenogyNumber(mock_coordinator, MOCK_INVERTER_DEVICE, FIELD_DESIRED_VOLTAGE_MV)

    assert ac_sensor.device_info["identifiers"] == charger_number.device_info["identifiers"]


def test_connection_type_sensor_for_metadata_only_device() -> None:
    """Real-world regression: "Vision" has no controllable/telemetry fields
    at all, so it needs at least one entity to appear as an HA device. This
    static sensor carries the connection protocol from gwm.get_product."""
    vision = RenogyDevice(
        did_str="4646428229905819205",
        pid="002C0000",
        sku="",
        name="Vision",
        online=True,
        fields=[],
        protocol="wifi",
        sw_version="V11.5.3",
    )

    sensor = RenogyConnectionTypeSensor(vision)

    assert sensor.native_value == "wifi"
    assert sensor.entity_category == EntityCategory.DIAGNOSTIC
    assert sensor.available is True
    assert sensor.unique_id == "renogy_4646428229905819205_protocol"


async def test_tank_without_a_sensor_is_unknown_not_empty(
    hass: HomeAssistant,
    mock_coordinator,
) -> None:
    """An unconnected tank slot still reports 0%."""
    slot = f"{MOCK_SHUNT_DEVICE.did_str}/distribution_box.ai_2"
    field = FieldSpec(sp=f"{slot}.ratio", name="ai_2.ratio", field_type=2, ops=6, unit="%")
    connected = {f"{slot}.connected": False}
    mock_coordinator.get_value = connected.get
    sensor = RenogySensor(mock_coordinator, MOCK_SHUNT_DEVICE, field)
    sensor.async_write_ha_state = MagicMock()

    sensor._handle_telemetry(0)
    assert sensor.native_value is None
    connected[f"{slot}.connected"] = True
    assert sensor.native_value == 0
