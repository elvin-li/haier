from homeassistant.components.number import NumberEntity
from homeassistant.const import Platform

from . import make_platform_setup
from .entity import HaierAbstractEntity


class HaierNumber(HaierAbstractEntity, NumberEntity):

    def _update_value(self):
        self._attr_native_value = self._attributes_data[self._attribute.key]

    def set_native_value(self, value: float) -> None:
        self._send_command({
            self._attribute.key: value
        })


async_setup_entry = make_platform_setup(Platform.NUMBER, HaierNumber)



