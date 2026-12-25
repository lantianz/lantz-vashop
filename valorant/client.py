"""Account exchange and shop integration adapted from GuJi08233's AstrBot plugin."""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass
from typing import Any

import aiohttp

MVAL = "https://app.mval.qq.com"
QQ_APP_ID = "102061775"
WX_APP_ID = "wxcbb49f1f39656c2a"
WEBVIEW = (
    "Mozilla/5.0 (Linux; Android 12; 23117RK66C Build/V417IR; wv) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Version/4.0 Chrome/101.0.4951.61 "
    "Mobile Safari/537.36"
)
APP_AGENT = f"mval/2.4.0.10053 Channel/10068 Manufacturer/Redmi {WEBVIEW}"


class ShopError(Exception):
    """A user-facing failure that contains no upstream response data."""


class LoginExpired(ShopError):
    pass


@dataclass(frozen=True)
class Credentials:
    user_id: str
    ticket: str
    mode: str
    openid: str = ""
    uin: str = ""
    access_token: str = ""


@dataclass(frozen=True)
class Skin:
    name: str
    price: str
    image_url: str


def client(timeout: int = 12) -> aiohttp.ClientSession:
    return aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=timeout))


async def read_image(response: aiohttp.ClientResponse, limit: int) -> bytes:
    if response.status != 200:
        return b""
    contents = bytearray()
    async for chunk in response.content.iter_chunked(64 * 1024):
        contents.extend(chunk)
        if len(contents) > limit:
            return b""
    return bytes(contents)


async def app_post(
    session: aiohttp.ClientSession, path: str, payload: dict, *, cookie: str = ""
) -> dict[str, Any]:
    headers = {"User-Agent": APP_AGENT, "Accept": "application/json", "GH-HEADER": "1-2-105-160-0"}
    if cookie:
        headers["Cookie"] = cookie
    async with session.post(MVAL + path, headers=headers, json=payload, allow_redirects=False) as response:
        if response.status in (401, 403) and cookie and "/go/auth/" not in path:
            raise LoginExpired("登录已失效，请私聊机器人重新发送 /瓦 绑定。")
        response.raise_for_status()
        result = await response.json(content_type=None)
    if not isinstance(result, dict):
        raise ValueError("Expected an object from the game API")
    return result


def login_payload(mode: str, **extra) -> dict:
    device, mcode = {
        "qq": ("23117RK66C", "132f0a77d34402abc8463d60100011d19b0e"),
        "wx": ("22041216C", "69028af6dca2c107f4f58290100011b1a303"),
    }[mode]
    return {
        "clienttype": 9,
        "config_params": {"client_dev_name": device, "lang_type": 0},
        "mappid": 10200,
        "mcode": mcode,
        "source_game_zone": "agame",
        "game_zone": "agame",
        **extra,
    }


def credentials_from(
    result: dict, mode: str, *, openid: str = "", access_token: str = ""
) -> Credentials:
    data = result.get("data") or {}
    info = data.get("login_info") or {}
    if result.get("result", 0) != 0 or info.get("result", 0) != 0:
        raise ShopError("游戏账号授权失败，请确认扫码账号已绑定国服无畏契约。")
    user_id = info.get("user_id")
    ticket = info.get("wt")
    if not user_id or not isinstance(ticket, str) or not ticket:
        raise ShopError("游戏接口未返回有效登录凭证，请重新扫码。")
    return Credentials(
        str(user_id), ticket, mode, openid or str(info.get("openid") or ""),
        str(info.get("uin") or ""), access_token or str(info.get("access_token") or ""),
    )


def account_cookie(auth: Credentials, *, include_access_token: bool = False) -> str:
    token = auth.access_token if include_access_token else ""
    values = {"clientType": "9", "openid": auth.openid or "null", "access_token": token or "null",
              "userId": auth.user_id, "accountType": "5", "tid": auth.ticket}
    if auth.mode == "qq":
        values.update({"uin": f"o{auth.uin or '0'}", "appid": QQ_APP_ID, "acctype": "qc"})
    else:
        values.update({"appid": WX_APP_ID, "acctype": "wx"})
    if any(any(char in value for char in ";\r\n") for value in values.values()):
        raise ShopError("登录凭证格式异常，请重新扫码。")
    return "; ".join(f"{key}={value}" for key, value in values.items())


def parse_shop(result: dict) -> list[Skin]:
    code = str(result.get("result"))
    message = str(result.get("errMsg") or result.get("msg") or "").lower()
    if code in {"1001", "1003", "999999"} or any(
        fragment in message for fragment in ("ticket expire", "auth web ticket fail")
    ):
        raise LoginExpired("登录已失效，请私聊机器人重新发送 /瓦 绑定。")
    if code != "0":
        raise ShopError("商店接口查询失败，请稍后重试。")
    data = result["data"]
    if isinstance(data, list):
        data = data[0] if data else None
    if data is None:
        return []
    goods = data.get("list", [])
    if not isinstance(goods, list):
        raise ValueError("Invalid shop list")
    return [
        Skin(str(item["goods_name"]), str(item.get("rmb_price") or ""), str(item.get("goods_pic") or ""))
        for item in goods if isinstance(item, dict) and item.get("goods_name")
    ]


async def fetch_shop(auth: Credentials) -> list[Skin]:
    cookie = account_cookie(auth)
    async with client(timeout=8) as session:
        for attempt in range(3):
            try:
                result = await app_post(session, "/go/mlol_store/agame/user_store",
                                        {"_t": int(time.time())}, cookie=cookie)
                return parse_shop(result)
            except (aiohttp.ClientError, TimeoutError):
                if attempt == 2:
                    raise ShopError("商店连接失败，请稍后重试。") from None
                await asyncio.sleep(1)
