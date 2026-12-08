from homeassistant.components.sensor import SensorEntity
from homeassistant.const import Platform

from . import make_platform_setup
from .core.attribute import HaierAttribute
from .core.device import HaierDevice
from .entity import HaierAbstractEntity


class HaierSensor(HaierAbstractEntity, SensorEntity):

    def __init__(self, device: HaierDevice, attribute: HaierAttribute):
        super().__init__(device, attribute)
        self._comparison_table = attribute.ext.get('value_comparison_table')

    def _update_value(self):
        value = self._attributes_data[self._attribute.key]
        if value in (None, ''):
            self._attr_native_value = None
            return

        if self._comparison_table:
            self._attr_native_value = self._comparison_table.get(value, value)
        else:
            self._attr_native_value = value


async_setup_entry = make_platform_setup(Platform.SENSOR, HaierSensor)





