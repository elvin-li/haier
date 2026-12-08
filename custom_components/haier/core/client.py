import asyncio
import hashlib
import json
import logging
import random
import time
from functools import wraps
from typing import Dict, List
from urllib.parse import urlparse

import aiohttp
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.storage import Store

from ..const import (
    API_ENDPOINT_MAP,
    API_HOSTS_MAP,
    APP_ID as OAUTH_APP_ID,
    APP_VERSION as OAUTH_APP_VERSION,
    DEFAULT_REGION,
)
from ..haier.utils import build_ha_gateway_headers
from .device import HaierDevice

_LOGGER = logging.getLogger(__name__)
_STRIP_WS = str.maketrans('', '', ' \t\r\n')

# token 来源客户端。refresh_token 与签发它的 appId 绑定，跨端刷新会触发 43005 异常
APP_SOURCE_WXAPP = 'wxapp'
APP_SOURCE_APP = 'app'
# 网页授权（OAuth2 授权码）：业务接口沿用 wxapp 凭据签名，刷新须回到 ha.haier.net OAuth2 端点
APP_SOURCE_OAUTH = 'oauth'

DEFAULT_APP_SOURCE = APP_SOURCE_WXAPP

APP_SOURCES = {
    APP_SOURCE_WXAPP: ('MB-SHEZJAPPWXXCX-0000', '79ce99cc7f9804663939676031b8a427'),
    APP_SOURCE_APP: ('MB-UZHSH-0001', '5dfca8714eb26e3a776e58a8273c8752'),
    APP_SOURCE_OAUTH: ('MB-SHEZJAPPWXXCX-0000', '79ce99cc7f9804663939676031b8a427'),
}

REFRESH_TOKEN_API = 'https://zj.haier.net/api-gw/oauthserver/account/v1/refreshToken'
OAUTH_REFRESH_TOKEN_API = f"https://{API_HOSTS_MAP[DEFAULT_REGION]}{API_ENDPOINT_MAP['refresh_token']}"
PHONE_LOGIN_API = 'https://zj.haier.net/api-gw/oauthserver/account/v1/login'
GET_USER_INFO_API = 'https://account-api.haier.net/v2/haier/userinfo'
GET_DEVICES_API = 'https://uws.haier.net/uds/v1/protected/deviceinfos'
GET_WSS_GW_API = 'https://uws.haier.net/gmsWS/wsag/assign'
GET_DIGITAL_MODEL_API = 'https://uws.haier.net/shadow/v1/devdigitalmodels'

_API_PATHS = {
    url: urlparse(url).path
    for url in (
        REFRESH_TOKEN_API,
        OAUTH_REFRESH_TOKEN_API,
        PHONE_LOGIN_API,
        GET_USER_INFO_API,
        GET_DEVICES_API,
        GET_WSS_GW_API,
        GET_DIGITAL_MODEL_API,
    )
}


def retry_on_exception(exceptions, max_tries=3):
    """在指定异常发生时按最大重试次数自动重试异步调用。"""

    def decorator(func):
        @wraps(func)
        async def wrapper(*args, **kwargs):
            last_exception = None
            attempt = 0

            while True:
                try:
                    return await func(*args, **kwargs)
                except exceptions as err:
                    if attempt < max_tries:
                        _LOGGER.warning(
                            "捕获到异常 %s。进行第 %s 次重试...",
                            type(err).__name__, attempt + 1
                        )
                    else:
                        last_exception = err
                        break
                finally:
                    attempt += 1

            _LOGGER.error("达到最大重试次数 (%s): %s", max_tries, last_exception)

            raise last_exception

        return wrapper

    return decorator


class TokenInfo:
    __slots__ = ('_token', '_refresh_token', '_expires_in')

    def __init__(self, token: str, refresh_token: str, expires_in: int):
        self._token = token
        self._refresh_token = refresh_token
        self._expires_in = expires_in

    @property
    def token(self) -> str:
        return self._token

    @property
    def refresh_token(self) -> str:
        return self._refresh_token

    @property
    def expires_in(self) -> int:
        return self._expires_in


class HaierClientException(Exception):
    pass


