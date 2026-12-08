import asyncio
import contextlib
import logging
import time
from datetime import timedelta

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EVENT_HOMEASSISTANT_STOP
from homeassistant.core import Event, HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed, ConfigEntryNotReady
from homeassistant.helpers.device_registry import DeviceEntry
from homeassistant.helpers.event import async_track_time_interval

from .const import DOMAIN, SUPPORTED_PLATFORMS, FILTER_TYPE_EXCLUDE, TOKEN_BUFFER_INTERVAL
from .core.client import APP_SOURCE_OAUTH, HaierClient, HaierClientException
from .core.config import (
    AccountConfig,
    DeviceFilterConfig,
    EntityFilterConfig,
    LocalControlConfig,
    PreferencesConfig,
)
from .core.device_gateway import HaierDeviceGateway
from .core.event import EVENT_DEVICE_CONTROL, listen_event
from .core.local.gateway import HaierLocalGateway
from .core.migration import CONFIG_ENTRY_MIGRATOR
from .helpers import find_device_by_id
from .services import async_setup_services, async_unload_services

_LOGGER = logging.getLogger(__name__)

# 网页授权 token 的刷新节流：entry_id -> 上次刷新时间戳。
# 防止"刷新拿到的有效期比缓冲窗口还短"时陷入 刷新->重载->刷新 的死循环。
_OAUTH_REFRESHED_AT: dict[str, int] = {}
_OAUTH_REFRESH_GUARD_SECONDS = 300


async def async_migrate_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """按版本迁移配置条目。"""
    return CONFIG_ENTRY_MIGRATOR.migrate(hass, entry)


async def _async_cancel_task(task: asyncio.Task | None) -> bool:
    if task is None:
        return False
    if not task.done():
        task.cancel()
    with contextlib.suppress(asyncio.CancelledError, TimeoutError):
        await asyncio.wait_for(task, timeout=5.0)
    return True


def _save_token_info(cfg: AccountConfig, token_info) -> None:
    cfg.token = token_info.token
    cfg.refresh_token = token_info.refresh_token
    cfg.expires_at = int(time.time()) + token_info.expires_in
    cfg.save()


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry):
    hass.data.setdefault(DOMAIN, {
        'devices': [],
        'cancel_token_updater': None,
        'gateway_task': None,
        'gateway_connected': False,
        'cloud_gateway': None,
        'cloud_device_online': {},
        'local_gateway': None,
        'local_gateway_task': None,
        'cancel_control_listener': None,
        'async_send_command': None,
    })

    # 定时更新token
    try:
        hass.data[DOMAIN]['cancel_token_updater'] = await token_updater(hass, entry)
    except HaierClientException as err:
        raise ConfigEntryNotReady('Haier authentication failed') from err

    account_cfg = AccountConfig(hass, entry)
    preferences_cfg = PreferencesConfig(hass, entry)
    client = HaierClient(hass, account_cfg.client_id, account_cfg.token, account_cfg.app_source)

    # 是否忽略设备离线状态，供实体在收到离线事件时判断是否保留最后状态
    hass.data[DOMAIN]['ignore_device_offline'] = preferences_cfg.ignore_device_offline

    devices = await client.get_devices()
    _LOGGER.info('共获取到{}个设备'.format(len(devices)))
    hass.data[DOMAIN]['devices'] = devices

    await hass.config_entries.async_forward_entry_setups(entry, SUPPORTED_PLATFORMS)

    # 实体完成注册后再启动网关，避免初始快照事件无人监听。
    filter_cfg = DeviceFilterConfig(hass, entry)
    filter_targets = set(filter_cfg.target_devices)
    if filter_cfg.filter_type == FILTER_TYPE_EXCLUDE:
        active_devices = [d for d in devices if d.id not in filter_targets]
    else:
        active_devices = [d for d in devices if d.id in filter_targets]

    gateway = HaierDeviceGateway(hass, client, account_cfg.token, account_cfg.client_id)
    hass.data[DOMAIN]['cloud_gateway'] = gateway
    local_cfg = LocalControlConfig(hass, entry)
    local_gateway = None
    if local_cfg.enabled:
        local_gateway = HaierLocalGateway(
            hass,
            lambda: (entry.data.get('account') or {}).get('token', ''),
            local_cfg.hosts,
        )
        hass.data[DOMAIN]['local_gateway'] = local_gateway
        local_task = hass.async_create_background_task(
            local_gateway.async_start(active_devices),
            'haier-local-gateway'
        )
        hass.data[DOMAIN]['local_gateway_task'] = local_task

        def _clear_local_task(_done_task: asyncio.Task) -> None:
            domain_data = hass.data.get(DOMAIN)
            if domain_data is not None and domain_data.get('local_gateway_task') is _done_task:
                domain_data['local_gateway_task'] = None

        local_task.add_done_callback(_clear_local_task)

        async def _async_stop_local(_event: Event) -> None:
            domain_data = hass.data.get(DOMAIN)
            running_task = domain_data.get('local_gateway_task') if domain_data is not None else None
            await _async_cancel_task(running_task)
            await local_gateway.async_stop()

        entry.async_on_unload(
            hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, _async_stop_local)
        )

    async def _async_dispatch_command(device_id: str, attributes: dict) -> bool:
        remaining = attributes
        if local_gateway is not None:
            try:
                remaining = await local_gateway.async_send_command_partial(device_id, attributes)
            except Exception as err:
                _LOGGER.warning(
                    'Local control error for %s (%s); falling back to cloud',
                    device_id,
                    err,
                )
                remaining = attributes
        if not remaining:
            return True
        try:
            sent = await gateway.async_send_command(device_id, remaining)
        except Exception as err:
            _LOGGER.warning('Cloud control error for %s (%s)', device_id, err)
            return False
        if not sent:
            _LOGGER.warning(
                'Dropped control command for %s: cloud gateway disconnected and local unavailable/unhandled',
                device_id,
            )
        return sent

    async def _handle_device_control(event):
        await _async_dispatch_command(event.data['deviceId'], event.data['attributes'])

    hass.data[DOMAIN]['async_send_command'] = _async_dispatch_command
    hass.data[DOMAIN]['cancel_control_listener'] = listen_event(
        hass, EVENT_DEVICE_CONTROL, _handle_device_control
    )
    hass.data[DOMAIN]['gateway_task'] = hass.async_create_background_task(
        gateway.connect(active_devices),
        'haier-gateway'
    )

    async_setup_services(hass)

    entry.async_on_unload(entry.add_update_listener(entry_update_listener))

    return True

