from typing import Any

from homeassistant.components.button import ButtonEntity
from homeassistant.const import Platform

from . import make_platform_setup
from .entity import HaierAbstractEntity

async_setup_entry = make_platform_setup(Platform.BUTTON, lambda device, attribute: HaierButton(device, attribute))


class HaierButton(HaierAbstractEntity, ButtonEntity):

    def _update_value(self):
        # 按钮实体不持久保存值；可用性由基类 _handle_data_changed 直接更新
        return None

    def press(self, **kwargs: Any) -> None:
        payload = getattr(self, '_command_payload', None)
        if payload is None:
            payload = {self._attribute.key: self._attribute.ext['command_value']}
            self._command_payload = payload
        self._send_command(payload)