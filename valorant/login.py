"""QQ and WeChat QR flows adapted from GuJi08233's AstrBot plugin (AGPL-3.0)."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import random
import re
import secrets
import time
from collections import deque
from urllib.parse import parse_qsl, unquote, urlencode, urljoin, urlsplit

import aiohttp
from yarl import URL

from .client import (
    QQ_APP_ID, WEBVIEW, WX_APP_ID, Credentials, ShopError, app_post,
    credentials_from, login_payload, read_image,
)

QQ_LOGIN = "https://xui.ptlogin2.qq.com"
QQ_OPENMOBILE = "https://openmobile.qq.com"
QQ_CALLBACK = "http://connect.qq.com"
WX_CONNECT = "https://open.weixin.qq.com/connect/sdk/qrconnect"
WX_POLL = "https://long.open.weixin.qq.com/connect/l/qrconnect"
QR_SECONDS = 30
LOGIN_MODES = {"q": "qq", "qq": "qq", "wx": "wx", "wechat": "wx", "weixin": "wx", "微信": "wx"}
QQ_HOSTS = {"xui.ptlogin2.qq.com", "ssl.ptlogin2.qq.com", "ptlogin4.openmobile.qq.com",
            "openmobile.qq.com", "connect.qq.com", "imgcache.qq.com"}
REDIRECT_KEYS = ("redirect_uri_key", "keystr", "key", "uikey", "superkey", "supertoken")
NESTED_URLS = ("u1", "url", "jump_url", "redirect_uri", "redirect_url", "target_url",
               "s_url", "f_url", "qtarget", "jump", "ru")
QQ_HEADERS = {
    "User-Agent": WEBVIEW,
    "Referer": f"{QQ_OPENMOBILE}/",
    "X-Requested-With": "com.tencent.apps.valorant",
}
QQ_APP_PARAMS = {
    "refer_cgi": "m_authorize",
    "redirect_uri": "auth://tauth.qq.com/",
    "client_id": QQ_APP_ID,
    "pf": "openmobile_android",
    "response_type": "token",
    "sdkp": "a",
    "sdkv": "3.5.17.lite",
    "sign": "a6479455d3e49b597350f13f776a6288",
    "status_machine": "MjMxMTdSSzY2Qw==",
    "status_os": "12",
    "switch": "1",
    "time": "1763280194",
    "h5sig": "trobryxo8IPM0GaSQH12mowKG-CY65brFzkK7_-9EW4",
    "loginty": "6",
}


def qq_cookie(session: aiohttp.ClientSession, name: str, origin: str = QQ_LOGIN) -> str:
    return next((
        morsel.value for path in ("/ssl/ptqrlogin", "/cgi-bin/xlogin", "/")
        if (morsel := session.cookie_jar.filter_cookies(URL(origin + path)).get(name))
    ), "")


def qq_poll_token(signature: str) -> int:
    token = 0
    for char in signature:
        token = ((token << 5) + token + ord(char)) & 0x7fffffff
    return token


def normalize_url(value: str) -> str:
    return value.replace("\\/", "/").replace("\\x26", "&").strip()


def redirect_params(value: str) -> dict[str, str]:
    """Extract nested QQ OAuth parameters without requesting embedded URLs."""
    fields: dict[str, str] = {}
    pending = deque([normalize_url(value)])
    visited: set[str] = set()
    while pending and len(visited) < 24:
        candidate = pending.popleft()
        if not candidate or candidate in visited:
            continue
        visited.add(candidate)
        url = urlsplit(candidate)
        decoded = unquote(candidate)
        if not (url.query or url.fragment) and decoded != candidate:
            pending.append(decoded)
        parts = [url.query, url.fragment]
        if not url.scheme and not any(parts):
            parts.append(candidate)
        for part in parts:
            for key, item in parse_qsl(part.replace("#&", "&").lstrip("&")):
                if not item:
                    continue
                fields.setdefault(key, item)
                if key in NESTED_URLS:
                    pending.append(normalize_url(item))
    return fields


def callback_url(body: str) -> str:
    body = normalize_url(body)
    for pattern in (
        r"""ptui(?:_auth_)?CB\('[^']*','[^']*','([^']+)'""",
        r"""location(?:\.href)?\s*=\s*['"]([^'"]+)""",
        r"""location\.replace\(\s*['"]([^'"]+)""",
        r"""(auth://tauth\.qq\.com/[^'"\s<>]+)""",
    ):
        if match := re.search(pattern, body):
            return match.group(1)
    return ""


