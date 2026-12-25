from __future__ import annotations

import asyncio
import base64
import json
import logging
import re
from datetime import datetime
from typing import cast
from zoneinfo import ZoneInfo

import aiohttp
from langbot_plugin.api.definition.components.common.event_listener import EventListener
from langbot_plugin.api.entities import events
from langbot_plugin.api.entities.builtin.platform.message import At, Image, MessageChain, Plain, Source
from langbot_plugin.api.entities.context import EventContext
from langbot_plugin.entities.io.errors import ActionCallError, ActionCallTimeoutError, ConnectionClosedError

from valorant.cards import shop_card
from valorant.career import DEFAULT_MATCHES, MAX_MATCHES, load_career, summarize
from valorant.client import LoginExpired, ShopError, client, fetch_shop
from valorant.intents import MessageOrigin, ShopDeliveryUncertain, group_key, message_key
from valorant.login import LOGIN_MODES, QQ_CALLBACK, QR_SECONDS, QQLogin, WeChatLogin
from valorant.plugin import Account, LantzVaShop, account_key, matching_skins, skin_list
from valorant.report import analyze, compact_summary, profile_status, render_report, report_text
from valorant.vision import image_question, inspect_images

logger = logging.getLogger(__name__)
NEED_LOGIN = "请先私聊机器人绑定国服无畏契约账号，可以说「帮我绑定」，也可以发送 /瓦。"
MONITOR_HELP = (
    "/商店监控 添加 皮肤名  添加监控\n"
    "/商店监控 删除 皮肤名  删除监控\n"
    "/商店监控 列表  查看已监控的皮肤\n"
    "/商店监控 查询  查看今天是否有监控皮肤上架\n"
    "/商店监控 开启  私聊开启定时通知\n"
    "/商店监控 关闭  关闭定时通知"
)
SHOP_COMMANDS = {"/瓦", "/瓦绑定", "/每日商店", "/商店监控", "/瓦战绩", "/瓦同步", "/瓦状态", "/瓦帮助"}
CAREER_HELP = (
    "/瓦状态 [@群友]  查看角色和已同步统计\n"
    f"/瓦战绩 [场次] [@群友]  分析近期战绩，默认 {DEFAULT_MATCHES} 场，可填 1–{MAX_MATCHES} 场\n"
    "/瓦同步  私聊同步角色与近 20 场统计\n"
    "/瓦同步 公开、/瓦同步 私密  私聊开启或关闭群友查询状态和战绩"
)
SHOP_HELP = (
    "无畏契约命令\n"
    "/瓦帮助  查看所有命令\n\n"
    "账号绑定（私聊）\n"
    "/瓦 [qq 或 wx]  扫码绑定，省略参数使用默认方式\n"
    "/瓦绑定  同 /瓦，也支持相同参数\n"
    "/瓦 清除  解除绑定并清除监控\n\n"
    "每日商店与监控\n"
    "/每日商店 [@群友]  查看本人或已绑定群友的商店\n"
    "/商店监控  查看监控用法和状态\n"
    f"{MONITOR_HELP}\n\n"
    f"账号状态与战绩\n{CAREER_HELP}\n\n"
    "群聊按机器人触发规则操作。查群友时在命令末尾 @ 一人。"
)
ANALYSIS_TIMEOUT = "模型调用超时。请稍后重试，或选择响应更快的模型。"
ANALYSIS_DISCONNECTED = "LangBot 插件连接已断开。请检查 Plugin Runtime。"


def analysis_call_error(error: ActionCallError) -> str:
    message = error.message.removeprefix("ActionCallError: ")
    if (
        "models.invoke" in (error.data.get("denied_capabilities") or [])
        or message.startswith("Plugin capability has not been granted")
    ):
        return "插件缺少调用模型权限。请在 LangBot 插件权限中授权。"
    if message.startswith("LLM model with llm_model_uuid ") and message.endswith(" not found"):
        return "所选模型在当前工作区不可用。请在插件配置中重新选择战绩分析模型。"
    if message.startswith("ActionCallTimeoutError: "):
        return ANALYSIS_TIMEOUT
    if message.startswith("ConnectionClosedError: "):
        return ANALYSIS_DISCONNECTED
    return "模型调用失败。请在 LangBot 模型设置中测试所选模型，并查看服务日志。"


async def reply(context: EventContext, text: str) -> None:
    await context.reply(MessageChain([Plain(text=text)]))


