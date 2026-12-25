"""Match history integration adapted from astrbot_plugin_valorant_analysis (MIT)."""

from __future__ import annotations

import asyncio
import logging
import math
import re
import time
from collections import defaultdict
from dataclasses import dataclass, field
from statistics import mean

import aiohttp
from pydantic import BaseModel

from .client import Credentials, LoginExpired, ShopError, account_cookie, app_post, client

logger = logging.getLogger(__name__)
ROLE = "/go/account/get_main_role_raw"
MATCH_LIST = "/go/agame/career/record/list"
SCOREBOARD = "/go/agame/career/record/scoreboard"
ZONE = "?source_game_zone=agame&game_zone=agame"
DEFAULT_MATCHES = 25
MAX_MATCHES = 50


class Profile(BaseModel):
    name: str = ""
    tier: str = ""
    level: str = ""
    summary: str = ""


@dataclass
class Performance:
    kda: tuple[int, int, int] | None = None
    acs: float | None = None
    headshot: float | None = None
    damage: float | None = None
    adr: float | None = None
    first_kills: float | None = None
    first_deaths: float | None = None
    agent: str = ""


@dataclass
class Match:
    battle_id: str
    match_id: str
    map_name: str
    mode: str
    result: str
    performance: Performance
    friends: dict[str, tuple[str, Performance]] = field(default_factory=dict)


def label(value: object) -> str:
    return " ".join(str(value or "").split())[:80]


def number(value: object, *, percent: bool = False) -> float | None:
    try:
        parsed = float(str(value).strip().removesuffix("%"))
    except ValueError:
        return None
    return parsed if math.isfinite(parsed) and parsed >= 0 and (not percent or parsed <= 100) else None


def performance(data: dict) -> Performance:
    agent = data.get("used_agent")
    headshot = number(data.get("head_shots_rate", data.get("headshot_rate")), percent=True)
    if headshot is None:
        head, body, leg = (number(data.get(f"total_{part}_shots")) for part in ("head", "body", "leg"))
        if head is not None and body is not None and leg is not None and head + body + leg:
            headshot = round(head / (head + body + leg) * 100, 1)
    result = Performance(
        agent=label(data.get("hero_name") or (agent.get("name") if isinstance(agent, dict) else "")),
        acs=number(data.get("score_avg")),
        headshot=headshot,
        damage=number(data.get("damage")),
        adr=number(data.get("adr")),
        first_kills=number(data.get("first_kill_count", data.get("first_bloods"))),
        first_deaths=number(data.get("first_death_count", data.get("first_deaths"))),
    )
    if match := re.fullmatch(r"\s*(\d{1,5})\s*/\s*(\d{1,5})\s*/\s*(\d{1,5})\s*", str(data.get("kda"))):
        result.kda = tuple(map(int, match.groups()))
    else:
        kills, deaths, assists = (number(data.get(key)) for key in ("kill", "death", "assist"))
        if kills is not None and deaths is not None and assists is not None:
            result.kda = int(kills), int(deaths), int(assists)
    return result


def parse_match(raw: dict) -> Match:
    mode = label(raw.get("game_mode") or raw.get("game_enum"))
    result = str(raw.get("result_title") or "").lower()
    outcomes = {
        "获胜": "胜", "胜利": "胜", "胜": "胜", "win": "胜", "victory": "胜",
        "失败": "负", "负": "负", "loss": "负", "lose": "负", "defeat": "负",
        "平局": "平", "平": "平", "draw": "平", "tie": "平",
    }
    outcome = outcomes.get(result, "未知")
    if outcome == "未知":
        won = number(raw.get("round_won"))
        lost = number(raw.get("round_fail"))
        if won is not None and lost is not None and (won or lost):
            outcome = "平" if won == lost else ("胜" if won > lost else "负")
    used_map = raw.get("used_map")
    map_name = (used_map.get("name") if isinstance(used_map, dict) else "") or raw.get("map_name")
    if not map_name:
        content = str(raw.get("content") or "")
        map_name = content.rpartition("|")[2] if "|" in content else ""
    return Match(
        str(raw.get("battle_id") or ""), str(raw.get("match_id") or ""),
        label(map_name), mode, outcome, performance(raw),
    )


