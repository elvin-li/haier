from homeassistant.components.climate import (
    FAN_AUTO,
    FAN_HIGH,
    FAN_LOW,
    FAN_MEDIUM,
    FAN_OFF,
    SWING_BOTH,
    SWING_HORIZONTAL,
    SWING_OFF,
    SWING_VERTICAL,
    ClimateEntity,
    ClimateEntityFeature,
    HVACMode,
)
from homeassistant.const import Platform, UnitOfTemperature

from . import make_platform_setup
from .core.attribute import HaierAttribute
from .core.device import HaierDevice
from .entity import HaierAbstractEntity
from .helpers import try_read_as_bool

NATIVE_TEMPERATURE = hasattr(ClimateEntity, "native_current_temperature")

_OP_MODE_TO_HVAC = {
    0: HVACMode.AUTO,
    1: HVACMode.COOL,
    2: HVACMode.DRY,
    4: HVACMode.HEAT,
    6: HVACMode.FAN_ONLY,
}
_HVAC_TO_OP_MODE = {v: k for k, v in _OP_MODE_TO_HVAC.items()}
_WIND_SPEED_TO_FAN = {
    1: FAN_HIGH,
    2: FAN_MEDIUM,
    3: FAN_LOW,
    5: FAN_AUTO,
}
_FAN_TO_WIND_SPEED = {v: k for k, v in _WIND_SPEED_TO_FAN.items()}
_SWING_TO_VH = {
    SWING_OFF: (0, 0),
    SWING_HORIZONTAL: (0, 7),
    SWING_VERTICAL: (8, 0),
    SWING_BOTH: (8, 7),
}
_BASE_WATCHED_KEYS = (
    'indoorTemperature',
    'indoorHumidity',
    'targetTemperature',
    'onOffStatus',
    'operationMode',
)
_SINGLE_VENT_KEYS = frozenset((
    *_BASE_WATCHED_KEYS,
    'windSpeed',
    'windDirectionVertical',
    'windDirectionHorizontal',
))
_MULTI_VENT_KEYS = frozenset((
    *_BASE_WATCHED_KEYS,
    'windSpeedL',
    'windDirectionVerticalL',
    'windDirectionHorizontalL',
))


class HaierClimate(HaierAbstractEntity, ClimateEntity):
    _attr_hvac_modes = [
        HVACMode.OFF,
        HVACMode.AUTO,
        HVACMode.COOL,
        HVACMode.HEAT,
        HVACMode.DRY,
        HVACMode.FAN_ONLY,
    ]
    _attr_fan_modes = [
        FAN_AUTO,
        FAN_LOW,
        FAN_MEDIUM,
        FAN_HIGH,
    ]
    _attr_swing_modes = [
        SWING_OFF,
        SWING_VERTICAL,
        SWING_HORIZONTAL,
        SWING_BOTH,
    ]
    _attr_supported_features = (
        ClimateEntityFeature.TARGET_TEMPERATURE
        | ClimateEntityFeature.FAN_MODE
        | ClimateEntityFeature.SWING_MODE
        | ClimateEntityFeature.TURN_OFF
        | ClimateEntityFeature.TURN_ON
    )

    def __init__(self, device: HaierDevice, attribute: HaierAttribute):
        super().__init__(device, attribute)
        self._exist_multiple_vents = bool(attribute.ext['exist_multiple_vents'])
        self._watched_keys = _MULTI_VENT_KEYS if self._exist_multiple_vents else _SINGLE_VENT_KEYS
        if NATIVE_TEMPERATURE:
            self._attr_native_temperature_unit = UnitOfTemperature.CELSIUS
        else:
            self._attr_temperature_unit = UnitOfTemperature.CELSIUS

    def _vent_attr(self, base_key: str, default=None):
        key = f'{base_key}L' if self._exist_multiple_vents else base_key
        if default is None:
            return self._attributes_data[key]
        return self._attributes_data.get(key, default)

    def _update_value(self):
        data = self._attributes_data
        if (indoor_temp := data.get('indoorTemperature')) is not None:
            temp_val = float(indoor_temp)
            if NATIVE_TEMPERATURE:
                self._attr_native_current_temperature = temp_val
            else:
                self._attr_current_temperature = temp_val

        if (humidity := data.get('indoorHumidity')) is not None:
            humidity_val = float(humidity)
            if humidity_val != 0:
                self._attr_current_humidity = humidity_val

        target_val = float(data['targetTemperature'])
        if NATIVE_TEMPERATURE:
            self._attr_native_target_temperature = target_val
        else:
            self._attr_target_temperature = target_val

        if not try_read_as_bool(data['onOffStatus']):
            # 关机状态
            self._attr_hvac_mode = HVACMode.OFF
            self._attr_fan_mode = FAN_OFF
            self._attr_swing_mode = SWING_OFF
            return

        self._attr_hvac_mode = _OP_MODE_TO_HVAC.get(int(data['operationMode']))
        self._attr_fan_mode = _WIND_SPEED_TO_FAN.get(int(self._vent_attr('windSpeed')))

        wind_vertical = int(self._vent_attr('windDirectionVertical', '0'))
        wind_horizontal = int(self._vent_attr('windDirectionHorizontal', '0'))
        if wind_horizontal == 0 and wind_vertical == 0:
            self._attr_swing_mode = SWING_OFF
        elif wind_horizontal != 0 and wind_vertical != 0:
            self._attr_swing_mode = SWING_BOTH
        elif wind_horizontal != 0:
            self._attr_swing_mode = SWING_HORIZONTAL
        else:
            self._attr_swing_mode = SWING_VERTICAL

    def turn_on(self) -> None:
        self.set_hvac_mode(HVACMode.AUTO)

    def turn_off(self) -> None:
        self.set_hvac_mode(HVACMode.OFF)

    def set_hvac_mode(self, hvac_mode: HVACMode) -> None:
        if hvac_mode == HVACMode.OFF:
            self._send_command({'onOffStatus': False})
            return

        if not try_read_as_bool(self._attributes_data['onOffStatus']):
            self._send_command({'onOffStatus': True})

        self._send_command({'operationMode': _HVAC_TO_OP_MODE[hvac_mode]})

    def set_fan_mode(self, fan_mode: str) -> None:
        value = _FAN_TO_WIND_SPEED[fan_mode]
        if self._exist_multiple_vents:
            self._send_command({'windSpeedL': value, 'windSpeedR': value})
        else:
            self._send_command({'windSpeed': value})

    def set_swing_mode(self, swing_mode: str) -> None:
        v_val, h_val = _SWING_TO_VH.get(swing_mode, (0, 0))
        if self._exist_multiple_vents:
            self._send_command({
                'windDirectionVerticalL': v_val,
                'windDirectionVerticalR': v_val,
                'windDirectionHorizontalL': h_val,
                'windDirectionHorizontalR': h_val,
            })
        else:
            self._send_command({
                'windDirectionVertical': v_val,
                'windDirectionHorizontal': h_val,
            })

    def set_temperature(self, **kwargs) -> None:
        self._send_command({'targetTemperature': kwargs['temperature']})


async_setup_entry = make_platform_setup(Platform.CLIMATE, HaierClimate)