class HaierClient:
    __slots__ = ('_client_id', '_token', '_app_id', '_app_key', '_hass', '_session')

    def __init__(self, hass: HomeAssistant, client_id: str, token: str, app_source: str = DEFAULT_APP_SOURCE):
        self._client_id = client_id
        self._token = token
        self._app_id, self._app_key = APP_SOURCES.get(app_source, APP_SOURCES[DEFAULT_APP_SOURCE])
        self._hass = hass
        self._session = async_get_clientsession(hass)

    async def _signed_request(self, method: str, url: str, payload: dict | None = None) -> dict:
        if payload is None:
            headers = self._generate_common_headers(url)
            async with self._session.request(method, url=url, headers=headers) as response:
                content = await response.json(content_type=None)
        else:
            body = json.dumps(payload, separators=(',', ':'))
            headers = self._generate_common_headers(url, body)
            headers['Content-Type'] = 'application/json'
            async with self._session.request(method, url=url, data=body, headers=headers) as response:
                content = await response.json(content_type=None)
        self._assert_response_successful(content)
        return content

    async def _post_token(self, api: str, payload: dict) -> TokenInfo:
        content = await self._signed_request('POST', api, payload)
        token_info = content['data']['tokenInfo']
        return TokenInfo(
            token_info['accountToken'],
            token_info['refreshToken'],
            token_info['expiresIn'],
        )

    @retry_on_exception(exceptions=(aiohttp.ClientError, asyncio.TimeoutError))
    async def phone_login(self, phone: str, password: str) -> TokenInfo:
        """手机号+密码登录（使用 App 来源的 appId/appKey）。"""
        return await self._post_token(
            PHONE_LOGIN_API,
            {'username': phone, 'password': password},
        )

    @retry_on_exception(exceptions=(aiohttp.ClientError, asyncio.TimeoutError))
    async def refresh_token(self, refresh_token: str) -> TokenInfo:
        """通过 zj 网关刷新 token。"""
        return await self._post_token(
            REFRESH_TOKEN_API,
            {'refreshToken': refresh_token},
        )

    @retry_on_exception(exceptions=(aiohttp.ClientError, asyncio.TimeoutError))
    async def oauth_refresh_token(self, refresh_token: str) -> TokenInfo:
        """刷新网页授权（OAuth2）签发的 token（走 ha.haier.net 端点，无需签名）。"""
        if not refresh_token:
            raise HaierClientException('缺少 refresh_token，需要重新网页授权')

        payload = {
            'refreshToken': refresh_token,
            'clientId': self._client_id,
            'grantType': 'refresh_token'
        }
        headers = build_ha_gateway_headers(
            self._client_id,
            language='zh',
            app_id=OAUTH_APP_ID,
            app_version=OAUTH_APP_VERSION,
        )

        async with self._session.post(url=OAUTH_REFRESH_TOKEN_API, headers=headers, json=payload) as response:
            content = await response.json(content_type=None)
            self._assert_response_successful(content)

            data = content.get('data') or {}
            access_token = data.get('accessToken')
            if not access_token:
                raise HaierClientException(f'OAuth2 刷新响应缺少 accessToken: {content}')

            _LOGGER.debug('OAuth2 token refreshed via ha gateway (clientId=%s)', self._client_id)

            return TokenInfo(
                access_token,
                # 刷新响应缺省 refreshToken 时沿用当前值
                data.get('refreshToken') or refresh_token,
                int(data.get('expiresIn') or 86400)
            )

    @retry_on_exception(exceptions=(aiohttp.ClientError, asyncio.TimeoutError))
    async def get_user_info(self) -> dict:
        """根据 token 获取当前用户信息。"""
        headers = {
            'Authorization': f'Bearer {self._token}',
        }
        async with self._session.get(url=GET_USER_INFO_API, headers=headers) as response:
            content = await response.json(content_type=None)
            if 'error_description' in content:
                raise HaierClientException(f"Error getting user info, error: {content['error_description']}")

            return {
                'userId': content['userId'],
                'mobile': content['mobile'],
                'username': content['username']
            }

    @retry_on_exception(exceptions=(aiohttp.ClientError, asyncio.TimeoutError))
    async def get_devices(self) -> List[HaierDevice]:
        """获取设备列表并并行初始化物模型。"""
        content = await self._signed_request('GET', GET_DEVICES_API)

        devices = []
        debug_enabled = _LOGGER.isEnabledFor(logging.DEBUG)
        for raw in content['deviceinfos']:
            if debug_enabled:
                _LOGGER.debug('Device Info: %s', raw)
            devices.append(HaierDevice(self, raw))

        if devices:
            await asyncio.gather(*(device.async_init() for device in devices))

        return devices

    @retry_on_exception(exceptions=(aiohttp.ClientError, asyncio.TimeoutError))
    async def get_digital_model(self, deviceId: str) -> list:
        """获取指定设备的属性模型列表。"""
        payload = {
            'deviceInfoList': [
                {
                    'deviceId': deviceId
                }
            ]
        }

        content = await self._signed_request('POST', GET_DIGITAL_MODEL_API, payload)
        detail = content['detailInfo'].get(deviceId)
        if detail is None:
            if _LOGGER.isEnabledFor(logging.WARNING):
                _LOGGER.warning(
                    "Device %s get digital model fail. response: %s",
                    deviceId,
                    json.dumps(content, ensure_ascii=False),
                )
            return []

        return json.loads(detail)['attributes']

    async def get_digital_model_from_cache(self, device: HaierDevice) -> list:
        """优先从本地缓存读取设备属性模型，缺失或损坏时从云端拉取并写入缓存。"""
        store = Store(self._hass, 1, f'haier/device_{device.id}.json')
        cache = None
        try:
            cache = await store.async_load()
            if isinstance(cache, str):
                raise RuntimeError('cache is invalid')
        except Exception:
            _LOGGER.warning("Device %s cache is invalid", device.id)
            await store.async_remove()
            cache = None

        if cache:
            _LOGGER.info("Device %s get digital model from cache successful", device.id)
            return cache['attributes']

        _LOGGER.info("Device %s get digital model from cache fail, attempt to obtain remotely", device.id)
        attributes = await self.get_digital_model(device.id)
        await store.async_save({
            'device': {
                'name': device.name,
                'type': device.type,
                'product_code': device.product_code,
                'product_name': device.product_name,
                'wifi_type': device.wifi_type
            },
            'attributes': attributes
        })

        return attributes

    @retry_on_exception(exceptions=(aiohttp.ClientError, asyncio.TimeoutError))
    async def get_device_snapshot_data(self, deviceId: str) -> dict:
        """获取指定设备最新的属性快照键值映射。"""
        attributes = await self.get_digital_model(deviceId)
        return {
            attribute['name']: attribute['value']
            for attribute in attributes
            if 'value' in attribute
        }

    @retry_on_exception(exceptions=(aiohttp.ClientError, asyncio.TimeoutError))
    async def get_devices_online_status(self) -> Dict[str, bool]:
        """获取所有绑定设备的在线状态映射。"""
        content = await self._signed_request('GET', GET_DEVICES_API)
        return {device['deviceId']: device['online'] for device in content['deviceinfos']}

    @retry_on_exception(exceptions=(aiohttp.ClientError, asyncio.TimeoutError))
    async def get_device_gateway(self) -> str:
        """获取 WebSocket 设备网关地址。"""
        content = await self._signed_request(
            'POST',
            GET_WSS_GW_API,
            {'clientId': self._client_id, 'token': self._token},
        )
        return content['agAddr'].replace('http://', 'wss://')

    def _generate_common_headers(self, api, body=''):
        """生成海尔 uws 接口公共签名请求头。"""
        now = time.time()
        timestamp = str(int(now * 1000))
        # 20 位交易流水号：前 14 位时间戳（yyyyMMddHHmmss）+ 后 6 位随机流水号
        sequence_id = f"{time.strftime('%Y%m%d%H%M%S', time.localtime(now))}{random.randint(100000, 999999)}"

        return {
            'accessToken': self._token,
            'appId': self._app_id,
            'appKey': self._app_key,
            'clientId': self._client_id,
            'sequenceId': sequence_id,
            'sign': self._sign(self._app_id, self._app_key, timestamp, body, api),
            'timestamp': timestamp,
            'timezone': '+8',
            'language': 'zh-CN'
        }

    @staticmethod
    def _assert_response_successful(resp):
        if 'retCode' in resp and resp['retCode'] != '00000':
            raise HaierClientException('接口返回异常: ' + resp['retInfo'])

    @staticmethod
    def _sign(app_id, app_key, timestamp, body, url):
        path = _API_PATHS.get(url) or urlparse(url).path
        clean_body = str(body).translate(_STRIP_WS)
        content = f'{path}{clean_body}{app_id}{app_key}{timestamp}'
        return hashlib.sha256(content.encode('utf-8')).hexdigest()