def image_message(data: bytes) -> Image:
    mime = "image/jpeg" if data.startswith(b"\xff\xd8") else "image/png"
    if data.startswith(b"GIF8"):
        mime = "image/gif"
    elif not data.startswith((b"\xff\xd8", b"\x89PNG\r\n\x1a\n")):
        raise ShopError("图片数据格式异常，请稍后重试。")
    return Image(base64=f"data:{mime};base64,{base64.b64encode(data).decode('ascii')}")


def command_parts(chain: MessageChain) -> tuple[str, str, list[str]]:
    text: list[str] = []
    mentions: list[str] = []
    started = False
    for part in chain:
        if isinstance(part, Plain):
            text.append(part.text)
            started |= bool(part.text.strip())
        elif started and isinstance(part, At):
            mentions.append(str(part.target))
    pieces = "".join(text).strip().split(maxsplit=1)
    if not pieces:
        return "", "", []
    return pieces[0], pieces[1].strip() if len(pieces) > 1 else "", mentions


class ShopListener(EventListener):
    async def initialize(self) -> None:
        await super().initialize()
        self.handler(events.GroupMessageReceived)(self.capture_group_fragment)
        self.handler(events.PersonNormalMessageReceived)(self.handle_message)
        self.handler(events.GroupNormalMessageReceived)(self.handle_message)
        self.handler(events.NormalMessageResponded)(self.limit_reply)

    async def capture_group_fragment(self, context: EventContext) -> None:
        event = context.event
        if not isinstance(event, events.GroupMessageReceived):
            return
        bot_uuid = await self.group_bot_uuid(context)
        if bot_uuid:
            plugin = cast(LantzVaShop, self.plugin)
            key = group_key(context, bot_uuid, event)
            if all(isinstance(part, (Plain, Source)) for part in event.message_chain):
                text = "".join(part.text for part in event.message_chain if isinstance(part, Plain)).strip()
                if text and not text.startswith(("/", "!", "！", "。")):
                    plugin.group_fragments.remember(key, context.query_id, text)

    async def group_bot_uuid(self, context: EventContext) -> str | None:
        try:
            return await context.get_bot_uuid()
        except (ActionCallError, ActionCallTimeoutError, ConnectionClosedError) as error:
            logger.warning("无法读取群聊来源（%s）", type(error).__name__)
            return None

    async def limit_reply(self, context: EventContext) -> None:
        plugin = cast(LantzVaShop, self.plugin)
        run = plugin.message_origins.get(message_key(context))
        if run is None:
            return
        if run.text_replied or run.tool_state in {"running", "replied"}:
            context.prevent_default()
            return
        if not context.event.response_text.strip():
            return
        run.text_replied = True

    async def handle_message(self, context: EventContext) -> None:
        event = context.event
        if not isinstance(event, (events.PersonNormalMessageReceived, events.GroupNormalMessageReceived)):
            return
        plugin = cast(LantzVaShop, self.plugin)
        command, argument, mentions = command_parts(event.message_chain)
        if isinstance(event, events.GroupNormalMessageReceived):
            if not await self.prepare_group_message(context, plugin, event, command in SHOP_COMMANDS):
                return
        if command in SHOP_COMMANDS:
            context.prevent_default()
            try:
                await ShopCommands().run(context, plugin, command, argument, mentions)
            except ShopDeliveryUncertain:
                pass
            return

        images = [part for part in event.message_chain if isinstance(part, Image)]
        question = "".join(part.text for part in event.message_chain if isinstance(part, Plain)).strip()
        if images and image_question(question):
            model = plugin.get_config().get("vision_model")
            if isinstance(model, str) and model.strip():
                context.prevent_default()
                answer = await inspect_images(plugin, model.strip(), images, question)
                event.reply_message_chain = MessageChain([Plain(text=answer)])
                return

        origin = MessageOrigin.from_event(context, event)
        if origin is not None:
            plugin.message_origins.remember(origin)

    async def prepare_group_message(
        self, context: EventContext, plugin: LantzVaShop, event: events.GroupNormalMessageReceived,
        is_command: bool,
    ) -> bool:
        earlier = []
        if plugin.group_fragments.fragments:
            bot_uuid = await self.group_bot_uuid(context)
            if bot_uuid:
                key = group_key(context, bot_uuid, event)
                earlier = plugin.group_fragments.drain(key, context.query_id)
        if is_command or event.user_message_alter is not None:
            return True
        actionable = any(
            not isinstance(part, (At, Source)) and (not isinstance(part, Plain) or part.text.strip())
            for part in event.message_chain
        )
        if earlier and all(isinstance(part, (Plain, At, Source)) for part in event.message_chain):
            event.user_message_alter = json.dumps(
                {"同一人刚发的群消息": earlier, "当前消息": str(event.message_chain) if actionable else ""},
                ensure_ascii=False,
            )
        elif not actionable:
            context.prevent_default()
            return False
        return True


