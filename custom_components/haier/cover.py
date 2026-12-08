import logging

from homeassistant.components.cover import CoverEntity
from homeassistant.const import Platform

from . import make_platform_setup
from .entity import HaierAbstractEntity
from .helpers import try_read_as_bool

_LOGGER = logging.getLogger(__name__)
_CMD_OPEN = {'onOffStatus': True}
_CMD_CLOSE = {'onOffStatus': False}
_CMD_STOP = {'pause': True}

async_setup_entry = make_platform_setup(Platform.COVER, lambda device, attribute: HaierCover(device, attribute))


class HaierCover(HaierAbstractEntity, CoverEntity):
    _watched_keys = frozenset(('onOffStatus', 'openDegree'))

    def _update_value(self):
        self._attr_is_closed = try_read_as_bool(self._attributes_data['onOffStatus'])
        self._attr_current_cover_position = int(self._attributes_data['openDegree'])

    def open_cover(self, **kwargs) -> None:
        _LOGGER.debug("执行窗帘打开")
        self._send_command(_CMD_OPEN)

    def close_cover(self, **kwargs) -> None:
        _LOGGER.debug("执行窗帘关闭")
        self._send_command(_CMD_CLOSE)

    def stop_cover(self, **kwargs) -> None:
        _LOGGER.debug("执行窗帘暂停")
        self._send_command(_CMD_STOP)

    def set_cover_position(self, position: int) -> None:
        _LOGGER.debug("执行设置窗帘开合度")
        self._send_command({
            'openDegree': position
        })