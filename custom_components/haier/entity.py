import logging
from abc import ABC, abstractmethod
import weakref

from homeassistant.const import Platform
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity import DeviceInfo, Entity
from homeassistant.util import slugify

from . import DOMAIN
from .core.attribute import HaierAttribute
from .core.device import HaierDevice
from .core.event import (
    EVENT_DEVICE_CONTROL,
    EVENT_DEVICE_DATA_CHANGED,
    EVENT_DEVICE_ONLINE_CHANGED,
    EVENT_GATEWAY_DISCONNECTED,
    fire_event,
    listen_event,
)
from .helpers import try_read_as_bool

_LOGGER = logging.getLogger(__name__)
_MISSING = object()
_DEVICE_INFO_CACHE: weakref.WeakKeyDictionary[HaierDevice, DeviceInfo] = weakref.WeakKeyDictionary()
_EVENT_HUBS: weakref.WeakKeyDictionary[HomeAssistant, '_EntityEventHub'] = weakref.WeakKeyDictionary()


def _get_device_info(device: HaierDevice) -> DeviceInfo:
    try:
        info = _DEVICE_INFO_CACHE.get(device)
    except TypeError:
        info = None
    if info is None:
        info = DeviceInfo(
            identifiers={(DOMAIN, device.id.lower())},
            name=device.name,
            manufacturer='海尔',
            model=device.product_name,
            serial_number=device.id,
        )
        try:
            _DEVICE_INFO_CACHE[device] = info
        except TypeError:
            pass
    return info


class _EntityEventHub:
    """Shared per-HomeAssistant event router dispatching bus events to indexed entities."""

    __slots__ = ('_hass', '_all', '_by_device', '_device_wide', '_by_key', '_unsubs')

    def __init__(self, hass: HomeAssistant) -> None:
        self._hass = hass
        self._all: set['HaierAbstractEntity'] = set()
        self._by_device: dict[str, set['HaierAbstractEntity']] = {}
        self._device_wide: dict[str, set['HaierAbstractEntity']] = {}
        self._by_key: dict[tuple[str, str], set['HaierAbstractEntity']] = {}
        self._unsubs: tuple = ()

    def _ensure_listening(self) -> None:
        if self._unsubs:
            return
        self._unsubs = (
            listen_event(self._hass, EVENT_GATEWAY_DISCONNECTED, self._on_gateway_disconnected),
            listen_event(self._hass, EVENT_DEVICE_DATA_CHANGED, self._on_data_changed),
            listen_event(self._hass, EVENT_DEVICE_ONLINE_CHANGED, self._on_device_online),
        )

    def _stop_if_empty(self) -> None:
        if self._all:
            return
        for unsub in self._unsubs:
            unsub()
        self._unsubs = ()
        if _EVENT_HUBS.get(self._hass) is self:
            _EVENT_HUBS.pop(self._hass, None)

    def register(self, entity: 'HaierAbstractEntity'):
        self._ensure_listening()
        dev_id = entity._device_id
        self._all.add(entity)
        dev_set = self._by_device.get(dev_id)
        if dev_set is None:
            dev_set = set()
            self._by_device[dev_id] = dev_set
        dev_set.add(entity)

        is_wide = entity._is_button or entity._is_customize
        if is_wide:
            wide_set = self._device_wide.get(dev_id)
            if wide_set is None:
                wide_set = set()
                self._device_wide[dev_id] = wide_set
            wide_set.add(entity)
        else:
            pair = (dev_id, entity._data_key)
            key_set = self._by_key.get(pair)
            if key_set is None:
                key_set = set()
                self._by_key[pair] = key_set
            key_set.add(entity)

        def _unregister() -> None:
            self._all.discard(entity)
            if (ds := self._by_device.get(dev_id)) is not None:
                ds.discard(entity)
                if not ds:
                    self._by_device.pop(dev_id, None)
            if is_wide:
                if (ws := self._device_wide.get(dev_id)) is not None:
                    ws.discard(entity)
                    if not ws:
                        self._device_wide.pop(dev_id, None)
            else:
                pair = (dev_id, entity._data_key)
                if (ks := self._by_key.get(pair)) is not None:
                    ks.discard(entity)
                    if not ks:
                        self._by_key.pop(pair, None)
            self._stop_if_empty()

        return _unregister

    @callback
    def _on_gateway_disconnected(self, event) -> None:
        for entity in tuple(self._all):
            entity._handle_gateway_disconnected(event)

    @callback
    def _on_data_changed(self, event) -> None:
        data = event.data
        dev_id = data['deviceId']
        wide = self._device_wide.get(dev_id)
        if wide:
            for entity in tuple(wide):
                entity._handle_data_changed(event)
        incoming = data['attributes']
        if self._by_key:
            for key in incoming:
                targets = self._by_key.get((dev_id, key))
                if targets:
                    for entity in tuple(targets):
                        entity._handle_data_changed(event)

    @callback
    def _on_device_online(self, event) -> None:
        targets = self._by_device.get(event.data['deviceId'])
        if targets:
            for entity in tuple(targets):
                entity._handle_device_online(event)


def _get_event_hub(hass: HomeAssistant) -> _EntityEventHub:
    hub = _EVENT_HUBS.get(hass)
    if hub is None:
        hub = _EntityEventHub(hass)
        _EVENT_HUBS[hass] = hub
    return hub