async def career_post(
    session: aiohttp.ClientSession, auth: Credentials, path: str, body: dict
) -> dict:
    result = await app_post(
        session, path, {**body, "_t": int(time.time())},
        cookie=account_cookie(auth, include_access_token=path != ROLE),
    )
    code = str(result.get("result"))
    message = str(result.get("errMsg") or result.get("msg") or "").lower()
    if code in {"1001", "1003", "999999"} or "ticket" in message:
        raise LoginExpired("掌瓦登录已失效，请私聊机器人重新扫码绑定。")
    if code != "0" or not isinstance(result.get("data"), dict):
        raise ShopError("掌瓦暂时无法返回战绩数据，请稍后重试。")
    return result["data"]


async def recent_matches(
    session: aiohttp.ClientSession, auth: Credentials, role_id: str, scene: str, count: int
) -> list[Match]:
    matches: list[Match] = []
    seen: set[str] = set()
    cursors: set[str] = set()
    baton = ""
    for page in range(1, 11):
        body = {"game_role_id": role_id, "scene": scene, "page_no": page, "page_size": 10}
        if baton:
            body["baton"] = baton
        data = await career_post(session, auth, MATCH_LIST + ZONE, body)
        records = data.get("battle_list") or data.get("list") or []
        if not records:
            break
        for record in records:
            if not isinstance(record, dict):
                continue
            mode = label(record.get("game_enum")).lower()
            mode_label = label(record.get("game_mode"))
            if mode not in {"competitive", "unrated"} and mode_label not in {
                "竞技模式", "匹配模式", "竞技", "匹配", "一般模式", "非排位",
            }:
                continue
            match = parse_match(record)
            match_key = match.battle_id or match.match_id
            if match_key and match_key in seen:
                continue
            if match_key:
                seen.add(match_key)
            matches.append(match)
            if len(matches) >= count:
                return matches
        baton = str(data.get("next_baton") or "")
        if not baton or baton in cursors:
            break
        cursors.add(baton)
    return matches


def add_scoreboard(match: Match, players: list[dict], role_id: str) -> bool:
    me = next((p for p in players if p.get("role_id") == role_id), None)
    if me is None:
        me = next((p for p in players if str(p.get("is_me")) == "1"), None)
    if me is None:
        return False
    detail = performance(me)
    for key in ("kda", "acs", "headshot", "damage", "adr", "first_kills", "first_deaths", "agent"):
        value = getattr(detail, key)
        if value is not None and value != "":
            setattr(match.performance, key, value)
    team = me.get("team")
    if team:
        for player in players:
            if player is me or player.get("team") != team or str(player.get("is_friend")) != "1":
                continue
            name = label(player.get("user_name"))
            identity = str(player.get("role_id") or name)
            if identity and name:
                match.friends[identity] = (name, performance(player))
    return True


