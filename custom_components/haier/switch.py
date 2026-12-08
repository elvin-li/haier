import logging
from typing import Any

from homeassistant.components.switch import SwitchEntity
from homeassistant.const import Platform

from . import make_platform_setup
from .entity import HaierAbstractEntity

_LOGGER = logging.getLogger(__name__)

async_setup_entry = make_platform_setup(Platform.SWITCH, lambda device, attribute: HaierSwitch(device, attribute))


class HaierSwitch(HaierAbstractEntity, SwitchEntity):

    def _update_value(self):
        val = self._read_bool_attribute(_LOGGER)
        if val is not None:
            self._attr_is_on = val

    def turn_on(self, **kwargs: Any) -> None:
        self._send_command({
            self._attribute.key: True
        })

    def turn_off(self, **kwargs: Any) -> None:
        self._send_command({
            self._attribute.key: False
        })