class HaierAbstractEntity(Entity, ABC):

    _device: HaierDevice

    _attribute: HaierAttribute

    _watched_keys: frozenset[str] | None = None

    def __init__(self, device: HaierDevice, attribute: HaierAttribute):
        self._attr_unique_id = '{}.{}_{}'.format(DOMAIN, device.id, attribute.key).lower()
        self.entity_id = '{}.{}'.format(attribute.platform, slugify(self._attr_unique_id))
        self._attr_should_poll = False

        self._attr_device_info = _get_device_info(device)

        self._attr_name = attribute.display_name
        for key, value in attribute.options.items():
            setattr(self, '_attr_' + key, value)

        self._device = device
        self._device_id = device.id
        self._attribute = attribute
        self._is_customize = bool(attribute.ext.get('customize'))
        self._data_key = attribute.ext.get('data_key', attribute.key)
        self._is_button = attribute.platform == Platform.BUTTON
        self._parse_failed = False
        self._attr_available = False
        self._attributes_data = None if self._is_button else {}

    def _send_command(self, attributes):
        """发送控制命令。"""
        fire_event(self.hass, EVENT_DEVICE_CONTROL, {
            'deviceId': self._device_id,
            'attributes': attributes
        })

    @abstractmethod
    def _update_value(self):
        pass

    def _read_bool_attribute(self, logger: logging.Logger) -> bool | None:
        try:
            return try_read_as_bool(self._attributes_data[self._attribute.key])
        except ValueError:
            logger.exception('entity [%s] read value failed', self._attr_unique_id)
            self._attr_available = False
            return None

    @callback
    def _get_connected_local_gateway(self):
        domain_data = self.hass.data.get(DOMAIN)
        local_gw = domain_data.get('local_gateway') if domain_data is not None else None
        if local_gw is not None and local_gw.is_device_connected(self._device_id):
            return local_gw
        return None

    @callback
    def _is_local_connected(self) -> bool:
        return self._get_connected_local_gateway() is not None

    @callback
    def _handle_gateway_disconnected(self, _event) -> None:
        if not self._attr_available or self._is_local_connected():
            return
        self._attr_available = False
        self.async_write_ha_state()

    @callback
    def _apply_update(self, *, track_parse_failure: bool = False) -> None:
        prev_available = self._attr_available
        self._attr_available = True
        if track_parse_failure:
            self._parse_failed = False
        try:
            self._update_value()
        except KeyError as e:
            # 云端下发局部快照时缺少当前实体所需属性，保留上次状态与可用性
            self._attr_available = prev_available
            _LOGGER.debug(
                'entity [%s] attribute %s missing in this snapshot, keep previous value',
                self._attr_unique_id, e
            )
            return
        if track_parse_failure and not self._attr_available:
            self._parse_failed = True
        if prev_available or self._attr_available:
            self.async_write_ha_state()

    @callback
    def _handle_data_changed(self, event) -> None:
        if event.data['deviceId'] != self._device_id:
            return

        if self._is_button:
            if self._attr_available:
                return
            incoming = event.data['attributes']
            source = event.data.get('source')
            if source == 'local' and self._data_key not in incoming:
                return
            if source == 'cloud' and not event.data.get('local_filtered'):
                local_gw = self._get_connected_local_gateway()
                if local_gw is not None:
                    live_keys = local_gw.get_live_attributes(self._device_id)
                    if live_keys and not any(k not in live_keys for k in incoming):
                        return
            self._attr_available = True
            self.async_write_ha_state()
            return

        incoming = event.data['attributes']
        if not self._is_customize:
            key = self._data_key
            if key not in incoming:
                return
            if event.data.get('source') == 'cloud' and not event.data.get('local_filtered'):
                local_gw = self._get_connected_local_gateway()
                if local_gw is not None and key in local_gw.get_live_attributes(self._device_id):
                    return
            new_val = incoming[key]
            old_val = self._attributes_data.get(key, _MISSING)
            if (
                old_val is not _MISSING
                and type(old_val) is type(new_val)
                and old_val == new_val
                and (self._attr_available or self._parse_failed)
            ):
                return
            self._attributes_data[key] = new_val
            self._apply_update(track_parse_failure=True)
            return

        live_keys = None
        if event.data.get('source') == 'cloud' and not event.data.get('local_filtered'):
            local_gw = self._get_connected_local_gateway()
            if local_gw is not None:
                live_keys = local_gw.get_live_attributes(self._device_id)

        watched = self._watched_keys
        changed = False
        attrs_data = self._attributes_data
        for k, v in incoming.items():
            if (watched is not None and k not in watched) or (live_keys and k in live_keys):
                continue
            old_v = attrs_data.get(k, _MISSING)
            if old_v is _MISSING or type(old_v) is not type(v) or old_v != v:
                attrs_data[k] = v
                changed = True
        if not changed and self._attr_available:
            return

        self._apply_update()

    @callback
    def _handle_device_online(self, event) -> None:
        if event.data['deviceId'] != self._device_id:
            return

        # 忽略离线配置启用时保留最后状态
        domain_data = self.hass.data.get(DOMAIN)
        if domain_data is not None and domain_data.get('ignore_device_offline', False):
            return

        online = event.data['online']
        if not online and self._is_local_connected():
            return
        if self._attr_available == online:
            return

        self._attr_available = online
        self.async_write_ha_state()

    async def async_added_to_hass(self) -> None:
        self.async_on_remove(_get_event_hub(self.hass).register(self))
