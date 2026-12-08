"""Support for water heaters."""
import asyncio

from homeassistant.components.water_heater import (
    STATE_GAS,
    WaterHeaterEntity,
    WaterHeaterEntityFeature,
)
from homeassistant.const import STATE_OFF, Platform, UnitOfTemperature

from . import make_platform_setup
from .core.attribute import HaierAttribute
from .core.device import HaierDevice
from .entity import HaierAbstractEntity
from .helpers import try_read_as_bool

SUPPORT_FLAGS = (
    WaterHeaterEntityFeature.AWAY_MODE
    | WaterHeaterEntityFeature.TARGET_TEMPERATURE
    | WaterHeaterEntityFeature.OPERATION_MODE
)

# HA 2026.11 起使用 native_temperature_* 属性，早期版本使用 temperature_* 属性
NATIVE_TEMPERATURE = hasattr(WaterHeaterEntity, 'native_current_temperature')
_DEFAULT_HEATING_MODE_VALUE_BY_OPTION = {'半胆加热': '1', '整胆加热': '2'}
_DEFAULT_HEATING_MODE_OPTION_BY_VALUE = {'1': '半胆加热', '2': '整胆加热'}
_GAS_WATCHED_KEYS = frozenset(('outWaterTemp', 'targetTemp', 'onOffStatus'))

async_setup_entry = make_platform_setup(
    Platform.WATER_HEATER,
    lambda device, attribute: (
        HaierElectricWaterHeater(device, attribute)
        if attribute.ext.get('water_heater_type') == 'electric'
        else HaierWaterHeater(device, attribute)
    ),
)


class _HaierBaseWaterHeater(HaierAbstractEntity, WaterHeaterEntity):
    _on_off_key = 'onOffStatus'

    def __init__(self, device: HaierDevice, attribute: HaierAttribute):
        super().__init__(device, attribute)
        if NATIVE_TEMPERATURE:
            self._attr_native_temperature_unit = UnitOfTemperature.CELSIUS
        else:
            self._attr_temperature_unit = UnitOfTemperature.CELSIUS

    def _set_temperature_attrs(self, current, target) -> None:
        if current is not None:
            val = float(current)
            if NATIVE_TEMPERATURE:
                self._attr_native_current_temperature = val
            else:
                self._attr_current_temperature = val
        if target is not None:
            val = float(target)
            if NATIVE_TEMPERATURE:
                self._attr_native_target_temperature = val
            else:
                self._attr_target_temperature = val

    def _set_power(self, on: bool) -> None:
        self._send_command({self._on_off_key: on})


class HaierWaterHeater(_HaierBaseWaterHeater):
    _watched_keys = _GAS_WATCHED_KEYS

    def __init__(self, device: HaierDevice, attribute: HaierAttribute):
        super().__init__(device, attribute)
        self._attr_supported_features = SUPPORT_FLAGS
        self._attr_operation_list = [STATE_OFF, STATE_GAS]

    def set_temperature(self, **kwargs) -> None:
        self._send_command({'targetTemp': kwargs['temperature']})

    def _update_value(self):
        data = self._attributes_data
        self._set_temperature_attrs(data.get('outWaterTemp'), data['targetTemp'])

        if not try_read_as_bool(data['onOffStatus']):
            self._attr_current_operation = STATE_OFF
            self._attr_is_away_mode_on = True
        else:
            self._attr_current_operation = STATE_GAS
            self._attr_is_away_mode_on = False

    def turn_away_mode_on(self):
        """Turn away mode on."""
        self._set_power(False)

    def turn_away_mode_off(self):
        """Turn away mode off."""
        self._set_power(True)

    def set_operation_mode(self, operation_mode):
        """Set operation mode."""
        self._set_power(operation_mode == STATE_GAS)