async def _try_update_oauth_token(hass: HomeAssistant, entry: ConfigEntry, cfg: AccountConfig) -> bool:
    """
    刷新网页授权（OAuth2）账户的 token，刷新成功返回 True。
    ha.haier.net 签发的 token 须回到签发端点并用授权时的 clientId 刷新。
    """
    now = int(time.time())
    remaining = cfg.expires_at - now

    if remaining > TOKEN_BUFFER_INTERVAL:
        return False

    if now - _OAUTH_REFRESHED_AT.get(entry.entry_id, 0) < _OAUTH_REFRESH_GUARD_SECONDS:
        _LOGGER.debug('web-auth token refreshed recently, skip')
        return False

    client = HaierClient(hass, cfg.client_id, cfg.token, cfg.app_source)

    try:
        token_info = await client.oauth_refresh_token(cfg.refresh_token)
    except HaierClientException as err:
        if remaining <= 0:
            raise ConfigEntryAuthFailed(
                'web-auth token expired, re-authorization required'
            ) from err

        _LOGGER.warning('web-auth token refresh failed, keep current token: %s', err)
        return False

    _save_token_info(cfg, token_info)
    _OAUTH_REFRESHED_AT[entry.entry_id] = now

    _LOGGER.info('web-auth token refreshed, expires_in=%s', token_info.expires_in)

    return True