class ShopCommands:
    async def run(
        self, context: EventContext, plugin: LantzVaShop, command: str, argument: str,
        mentions: list[str], bot_uuid: str | None = None, *, show_progress: bool = True,
    ) -> None:
        event = context.event
        assert isinstance(event, (events.PersonNormalMessageReceived, events.GroupNormalMessageReceived))
        is_group = isinstance(event, events.GroupNormalMessageReceived)
        if is_group and command in {"/瓦", "/瓦绑定"}:
            await reply(context, "请私聊机器人使用 /瓦 绑定或清除账号。")
            return
        try:
            if command == "/瓦帮助":
                await reply(context, SHOP_HELP)
                return
            bot_uuid = bot_uuid or await context.get_bot_uuid()
            sender = str(event.sender_id)
            key = account_key(bot_uuid, sender)
            if command in {"/瓦", "/瓦绑定"}:
                await self.bind_account(context, plugin, key, argument)
            elif command == "/每日商店":
                if argument or len(mentions) > 1 or (mentions and not is_group):
                    await reply(context, "用法：/每日商店，或在群里发送 /每日商店 @群成员。")
                    return
                await self.daily_shop(context, plugin, bot_uuid, mentions[0] if mentions else sender)
            elif command == "/商店监控":
                await self.monitor(context, plugin, key, argument, bot_uuid, sender, is_group)
            else:
                await self.career(context, plugin, command, argument, mentions, bot_uuid, key, is_group, show_progress)
        except ShopError as error:
            await reply(context, str(error))
        except (aiohttp.ClientError, TimeoutError, ValueError, TypeError, KeyError, AttributeError,
                ActionCallError, ActionCallTimeoutError, ConnectionClosedError) as error:
            logger.warning("商店命令执行失败（%s）", type(error).__name__)
            await reply(context, "暂时无法完成操作，请稍后重试。")

    async def bind_account(
        self, context: EventContext, plugin: LantzVaShop, key: str, argument: str
    ) -> None:
        if argument in {"清除", "解绑", "clear"}:
            async with plugin.account_lock:
                plugin.pending_logins.pop(key, None)
                account = await plugin.load_account(key)
                if account.credentials or account.watchlist:
                    await plugin.delete_plugin_storage(key)
            await reply(context, "已清除绑定和监控设置。")
            return
        config = plugin.get_config()
        default = LOGIN_MODES.get(str(config.get("default_login_mode", "qq")).strip().lower(), "qq")
        mode = LOGIN_MODES.get(argument.lower()) if argument else default
        if mode is None:
            await reply(context, "用法：/瓦、/瓦 qq、/瓦 wx 或 /瓦 清除。")
            return
        if key in plugin.pending_logins:
            await reply(context, "已有扫码请求，请完成扫码或发送 /瓦 清除。")
            return
        request = object()
        plugin.pending_logins[key] = request
        try:
            async with client() as session:
                if mode == "qq":
                    callback = str(config.get("login_callback_url") or QQ_CALLBACK).strip()
                    poll_callback = str(config.get("login_u1_url") or QQ_CALLBACK).strip()
                    login = QQLogin(session, callback, poll_callback)
                else:
                    login = WeChatLogin(session)
                image = await login.image()
                if plugin.pending_logins.get(key) is not request:
                    return
                label = "QQ" if mode == "qq" else "微信"
                await context.reply(MessageChain([
                    image_message(image),
                    Plain(text=f"请在 {QR_SECONDS} 秒内用{label}扫码并确认。绑定后，同一机器人群里的成员可以通过 @ 查询你的商店，卡片会显示可获取的游戏名。"),
                ]))
                try:
                    credentials = await login.wait()
                except TimeoutError:
                    if plugin.pending_logins.get(key) is request:
                        await reply(context, "扫码等待超时，请发送 /瓦 重新获取二维码。")
                    return
                except ShopError:
                    if plugin.pending_logins.get(key) is request:
                        raise
                    return
            async with plugin.account_lock:
                if plugin.pending_logins.get(key) is not request:
                    return
                account = await plugin.load_account(key)
                if account.credentials and (
                    account.credentials.user_id != credentials.user_id or account.credentials.mode != credentials.mode
                ):
                    account.career_profile = None
                    account.share_career = False
                account.credentials = credentials
                await plugin.save_account(key, account)
            await reply(context, "绑定成功。可以说「看看今天的商店」，或发送 /每日商店。")
        finally:
            if plugin.pending_logins.get(key) is request:
                plugin.pending_logins.pop(key)

    async def daily_shop(self, context: EventContext, plugin: LantzVaShop, bot_uuid: str, target: str) -> None:
        event = context.event
        assert isinstance(event, (events.PersonNormalMessageReceived, events.GroupNormalMessageReceived))
        other = target != str(event.sender_id)
        key = account_key(bot_uuid, target)
        account = await plugin.load_account(key)
        if not account.credentials:
            await reply(context, "被 @ 的用户尚未绑定账号。" if other else NEED_LOGIN)
            return
        try:
            skins = await fetch_shop(account.credentials)
        except LoginExpired:
            if not other:
                raise
            await reply(context, "该用户的登录已失效，请其重新绑定。")
            return
        if not skins:
            await reply(context, "今日商店暂无商品。")
            return
        profile = account.career_profile
        if not profile or not profile.name:
            try:
                profile, _, _ = await load_career(account.credentials, 0)
            except (aiohttp.ClientError, TimeoutError, ShopError, ValueError, TypeError, AttributeError):
                profile = None
        latest = await plugin.load_account(key)
        if latest.credentials != account.credentials:
            raise ShopError("账号绑定已更新，请重新查询。")
        owner = profile.name if profile else ""
        today = datetime.now(ZoneInfo("Asia/Shanghai")).date()
        try:
            response = MessageChain([image_message(await shop_card(skins, today, owner))])
        except (OSError, ValueError, ShopError):
            response = MessageChain([Plain(text=f"{today.isoformat()} 每日商店\n{skin_list(skins)}")])
        try:
            await context.reply(response)
        except (ActionCallError, ActionCallTimeoutError, ConnectionClosedError, TimeoutError) as error:
            # A missing or failed acknowledgement does not prove the platform did not deliver.
            logger.warning("无法确认每日商店回复是否送达（%s）", type(error).__name__)
            raise ShopDeliveryUncertain from error

    async def career(
        self, context: EventContext, plugin: LantzVaShop, command: str, argument: str,
        mentions: list[str], bot_uuid: str, key: str, is_group: bool, show_progress: bool,
    ) -> None:
        if (mentions and (not is_group or len(mentions) != 1 or command == "/瓦同步")
                or command == "/瓦状态" and argument):
            await reply(context, CAREER_HELP)
            return
        if command == "/瓦同步":
            if is_group:
                await reply(context, "请私聊机器人执行 /瓦同步。")
                return
            if argument in {"公开", "私密"}:
                async with plugin.account_lock:
                    account = await plugin.load_account(key)
                    if not account.credentials:
                        raise ShopError(NEED_LOGIN)
                    account.share_career = argument == "公开"
                    await plugin.save_account(key, account)
                await reply(context, "已允许群友查询战绩。" if account.share_career else "已关闭群友查询战绩。")
                return
            if argument:
                await reply(context, CAREER_HELP)
                return
        count = DEFAULT_MATCHES
        if command == "/瓦战绩" and argument:
            if not re.fullmatch(r"[0-9]{1,2}", argument) or not 1 <= int(argument) <= MAX_MATCHES:
                await reply(context, f"用法：/瓦战绩 [1–{MAX_MATCHES}] [@群友]")
                return
            count = int(argument)
        if command == "/瓦同步":
            count = 20
        elif command == "/瓦状态":
            count = 0

        target = account_key(bot_uuid, mentions[0]) if mentions else key
        other = target != key
        account = await plugin.load_account(target)
        if other and not account.share_career:
            await reply(context, "该用户尚未开启群友查询战绩。")
            return
        if not account.credentials:
            await reply(context, NEED_LOGIN)
            return
        if command == "/瓦状态" and account.career_profile:
            await reply(context, profile_status(account.career_profile))
            return
        if target in plugin.pending_analysis:
            await reply(context, "该账号已有战绩查询正在进行，请稍后再试。")
            return
        plugin.pending_analysis.add(target)
        try:
            if command == "/瓦同步" and show_progress:
                await reply(context, f"正在查询近期 {count} 场以内的竞技和匹配记录，请稍候。")
            try:
                profile, matches, detail_count = await load_career(
                    account.credentials, count, details=command == "/瓦战绩"
                )
            except LoginExpired:
                if other:
                    raise ShopError("该用户的战绩登录已失效，请其重新绑定。") from None
                raise
            stats = summarize(matches, detail_count)
            async with plugin.account_lock:
                latest = await plugin.load_account(target)
                if latest.credentials != account.credentials or (other and not latest.share_career):
                    raise ShopError("账号绑定或共享状态已更新，请重新查询。")
                if not other and command == "/瓦同步":
                    profile.summary = compact_summary(stats)
                    latest.career_profile = profile
                    await plugin.save_account(target, latest)

            if command != "/瓦战绩":
                await reply(context, profile_status(profile, "角色同步完成" if count else ""))
                return
            if not matches:
                await reply(context, "暂无近期竞技或匹配记录。")
                return
            model = plugin.get_config().get("analysis_model")
            analysis = ""
            if isinstance(model, str) and model.strip():
                try:
                    analysis = await analyze(plugin, model.strip(), profile, stats)
                except ActionCallError as error:
                    analysis = analysis_call_error(error)
                except (ActionCallTimeoutError, TimeoutError):
                    analysis = ANALYSIS_TIMEOUT
                except ConnectionClosedError:
                    analysis = ANALYSIS_DISCONNECTED
                except ValueError:
                    analysis = "模型请求或响应格式异常。请查看 LangBot 服务日志。"
                else:
                    if not analysis:
                        analysis = "模型未返回可用的分析正文。请检查所选模型。"
            latest = await plugin.load_account(target)
            if latest.credentials != account.credentials or (other and not latest.share_career):
                raise ShopError("账号绑定或共享状态已更新，请重新查询。")
            try:
                image = image_message(await asyncio.to_thread(render_report, profile, stats, analysis))
                await context.reply(MessageChain([image]))
            except (ActionCallError, OSError, ValueError, ShopError):
                await reply(context, report_text(profile, stats, analysis))
        finally:
            plugin.pending_analysis.discard(target)

    async def monitor(
        self, context: EventContext, plugin: LantzVaShop, key: str, argument: str,
        bot_uuid: str, sender: str, is_group: bool,
    ) -> None:
        parts = argument.split(maxsplit=1)
        action = parts[0] if parts else ""
        item = parts[1] if len(parts) > 1 else ""
        if not action:
            account = await plugin.load_account(key)
            status = "已开启" if account.notify_user else "已关闭"
            await reply(context, f"{MONITOR_HELP}\n当前{status}，每天 {plugin.monitor_time}（{plugin.timezone}）查询。")
            return
        if action in {"列表", "查询"} and not item:
            account = await plugin.load_account(key)
            if action == "列表":
                items = "\n".join(f"• {name}" for name in account.watchlist)
                await reply(context, items or "监控列表为空。")
            elif not account.credentials:
                await reply(context, NEED_LOGIN)
            elif not account.watchlist:
                await reply(context, "监控列表为空。先用 /商店监控 添加 皮肤名 添加一项。")
            else:
                skins = matching_skins(await fetch_shop(account.credentials), account.watchlist)
                await reply(context, f"今日商店监控命中\n{skin_list(skins)}" if skins else "今日没有监控商品上架。")
            return
        if action not in {"添加", "删除", "开启", "关闭"} or (action in {"开启", "关闭"} and item):
            await reply(context, MONITOR_HELP)
            return
        if action == "开启" and (is_group or not plugin.scheduler):
            await reply(context, "请私聊机器人开启商店监控，通知会发到该私聊。" if is_group
                        else "定时监控配置有误，请联系管理员。")
            return
        if action in {"添加", "删除"}:
            item = item.strip().strip("\"'“”").strip()
            if not item or len(item) > 80 or any(char in item for char in "\r\n"):
                await reply(context, "请输入 1 至 80 个字符的皮肤名称。")
                return
        async with plugin.account_lock:
            account = await plugin.load_account(key)
            message = await self.update_monitor(plugin, key, account, action, item, bot_uuid, sender)
        await reply(context, message)

    async def update_monitor(
        self, plugin: LantzVaShop, key: str, account: Account, action: str,
        item: str, bot_uuid: str, sender: str,
    ) -> str:
        if not account.credentials:
            return NEED_LOGIN
        if action == "添加":
            if item in account.watchlist:
                return f"已在监控列表中：{item}"
            if len(account.watchlist) >= 50:
                return "监控列表最多保存 50 项，请先删除一项。"
            account.watchlist.append(item)
            message = f"已添加监控：{item}"
        elif action == "删除":
            if item not in account.watchlist:
                return f"监控列表中没有：{item}"
            account.watchlist.remove(item)
            message = f"已删除监控：{item}"
        elif action == "开启":
            account.notify_bot = bot_uuid
            account.notify_user = sender
            message = f"自动监控已开启，每天 {plugin.monitor_time}（{plugin.timezone}）查询。"
        else:
            account.notify_bot = ""
            account.notify_user = ""
            message = "自动监控已关闭。"
        await plugin.save_account(key, account)
        return message