class HaierElectricWaterHeater(_HaierBaseWaterHeater):
    """储水式电热水器。

    物模型中 targetTemperature 为只读属性，控温实际使用可写的组命令
    scourTargetTemp（“洗浴温度”）；heatingMode（半胆加热/整胆加热）只在
    开机状态下写入才会生效，因此从关机状态切换到加热模式时会先开机，
    并延迟 3 秒后再下发模式命令。
    """

    def __init__(self, device: HaierDevice, attribute: HaierAttribute):
        super().__init__(device, attribute)
        self._attr_supported_features = (
            WaterHeaterEntityFeature.TARGET_TEMPERATURE
            | WaterHeaterEntityFeature.OPERATION_MODE
            | WaterHeaterEntityFeature.ON_OFF
        )

        ext = attribute.ext
        self._set_temperature_key = ext.get('set_temperature_key', 'scourTargetTemp')
        self._target_temperature_key = ext.get('target_temperature_key', 'targetTemperature')
        self._current_temperature_key = ext.get('current_temperature_key', 'currentTemperature')
        self._on_off_key = ext.get('on_off_key', 'onOffStatus')
        self._heating_mode_key = ext.get('heating_mode_key', 'heatingMode')
        self._heating_mode_value_by_option = ext.get(
            'heating_mode_value_by_option', _DEFAULT_HEATING_MODE_VALUE_BY_OPTION
        )
        self._heating_mode_option_by_value = ext.get(
            'heating_mode_option_by_value', _DEFAULT_HEATING_MODE_OPTION_BY_VALUE
        )
        self._default_operation = ext.get('default_operation', '整胆加热')
        self._round_temp = float(attribute.options.get('target_temperature_step') or 1) >= 1
        self._watched_keys = frozenset((
            self._current_temperature_key,
            self._target_temperature_key,
            self._on_off_key,
            self._heating_mode_key,
        ))
        self._attr_operation_list = [STATE_OFF, *self._heating_mode_value_by_option]
        self._attr_current_operation = STATE_OFF

    def set_temperature(self, **kwargs) -> None:
        """Set new target temperature."""
        temperature = kwargs.get('temperature')
        if temperature is None:
            return

        value = float(temperature)
        # 物模型 dataType 为 Integer，云端接受的属性值为字符串
        if self._round_temp:
            value = int(round(value))

        self._send_command({self._set_temperature_key: str(value)})

    def turn_on(self, **kwargs) -> None:
        """Turn the water heater on."""
        self._set_power(True)

    def turn_off(self, **kwargs) -> None:
        """Turn the water heater off."""
        self._set_power(False)

    def set_operation_mode(self, operation_mode: str) -> None:
        """Set new operation mode."""
        if operation_mode == STATE_OFF:
            self._set_power(False)
            return

        mode_value = self._heating_mode_value_by_option.get(operation_mode)
        if mode_value is None:
            raise ValueError(f'Unsupported operation mode: {operation_mode}')

        if self._is_power_on():
            self._send_command({self._heating_mode_key: mode_value})
            return

        # 关机状态下 heatingMode 命令不会生效，需要先开机再延迟下发加热模式
        self._set_power(True)
        self._send_command_later({self._heating_mode_key: mode_value}, delay=3)

    def _is_power_on(self) -> bool:
        try:
            return try_read_as_bool(self._attributes_data.get(self._on_off_key))
        except ValueError:
            return False

    def _send_command_later(self, attributes: dict, delay: float) -> None:
        """延迟发送控制命令（如开机后再切换加热模式）。"""

        async def send_later():
            await asyncio.sleep(delay)
            self._send_command(attributes)

        # set_operation_mode 在 executor 线程中执行，使用 add_job 调度回事件循环
        self.hass.add_job(send_later)

    def _update_value(self):
        data = self._attributes_data
        self._set_temperature_attrs(
            data.get(self._current_temperature_key),
            data.get(self._target_temperature_key),
        )

        on_off = data.get(self._on_off_key)
        if on_off is not None and not try_read_as_bool(on_off):
            self._attr_current_operation = STATE_OFF
            return

        heating_mode = data.get(self._heating_mode_key)
        if heating_mode is not None:
            self._attr_current_operation = self._heating_mode_option_by_value.get(
                str(heating_mode), self._default_operation
            )