async def token_updater(hass: HomeAssistant, entry: ConfigEntry):
    """创建并启动每小时运行一次的 token 刷新定时器。"""
    async def try_update_token():
        """检查当前 token 并在临近过期或失效时执行刷新。"""
        _LOGGER.debug("try update token...")

        cfg = AccountConfig(hass, entry)

        if cfg.app_source == APP_SOURCE_OAUTH:
            return await _try_update_oauth_token(hass, entry, cfg)

        client = HaierClient(hass, cfg.client_id, cfg.token, cfg.app_source)

        token_valid = True
        try:
            await client.get_user_info()
        except HaierClientException:
            token_valid = False

        # token 有效且距离过期时间大于 1 天时不刷新
        if token_valid and cfg.expires_at - int(time.time()) > 86400:
            return False

        token_info = await client.refresh_token(cfg.refresh_token)
        _save_token_info(cfg, token_info)

        return True

    async def task(now):
        try:
            if await try_update_token():
                _LOGGER.info('token refreshed, reload integration...')
                await hass.config_entries.async_reload(entry.entry_id)
            else:
                _LOGGER.debug('token is valid')
        except ConfigEntryAuthFailed:
            # 续期失败且 token 已过期：让用户重新授权，别静默空转
            _LOGGER.warning('token expired, starting re-authorization')
            entry.async_start_reauth(hass)
        except HaierClientException:
            _LOGGER.warning('token refresh authentication failed')
        except Exception:
            _LOGGER.exception('token update failed')

    # 手动执行一次更新
    await try_update_token()

    # 每1小时检查一次token有效性，若token刷新则重载集成
    return async_track_time_interval(hass, task, timedelta(hours=1))

async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry):
    if not await hass.config_entries.async_unload_platforms(entry, SUPPORTED_PLATFORMS):
        return False

    domain_data = hass.data.get(DOMAIN, {})
    try:
        # 停止token更新
        if domain_data.get('cancel_token_updater'):
            domain_data['cancel_token_updater']()
            _LOGGER.info('token updater stopped')

        # 停止统一控制分发监听
        if domain_data.get('cancel_control_listener'):
            domain_data['cancel_control_listener']()

        # 停止局域网本地会话（先取消启动任务，再关闭活跃 TCP 会话）
        await _async_cancel_task(domain_data.get('local_gateway_task'))
        if domain_data.get('local_gateway'):
            await domain_data['local_gateway'].async_stop()
            _LOGGER.info('local gateway stopped')

        # 断开网关并等待清理完成，避免重载时竞态覆盖连接状态
        if await _async_cancel_task(domain_data.get('gateway_task')):
            _LOGGER.info('gateway task cancelled')
    finally:
        async_unload_services(hass)

        # 刷新节流是按 entry 记的，条目卸载后这条记录没有意义了
        _OAUTH_REFRESHED_AT.pop(entry.entry_id, None)

        hass.data.pop(DOMAIN, None)

    return True


async def entry_update_listener(hass: HomeAssistant, entry: ConfigEntry) -> None:
    _LOGGER.info('reload haier integration...')
    await hass.config_entries.async_reload(entry.entry_id)

async def async_remove_config_entry_device(hass: HomeAssistant, config: ConfigEntry, device: DeviceEntry) -> bool:
    device_id = list(device.identifiers)[0][1]

    _LOGGER.info('Device [%s] removing...', device_id)

    target_device = find_device_by_id(hass.data[DOMAIN]['devices'], device_id, ignore_case=True)
    if target_device is None:
        _LOGGER.error('Device [%s] not found', device_id)
        return False

    cfg = DeviceFilterConfig(hass, config)
    if cfg.filter_type == FILTER_TYPE_EXCLUDE:
        cfg.add_device(target_device.id)
    else:
        cfg.remove_device(target_device.id)

    cfg.save()

    _LOGGER.info('Device [%s] removed', device_id)

    return True


async def async_register_entity(hass: HomeAssistant, entry: ConfigEntry, async_add_entities, platform, setup) -> None:
    device_filter = DeviceFilterConfig(hass, entry)
    device_exclude = device_filter.filter_type == FILTER_TYPE_EXCLUDE
    device_targets = set(device_filter.target_devices)

    entity_filter = EntityFilterConfig(hass, entry)
    entities = []
    for device in hass.data[DOMAIN]['devices']:
        dev_id = device.id
        if (dev_id in device_targets) if device_exclude else (dev_id not in device_targets):
            continue

        entity_exclude = entity_filter.get_filter_type(dev_id) == FILTER_TYPE_EXCLUDE
        entity_targets = set(entity_filter.get_target_entities(dev_id))
        for attribute in device.attributes:
            if attribute.platform != platform:
                continue

            if (attribute.key in entity_targets) if entity_exclude else (attribute.key not in entity_targets):
                continue

            entities.append(setup(device, attribute))

    async_add_entities(entities)


def make_platform_setup(platform, entity_factory):
    """Build a standard Home Assistant ``async_setup_entry`` coroutine for a platform."""
    async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry, async_add_entities) -> None:
        await async_register_entity(hass, entry, async_add_entities, platform, entity_factory)

    return async_setup_entry
