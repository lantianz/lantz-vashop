from __future__ import annotations

import asyncio
import hashlib
import logging
import re
from datetime import datetime
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from langbot_plugin.api.definition.plugin import BasePlugin
from langbot_plugin.api.entities.builtin.platform.message import MessageChain, Plain
from langbot_plugin.entities.io.errors import ActionCallError
from pydantic import BaseModel, Field

from .career import Profile
from .client import Credentials, LoginExpired, Skin, fetch_shop
from .intents import GroupFragments, MessageOrigins

logger = logging.getLogger(__name__)
STORAGE_PREFIX = "vashop:"


class Account(BaseModel):
    credentials: Credentials | None = None
    watchlist: list[str] = Field(default_factory=list)
    notify_bot: str = ""
    notify_user: str = ""
    career_profile: Profile | None = None
    share_career: bool = False


def account_key(bot_uuid: str, sender_id: str) -> str:
    identity = f"{len(bot_uuid)}:{bot_uuid}{sender_id}"
    return STORAGE_PREFIX + hashlib.sha256(identity.encode()).hexdigest()


def matching_skins(skins: list[Skin], watchlist: list[str]) -> list[Skin]:
    names = [name.casefold() for name in watchlist]
    matches = []
    for skin in skins:
        label = skin.name.casefold()
        if label and any(name in label or label in name for name in names):
            matches.append(skin)
    return matches


def skin_list(skins: list[Skin]) -> str:
    return "\n".join(f"• {skin.name}（{skin.price}）" if skin.price else f"• {skin.name}" for skin in skins)


class LantzVaShop(BasePlugin):
    async def initialize(self) -> None:
        self.account_lock = asyncio.Lock()
        self.pending_logins: dict[str, object] = {}
        self.pending_analysis: set[str] = set()
        self.message_origins = MessageOrigins()
        self.group_fragments = GroupFragments()
        config = self.get_config()
        self.monitor_time = str(config.get("monitor_time", "08:01"))
        self.timezone = str(config.get("timezone", "Asia/Shanghai"))
        self.scheduler = None
        try:
            if not re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", self.monitor_time):
                raise ValueError("Invalid monitor time")
            timezone = ZoneInfo(self.timezone)
        except (ValueError, ZoneInfoNotFoundError):
            logger.warning("商店监控时间或时区无效，请检查插件配置。")
            return

        hour, minute = map(int, self.monitor_time.split(":"))
        self.scheduler = AsyncIOScheduler(timezone=timezone)
        self.scheduler.add_job(self.daily_monitor, "cron", hour=hour, minute=minute,
                               max_instances=1, coalesce=True, misfire_grace_time=300)
        self.scheduler.start()

    async def load_account(self, key: str) -> Account:
        try:
            raw = await self.get_plugin_storage(key)
        except ActionCallError as error:
            if f"Storage with key {key} not found" in str(error):
                return Account()
            raise
        return Account.model_validate_json(raw)

    async def save_account(self, key: str, account: Account) -> None:
        await self.set_plugin_storage(key, account.model_dump_json().encode())

    async def daily_monitor(self) -> None:
        try:
            keys = await self.get_plugin_storage_keys()
        except Exception as error:
            logger.warning("读取商店监控账号列表失败（%s）", type(error).__name__)
            return

        for key in keys:
            if not key.startswith(STORAGE_PREFIX):
                continue
            try:
                account = await self.load_account(key)
                if not (account.credentials and account.notify_bot and account.notify_user and account.watchlist):
                    continue
                skins = await fetch_shop(account.credentials)
                latest = await self.load_account(key)
                if (latest.credentials, latest.notify_bot, latest.notify_user) != (
                    account.credentials, account.notify_bot, account.notify_user
                ):
                    continue
                matched = matching_skins(skins, latest.watchlist)
                if matched:
                    today = datetime.now(ZoneInfo(self.timezone)).date().isoformat()
                    await self.send_message(account.notify_bot, "person", account.notify_user, MessageChain([
                        Plain(text=f"{today} 商店监控命中\n{skin_list(matched)}\n发送 /每日商店 查看全部商品。")
                    ]))
            except LoginExpired:
                continue
            except Exception as error:
                logger.warning("商店监控检查或通知失败（%s）", type(error).__name__)
