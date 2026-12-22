"""Direct OAuth token exchange for user-owned SmartThings apps."""

import ssl
import time
from typing import Any

import aiohttp
import certifi

from const import SMARTTHINGS_TOKEN_URL


async def exchange_tokens(client_id: str, client_secret: str, data: dict[str, str]) -> dict[str, Any]:
    """Exchange locally; never send app secrets or tokens through a worker."""
    connector = aiohttp.TCPConnector(ssl=ssl.create_default_context(cafile=certifi.where()))
    async with aiohttp.ClientSession(connector=connector, timeout=aiohttp.ClientTimeout(total=30)) as session:
        async with session.post(
            SMARTTHINGS_TOKEN_URL,
            data=data,
            headers={"Authorization": aiohttp.encode_basic_auth(client_id, client_secret)},
        ) as response:
            response.raise_for_status()
            tokens = await response.json()
    access = tokens.get("access_token")
    refresh = tokens.get("refresh_token") or data.get("refresh_token")
    expires = int(tokens.get("expires_in", 86400))
    if not isinstance(access, str) or not access or not isinstance(refresh, str) or not refresh or expires <= 0:
        raise ValueError("Invalid OAuth token response")
    return {
        "smartthings_access_token": access,
        "smartthings_refresh_token": refresh,
        "smartthings_token_expires": int(time.time()) + expires,
    }