class QQLogin:
    def __init__(self, session: aiohttp.ClientSession, callback: str, poll_callback: str):
        self.session = session
        self.poll_callback = poll_callback
        self.login_url = f"{QQ_LOGIN}/cgi-bin/xlogin?" + urlencode({
            "pt_enable_pwd": "1", "appid": "716027609", "pt_3rd_aid": QQ_APP_ID,
            "daid": "381", "pt_skey_valid": "0", "style": "35", "force_qr": "1",
            "autorefresh": "1", "s_url": callback, "ucheck": "1", "fall_to_wv": "1",
            "scope": "all", "show_download_ui": "true", **QQ_APP_PARAMS,
        })
        self.poll_params: dict[str, str] = {}

    async def image(self) -> bytes:
        async with self.session.get(self.login_url, headers=QQ_HEADERS,
                                    allow_redirects=False) as response:
            response.raise_for_status()
            page = await response.text(errors="ignore")
        login_sig = re.search(r'g_login_sig\s*=\s*encodeURIComponent\("([^"]+)"\)', page)
        jsver = re.search(r"/monorepo/([0-9a-zA-Z]+)/ptlogin/js/", page)
        openlogin = urlencode({
            "which": "", "state": "", "display": "", "openapi": "1011", "src": "1",
            "tid": qq_cookie(self.session, "idt") or str(int(time.time())),
            "need_pay": "0", "browser": "0", "browser_error": "", "serial": "",
            "token_key": "", "status_version": "", "page_type": "1", "has_auth": "1",
            "update_auth": "1", "auth_time": str(int(time.time() * 1000)), "loginfrom": "",
            **QQ_APP_PARAMS,
        })
        headers = {**QQ_HEADERS, "Referer": self.login_url}
        async with self.session.get(
            f"{QQ_LOGIN}/ssl/ptqrshow", headers=headers, allow_redirects=False,
            params={"s": "8", "e": "0", "appid": "716027609", "type": "0", "t": str(random.random()),
                    "u1": self.poll_callback, "daid": "381", "pt_3rd_aid": QQ_APP_ID},
        ) as response:
            response.raise_for_status()
            image = await read_image(response, 512_000)
        signature = qq_cookie(self.session, "qrsig") or qq_cookie(
            self.session, "qrsig", "https://ssl.ptlogin2.qq.com"
        )
        if not image or not signature:
            raise ShopError("QQ 未返回有效二维码，请稍后重试。")
        self.poll_params = {
            "u1": self.poll_callback, "from_ui": "1", "type": "1", "ptlang": "2052",
            "ptqrtoken": str(qq_poll_token(signature)), "daid": "381", "aid": "716027609",
            "pt_3rd_aid": QQ_APP_ID, "pt_openlogin_data": openlogin, "device": "2", "ptopt": "1",
            "pt_uistyle": "35", "jsver": jsver.group(1) if jsver else "28d22679",
        }
        sig = login_sig.group(1) if login_sig else (
            qq_cookie(self.session, "pt_login_sig") or
            qq_cookie(self.session, "pt_login_sig", "https://ssl.ptlogin2.qq.com")
        )
        if sig:
            self.poll_params["login_sig"] = sig
        aegis = qq_cookie(self.session, "__aegis_uid")
        server = qq_cookie(self.session, "pt_serverip")
        local = qq_cookie(self.session, "pt_clientip")
        if aegis or (server and local):
            self.poll_params["aegis_uid"] = aegis or f"{server}-{local}-4458"
        return image

    async def wait(self) -> Credentials:
        headers = {**QQ_HEADERS, "Referer": self.login_url, "User-Agent": f"{WEBVIEW} tencent_game_emulator"}
        async with asyncio.timeout(QR_SECONDS):
            while True:
                async with self.session.get(
                    f"{QQ_LOGIN}/ssl/ptqrlogin", headers=headers, allow_redirects=False,
                    params={**self.poll_params, "r": str(random.random())},
                ) as response:
                    response.raise_for_status()
                    body = await response.text(errors="ignore")
                match = re.search(r"ptuiCB\('(\d+)','[^']*','([^']*)'", body)
                if match:
                    code, redirect = match.groups()
                    if code == "0":
                        break
                    if code not in {"66", "67"}:
                        raise ShopError("QQ 扫码已取消或二维码已失效，请重新获取。")
                await asyncio.sleep(2)

        async with asyncio.timeout(20):
            auth = await self.resolve(normalize_url(redirect), headers)
            result = await app_post(
                self.session, "/go/auth/login_by_qq?source_game_zone=agame&game_zone=agame",
                login_payload("qq", login_info={
                    "appid": int(QQ_APP_ID), "openid": auth["openid"], "qq_info_type": 5,
                    "sig": auth["access_token"], "uin": 0,
                }),
                cookie="clientType=9; openid=null; access_token=null",
            )
        return credentials_from(result, "qq", openid=auth["openid"], access_token=auth["access_token"])

    async def resolve(self, redirect: str, headers: dict[str, str]) -> dict[str, str]:
        fields = redirect_params(redirect)
        if fields.get("openid") and fields.get("access_token"):
            return fields
        parsed = urlsplit(redirect)
        if (parsed.scheme == "https" and parsed.hostname in QQ_HOSTS and parsed.username is None
                and parsed.port in (None, 443) and "check_sig" in parsed.path):
            async with self.session.get(redirect, headers=headers, allow_redirects=False) as response:
                location = response.headers.get("Location") or callback_url(await response.text(errors="ignore"))
            fields.update(redirect_params(urljoin(redirect, location)))
            if fields.get("openid") and fields.get("access_token"):
                return fields
        candidates = dict.fromkeys(
            [fields.get(key, "") for key in REDIRECT_KEYS] +
            [qq_cookie(self.session, key, f"https://{host}")
             for host in sorted(QQ_HOSTS) for key in REDIRECT_KEYS]
        )
        for key in candidates:
            if not key:
                continue
            async with self.session.get(
                f"{QQ_OPENMOBILE}/oauth2.0/m_get_redirect_url", allow_redirects=False,
                params={"keystr": key}, headers={"User-Agent": headers["User-Agent"],
                                                "Referer": "https://imgcache.qq.com/"},
            ) as response:
                if response.status != 200:
                    continue
                body = await response.text(errors="ignore")
            if match := re.search(r"_Callback\s*\((\{.*\})\)\s*;?\s*$", body, flags=re.DOTALL):
                try:
                    body = str(json.loads(match.group(1)).get("url", ""))
                except (ValueError, AttributeError):
                    pass
            fields.update(redirect_params(callback_url(body) or body))
            if fields.get("openid") and fields.get("access_token"):
                return fields
        raise ShopError("QQ 授权完成，但游戏登录凭证未返回，请重新扫码。")


