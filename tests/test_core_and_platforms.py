from __future__ import annotations

import asyncio
import base64
import json
from pathlib import Path
from types import MappingProxyType, SimpleNamespace
from typing import Any
import weakref
import zlib

import pytest

from homeassistant import loader
from homeassistant.components.climate import (
    FAN_AUTO,
    FAN_HIGH,
    FAN_MEDIUM,
    FAN_OFF,
    SWING_BOTH,
    SWING_HORIZONTAL,
    SWING_OFF,
    SWING_VERTICAL,
    HVACMode,
)
from homeassistant.components.water_heater import STATE_GAS
from homeassistant.config_entries import ConfigEntries, ConfigEntry
from homeassistant.const import Platform, STATE_OFF
from homeassistant.core import HomeAssistant, callback

import custom_components.haier.core.client as client_mod
import custom_components.haier.haier.http_client as http_mod
import custom_components.haier.haier.oauth2 as oauth_mod
from custom_components.haier.binary_sensor import HaierBinarySensor
from custom_components.haier.button import HaierButton
from custom_components.haier.climate import (
    NATIVE_TEMPERATURE as CLIMATE_NATIVE_TEMPERATURE,
    HaierClimate,
)
from custom_components.haier.config_flow import OptionsFlowHandler
from custom_components.haier.const import (
    CONFIG_ENTRY_VERSION,
    DEFAULT_LANGUAGE,
    DEFAULT_REGION,
    DOMAIN,
    FILTER_TYPE_EXCLUDE,
    FILTER_TYPE_INCLUDE,
)
from custom_components.haier.core.attribute import HaierAttribute, V1SpecAttributeParser
from custom_components.haier.core.client import (
    APP_SOURCE_OAUTH,
    APP_SOURCE_WXAPP,
    HaierClient,
    HaierClientException,
    TokenInfo,
)
from custom_components.haier.core.config import (
    AccountConfig,
    DeviceFilterConfig,
    EntityFilterConfig,
    LocalControlConfig,
    PreferencesConfig,
)
from custom_components.haier.core.device import HaierDevice
from custom_components.haier.core.device_gateway import (
    _MAX_DIGITAL_MODEL_BYTES,
    HaierDeviceGateway,
)
from custom_components.haier.core.event import (
    EVENT_DEVICE_CONTROL,
    EVENT_DEVICE_DATA_CHANGED,
    EVENT_DEVICE_ONLINE_CHANGED,
    EVENT_GATEWAY_DISCONNECTED,
    fire_event,
)
from custom_components.haier.core.migration import CONFIG_ENTRY_MIGRATOR
from custom_components.haier.cover import HaierCover
from custom_components.haier.entity import _EVENT_HUBS
from custom_components.haier.haier.http_client import HaierAPIError, async_get_account_info
from custom_components.haier.haier.oauth2 import async_request_token
from custom_components.haier.haier.utils import (
    build_ha_gateway_headers,
    generate_ag_client_id,
    mask_token,
    validate_construct_token,
)
from custom_components.haier.helpers import (
    diff_attributes,
    find_device_by_id,
    try_read_as_bool,
)
from custom_components.haier.number import HaierNumber
from custom_components.haier.select import HaierSelect
from custom_components.haier.sensor import HaierSensor
from custom_components.haier.switch import HaierSwitch
from custom_components.haier.water_heater import (
    NATIVE_TEMPERATURE as WH_NATIVE_TEMPERATURE,
    HaierElectricWaterHeater,
    HaierWaterHeater,
)


async def _make_hass(tmp_path: Path) -> HomeAssistant:
    hass = HomeAssistant(str(tmp_path))
    loader.async_setup(hass)
    hass.config_entries = ConfigEntries(hass, {})
    await hass.config_entries.async_initialize()
    return hass


def _make_entry(
    data: dict[str, Any] | None = None,
    *,
    version: int = CONFIG_ENTRY_VERSION,
    entry_id: str = "entry_core_1",
) -> ConfigEntry:
    return ConfigEntry(
        version=version,
        minor_version=1,
        domain=DOMAIN,
        title="Haier: Test",
        data=data or {
            "account": {
                "client_id": "cid-1",
                "token": "tok-1",
                "refresh_token": "rtok-1",
                "expires_at": 1800000000,
                "app_source": APP_SOURCE_WXAPP,
            },
            "preferences": {
                "default_load_all_entity": True,
                "ignore_device_offline": False,
            },
            "local_control": {
                "enabled": False,
                "hosts": [],
            },
        },
        source="user",
        options={},
        discovery_keys=MappingProxyType({}),
        subentries_data=None,
        entry_id=entry_id,
        unique_id="test_uid",
    )


def _make_device(dev_id: str = "DEV001", name: str = "Test Device") -> HaierDevice:
    raw = {
        "deviceId": dev_id,
        "deviceName": name,
        "deviceType": "AC",
        "productCodeT": "PCODE",
        "productNameT": "PNAME",
        "wifiType": "WIFI",
    }
    return HaierDevice(None, raw)


def _bind_entity(entity: Any, hass: HomeAssistant) -> None:
    entity.hass = hass
    entity.async_write_ha_state = lambda: None  # type: ignore[method-assign]


