import logging

from homeassistant.components.binary_sensor import BinarySensorEntity
from homeassistant.const import Platform

from . import make_platform_setup
from .entity import HaierAbstractEntity

_LOGGER = logging.getLogger(__name__)

async_setup_entry = make_platform_setup(Platform.BINARY_SENSOR, lambda device, attribute: HaierBinarySensor(device, attribute))


class HaierBinarySensor(HaierAbstractEntity, BinarySensorEntity):

    def _update_value(self):
        val = self._read_bool_attribute(_LOGGER)
        if val is not None:
            self._attr_is_on = val

