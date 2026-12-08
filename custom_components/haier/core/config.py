import time
from typing import List

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant

from custom_components.haier.const import FILTER_TYPE_EXCLUDE, FILTER_TYPE_INCLUDE
from custom_components.haier.core.client import DEFAULT_APP_SOURCE

_VALID_FILTER_TYPES = (FILTER_TYPE_EXCLUDE, FILTER_TYPE_INCLUDE)


def _matches_filter(filter_type: str, targets, item_id: str) -> bool:
    return item_id in targets if filter_type == FILTER_TYPE_EXCLUDE else item_id not in targets


class _BaseEntryConfig:
    __slots__ = ('_hass', '_config')

    def __init__(self, hass: HomeAssistant, config: ConfigEntry):
        self._hass = hass
        self._config = config

    def _save_section(self, data_patch: dict, *, title: str | None = None) -> None:
        kwargs: dict = {'data': {**self._config.data, **data_patch}}
        if title is not None:
            kwargs['title'] = title
        self._hass.config_entries.async_update_entry(self._config, **kwargs)


class AccountConfig(_BaseEntryConfig):
    """账户配置。"""

    __slots__ = ('client_id', 'token', 'refresh_token', 'expires_at', 'app_source')

    client_id: str
    token: str
    refresh_token: str
    expires_at: int
    app_source: str

    def __init__(self, hass: HomeAssistant, config: ConfigEntry):
        super().__init__(hass, config)
        cfg = config.data.get('account', {})
        self.client_id = cfg.get('client_id', '')
        self.token = cfg.get('token', '')
        self.refresh_token = cfg.get('refresh_token', '')
        self.expires_at = cfg.get('expires_at', 0)
        self.app_source = cfg.get('app_source', DEFAULT_APP_SOURCE)

    def save(self, mobile: str | None = None):
        self._save_section(
            {
                'account': {
                    'client_id': self.client_id,
                    'token': self.token,
                    'refresh_token': self.refresh_token,
                    'expires_at': self.expires_at,
                    'app_source': self.app_source,
                }
            },
            title=f'Haier: {mobile}' if mobile else self._config.title,
        )


class PreferencesConfig(_BaseEntryConfig):
    """偏好配置。"""

    __slots__ = ('default_load_all_entity', 'ignore_device_offline')

    default_load_all_entity: bool
    ignore_device_offline: bool

    def __init__(self, hass: HomeAssistant, config: ConfigEntry):
        super().__init__(hass, config)
        cfg = config.data.get('preferences', {})
        self.default_load_all_entity = cfg.get('default_load_all_entity', True)
        self.ignore_device_offline = cfg.get('ignore_device_offline', False)

    def save(self):
        self._save_section(
            {
                'preferences': {
                    'default_load_all_entity': self.default_load_all_entity,
                    'ignore_device_offline': self.ignore_device_offline,
                }
            }
        )


class LocalControlConfig(_BaseEntryConfig):
    """局域网本地控制配置（实验性，默认关闭）。"""

    __slots__ = ('enabled', 'hosts')

    def __init__(self, hass: HomeAssistant, config: ConfigEntry):
        super().__init__(hass, config)
        cfg = config.data.get('local_control') or {}
        self.enabled = bool(cfg.get('enabled', False))
        raw_hosts = cfg.get('hosts', [])
        self.hosts = (
            [s for h in raw_hosts if (s := str(h).strip())]
            if isinstance(raw_hosts, list)
            else []
        )

    def save(self):
        payload = {
            'enabled': bool(self.enabled),
            'hosts': list(self.hosts),
        }
        cur = self._config.data.get('local_control')
        if cur == payload or (cur is None and not payload['enabled'] and not payload['hosts']):
            return
        self._save_section({'local_control': payload})


