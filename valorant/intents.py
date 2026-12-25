from __future__ import annotations

from dataclasses import dataclass
from time import monotonic
from typing import Literal

from langbot_plugin.api.entities.builtin.platform.message import At, Plain
from langbot_plugin.api.entities.context import EventContext
from langbot_plugin.api.entities.events import (
    GroupMessageReceived,
    GroupNormalMessageReceived,
    PersonNormalMessageReceived,
)

ORIGIN_SECONDS = 35 * 60
MAX_MESSAGE_RUNS = 2048
MAX_ORIGINS = 256
GROUP_CONTEXT_SECONDS = 90
MAX_GROUP_FRAGMENTS = 3
MAX_FRAGMENT_CHARS = 160

Scope = tuple[str | None, str | None]
QueryKey = tuple[Scope, str | int]
GroupKey = tuple[Scope, str, str, str]


@dataclass(frozen=True)
class MessageOrigin:
    context: EventContext
    chat_type: str
    chat_id: str
    sender: str
    mentions: tuple[str, ...]

    @classmethod
    def from_event(
        cls, context: EventContext, event: GroupNormalMessageReceived | PersonNormalMessageReceived
    ) -> MessageOrigin | None:
        if not event.launcher_id or not event.sender_id:
            return None
        # A leading mention in a group message is commonly how the user addresses the bot.
        started = False
        mentions = []
        for part in event.message_chain:
            if isinstance(part, Plain) and part.text.strip():
                started = True
            elif isinstance(part, At) and started:
                mentions.append(str(part.target))
        return cls(context, event.launcher_type, str(event.launcher_id), str(event.sender_id),
                   tuple(dict.fromkeys(mentions)))

    @property
    def query_key(self) -> QueryKey:
        return message_key(self.context)


def message_key(context: EventContext) -> QueryKey:
    return (context.instance_uuid, context.workspace_uuid), context.query_uuid or context.query_id


def group_key(
    context: EventContext, bot_uuid: str, event: GroupMessageReceived | GroupNormalMessageReceived
) -> GroupKey:
    return (context.instance_uuid, context.workspace_uuid), bot_uuid, str(event.launcher_id), str(event.sender_id)


@dataclass(frozen=True)
class ShopIntent:
    command: str
    argument: str
    mentions: tuple[str, ...]


class ShopDeliveryUncertain(Exception):
    """A shop reply was attempted without a confirmed result."""


@dataclass
class MessageRun:
    origin: MessageOrigin
    expires_at: float
    tool_state: Literal["unused", "running", "replied", "failed"] = "unused"
    text_replied: bool = False


class MessageOrigins:
    def __init__(self) -> None:
        self.origins: dict[QueryKey, MessageRun] = {}

    def prune(self, now: float) -> None:
        for key, run in list(self.origins.items()):
            if run.expires_at <= now and run.tool_state != "running":
                del self.origins[key]

    def remember(self, origin: MessageOrigin) -> None:
        now = monotonic()
        self.prune(now)
        if origin.query_key in self.origins:
            return
        if len(self.origins) >= MAX_MESSAGE_RUNS:
            oldest = next((key for key, run in self.origins.items() if run.tool_state != "running"), None)
            if oldest is None:
                return
            del self.origins[oldest]
        self.origins[origin.query_key] = MessageRun(origin, now + ORIGIN_SECONDS)

    def get(self, key: QueryKey) -> MessageRun | None:
        self.prune(monotonic())
        return self.origins.get(key)


@dataclass(frozen=True)
class GroupFragment:
    query_id: int
    expires_at: float
    text: str


class GroupFragments:
    def __init__(self) -> None:
        self.fragments: dict[GroupKey, list[GroupFragment]] = {}
        self.member_names: dict[GroupKey, str] = {}

    def remember_name(self, key: GroupKey, name: str) -> None:
        if not name or name == key[-1]:
            return
        self.member_names.pop(key, None)
        if len(self.member_names) >= MAX_ORIGINS:
            del self.member_names[next(iter(self.member_names))]
        self.member_names[key] = name[:80]

    def remember(self, key: GroupKey, query_id: int, text: str) -> None:
        now = monotonic()
        for group, lines in list(self.fragments.items()):
            fresh = [line for line in lines if line.expires_at > now]
            if fresh:
                self.fragments[group] = fresh
            else:
                del self.fragments[group]
        if key not in self.fragments and len(self.fragments) >= MAX_ORIGINS:
            del self.fragments[next(iter(self.fragments))]
        lines = self.fragments.pop(key, [])
        if not any(line.query_id == query_id for line in lines):
            lines.append(GroupFragment(query_id, now + GROUP_CONTEXT_SECONDS, text[:MAX_FRAGMENT_CHARS]))
        self.fragments[key] = sorted(lines, key=lambda line: line.query_id)[-MAX_GROUP_FRAGMENTS:]

    def drain(self, key: GroupKey, query_id: int) -> list[str]:
        now = monotonic()
        lines = [line for line in self.fragments.pop(key, []) if line.expires_at > now]
        remaining = [line for line in lines if line.query_id > query_id]
        if remaining:
            self.fragments[key] = remaining
        return [line.text for line in lines if line.query_id < query_id]
