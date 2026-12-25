"""Render the shop and its product thumbnails as an in-memory image."""

from __future__ import annotations

import asyncio
from datetime import date
from io import BytesIO
from pathlib import Path
from time import monotonic
from urllib.parse import urljoin, urlsplit

import aiohttp
from PIL import Image, ImageDraw, ImageFont

from .client import Skin, client, read_image

FONT = Path(__file__).resolve().parent.parent / "assets" / "NotoSansSC-Regular.ttf"
CDN_DOMAINS = {"qq.com", "gtimg.cn", "gtimg.com", "qpic.cn", "idqqimg.com"}
CATALOG_URL = "https://valorant-api.com/v1/weapons/skins?language=zh-CN"
CATALOG_CDN = "media.valorant-api.com"
IMAGE_SIZE = (247, 112)
IMAGE_BYTES = 8_000_000
IMAGE_PIXELS = 12_000_000
REDIRECT_STATUSES = {301, 302, 303, 307, 308}
_catalog_icons: dict[str, str] = {}
_catalog_refresh_at = 0.0
_catalog_lock = asyncio.Lock()


def image_url(url: str, *, from_catalog: bool) -> str:
    url = url.strip()
    if url.startswith("//"):
        url = f"https:{url}"
    parsed = urlsplit(url)
    host = parsed.hostname or ""
    allowed = host == CATALOG_CDN if from_catalog else any(
        host == domain or host.endswith("." + domain) for domain in CDN_DOMAINS
    )
    if (parsed.scheme in {"https", "http"} and parsed.username is None
            and parsed.port in {None, 443} and allowed):
        return parsed._replace(scheme="https", fragment="").geturl()
    return ""


async def download_image(session: aiohttp.ClientSession, url: str, *, from_catalog: bool) -> bytes:
    for _ in range(4):
        url = image_url(url, from_catalog=from_catalog)
        if not url:
            return b""
        async with session.get(url, allow_redirects=False) as response:
            if response.status in REDIRECT_STATUSES:
                location = response.headers.get("Location")
                if not location:
                    return b""
                url = urljoin(url, location)
                continue
            response.raise_for_status()
            return await read_image(response, IMAGE_BYTES)
    return b""


def prepare_icon(data: bytes) -> Image.Image | None:
    if not data:
        return None
    try:
        with Image.open(BytesIO(data)) as source:
            if source.width * source.height > IMAGE_PIXELS:
                return None
            icon = source.convert("RGBA")
        bounds = icon.getbbox()
        if not bounds:
            return None
        icon = icon.crop(bounds)
        icon.thumbnail(IMAGE_SIZE, Image.Resampling.LANCZOS)
        return icon
    except (OSError, ValueError, Image.DecompressionBombError):
        return None


async def thumbnail(
    session: aiohttp.ClientSession, url: str, *, from_catalog: bool = False
) -> Image.Image | None:
    for attempt in range(2):
        try:
            async with asyncio.timeout(6):
                data = await download_image(session, url, from_catalog=from_catalog)
            return await asyncio.to_thread(prepare_icon, data)
        except aiohttp.ClientResponseError as error:
            if error.status and error.status not in {408, 429} and error.status < 500:
                return None
        except (aiohttp.ClientError, TimeoutError):
            pass
        except ValueError:
            return None
        if attempt == 0:
            await asyncio.sleep(0.25)
    return None


def catalog_name(name: str) -> str:
    return "".join(name.split()).casefold()


def index_catalog(entries: list[dict]) -> dict[str, str]:
    icons: dict[str, str] = {}
    ambiguous: set[str] = set()
    for entry in entries:
        name, url = entry.get("displayName"), entry.get("displayIcon")
        if not isinstance(name, str) or not isinstance(url, str) or not url:
            continue
        key = catalog_name(name)
        if key in icons and icons[key] != url:
            ambiguous.add(key)
        icons[key] = url
    return {name: url for name, url in icons.items() if name not in ambiguous}


async def catalog_icons(session: aiohttp.ClientSession) -> dict[str, str]:
    global _catalog_icons, _catalog_refresh_at
    async with _catalog_lock:
        if monotonic() < _catalog_refresh_at:
            return _catalog_icons
        try:
            async with session.get(CATALOG_URL, allow_redirects=False) as response:
                if response.status != 200:
                    raise ValueError("Unexpected skin catalog status")
                payload = await response.json()
            icons = index_catalog(payload["data"])
            if not icons:
                raise ValueError("Empty skin catalog")
        except (aiohttp.ClientError, TimeoutError, ValueError, TypeError, KeyError, AttributeError):
            _catalog_refresh_at = monotonic() + 60
        else:
            _catalog_icons = icons
            _catalog_refresh_at = monotonic() + 6 * 3600
        return _catalog_icons


def render(skins: list[Skin], thumbnails: list[Image.Image | None], shop_date: date) -> bytes:
    width, row = 880, 146
    canvas = Image.new("RGB", (width, 130 + row * len(skins)), "#101923")
    draw = ImageDraw.Draw(canvas)
    title = ImageFont.truetype(str(FONT), 38)
    name = ImageFont.truetype(str(FONT), 27)
    price = ImageFont.truetype(str(FONT), 22)
    draw.rectangle((28, 30, 35, 85), fill="#ff4655")
    draw.text((54, 27), "无畏契约每日商店", fill="#ffffff", font=title)
    draw.text((56, 78), shop_date.isoformat(), fill="#a9b9c8", font=price)
    for index, (skin, icon) in enumerate(zip(skins, thumbnails, strict=True)):
        y = 116 + row * index
        draw.rounded_rectangle((28, y, width - 28, y + row - 12), radius=12, fill="#1d2b38")
        if icon is None:
            draw.text((171, y + 67), "暂无图片", fill="#a9b9c8", font=price, anchor="mm")
        else:
            x = 48 + (IMAGE_SIZE[0] - icon.width) // 2
            canvas.paste(icon, (x, y + (134 - icon.height) // 2), icon)
        label = skin.name.replace("\n", " ")
        if draw.textlength(label, font=name) > 510:
            while label and draw.textlength(label + "…", font=name) > 510:
                label = label[:-1]
            label += "…"
        draw.text((319, y + 28), label, fill="#ffffff", font=name)
        if skin.price:
            draw.text((319, y + 76), skin.price, fill="#ffb7be", font=price)
    buffer = BytesIO()
    canvas.save(buffer, format="PNG")
    return buffer.getvalue()


async def shop_card(skins: list[Skin], shop_date: date) -> bytes:
    async with client(timeout=6) as session:
        images = await asyncio.gather(*(thumbnail(session, skin.image_url) for skin in skins))
        missing = [index for index, icon in enumerate(images) if icon is None]
        if missing:
            icons = await catalog_icons(session)
            fallbacks = await asyncio.gather(*(
                thumbnail(session, icons.get(catalog_name(skins[index].name), ""), from_catalog=True)
                for index in missing
            ))
            for index, icon in zip(missing, fallbacks, strict=True):
                images[index] = icon
    return await asyncio.to_thread(render, skins, images, shop_date)