class DeviceFilterConfig(_BaseEntryConfig):
    """设备筛选配置。"""

    __slots__ = ('_filter_type', '_target_devices')

    _filter_type: str
    _target_devices: List[str]

    def __init__(self, hass: HomeAssistant, config: ConfigEntry):
        super().__init__(hass, config)
        cfg = config.data.get('device_filter', {})
        self._filter_type = cfg.get('filter_type', FILTER_TYPE_EXCLUDE)
        self._target_devices = cfg.get('target_devices', [])

    def set_filter_type(self, filter_type: str):
        if filter_type not in _VALID_FILTER_TYPES:
            raise ValueError()
        self._filter_type = filter_type

    @property
    def filter_type(self):
        return self._filter_type

    def set_target_devices(self, devices: List[str]):
        if not isinstance(devices, list):
            raise ValueError()
        self._target_devices = devices

    @property
    def target_devices(self):
        return self._target_devices

    def add_device(self, device: str):
        if device not in self._target_devices:
            self._target_devices.append(device)

    def remove_device(self, device: str):
        self._target_devices.remove(device)

    @staticmethod
    def is_skip(hass: HomeAssistant, config: ConfigEntry, device_id: str) -> bool:
        cfg = config.data.get('device_filter', {})
        return _matches_filter(
            cfg.get('filter_type', FILTER_TYPE_EXCLUDE),
            cfg.get('target_devices', ()),
            device_id,
        )

    def save(self):
        self._save_section(
            {
                'device_filter': {
                    'filter_type': self._filter_type,
                    'target_devices': self._target_devices,
                }
            }
        )


class EntityFilterConfig(_BaseEntryConfig):
    """实体筛选配置。"""

    __slots__ = ('_preferences_cfg', '_cfg')

    _cfg: List[dict]

    def __init__(self, hass: HomeAssistant, config: ConfigEntry):
        super().__init__(hass, config)
        self._preferences_cfg = PreferencesConfig(hass, config)
        self._cfg = config.data.get('entity_filter', [])

    def _find_item(self, device_id: str) -> dict | None:
        for item in self._cfg:
            if item['device_id'] == device_id:
                return item
        return None

    def set_filter_type(self, device_id: str, filter_type: str):
        if filter_type not in _VALID_FILTER_TYPES:
            raise ValueError()
        item = self._find_item(device_id)
        if item is not None:
            item['filter_type'] = filter_type
        else:
            self._cfg.append(self._generate_entity_filer_item(device_id, filter_type=filter_type))

    def get_filter_type(self, device_id: str) -> str:
        item = self._find_item(device_id)
        if item is not None:
            return item['filter_type']
        return FILTER_TYPE_EXCLUDE if self._preferences_cfg.default_load_all_entity else FILTER_TYPE_INCLUDE

    def set_target_entities(self, device_id: str, entities: List[str]):
        if not isinstance(entities, list):
            raise ValueError()
        item = self._find_item(device_id)
        if item is not None:
            item['target_entities'] = entities
        else:
            self._cfg.append(self._generate_entity_filer_item(device_id, entities=entities))

    def get_target_entities(self, device_id: str) -> List[str]:
        item = self._find_item(device_id)
        return item['target_entities'] if item is not None else []

    @staticmethod
    def is_skip(hass: HomeAssistant, config: ConfigEntry, device_id: str, attr: str) -> bool:
        entry_cfg = config.data.get('entity_filter', ())
        item = next((x for x in entry_cfg if x['device_id'] == device_id), None)
        if item is not None:
            filter_type = item['filter_type']
            target_entities = item['target_entities']
        else:
            default_all = config.data.get('preferences', {}).get('default_load_all_entity', True)
            filter_type = FILTER_TYPE_EXCLUDE if default_all else FILTER_TYPE_INCLUDE
            target_entities = ()
        return _matches_filter(filter_type, target_entities, attr)

    def save(self):
        self._save_section(
            {
                'entity_filter': self._cfg,
                # 写入时间戳确保 async_update_entry 触发变更保存，避免列表原地修改被忽略
                'entity_filter_updated_at': int(time.time()),
            }
        )

    @staticmethod
    def _generate_entity_filer_item(
        device_id: str,
        filter_type: str = FILTER_TYPE_INCLUDE,
        entities: List[str] | None = None,
    ):
        return {
            'device_id': device_id,
            'filter_type': filter_type,
            'target_entities': [] if entities is None else entities,
        }
