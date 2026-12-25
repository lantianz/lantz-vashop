from __future__ import annotations

import logging
from typing import Any, Literal, cast

from langbot_plugin.api.definition.components.tool.tool import Tool
from langbot_plugin.api.entities.builtin.provider.session import Session
from langbot_plugin.entities.io.errors import ActionCallError, ActionCallTimeoutError, ConnectionClosedError
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from components.event_listener.shop import ShopCommands
from valorant.career import MAX_MATCHES
from valorant.intents import MessageOrigin, ShopDeliveryUncertain, ShopIntent
from valorant.plugin import LantzVaShop

logger = logging.getLogger(__name__)
DELIVERED = "插件已向当前会话发送执行结果。本轮无需额外回复。"
UNAVAILABLE = "当前消息无法调用无畏契约工具。若工具已发送执行结果，请直接结束本轮。"

SIMPLE_ACTIONS = {
    "daily_shop": ("/每日商店", ""),
    "account_status": ("/瓦状态", ""),
    "sync_career": ("/瓦同步", ""),
    "share_career": ("/瓦同步", "公开"),
    "hide_career": ("/瓦同步", "私密"),
    "clear_account": ("/瓦", "清除"),
    "monitor_status": ("/商店监控", ""),
    "monitor_list": ("/商店监控", "列表"),
    "monitor_check": ("/商店监控", "查询"),
    "monitor_enable": ("/商店监控", "开启"),
    "monitor_disable": ("/商店监控", "关闭"),
    "help": ("/瓦帮助", ""),
}
PRIVATE_ACTIONS = {"bind_account", "clear_account", "sync_career", "share_career", "hide_career", "monitor_enable"}
MENTION_ACTIONS = {"daily_shop", "account_status", "match_report"}


class Request(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)

    action: str
    login_mode: Literal["qq", "wx"] | None = None
    matches: int | None = Field(default=None, ge=1, le=MAX_MATCHES)
    skin: str | None = Field(default=None, min_length=1, max_length=80, pattern=r"^[^\r\n]+$")
    target: Literal["self", "mentioned"] = "self"

    def intent(self, origin: MessageOrigin) -> ShopIntent:
        is_group = origin.chat_type == "group"
        if is_group and self.action in PRIVATE_ACTIONS:
            raise ValueError("这项操作需要私聊。请在私聊里告诉我你想做什么。")
        if ((self.login_mode is not None and self.action != "bind_account")
                or (self.matches is not None and self.action != "match_report")
                or (self.skin is not None and self.action not in {"monitor_add", "monitor_remove"})):
            raise ValueError("操作的参数与意图不匹配。")
        mentions = ()
        if self.target == "mentioned":
            if self.action not in MENTION_ACTIONS or not is_group or len(origin.mentions) != 1:
                raise ValueError("请在群里重发请求，并在文字后 @ 一位要查询的群友。")
            mentions = origin.mentions

        if self.action in SIMPLE_ACTIONS:
            command, argument = SIMPLE_ACTIONS[self.action]
            return ShopIntent(command, argument, mentions)
        if self.action == "match_report":
            return ShopIntent("/瓦战绩", str(self.matches) if self.matches else "", mentions)
        if self.action == "bind_account":
            return ShopIntent("/瓦", self.login_mode or "", ())
        if self.action in {"monitor_add", "monitor_remove"}:
            skin = (self.skin or "").strip("\"'“”").strip()
            if not skin:
                raise ValueError("请告诉我要监控哪款皮肤。")
            verb = "添加" if self.action == "monitor_add" else "删除"
            return ShopIntent("/商店监控", f"{verb} {skin}", ())
        raise ValueError("这项无畏契约操作暂不可用。")


class ValorantRequest(Tool):
    async def call(
        self, params: dict[str, Any], session: Session, query_id: int, query_uuid: str | None = None
    ) -> str:
        plugin = cast(LantzVaShop, self.plugin)
        key = ((session.instance_uuid, session.workspace_uuid), query_uuid or query_id)
        run = plugin.message_origins.get(key)
        if (run is None or run.text_replied or run.tool_state != "unused"
                or session.host_trigger in {"schedule", "member_schedule"}):
            return UNAVAILABLE
        origin = run.origin
        if (origin.chat_type, origin.chat_id, origin.sender) != (
            session.launcher_type.value, str(session.launcher_id), str(session.sender_id)
        ):
            return UNAVAILABLE

        try:
            intent = Request.model_validate(params).intent(origin)
        except ValidationError:
            return "工具参数无效，请根据用户实际提供的信息重试，缺失的信息请询问用户。"
        except ValueError as error:
            return str(error)

        # Mark the real message before awaiting, so retries cannot run it twice.
        run.tool_state = "running"
        try:
            bot_uuid = await origin.context.get_bot_uuid()
            if not bot_uuid or (session.bot_uuid and bot_uuid != session.bot_uuid):
                return UNAVAILABLE
            await ShopCommands().run(
                origin.context, plugin, intent.command, intent.argument, list(intent.mentions), bot_uuid,
                show_progress=False,
            )
            run.tool_state = "replied"
            return DELIVERED
        except ShopDeliveryUncertain:
            run.tool_state = "replied"
            return "插件已尝试发送每日商店，平台回执不明确。请直接结束本轮。"
        except (ActionCallError, ActionCallTimeoutError, ConnectionClosedError) as error:
            logger.warning("无畏契约工具调用失败（%s）", type(error).__name__)
            return "暂时无法获取操作结果，请让用户稍后重试。"
        finally:
            if run.tool_state == "running":
                run.tool_state = "failed"