async def load_career(
    auth: Credentials, count: int, *, details: bool = True
) -> tuple[Profile, list[Match], int]:
    async with client(timeout=7) as session:
        async with asyncio.timeout(45):
            raw = await career_post(session, auth, ROLE, {})
            roles = raw.get("list") or []
            if not roles or not isinstance(roles[0], dict):
                raise ShopError("掌瓦未返回国服角色，请确认扫码账号已绑定游戏角色。")
            role = roles[0]
            profile = Profile(name=label(role.get("role_name")), tier=label(role.get("tier_text")),
                              level=label(role.get("role_level")))
            role_id = str(role.get("game_role_id") or "")
            scene = str(role.get("scene") or "")
            if not count:
                return profile, [], 0
            if not role_id or not scene:
                raise ShopError("掌瓦未返回战绩查询所需的角色信息，请重新扫码后重试。")
            matches = await recent_matches(session, auth, role_id, scene, count)
        if not details or not matches:
            return profile, matches, 0
        enriched: set[int] = set()
        limit = asyncio.Semaphore(5)

        async def fetch_detail(index: int, match: Match) -> None:
            if not match.battle_id or not match.match_id:
                return
            async with limit:
                try:
                    data = await career_post(session, auth, SCOREBOARD + ZONE, {
                        "battle_id": match.battle_id, "match_id": match.match_id, "scene": scene,
                    })
                    players = [p for p in data.get("scoreboard", []) if isinstance(p, dict)]
                    if add_scoreboard(match, players, role_id):
                        enriched.add(index)
                except (aiohttp.ClientError, TimeoutError, ShopError, TypeError, ValueError, AttributeError):
                    pass

        try:
            async with asyncio.timeout(25):
                await asyncio.gather(*(fetch_detail(index, match) for index, match in enumerate(matches)))
        except TimeoutError:
            logger.info("战绩记分板拉取超时，使用已取得的对局数据。")
    return profile, matches, len(enriched)


def average(values: list[float | None]) -> float | None:
    present = [value for value in values if value is not None]
    return round(mean(present), 1) if present else None


def performance_summary(items: list[Performance]) -> dict:
    kdas = [item.kda for item in items if item.kda is not None]
    ratio = None
    kda = None
    if kdas:
        kills, deaths, assists = (sum(column) for column in zip(*kdas))
        kda = [round(total / len(kdas), 1) for total in (kills, deaths, assists)]
        ratio = round((kills + assists) / deaths, 2) if deaths else None
    return {
        "kda": kda, "ratio": ratio,
        **{key: average([getattr(item, key) for item in items])
           for key in ("acs", "headshot", "damage", "adr", "first_kills", "first_deaths")},
    }


def outcomes(matches: list[Match]) -> dict:
    wins = sum(match.result == "胜" for match in matches)
    losses = sum(match.result == "负" for match in matches)
    draws = sum(match.result == "平" for match in matches)
    known = wins + losses + draws
    return {
        "games": len(matches), "wins": wins, "losses": losses, "draws": draws,
        "unknown": len(matches) - known, "win_rate": round(wins / known * 100, 1) if known else None,
    }


def summarize(matches: list[Match], detail_count: int) -> dict:
    agents: dict[str, list[Match]] = defaultdict(list)
    maps: dict[str, list[Match]] = defaultdict(list)
    friends: dict[str, list[tuple[str, Performance]]] = defaultdict(list)
    for match in matches:
        if match.performance.agent:
            agents[match.performance.agent].append(match)
        if match.map_name:
            maps[match.map_name].append(match)
        for identity, entry in match.friends.items():
            friends[identity].append(entry)
    ranking = []
    for group in friends.values():
        if len(group) < 2:
            continue
        summary = performance_summary([stats for _, stats in group])
        ratio, acs = summary["ratio"], summary["acs"]
        ranking.append({
            "name": group[0][0], "games": len(group), **summary,
            "score": round(ratio * 100 + acs * 0.5, 1) if ratio is not None and acs is not None else None,
        })
    ranking.sort(key=lambda entry: (entry["score"] is not None, entry["score"] or 0, entry["games"]), reverse=True)
    return {
        **outcomes(matches), **performance_summary([match.performance for match in matches]),
        "detail_count": detail_count,
        "agents": {name: {**outcomes(group), **performance_summary([m.performance for m in group])}
                   for name, group in sorted(agents.items(), key=lambda entry: -len(entry[1]))},
        "maps": {name: outcomes(group) for name, group in sorted(maps.items(), key=lambda entry: -len(entry[1]))},
        "friends": ranking[:10],
        "recent": [match.result for match in matches[:10]],
    }