class _MockResponse:
    def __init__(self, payload: dict[str, Any]) -> None:
        self._payload = payload

    async def __aenter__(self) -> _MockResponse:
        return self

    async def __aexit__(self, *_args: Any) -> None:
        return None

    def raise_for_status(self) -> None:
        return None

    async def json(self, **_kwargs: Any) -> dict[str, Any]:
        return self._payload


class _MockSession:
    def __init__(self, handler: Any) -> None:
        self._handler = handler
        self.calls: list[tuple[str, str, dict[str, Any]]] = []

    def request(self, method: str, url: str, **kwargs: Any) -> _MockResponse:
        self.calls.append((method, url, kwargs))
        return _MockResponse(self._handler(method, url, kwargs))

    def get(self, url: str, **kwargs: Any) -> _MockResponse:
        return self.request("GET", url, **kwargs)

    def post(self, url: str, **kwargs: Any) -> _MockResponse:
        return self.request("POST", url, **kwargs)


def test_helpers_core() -> None:
    assert try_read_as_bool(True) is True
    assert try_read_as_bool(False) is False
    assert try_read_as_bool("true") is True
    assert try_read_as_bool("false") is False
    with pytest.raises(ValueError):
        try_read_as_bool(123)

    prev: dict[str, Any] = {}
    first = {"a": "1", "b": 2}
    assert diff_attributes(prev, first) is first
    assert prev == {"a": "1", "b": 2}
    assert diff_attributes(prev, {"a": "1", "b": 2}) == {}
    # Type changes ("1" -> 1) and value changes must both emit
    delta = diff_attributes(prev, {"a": 1, "b": 3, "c": True})
    assert delta == {"a": 1, "b": 3, "c": True}
    assert prev == {"a": 1, "b": 3, "c": True}

    d1 = _make_device("AbCd12")
    d2 = _make_device("XY99")
    assert find_device_by_id([d1, d2], "AbCd12") is d1
    assert find_device_by_id([d1, d2], "abcd12") is None
    assert find_device_by_id([d1, d2], "abcd12", ignore_case=True) is d1


@pytest.mark.asyncio
async def test_haier_utils_http_and_oauth_helpers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    hass = await _make_hass(tmp_path)
    try:
        headers = build_ha_gateway_headers("cid-x", language=DEFAULT_LANGUAGE, access_token="acc-1")
        assert headers["clientId"] == "cid-x"
        assert headers["accessToken"] == "acc-1"
        assert headers["Accept-Language"] == DEFAULT_LANGUAGE

        ag_id = generate_ag_client_id(DEFAULT_REGION)
        parts = ag_id.split(".")
        assert len(parts) == 3 and parts[0].startswith("HA") and len(parts[0]) == 12
        assert parts[1] == DEFAULT_REGION and len(parts[2]) == 16

        assert mask_token(None) == "<none>"
        assert mask_token("abcdef") == "abcd***"

        tok = validate_construct_token(
            {"accessToken": "a1", "refreshToken": "r1", "expiresIn": "3600"}
        )
        assert tok["access_token"] == "a1" and tok["refresh_token"] == "r1" and tok["expires_in"] == 3600
        with pytest.raises(ValueError):
            validate_construct_token({})
        with pytest.raises(ValueError):
            validate_construct_token({"accessToken": "a1"})

        session = _MockSession(
            lambda m, u, _kw: (
                {"retCode": "00000", "data": {"userId": "u-1"}}
                if m == "GET"
                else {"retCode": "00000", "data": {"accessToken": "at", "refreshToken": "rt", "expiresIn": 120}}
            )
        )
        monkeypatch.setattr(http_mod, "async_get_clientsession", lambda _h: session)
        monkeypatch.setattr(oauth_mod, "async_get_clientsession", lambda _h: session)

        acc = await async_get_account_info(hass, DEFAULT_REGION, ag_id, "tok-1")
        assert acc == {"userId": "u-1"}

        token_res = await async_request_token(
            hass, DEFAULT_REGION, ag_id, {"grantType": "authorization_code"}, "token", "err"
        )
        assert token_res["access_token"] == "at" and token_res["expires_in"] == 120
        assert session.calls[1][2]["json"] == {"grantType": "authorization_code"}

        err_session = _MockSession(lambda *_args: {"retCode": "40001", "retInfo": "bad token"})
        monkeypatch.setattr(http_mod, "async_get_clientsession", lambda _h: err_session)
        with pytest.raises(HaierAPIError, match="40001"):
            await async_get_account_info(hass, DEFAULT_REGION, ag_id, "tok-1")
    finally:
        await hass.async_stop()


