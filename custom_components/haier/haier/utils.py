"""Utility functions for Haier API client."""

import random
import string
import time
import uuid
from typing import Any

from ..const import APP_ID, APP_VERSION, DEFAULT_LANGUAGE

_INSTANCE_ID_CHARS = string.ascii_uppercase + string.digits
_HA_USER_AGENT = "Apache-HttpClient/4.5.14 (Java/1.8.0_442)"


def build_ha_gateway_headers(
    client_id: str,
    language: str = DEFAULT_LANGUAGE,
    access_token: str | None = None,
    *,
    app_id: str = APP_ID,
    app_version: str = APP_VERSION,
) -> dict[str, str]:
    """Build standard headers for ``ha.haier.net`` OAuth2/account endpoints."""
    headers = {
        "Connection": "keep-alive",
        "Content-Type": "application/json;charset=utf-8",
        "appId": app_id,
        "appVersion": app_version,
        "clientId": client_id,
        "Accept-Language": language,
        "timestamp": str(int(time.time() * 1000)),
        "User-Agent": _HA_USER_AGENT,
    }
    if access_token is not None:
        headers["accessToken"] = access_token
    return headers


def generate_instant_id() -> str:
    """Generate a 12-character instance ID with letters and digits."""
    return "HA" + "".join(random.choices(_INSTANCE_ID_CHARS, k=10))


def generate_ag_client_id(area: str) -> str:
    """Generate the client instance identifier ``{instant_id}.{area}.{ha_uuid}``."""
    return f"{generate_instant_id()}.{area}.{uuid.uuid4().hex[:16]}"


def mask_token(token: str | None, prefix: int = 4) -> str:
    """Return a masked preview showing only the first *prefix* token characters."""
    if not token:
        return "<none>"
    return f"{token[:prefix]}***"


def validate_construct_token(token_data: dict[str, Any]) -> dict[str, Any]:
    """把接口返回的 token 字段整理成 HA 惯用的形态。"""
    if not token_data:
        raise ValueError("Token data is empty")
    if not (
        "accessToken" in token_data and "refreshToken" in token_data and "expiresIn" in token_data
    ):
        raise ValueError("Token data is invalid, missing required fields")
    expires_in = int(token_data["expiresIn"])
    expires_at = time.time() + expires_in
    return {
        "access_token": token_data["accessToken"],
        "refresh_token": token_data["refreshToken"],
        "expires_in": expires_in,
        "expires_at": expires_at,
    }
