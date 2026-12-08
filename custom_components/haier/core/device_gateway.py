import asyncio
import base64
import logging
import random
import zlib
from datetime import timedelta
from typing import List

import aiohttp
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.helpers.json import json_dumps
from homeassistant.util.json import json_loads

from ..const import DOMAIN
from ..helpers import diff_attributes
from .client import HaierClient
from .device import HaierDevice
from .event import (
    EVENT_DEVICE_DATA_CHANGED,
    EVENT_DEVICE_ONLINE_CHANGED,
    EVENT_GATEWAY_DISCONNECTED,
    fire_event,
)

_LOGGER = logging.getLogger(__name__)
_MAX_DIGITAL_MODEL_BYTES = 1024 * 1024

FORCE_REFRESH_PRODUCT_NAMES = [
    'JSQ30-16R3BWU1'
]


def random_str(length: int = 32) -> str:
    if length == 32:
        return f'{random.getrandbits(128):032x}'
    return ''.join(random.choice('abcdef1234567890') for _ in range(length))


class HaierDeviceGateway:

    def __init__(self, hass: HomeAssistant, client: HaierClient, token: str, client_id: str):
        self._hass = hass
        self._client = client
        self._token = token
        self._client_id = client_id or random_str(32)
        self._session = async_get_clientsession(hass)
        self._ws = None
        self._last_cloud_attrs: dict[str, dict] = {}
        self._target_device_ids: set[str] = set()

    def invalidate_device_cache(self, device_id: str | None = None) -> None:
        cache = getattr(self, '_last_cloud_attrs', None)
        if cache is None:
            return
        if device_id is None:
            cache.clear()
        else:
            cache.pop(device_id, None)

    def _diff_cloud_attributes(self, device_id: str, attributes: dict, *, reset: bool = False) -> dict | None:
        cache = getattr(self, '_last_cloud_attrs', None)
        if cache is None:
            cache = {}
            self._last_cloud_attrs = cache
        target_ids = getattr(self, '_target_device_ids', None)
        if target_ids:
            if device_id not in target_ids:
                return None
            if len(cache) > len(target_ids):
                for stale_id in list(cache):
                    if stale_id not in target_ids:
                        cache.pop(stale_id, None)
        if reset:
            cache[device_id] = dict(attributes)
            return attributes
        prev = cache.get(device_id)
        if prev is None:
            cache[device_id] = dict(attributes)
            return attributes
        delta = diff_attributes(prev, attributes)
        return delta or None

    async def connect(self, target_devices: List[HaierDevice]):
        """循环监听设备状态。"""
        while True:
            try:
                await self._connect(target_devices)
            except asyncio.CancelledError:
                _LOGGER.debug("device gateway stopped")
                return
            except:
                _LOGGER.exception("device gateway disconnected. Waiting to retry.")
                await asyncio.sleep(30)

    async def _connect(self, target_devices: List[HaierDevice]):
        server = await self._client.get_device_gateway()
        _LOGGER.debug('device gateway: %s', server)

        agClientId = self._client_id
        self._target_device_ids = {device.id for device in target_devices}
        cancels = []
        was_connected = False
        try:
            params = {'token': self._token, 'agClientId': agClientId}
            async with self._session.ws_connect(f'{server}/userag', params=params) as ws:
                _LOGGER.debug('device gateway connected')
                was_connected = True
                self._ws = ws
                self._set_connected(True)

                # 订阅设备状态
                await ws.send_str(json_dumps({
                    'agClientId': agClientId,
                    'topic': 'BoundDevs',
                    'content': {
                        'devs': [device.id for device in target_devices]
                    }
                }))

                # 定期发送心跳包
                cancels.append(await self._start_heartbeat_sender(ws, agClientId))

                # 对于部分设备需要定时发送刷新命令以保持数据更新
                force_refresh_devices = [d for d in target_devices if d.product_name in FORCE_REFRESH_PRODUCT_NAMES]
                if force_refresh_devices:
                    cancels.append(
                        await self._start_force_refresh_property_tracker(ws, agClientId, force_refresh_devices)
                    )

                # 网关仅在设备数据变更时下发增量，连线时主动拉取首包快照
                await self._init_devices(target_devices)

                async for msg in ws:
                    if msg.type == aiohttp.WSMsgType.TEXT:
                        await self._parse_message(msg.data)
                    elif msg.type in (aiohttp.WSMsgType.CLOSED, aiohttp.WSMsgType.CLOSING):
                        raise RuntimeError("WebSocket 连接已关闭")
                    elif msg.type == aiohttp.WSMsgType.ERROR:
                        raise RuntimeError(f"WebSocket 连接发生异常: {ws.exception()}")
                    else:
                        _LOGGER.warning("收到未知类型的消息: %s", msg.type)
        finally:
            for cancel in cancels:
                cancel()
            self._ws = None
            self._target_device_ids.clear()
            self.invalidate_device_cache()
            domain_data = self._hass.data.get(DOMAIN)
            if domain_data is not None:
                domain_data.get('cloud_device_online', {}).clear()
            self._set_connected(False)
            if was_connected:
                fire_event(self._hass, EVENT_GATEWAY_DISCONNECTED, {})

    def _set_connected(self, connected: bool) -> None:
        """记录网关连接状态，供服务调用判断指令能否下发。"""
        # 卸载流程会先取消网关任务再清理 hass.data
        if DOMAIN in self._hass.data:
            self._hass.data[DOMAIN]['gateway_connected'] = connected

    async def _start_heartbeat_sender(self, ws, agClientId: str):
        async def task(now):
            try:
                await ws.send_str(json_dumps({
                    'agClientId': agClientId,
                    'topic': 'HeartBeat',
                    'content': {
                        'sn': random_str(32),
                        'duration': 0
                    }
                }))

                _LOGGER.debug('Sending heartbeat')
            except Exception:
                _LOGGER.exception('Failed to send heartbeat')

        return async_track_time_interval(self._hass, task, timedelta(seconds=60))

    async def _start_force_refresh_property_tracker(self, ws, agClientId: str, devices: List[HaierDevice]):
        async def task(now):
            for device in devices:
                try:
                    await self._send_command(ws, agClientId, device.id, {'getAllProperty': 'getAllProperty'})
                    _LOGGER.debug('Sent force refresh command to device: %s', device.id)
                except Exception:
                    _LOGGER.exception('Failed to send force refresh to device: %s', device.id)

        return async_track_time_interval(self._hass, task, timedelta(seconds=60))

    def _get_live_keys(self, device_id: str):
        domain_data = self._hass.data.get(DOMAIN)
        local_gw = domain_data.get('local_gateway') if domain_data is not None else None
        if local_gw is not None and local_gw.is_device_connected(device_id):
            live_keys = local_gw.get_live_attributes(device_id)
            if live_keys:
                cache = getattr(self, '_last_cloud_attrs', None)
                if cache is not None and device_id in cache:
                    cached = cache[device_id]
                    for k in live_keys:
                        cached.pop(k, None)
                return live_keys
        return None

    def _filter_local_attributes(self, device_id: str, attributes: dict) -> dict | None:
        if not attributes:
            return None
        live_keys = self._get_live_keys(device_id)
        if live_keys:
            attributes = {k: v for k, v in attributes.items() if k not in live_keys}
            if not attributes:
                return None
        return attributes

    async def _init_devices(self, target_devices: List[HaierDevice]):
        device_online_statues = await self._client.get_devices_online_status()
        domain_data = self._hass.data.get(DOMAIN)
        cloud_online = (
            domain_data.setdefault('cloud_device_online', {})
            if domain_data is not None
            else {}
        )

        for device in target_devices:
            is_online = device_online_statues.get(device.id) is not False
            cloud_online[device.id] = is_online
            if not is_online:
                fire_event(self._hass, EVENT_DEVICE_ONLINE_CHANGED, {
                    'deviceId': device.id,
                    'online': False
                })

        async def _fetch_snapshot(device):
            if device_online_statues.get(device.id) is False:
                return

            _LOGGER.debug("Fetching snapshot data for device: %s", device.id)

            snapshot_data = await self._client.get_device_snapshot_data(device.id)
            filtered = self._filter_local_attributes(device.id, snapshot_data)
            if filtered is None:
                return
            payload = self._diff_cloud_attributes(device.id, filtered, reset=True)
            if payload is None:
                return
            fire_event(self._hass, EVENT_DEVICE_DATA_CHANGED, {
                'deviceId': device.id,
                'attributes': payload,
                'source': 'cloud',
                'local_filtered': True,
            })

        async def _fetch_snapshot_safely(device):
            try:
                await _fetch_snapshot(device)
            except Exception:
                _LOGGER.exception("Failed to fetch initial snapshot for device: %s", device.id)

        await asyncio.gather(*[_fetch_snapshot_safely(d) for d in target_devices])

    async def _parse_message(self, msg):
        raw_msg = msg
        parsed = json_loads(raw_msg)
        if parsed['topic'] != 'GenMsgDown':
            _LOGGER.debug('Received websocket data: %s', raw_msg)
            return

        content = parsed['content']
        busin_type = content['businType']
        if busin_type == 'DigitalModel':
            data = json_loads(base64.b64decode(content['data']))
            await self._process_digital_model(data)
            return

        if busin_type in ('DevOfflineNotify', 'DevOnlineNotify'):
            data = json_loads(base64.b64decode(content['data']))
            domain_data = self._hass.data.get(DOMAIN)
            if domain_data is not None:
                cloud_online = domain_data.setdefault('cloud_device_online', {})
                local_gw = domain_data.get('local_gateway')
                ignore_offline = bool(domain_data.get('ignore_device_offline'))
            else:
                cloud_online = {}
                local_gw = None
                ignore_offline = False
            online = busin_type == 'DevOnlineNotify'
            for device_id in data['devs']:
                prev = cloud_online.get(device_id)
                cloud_online[device_id] = online
                _LOGGER.info('Device %s is %s', device_id, 'Online' if online else 'Offline')
                if prev is not online:
                    self.invalidate_device_cache(device_id)
                if prev is online or ignore_offline:
                    continue
                if not online and local_gw is not None and local_gw.is_device_connected(device_id):
                    continue
                fire_event(self._hass, EVENT_DEVICE_ONLINE_CHANGED, {
                    'deviceId': device_id,
                    'online': online
                })
            return

        _LOGGER.debug('Received websocket data: %s', raw_msg)

    async def _process_digital_model(self, data):
        deviceId = data['dev']
        raw_gz = base64.b64decode(data['args'])
        decomp = zlib.decompressobj(16 + zlib.MAX_WBITS)
        raw_json = decomp.decompress(raw_gz, _MAX_DIGITAL_MODEL_BYTES + 1)
        if len(raw_json) > _MAX_DIGITAL_MODEL_BYTES:
            _LOGGER.warning('DigitalModel payload for %s exceeded size limit; dropped', deviceId)
            return
        decoded = json_loads(raw_json)

        live_keys = self._get_live_keys(deviceId)
        attributes = {}
        for attribute in decoded['attributes']:
            # 部分 attribute 缺少 value 字段时跳过
            if 'value' not in attribute:
                continue
            name = attribute['name']
            if live_keys and name in live_keys:
                continue
            attributes[name] = attribute['value']

        if not attributes:
            return
        delta = self._diff_cloud_attributes(deviceId, attributes)
        if delta is None:
            return
        fire_event(self._hass, EVENT_DEVICE_DATA_CHANGED, {
            'deviceId': deviceId,
            'attributes': delta,
            'source': 'cloud',
            'local_filtered': True,
        })

    async def async_send_command(self, device_id: str, attributes: dict) -> bool:
        """通过云端 WebSocket 网关下发控制指令，未连接时返回 False。"""
        ws = self._ws
        if ws is None or ws.closed:
            return False
        await self._send_command(ws, self._client_id, device_id, attributes)
        return True

    @staticmethod
    async def _send_command(ws, agClientId, deviceId: str, attributes: dict):
        """通过 WebSocket 发送设备控制属性 (如 {"targetTemp": "42"})。"""
        sn = random_str(32)
        await ws.send_str(json_dumps({
            'agClientId': agClientId,
            "topic": "BatchCmdReq",
            'content': {
                'trace': random_str(32),
                'sn': sn,
                'data': [
                    {
                        'sn': sn,
                        'index': 0,
                        'delaySeconds': 0,
                        'subSn': sn + ':0',
                        'deviceId': deviceId,
                        'cmdArgs': attributes
                    }
                ]
            }
        }))
