"""Render the shop and its product thumbnails as an in-memory image."""

from __future__ import annotations

import asyncio
from datetime import date
from io import BytesIO
from pathlib import Path
from urllib.parse import urlsplit

import aiohttp
from PIL import Image, ImageDraw, ImageFont

from .client import Skin, client, read_image

FONT = Path(__file__).resolve().parent.parent / "assets" / "NotoSansSC-Regular.ttf"
CDN_DOMAINS = {"qq.com", "gtimg.cn", "gtimg.com", "qpic.cn", "idqqimg.com"}


async def thumbnail(session: aiohttp.ClientSession, url: str) -> bytes:
    try:
        if url.startswith("//"):
            url = f"https:{url}"
        parsed = urlsplit(url)
        host = parsed.hostname or ""
        if (parsed.scheme not in {"https", "http"} or parsed.username is not None
                or parsed.port is not None
                or not any(host == domain or host.endswith("." + domain) for domain in CDN_DOMAINS)):
            return b""
        async with session.get(parsed._replace(scheme="https").geturl(), allow_redirects=False) as response:
            return await read_image(response, 2_000_000)
    except (aiohttp.ClientError, TimeoutError, ValueError):
        return b""


def render(skins: list[Skin], thumbnails: list[bytes], shop_date: date) -> bytes:
    width, row = 880, 146
    canvas = Image.new("RGB", (width, 130 + row * len(skins)), "#101923")
    draw = ImageDraw.Draw(canvas)
    title = ImageFont.truetype(str(FONT), 38)
    name = ImageFont.truetype(str(FONT), 27)
    price = ImageFont.truetype(str(FONT), 22)
    draw.rectangle((28, 30, 35, 85), fill="#ff4655")
    draw.text((54, 27), "无畏契约每日商店", fill="#ffffff", font=title)
    draw.text((56, 78), shop_date.isoformat(), fill="#a9b9c8", font=price)
    for index, (skin, raw) in enumerate(zip(skins, thumbnails, strict=True)):
        y = 116 + row * index
        draw.rounded_rectangle((28, y, width - 28, y + row - 12), radius=12, fill="#1d2b38")
        if raw:
            try:
                with Image.open(BytesIO(raw)) as source:
                    if source.width * source.height <= 8_000_000:
                        icon = source.convert("RGBA")
                        icon.thumbnail((247, 112), Image.Resampling.LANCZOS)
                        canvas.paste(icon, (48 + (247 - icon.width) // 2, y + (134 - icon.height) // 2), icon)
            except (OSError, ValueError, Image.DecompressionBombError):
                pass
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
    async with client(timeout=5) as session:
        images = await asyncio.gather(*(thumbnail(session, skin.image_url) for skin in skins))
    return await asyncio.to_thread(render, skins, images, shop_date)
