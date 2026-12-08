import logging

from homeassistant.components.select import SelectEntity
from homeassistant.const import Platform

from . import make_platform_setup
from .core.attribute import HaierAttribute
from .core.device import HaierDevice
from .entity import HaierAbstractEntity

_LOGGER = logging.getLogger(__name__)
_MISSING = object()


class HaierSelect(HaierAbstractEntity, SelectEntity):

    def __init__(self, device: HaierDevice, attribute: HaierAttribute):
        super().__init__(device, attribute)

        table = attribute.ext.get('value_comparison_table')
        if table is None:
            raise ValueError('value_comparison_table must exist')
        self._comparison_table = table

    def _update_value(self):
        self._attr_current_option = self._get_value_from_comparison_table(self._attributes_data[self._data_key])

    def select_option(self, option: str) -> None:
        self._send_command({
            self._data_key: self._get_value_from_comparison_table(option)
        })

    def _get_value_from_comparison_table(self, value):
        key = str(value)
        mapped = self._comparison_table.get(key, _MISSING)
        if mapped is _MISSING:
            _LOGGER.warning(
                'Device [%s] attribute [%s] value [%s] not recognizable',
                self._device_id,
                self._attribute.key,
                value,
            )
            return value

        return mapped


async_setup_entry = make_platform_setup(Platform.SELECT, HaierSelect)