@pytest.mark.asyncio
async def test_haier_client_device_slots_and_methods(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    hass = await _make_hass(tmp_path)
    try:
        ti = TokenInfo("t", "r", 60)
        assert not hasattr(ti, "__dict__")
        assert ti.token == "t" and ti.refresh_token == "r" and ti.expires_in == 60

        models = {
            "D1": json.dumps(
                {
                    "attributes": [
                        {
                            "name": "onOffStatus",
                            "desc": "开关",
                            "writable": True,
                            "readable": True,
                            "value": "true",
                            "valueRange": {
                                "type": "LIST",
                                "dataList": [
                                    {"data": "true", "desc": "开"},
                                    {"data": "false", "desc": "关"},
                                ],
                            },
                        }
                    ]
                }
            ),
            "D2": json.dumps({"attributes": []}),
        }

        def _handler(_method: str, url: str, kwargs: dict[str, Any]) -> dict[str, Any]:
            if url == client_mod.PHONE_LOGIN_API:
                return {
                    "retCode": "00000",
                    "data": {"tokenInfo": {"accountToken": "tk", "refreshToken": "rf", "expiresIn": 7200}},
                }
            if url == client_mod.REFRESH_TOKEN_API:
                return {
                    "retCode": "00000",
                    "data": {"tokenInfo": {"accountToken": "tk2", "refreshToken": "rf2", "expiresIn": 3600}},
                }
            if url == client_mod.OAUTH_REFRESH_TOKEN_API:
                return {"retCode": "00000", "data": {"accessToken": "oa", "expiresIn": 1800}}
            if url == client_mod.GET_DEVICES_API:
                return {
                    "retCode": "00000",
                    "deviceinfos": [
                        {"deviceId": "D1", "deviceName": "One", "wifiType": "W1"},
                        {"deviceId": "D2", "deviceName": "Two", "wifiType": "W2"},
                    ],
                }
            if url == client_mod.GET_DIGITAL_MODEL_API:
                did = json.loads(kwargs["data"])["deviceInfoList"][0]["deviceId"]
                return {"retCode": "00000", "detailInfo": {did: models[did]}}
            return {"retCode": "99999", "retInfo": "unexpected"}

        session = _MockSession(_handler)
        monkeypatch.setattr(client_mod, "async_get_clientsession", lambda _h: session)

        client = HaierClient(hass, "cid-1", "tok-0", app_source=APP_SOURCE_OAUTH)
        assert not hasattr(client, "__dict__")
        hdrs = client._generate_common_headers(client_mod.GET_DEVICES_API, "")
        assert "sign" in hdrs and hdrs["clientId"] == "cid-1"

        assert (await client.phone_login("13800000000", "pwd")).token == "tk"
        assert (await client.refresh_token("rf")).token == "tk2"
        oa_tok = await client.oauth_refresh_token("rf-old")
        assert oa_tok.token == "oa" and oa_tok.refresh_token == "rf-old" and oa_tok.expires_in == 1800

        devices = await client.get_devices()
        assert [d.id for d in devices] == ["D1", "D2"]
        assert not hasattr(devices[0], "__dict__")
        assert weakref.ref(devices[0])() is devices[0]
        assert len(devices[0].attributes) == 1 and devices[0].attributes[0].platform == Platform.SWITCH
        assert json.loads(str(devices[0]))["id"] == "D1"

        err_session = _MockSession(lambda *_a: {"retCode": "43005", "retInfo": "auth err"})
        monkeypatch.setattr(client, "_session", err_session)
        with pytest.raises(HaierClientException, match="auth err"):
            await client.get_digital_model("D1")
    finally:
        await hass.async_stop()


def test_attribute_parser_single_and_global_specs() -> None:
    empty_attr = HaierAttribute("k", "K", Platform.SENSOR)
    assert not hasattr(empty_attr, "__dict__")
    assert isinstance(empty_attr.options, MappingProxyType)
    assert isinstance(empty_attr.ext, MappingProxyType)

    parser = V1SpecAttributeParser()

    assert parser.parse_attribute({"name": "no_val", "desc": "X", "writable": False, "readable": True}) is None
    assert parser.parse_attribute({"name": "hidden", "desc": "X", "writable": False, "readable": False, "value": "1"}) is None

    ro_bin = parser.parse_attribute(
        {
            "name": "doorOpen",
            "desc": "门",
            "writable": False,
            "readable": True,
            "value": "false",
            "valueRange": {"type": "LIST", "dataList": [{"data": "true", "desc": "开"}, {"data": "false", "desc": "关"}]},
        }
    )
    assert ro_bin.platform == Platform.BINARY_SENSOR

    ro_enum = parser.parse_attribute(
        {
            "name": "fault",
            "desc": "状态",
            "writable": False,
            "readable": True,
            "value": "0",
            "valueRange": {"type": "LIST", "dataList": [{"data": "0", "desc": "正常"}, {"data": "1", "desc": "故障"}]},
        }
    )
    assert ro_enum.platform == Platform.SENSOR and ro_enum.options["options"] == ["正常", "故障"]

    ro_temp = parser.parse_attribute(
        {
            "name": "indoorTemp",
            "desc": "累计室内温度",
            "writable": False,
            "readable": True,
            "value": "25",
            "valueRange": {"type": "STEP", "dataStep": {"dataType": "Integer", "minValue": "0", "maxValue": "50", "step": 1}},
        }
    )
    assert ro_temp.platform == Platform.SENSOR and ro_temp.options["native_unit_of_measurement"] is not None

    rw_num = parser.parse_attribute(
        {
            "name": "targetTemp",
            "desc": "目标温度",
            "writable": True,
            "readable": True,
            "value": "45",
            "valueRange": {"type": "STEP", "dataStep": {"dataType": "Double", "minValue": "30", "maxValue": "65", "step": 0.5}},
        }
    )
    assert rw_num.platform == Platform.NUMBER and rw_num.options["native_max_value"] == 65.0

    rw_btn = parser.parse_attribute(
        {
            "name": "sterilize",
            "desc": "高温杀菌",
            "writable": True,
            "readable": True,
            "value": "false",
            "valueRange": {"type": "LIST", "dataList": [{"data": "true", "desc": "开启"}]},
        }
    )
    assert rw_btn.platform == Platform.BUTTON and rw_btn.ext["command_value"] == "true"

    rw_sel = parser.parse_attribute(
        {
            "name": "mode",
            "desc": "模式",
            "writable": True,
            "readable": True,
            "value": "1",
            "valueRange": {"type": "LIST", "dataList": [{"data": "1", "desc": "标准"}, {"data": "2", "desc": "节能"}]},
        }
    )
    assert rw_sel.platform == Platform.SELECT and rw_sel.options["options"] == ["标准", "节能"]

    ac_single_spec = [
        {"name": "targetTemperature", "desc": "目标温度", "valueRange": {"type": "STEP", "dataStep": {"minValue": 16, "maxValue": 30, "step": 1}}},
        {"name": "operationMode", "desc": "模式", "valueRange": {"type": "LIST", "dataList": []}},
        {"name": "windSpeed", "desc": "风速", "valueRange": {"type": "LIST", "dataList": []}},
        {"name": "runningMode", "desc": "运行模式", "valueRange": {"type": "LIST", "dataList": [{"data": "1", "desc": "A"}]}},
    ]
    g_ac = list(parser.parse_global(ac_single_spec))
    assert any(a.platform == Platform.CLIMATE and not a.ext["exist_multiple_vents"] for a in g_ac)
    assert any(a.key == "runningMode_sel" and a.platform == Platform.SELECT for a in g_ac)

    ac_multi_spec = [
        {"name": "targetTemperature", "desc": "目标温度", "valueRange": {"type": "STEP", "dataStep": {"minValue": 16, "maxValue": 30, "step": 1}}},
        {"name": "operationMode", "desc": "模式", "valueRange": {"type": "LIST", "dataList": []}},
        {"name": "windSpeedL", "desc": "左风速", "valueRange": {"type": "LIST", "dataList": []}},
        {"name": "windSpeedR", "desc": "右风速", "valueRange": {"type": "LIST", "dataList": []}},
    ]
    g_multi = list(parser.parse_global(ac_multi_spec))
    assert any(a.platform == Platform.CLIMATE and a.ext["exist_multiple_vents"] for a in g_multi)

    gas_wh_spec = [
        {"name": "outWaterTemp", "desc": "出水温度"},
        {"name": "targetTemp", "desc": "目标温度", "valueRange": {"type": "STEP", "dataStep": {"minValue": 35, "maxValue": 60, "step": 1}}},
        {"name": "totalUseGasL", "desc": "总用气"},
    ]
    g_gas = list(parser.parse_global(gas_wh_spec))
    assert any(a.platform == Platform.WATER_HEATER and "water_heater_type" not in a.ext for a in g_gas)

    elec_wh_spec = [
        {"name": "targetTemperature", "desc": "目标温度", "writable": False, "valueRange": {"type": "STEP", "dataStep": {"minValue": 35, "maxValue": 75, "step": 1}}},
        {"name": "scourTargetTemp", "desc": "洗浴温度", "writable": True, "valueRange": {"type": "STEP", "dataStep": {"minValue": 35, "maxValue": 75, "step": 1}}},
        {"name": "currentTemperature", "desc": "当前温度"},
        {"name": "heatingMode", "desc": "加热模式", "valueRange": {"type": "LIST", "dataList": [{"data": "0", "desc": "未设置"}, {"data": "1", "desc": "半胆加热"}, {"data": "2", "desc": "整胆加热"}]}},
        {"name": "openDegree", "desc": "开合度", "valueRange": {"type": "STEP", "dataStep": {"minValue": 0, "maxValue": 100, "step": 1}}},
    ]
    g_elec = list(parser.parse_global(elec_wh_spec))
    ewh = next(a for a in g_elec if a.platform == Platform.WATER_HEATER)
    assert ewh.ext["water_heater_type"] == "electric" and ewh.ext["set_temperature_key"] == "scourTargetTemp"
    assert ewh.ext["heating_mode_value_by_option"] == {"半胆加热": "1", "整胆加热": "2"}
    assert any(a.platform == Platform.COVER for a in g_elec)


@pytest.mark.asyncio
async def test_configs_and_migration(tmp_path: Path) -> None:
    hass = await _make_hass(tmp_path)
    try:
        # 1. Config migration v1 -> v3
        v1_entry = _make_entry(
            data={
                "account": {"client_id": "c", "token": "t", "refresh_token": "r", "expires_at": 1, "default_load_all_entity": False, "ignore_device_offline": True}
            },
            version=1,
            entry_id="mig_1",
        )
        hass.config_entries._entries[v1_entry.entry_id] = v1_entry
        assert CONFIG_ENTRY_MIGRATOR.migrate(hass, v1_entry) is True
        assert v1_entry.version == CONFIG_ENTRY_VERSION
        assert v1_entry.data["preferences"] == {
            "default_load_all_entity": False,
            "ignore_device_offline": True,
        }

        future_entry = _make_entry(version=CONFIG_ENTRY_VERSION + 1, entry_id="mig_future")
        assert CONFIG_ENTRY_MIGRATOR.migrate(hass, future_entry) is False

        # 2. Config classes & fast is_skip
        entry = _make_entry()
        hass.config_entries._entries[entry.entry_id] = entry

        acc = AccountConfig(hass, entry)
        assert not hasattr(acc, "__dict__")
        acc.token = "tok-new"
        acc.save("13900000000")
        assert entry.data["account"]["token"] == "tok-new"
        assert entry.title == "Haier: 13900000000"

        prefs = PreferencesConfig(hass, entry)
        assert not hasattr(prefs, "__dict__")
        prefs.ignore_device_offline = True
        prefs.save()
        assert entry.data["preferences"]["ignore_device_offline"] is True

        df = DeviceFilterConfig(hass, entry)
        assert not hasattr(df, "__dict__")
        df.set_filter_type(FILTER_TYPE_INCLUDE)
        df.add_device("D1")
        df.add_device("D1")
        df.save()
        assert DeviceFilterConfig.is_skip(hass, entry, "D1") is False
        assert DeviceFilterConfig.is_skip(hass, entry, "D2") is True
        df.remove_device("D1")
        assert df.target_devices == []

        ef = EntityFilterConfig(hass, entry)
        assert not hasattr(ef, "__dict__")
        assert EntityFilterConfig.is_skip(hass, entry, "D1", "onOffStatus") is False
        ef.set_filter_type("D1", FILTER_TYPE_INCLUDE)
        ef.set_target_entities("D1", ["onOffStatus"])
        ef.save()
        assert EntityFilterConfig.is_skip(hass, entry, "D1", "onOffStatus") is False
        assert EntityFilterConfig.is_skip(hass, entry, "D1", "temp") is True
        # Non-shared mutable default check
        ef2 = EntityFilterConfig(hass, _make_entry(entry_id="e2"))
        i1 = ef2._generate_entity_filer_item("A")
        i2 = ef2._generate_entity_filer_item("B")
        assert i1["target_entities"] is not i2["target_entities"]
    finally:
        await hass.async_stop()


@pytest.mark.asyncio
async def test_device_gateway_delta_and_digital_model_bounds(tmp_path: Path) -> None:
    hass = await _make_hass(tmp_path)
    try:
        events: list[dict[str, Any]] = []

        @callback
        def _on_data(e: Any) -> None:
            events.append(dict(e.data))

        unsub = hass.bus.async_listen(f"{DOMAIN}_{EVENT_DEVICE_DATA_CHANGED}", _on_data)
        try:
            gw = HaierDeviceGateway.__new__(HaierDeviceGateway)
            gw._hass = hass
            gw._last_cloud_attrs = {"STALE1": {"x": "1"}, "STALE2": {"y": "2"}}
            gw._target_device_ids = {"DEV1"}

            # Ignored unknown device and prunes stale IDs when cache exceeds target count
            assert gw._diff_cloud_attributes("OTHER", {"k": "v"}) is None
            d = gw._diff_cloud_attributes("DEV1", {"onOffStatus": "true", "temp": "25"})
            assert d == {"onOffStatus": "true", "temp": "25"}
            assert "STALE1" not in gw._last_cloud_attrs and "STALE2" not in gw._last_cloud_attrs
            assert gw._diff_cloud_attributes("DEV1", {"onOffStatus": "true", "temp": "25"}) is None

            # Oversized gzip payload rejected
            oversized = zlib.compress(b"a" * (_MAX_DIGITAL_MODEL_BYTES + 2048), wbits=16 + zlib.MAX_WBITS)
            await gw._process_digital_model({"dev": "DEV1", "args": base64.b64encode(oversized).decode("ascii")})
            await hass.async_block_till_done()
            assert events == []

            # Live local keys stripped in _process_digital_model, cloud-only key emitted as delta
            hass.data[DOMAIN] = {
                "local_gateway": SimpleNamespace(
                    is_device_connected=lambda did: did == "DEV1",
                    get_live_attributes=lambda _did: {"onOffStatus"},
                )
            }
            payload_json = json.dumps(
                {
                    "attributes": [
                        {"name": "onOffStatus", "value": "false"},
                        {"name": "temp", "value": "26"},
                        {"name": "missingVal"},
                    ]
                }
            ).encode("utf-8")
            gz_ok = zlib.compress(payload_json, wbits=16 + zlib.MAX_WBITS)
            await gw._process_digital_model({"dev": "DEV1", "args": base64.b64encode(gz_ok).decode("ascii")})
            await hass.async_block_till_done()

            assert len(events) == 1
            assert events[0]["attributes"] == {"temp": "26"}
            assert events[0]["local_filtered"] is True
        finally:
            unsub()
    finally:
        await hass.async_stop()


@pytest.mark.asyncio
async def test_entity_event_hub_consolidation_routing_and_cleanup(tmp_path: Path) -> None:
    hass = await _make_hass(tmp_path)
    try:
        devices = [_make_device(f"DEV{i}", f"Dev {i}") for i in range(10)]
        entities: list[HaierSensor] = []
        write_counts: dict[str, int] = {}

        for d_idx, dev in enumerate(devices):
            for a_idx in range(10):
                key = f"attr_{a_idx}"
                ent = HaierSensor(dev, HaierAttribute(key, f"Attr {a_idx}", Platform.SENSOR))
                ent.hass = hass
                uid = f"{dev.id}:{key}"
                write_counts[uid] = 0

                def _make_spy(target_uid: str) -> Any:
                    def _spy() -> None:
                        write_counts[target_uid] += 1

                    return _spy

                ent.async_write_ha_state = _make_spy(uid)  # type: ignore[method-assign]
                await ent.async_added_to_hass()
                entities.append(ent)

        # Shared DeviceInfo per device
        assert entities[0]._attr_device_info is entities[1]._attr_device_info
        assert entities[0]._attr_device_info is not entities[10]._attr_device_info

        # 100 entities share exactly 1 listener per HA bus event type
        listeners = hass.bus.async_listeners()
        assert listeners.get(f"{DOMAIN}_{EVENT_GATEWAY_DISCONNECTED}") == 1
        assert listeners.get(f"{DOMAIN}_{EVENT_DEVICE_DATA_CHANGED}") == 1
        assert listeners.get(f"{DOMAIN}_{EVENT_DEVICE_ONLINE_CHANGED}") == 1
        assert hass in _EVENT_HUBS

        # Event for DEV0:attr_3 updates ONLY that single entity
        fire_event(
            hass,
            EVENT_DEVICE_DATA_CHANGED,
            {"deviceId": "DEV0", "attributes": {"attr_3": "42"}, "source": "cloud"},
        )
        await hass.async_block_till_done()
        assert write_counts["DEV0:attr_3"] == 1
        assert sum(write_counts.values()) == 1
        assert entities[3].native_value == "42"

        # Invalid binary value transitions unavailable -> unavailable without writing HA state
        sw_attr = HaierAttribute("sw_key", "Switch", Platform.SWITCH)
        sw = HaierSwitch(devices[0], sw_attr)
        sw_writes = 0
        sw.hass = hass
        sw.async_write_ha_state = lambda: None  # placeholder before spy
        await sw.async_added_to_hass()
        entities.append(sw)  # type: ignore[arg-type]

        def _count_sw_write() -> None:
            nonlocal sw_writes
            sw_writes += 1

        sw.async_write_ha_state = _count_sw_write  # type: ignore[method-assign]
        fire_event(
            hass,
            EVENT_DEVICE_DATA_CHANGED,
            {"deviceId": "DEV0", "attributes": {"sw_key": 123}, "source": "cloud"},
        )
        await hass.async_block_till_done()
        assert sw._attr_available is False and sw_writes == 0

        # Removing all entities unregisters all bus listeners and clears hub cache
        for ent in entities:
            await ent.async_remove()
        listeners_after = hass.bus.async_listeners()
        assert listeners_after.get(f"{DOMAIN}_{EVENT_GATEWAY_DISCONNECTED}", 0) == 0
        assert listeners_after.get(f"{DOMAIN}_{EVENT_DEVICE_DATA_CHANGED}", 0) == 0
        assert listeners_after.get(f"{DOMAIN}_{EVENT_DEVICE_ONLINE_CHANGED}", 0) == 0
        assert hass not in _EVENT_HUBS
    finally:
        await hass.async_stop()


@pytest.mark.asyncio
async def test_all_platforms_state_commands_and_watched_keys(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    hass = await _make_hass(tmp_path)
    try:
        dev = _make_device("PLAT1")
        commands: list[tuple[str, dict[str, Any]]] = []

        @callback
        def _on_cmd(e: Any) -> None:
            commands.append((e.data["deviceId"], dict(e.data["attributes"])))

        unsub_cmd = hass.bus.async_listen(f"{DOMAIN}_{EVENT_DEVICE_CONTROL}", _on_cmd)
        try:
            # Simple platforms
            bs = HaierBinarySensor(dev, HaierAttribute("door", "门", Platform.BINARY_SENSOR))
            sw = HaierSwitch(dev, HaierAttribute("power", "开关", Platform.SWITCH))
            btn = HaierButton(dev, HaierAttribute("reset", "复位", Platform.BUTTON, ext={"command_value": "true"}))
            num = HaierNumber(dev, HaierAttribute("level", "档位", Platform.NUMBER))
            sel = HaierSelect(
                dev,
                HaierAttribute(
                    "mode_sel",
                    "模式",
                    Platform.SELECT,
                    {"options": ["A", "B"]},
                    {"value_comparison_table": {"1": "A", "A": "1", "2": "B", "B": "2"}, "data_key": "mode"},
                ),
            )
            sen = HaierSensor(
                dev,
                HaierAttribute(
                    "fault",
                    "故障",
                    Platform.SENSOR,
                    {},
                    {"value_comparison_table": {"0": "正常"}},
                ),
            )
            cov = HaierCover(dev, HaierAttribute("cover", "窗帘", Platform.COVER, {}, {"customize": True}))

            for ent in (bs, sw, btn, num, sel, sen, cov):
                _bind_entity(ent, hass)
                await ent.async_added_to_hass()

            assert btn._attributes_data is None
            assert cov._watched_keys == frozenset(("onOffStatus", "openDegree"))

            fire_event(
                hass,
                EVENT_DEVICE_DATA_CHANGED,
                {
                    "deviceId": "PLAT1",
                    "attributes": {
                        "door": "true",
                        "power": "false",
                        "level": 3,
                        "mode": "2",
                        "fault": "0",
                        "onOffStatus": "true",
                        "openDegree": "60",
                        "unrelated": "ignored",
                    },
                    "source": "cloud",
                },
            )
            await hass.async_block_till_done()

            assert bs.is_on is True
            assert sw.is_on is False
            assert btn.available is True
            assert num.native_value == 3
            assert sel.current_option == "B"
            assert sen.native_value == "正常"
            assert cov.is_closed is True and cov.current_cover_position == 60
            assert "unrelated" not in cov._attributes_data

            btn.press()
            btn.press()
            assert btn._command_payload == {"reset": "true"}
            sw.turn_on()
            num.set_native_value(5)
            sel.select_option("A")
            cov.open_cover()
            cov.close_cover()
            cov.stop_cover()
            cov.set_cover_position(45)

            # Climate: single & multi-vent + watched_keys + NATIVE_TEMPERATURE
            cli_s = HaierClimate(
                dev,
                HaierAttribute("climate", "Climate", Platform.CLIMATE, {"min_temp": 16, "max_temp": 30}, {"customize": True, "exist_multiple_vents": False}),
            )
            cli_m = HaierClimate(
                dev,
                HaierAttribute("climate_m", "ClimateM", Platform.CLIMATE, {"min_temp": 16, "max_temp": 30}, {"customize": True, "exist_multiple_vents": True}),
            )
            for ent in (cli_s, cli_m):
                _bind_entity(ent, hass)
                await ent.async_added_to_hass()

            fire_event(
                hass,
                EVENT_DEVICE_DATA_CHANGED,
                {
                    "deviceId": "PLAT1",
                    "attributes": {
                        "indoorTemperature": "25.5",
                        "indoorHumidity": "45",
                        "targetTemperature": "24",
                        "onOffStatus": "true",
                        "operationMode": "1",
                        "windSpeed": "2",
                        "windDirectionVertical": "8",
                        "windDirectionHorizontal": "0",
                        "windSpeedL": "1",
                        "windDirectionVerticalL": "8",
                        "windDirectionHorizontalL": "7",
                        "extraKey": "skip",
                    },
                    "source": "cloud",
                },
            )
            await hass.async_block_till_done()

            assert "extraKey" not in cli_s._attributes_data
            assert cli_s.hvac_mode == HVACMode.COOL
            assert cli_s.fan_mode == FAN_MEDIUM
            assert cli_s.swing_mode == SWING_VERTICAL
            assert cli_m.fan_mode == FAN_HIGH
            assert cli_m.swing_mode == SWING_BOTH
            if CLIMATE_NATIVE_TEMPERATURE:
                assert cli_s._attr_native_current_temperature == 25.5
                assert cli_s._attr_native_target_temperature == 24.0
            else:
                assert cli_s._attr_current_temperature == 25.5
                assert cli_s._attr_target_temperature == 24.0

            cli_s.set_temperature(temperature=23)
            cli_s.set_fan_mode(FAN_AUTO)
            cli_s.set_swing_mode(SWING_HORIZONTAL)
            cli_m.set_swing_mode(SWING_OFF)

            # Gas & electric water heaters
            gas_wh = HaierWaterHeater(
                dev,
                HaierAttribute("gas_wh", "GasWH", Platform.WATER_HEATER, {}, {"customize": True}),
            )
            elec_wh = HaierElectricWaterHeater(
                dev,
                HaierAttribute(
                    "elec_wh",
                    "ElecWH",
                    Platform.WATER_HEATER,
                    {"target_temperature_step": 1},
                    {
                        "customize": True,
                        "water_heater_type": "electric",
                        "heating_mode_value_by_option": {"半胆加热": "1", "整胆加热": "2"},
                        "heating_mode_option_by_value": {"1": "半胆加热", "2": "整胆加热"},
                    },
                ),
            )
            for ent in (gas_wh, elec_wh):
                _bind_entity(ent, hass)
                await ent.async_added_to_hass()

            assert gas_wh.operation_list == [STATE_OFF, STATE_GAS]
            assert elec_wh.operation_list == [STATE_OFF, "半胆加热", "整胆加热"]

            fire_event(
                hass,
                EVENT_DEVICE_DATA_CHANGED,
                {
                    "deviceId": "PLAT1",
                    "attributes": {
                        "outWaterTemp": "42",
                        "targetTemp": "45",
                        "onOffStatus": "true",
                        "currentTemperature": "38",
                        "targetTemperature": "50",
                        "heatingMode": "1",
                    },
                    "source": "cloud",
                },
            )
            await hass.async_block_till_done()

            assert gas_wh.current_operation == STATE_GAS and gas_wh.is_away_mode_on is False
            assert elec_wh.current_operation == "半胆加热"
            if WH_NATIVE_TEMPERATURE:
                assert gas_wh._attr_native_target_temperature == 45.0
                assert elec_wh._attr_native_current_temperature == 38.0

            gas_wh.set_temperature(temperature=48)
            elec_wh.set_temperature(temperature=55.4)
            elec_wh.set_operation_mode("整胆加热")

            # Off -> mode change powers on then sends delayed heatingMode
            fire_event(
                hass,
                EVENT_DEVICE_DATA_CHANGED,
                {"deviceId": "PLAT1", "attributes": {"onOffStatus": "false"}, "source": "cloud"},
            )
            await hass.async_block_till_done()
            assert elec_wh.current_operation == STATE_OFF

            orig_sleep = asyncio.sleep

            async def _fast_sleep(_d: float) -> None:
                await orig_sleep(0)

            monkeypatch.setattr(asyncio, "sleep", _fast_sleep)
            elec_wh.set_operation_mode("半胆加热")
            await hass.async_block_till_done()
            await orig_sleep(0)
            await hass.async_block_till_done()

            await hass.async_block_till_done()
            attrs_sent = [a for _did, a in commands]
            assert {"reset": "true"} in attrs_sent
            assert {"power": True} in attrs_sent
            assert {"scourTargetTemp": "55"} in attrs_sent
            assert {"heatingMode": "2"} in attrs_sent
            assert {"onOffStatus": True} in attrs_sent
            assert {"heatingMode": "1"} in attrs_sent
            assert any("windDirectionHorizontalL" in a for a in attrs_sent)
            assert any("targetTemp" in a for a in attrs_sent)
            assert FAN_OFF not in cli_s.fan_modes
        finally:
            unsub_cmd()
    finally:
        await hass.async_stop()


@pytest.mark.asyncio
async def test_options_flow_filters_and_translation_alignment(tmp_path: Path) -> None:
    hass = await _make_hass(tmp_path)
    try:
        entry = _make_entry()
        hass.config_entries._entries[entry.entry_id] = entry
        dev = _make_device("D1", "Living AC")
        dev._attributes = [HaierAttribute("onOffStatus", "开关", Platform.SWITCH)]
        hass.data[DOMAIN] = {"devices": [dev]}

        flow = OptionsFlowHandler(entry)
        flow.hass = hass
        flow.handler = entry.entry_id

        res_dev = await flow.async_step_device(
            {"filter_type": FILTER_TYPE_INCLUDE, "target_devices": ["D1"]}
        )
        assert res_dev["type"] == "create_entry"
        assert entry.data["device_filter"] == {
            "filter_type": FILTER_TYPE_INCLUDE,
            "target_devices": ["D1"],
        }

        res_sel = await flow.async_step_entity_device_selector({"target_device": "D1"})
        assert res_sel["type"] == "form" and res_sel["step_id"] == "entity_filter"

        res_ent = await flow.async_step_entity_filter(
            {
                "device_id": "D1",
                "filter_type": FILTER_TYPE_EXCLUDE,
                "target_entities": ["onOffStatus"],
            }
        )
        assert res_ent["type"] == "create_entry"
        assert entry.data["entity_filter"] == [
            {
                "device_id": "D1",
                "filter_type": FILTER_TYPE_EXCLUDE,
                "target_entities": ["onOffStatus"],
            }
        ]

        res_pref = await flow.async_step_preferences(
            {"default_load_all_entity": False, "ignore_device_offline": True}
        )
        assert res_pref["type"] == "create_entry"
        assert entry.data["preferences"] == {
            "default_load_all_entity": False,
            "ignore_device_offline": True,
        }
    finally:
        await hass.async_stop()

    base = Path(__file__).resolve().parents[1] / "custom_components" / "haier"
    strings = json.loads((base / "strings.json").read_text(encoding="utf-8"))
    en = json.loads((base / "translations" / "en.json").read_text(encoding="utf-8"))
    zh = json.loads((base / "translations" / "zh-Hans.json").read_text(encoding="utf-8"))

    for payload in (strings, en, zh):
        serialized = json.dumps(payload, ensure_ascii=False)
        assert "filter_method" not in serialized
        assert "filter_type" in serialized

    def _key_tree(obj: dict[str, Any]) -> Any:
        return {k: _key_tree(v) if isinstance(v, dict) else None for k, v in obj.items()}

    assert _key_tree(strings) == _key_tree(en) == _key_tree(zh)

    for label, payload in (("strings.json", strings), ("en.json", en)):
        lc_text = json.dumps(payload["options"]["step"]["local_control"], ensure_ascii=False)
        assert not any("\u4e00" <= ch <= "\u9fff" for ch in lc_text), label