class WeChatLogin:
    def __init__(self, session: aiohttp.ClientSession):
        self.session = session
        self.uuid = ""

    async def image(self) -> bytes:
        result = await app_post(self.session, "/go/auth/get_sdk_ticket",
                                login_payload("wx", sdk_appid=WX_APP_ID))
        ticket = (result.get("data") or {}).get("ticket")
        if not ticket:
            raise ShopError("微信登录服务未返回授权票据，请稍后重试。")
        timestamp = str(int(time.time()))
        nonce = secrets.token_hex(3)
        signature = hashlib.sha1(
            f"appid={WX_APP_ID}&noncestr={nonce}&sdk_ticket={ticket}&timestamp={timestamp}".encode()
        ).hexdigest()
        async with self.session.get(
            WX_CONNECT, allow_redirects=False, headers={"User-Agent": WEBVIEW},
            params={"f": "json", "appid": WX_APP_ID, "noncestr": nonce, "timestamp": timestamp,
                    "scope": "snsapi_userinfo", "signature": signature},
        ) as response:
            response.raise_for_status()
            qr = await response.json(content_type=None)
        image = (qr.get("qrcode") or {}).get("qrcodebase64")
        self.uuid = qr.get("uuid") or ""
        if qr.get("errcode") != 0 or not self.uuid or not image:
            raise ShopError("微信未返回有效二维码，请稍后重试。")
        return base64.b64decode(image.rsplit(",", 1)[-1], validate=True)

    async def wait(self) -> Credentials:
        params: dict[str, str] = {"f": "json", "uuid": self.uuid}
        async with asyncio.timeout(QR_SECONDS):
            while True:
                try:
                    async with self.session.get(
                        WX_POLL, params=params, headers={"User-Agent": WEBVIEW},
                        allow_redirects=False,
                    ) as response:
                        response.raise_for_status()
                        status, code = parse_wechat_poll(await response.text())
                except TimeoutError:
                    continue
                if status in {"0", "405"} and code:
                    break
                if status not in {"404", "408"}:
                    raise ShopError("微信扫码已取消或二维码已失效，请重新获取。")
                params["last"] = status
                await asyncio.sleep(1)
        result = await app_post(self.session, "/go/auth/login_by_wechat",
                                login_payload("wx", login_info={
                                    "appid": WX_APP_ID, "check_third_type": 1, "code": code, "wx_info_type": 1,
                                }), cookie="clientType=9; openid=null; access_token=null")
        return credentials_from(result, "wx")


def parse_wechat_poll(body: str) -> tuple[str, str]:
    try:
        result = json.loads(body)
    except ValueError:
        status = re.search(r"\bwx_errcode\s*=\s*(\d+)", body)
        code = re.search(r"""\bwx_code\s*=\s*['"]([^'"]+)['"]""", body)
        return (status.group(1) if status else "", code.group(1) if code else "")
    return str(result.get("wx_errcode", "")), str(result.get("wx_code") or "")
