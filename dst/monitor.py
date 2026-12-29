"""大厅轮询：对比快照，产出进出/上下线文案。"""

from __future__ import annotations

import asyncio
import copy
import re
import time
from dataclasses import dataclass, field
from typing import Any

from .i18n import character_name, season_name, status_mode_intent
from .lobby import (
    LobbyClient,
    LobbyError,
    LobbyPlayer,
    LobbyServer,
    apply_details,
)
from .log import logger
from .store import PluginStore
from .targets import RuleKey, Target, TargetError, parse_targets

RULE_MATCH_CONCURRENCY = 8
ROOM_DETAIL_CONCURRENCY = 8


class PushMessage(str):
    """带分类的推送文本：status=房间上下线/人数，join=玩家进出。"""

    kind: str = "status"

    def __new__(cls, text: str, kind: str = "status") -> "PushMessage":
        obj = super().__new__(cls, text)
        obj.kind = kind
        return obj


@dataclass
class PendingJoin:
    """已出现在大厅、但还没读到角色的玩家。"""

    player: LobbyPlayer
    polls: int = 0


@dataclass
class Snapshot:
    found: bool = False
    missing_streak: int = 0
    server: LobbyServer | None = None
    players: dict[str, LobbyPlayer] = field(default_factory=dict)
    pending: dict[str, PendingJoin] = field(default_factory=dict)
    # 已经推过进入、但这轮名单里没看到的连续次数。闪断一轮先留着。
    absent: dict[str, int] = field(default_factory=dict)
    # 还在等角色、但这轮名单里没看到的连续次数。
    pending_absent: dict[str, int] = field(default_factory=dict)
    connected: int = 0


@dataclass
class FetchResult:
    """一次按需查询或轮询取数的结果。"""

    server: LobbyServer | None = None
    error: str = ""
    token_warning: str = ""


LobbyCache = dict[tuple[str, str], "list[LobbyServer] | LobbyError"]


# 角色没读到时最多等几轮再推“进入”。45 秒一轮，默认再等两轮。
JOIN_PREFAB_WAIT_POLLS = 3
# 连续几轮没看到才推“离开”。留一轮余量，避免大厅闪断造成离开后又进入。
LEAVE_CONFIRM_POLLS = 2


async def load_server_details(
    server: LobbyServer,
    token: str,
    client: LobbyClient,
    store: PluginStore,
) -> FetchResult:
    """复制大厅条目并读取详情；列表缓存里的原对象保持不变。"""
    server = copy.deepcopy(server)
    token_warning = ""
    room_desc = (
        f"「{server.name or server.addr}」"
        f"（{server.addr}:{server.port}，region={server.region}，"
        f"row_id={server.row_id}）"
    )
    if token and server.row_id:
        started = time.monotonic()
        try:
            details = await client.fetch_details(server.region, server.row_id, token)
            apply_details(server, details)
            store.enrich_players(server.players)
            elapsed = (time.monotonic() - started) * 1000
            logger.debug(
                f"读取房间详情成功：{room_desc}，在线 "
                f"{server.player_count}/{server.max_connections or '?'}，"
                f"耗时 {elapsed:.0f}ms"
            )
        except LobbyError as exc:
            token_warning = str(exc)
            logger.warning(f"读取房间详情失败：{room_desc}：{exc}")
    elif not token:
        token_warning = "未配置 Token，无法显示玩家详情和谁进谁出。"
        logger.debug(f"房间未配置 Token，仅监测人数：{room_desc}")
    else:
        logger.debug(f"房间缺少大厅 row_id，跳过详情：{room_desc}")
    return FetchResult(server=server, token_warning=token_warning)


class ServerMonitor:
    def __init__(self, store: PluginStore, *, ready: bool = False) -> None:
        self.store = store
        self.snapshot = Snapshot()
        # ready=False 时首轮只建立基线，丢弃本轮推送；启动首轮用它避免重启刷屏。
        self._ready = ready
        self.last_error = ""
        self.last_server: LobbyServer | None = None
        self.last_token_warning = ""

    async def update(
        self, server: LobbyServer, config: dict[str, Any], token_warning: str = ""
    ) -> list[PushMessage]:
        self.last_token_warning = token_warning
        self.last_error = ""
        _, _, messages = self._mark_found(
            config, server, roster_ok=server.roster_known
        )
        return self._after_poll(messages)

    async def poll_missing(self, config: dict[str, Any]) -> list[PushMessage]:
        return self._after_poll(self._mark_missing(config))

    def _after_poll(self, messages: list[PushMessage]) -> list[PushMessage]:
        if not self._ready:
            self._ready = True
            if messages:
                logger.debug(f"首轮建立基线，跳过 {len(messages)} 条推送")
            return []
        return messages

    def _mark_missing(self, config: dict[str, Any]) -> list[PushMessage]:
        threshold = max(1, int(config.get("offline_threshold") or 3))
        self.snapshot.missing_streak += 1
        if self.snapshot.missing_streak < threshold:
            logger.debug(
                f"房间本轮未找到（连续 {self.snapshot.missing_streak}/{threshold} 次）："
                f"{self.last_server.name if self.last_server else '未知房间'}"
            )
            return []
        was_found = self.snapshot.found
        self.snapshot.found = False
        self.snapshot.players = {}
        self.snapshot.pending = {}
        self.snapshot.absent = {}
        self.snapshot.pending_absent = {}
        self.snapshot.connected = 0
        if was_found and bool(config.get("notify_online_offline", True)):
            title = (self.last_server.name if self.last_server else "") or "目标房间"
            logger.info(
                f"房间连续 {threshold} 次未在大厅找到，判定下线：「{title}」"
            )
            return [
                PushMessage(
                    f"**[饥荒]** 「{md_escape(title)}」**已下线**（可能关服、重启或未公开）。",
                    "status",
                )
            ]
        return []

    def _mark_found(
        self,
        config: dict[str, Any],
        server: LobbyServer,
        *,
        roster_ok: bool = True,
    ) -> tuple[list[LobbyPlayer], list[LobbyPlayer], list[PushMessage]]:
        messages: list[PushMessage] = []
        prev = self.snapshot
        just_online = not prev.found
        collapsed = _collapse_roster(server.players)
        server.players = collapsed
        incoming = [player for player in collapsed if player.key]
        if roster_ok and not incoming and server.player_count > 0:
            # 详情说有人在线，却没给出名单：按“名单不可用”处理，别把旧名单清空。
            roster_ok = False

        notify_online = bool(config.get("notify_online_offline", True))
        notify_join = bool(config.get("notify_join_leave", True))

        if not roster_ok:
            if just_online and notify_online:
                messages.append(PushMessage(_online_appearance(server), "status"))
            elif not just_online and notify_join and prev.connected != server.player_count:
                hint = ""
                if self.last_token_warning:
                    hint = "；仅人数"
                messages.append(
                    PushMessage(
                        f"**[饥荒]** 在线人数 **{prev.connected} → {server.player_count}**"
                        f"（{server.player_count}/{server.max_connections or '?'}{hint}）",
                        "status",
                    )
                )
            self.last_server = server
            self.snapshot = Snapshot(
                found=True,
                missing_streak=0,
                server=server,
                players=dict(prev.players),
                pending=dict(prev.pending),
                absent=dict(prev.absent),
                pending_absent=dict(prev.pending_absent),
                connected=server.player_count,
            )
            return [], [], messages

        if just_online:
            if notify_online:
                if self._ready:
                    logger.info(
                        f"房间已上线：「{server.name}」"
                        f"（{server.addr}:{server.port}，"
                        f"{server.player_count}/{server.max_connections or '?'}）"
                    )
                else:
                    logger.info(
                        f"首次发现房间，建立基线（不推送上线）：「{server.name}」"
                        f"（{server.addr}:{server.port}，"
                        f"{server.player_count}/{server.max_connections or '?'}）"
                    )
                messages.append(PushMessage(_online_appearance(server), "status"))
            self.last_server = server
            self.snapshot = Snapshot(
                found=True,
                missing_streak=0,
                server=server,
                players={player.key: player for player in incoming},
                connected=server.player_count,
            )
            return [], [], messages

        pool: list[tuple[str, LobbyPlayer, str]] = [
            (key, player, "players") for key, player in prev.players.items()
        ]
        pool.extend(
            (key, item.player, "pending") for key, item in prev.pending.items()
        )
        assignments = _assign_previous(incoming, pool)
        used_player_keys: set[str] = set()
        used_pending_keys: set[str] = set()

        joined: list[LobbyPlayer] = []
        brief: list[LobbyPlayer] = []
        left: list[LobbyPlayer] = []
        next_players: dict[str, LobbyPlayer] = {}
        next_pending: dict[str, PendingJoin] = {}
        next_absent: dict[str, int] = {}
        next_pending_absent: dict[str, int] = {}
        renames: list[tuple[str, str]] = []
        swaps: list[tuple[str, str, str]] = []

        for player in incoming:
            assigned = assignments.get(id(player))
            if assigned is None:
                self._admit_newcomer(player, joined, next_players, next_pending)
                continue
            old_key, previous, kind = assigned
            if kind == "players":
                used_player_keys.add(old_key)
                self._keep_announced(player, previous, next_players, renames, swaps)
            else:
                used_pending_keys.add(old_key)
                waited = prev.pending.get(old_key)
                polls = (waited.polls if waited else 0) + 1
                self._keep_pending(
                    player, polls, joined, next_players, next_pending
                )

        for key, player in prev.players.items():
            if key in used_player_keys or _already_tracked(player, next_players, next_pending):
                continue
            misses = prev.absent.get(key, 0) + 1
            if misses >= LEAVE_CONFIRM_POLLS:
                left.append(player)
            elif key not in next_players:
                next_players[key] = player
                next_absent[key] = misses

        for key, item in prev.pending.items():
            if key in used_pending_keys or _already_tracked(
                item.player, next_players, next_pending
            ):
                continue
            misses = prev.pending_absent.get(key, 0) + 1
            if misses >= LEAVE_CONFIRM_POLLS:
                brief.append(item.player)
            elif key not in next_pending:
                next_pending[key] = item
                next_pending_absent[key] = misses

        if notify_join:
            if joined or left or brief or renames or swaps:
                logger.info(
                    f"房间人员变化：「{server.name}」进入 {len(joined)}，"
                    f"离开 {len(left)}，进入后离开 {len(brief)}，"
                    f"改名 {len(renames)}，换角色 {len(swaps)}"
                )
            lines: list[str] = []
            lines.extend(
                f"**[饥荒]** {md_escape(new)} **已改名**（{md_escape(old)} → {md_escape(new)}）"
                for old, new in renames
            )
            lines.extend(
                f"**[饥荒]** {md_escape(name)} **已更换角色**（{md_escape(old)} → {md_escape(new)}）"
                for name, old, new in swaps
            )
            if lines:
                messages.append(PushMessage("\n".join(lines), "join"))

            if joined or left or brief:
                chunk: list[str] = []
                for player in joined:
                    chunk.append(_join_leave_line(server, player, joined=True))
                for player in left:
                    chunk.append(_join_leave_line(server, player, joined=False))
                for player in brief:
                    chunk.append(_brief_visit_line(server, player))
                if chunk:
                    chunk.extend(_online_digest(server))
                    messages.append(PushMessage("\n".join(chunk), "join"))
            elif not incoming and not next_players and not next_pending:
                old_count = prev.connected
                new_count = server.player_count
                if old_count != new_count:
                    hint = ""
                    if self.last_token_warning:
                        hint = "；仅人数"
                    messages.append(
                        PushMessage(
                            f"**[饥荒]** 在线人数 **{old_count} → {new_count}**"
                            f"（{new_count}/{server.max_connections or '?'}{hint}）",
                            "status",
                        )
                    )

        self.last_server = server
        self.snapshot = Snapshot(
            found=True,
            missing_streak=0,
            server=server,
            players=next_players,
            pending=next_pending,
            absent=next_absent,
            pending_absent=next_pending_absent,
            connected=server.player_count,
        )
        return joined + brief, left + brief, messages

    def _admit_newcomer(
        self,
        player: LobbyPlayer,
        joined: list[LobbyPlayer],
        players: dict[str, LobbyPlayer],
        pending: dict[str, PendingJoin],
    ) -> None:
        if (player.prefab or "").strip():
            joined.append(player)
            players[player.key] = player
            return
        pending[player.key] = PendingJoin(player=player, polls=1)

    def _keep_pending(
        self,
        player: LobbyPlayer,
        polls: int,
        joined: list[LobbyPlayer],
        players: dict[str, LobbyPlayer],
        pending: dict[str, PendingJoin],
    ) -> None:
        if (player.prefab or "").strip() or polls >= JOIN_PREFAB_WAIT_POLLS:
            joined.append(player)
            players[player.key] = player
            return
        pending[player.key] = PendingJoin(player=player, polls=polls)

    def _keep_announced(
        self,
        player: LobbyPlayer,
        previous: LobbyPlayer,
        players: dict[str, LobbyPlayer],
        renames: list[tuple[str, str]],
        swaps: list[tuple[str, str, str]],
    ) -> None:
        if previous.name and player.name and previous.name != player.name:
            old = self.store.adopt_rename(player) or previous.name
            if old and old != player.name:
                renames.append((old, player.name))
        old_prefab = (previous.prefab or "").strip()
        new_prefab = (player.prefab or "").strip()
        if not new_prefab and old_prefab:
            # 过图或慢加载时角色会短暂变空：沿用上一轮已经推送过的角色。
            player.prefab = previous.prefab
            new_prefab = old_prefab
        if old_prefab and new_prefab and old_prefab.lower() != new_prefab.lower():
            swaps.append(
                (
                    player.name,
                    character_name(old_prefab),
                    character_name(new_prefab),
                )
            )
        players[player.key] = player


@dataclass
class ResolvedRoom:
    key: str
    server: LobbyServer
    token: str
    rules: list[Target]
    label: str = ""


@dataclass
class RoomView:
    key: str
    label: str
    server: LobbyServer
    token_warning: str = ""

    @property
    def name(self) -> str:
        return self.server.name

    @property
    def ip(self) -> str:
        return self.server.addr


_TOKEN_HOST = re.compile(r"^pds-g\^([^^]+)\^")


def _host_id(value: str) -> str:
    text = (value or "").strip()
    match = _TOKEN_HOST.match(text)
    return match.group(1) if match else text


def _room_key(server: LobbyServer) -> str:
    """房间以 host + 公网 IP + 端口为身份，重启更换大厅 row_id 时延续监听状态。"""
    host = _host_id(str(server.raw.get("host") or ""))
    if server.addr and server.port:
        endpoint = f"net:{server.addr}:{server.port}"
        return f"host:{host}|{endpoint}" if host else endpoint
    if server.row_id:
        return f"id:{server.row_id}"
    if server.addr or server.port:
        return f"net:{server.addr}:{server.port}"
    return f"name:{(server.name or '').casefold()}"


def _label_rooms(rooms: list[ResolvedRoom]) -> None:
    counts: dict[str, int] = {}
    for room in rooms:
        base = room.server.name or f"{room.server.addr}:{room.server.port}"
        counts[base.casefold()] = counts.get(base.casefold(), 0) + 1
    for room in rooms:
        base = room.server.name or f"{room.server.addr}:{room.server.port}"
        if counts[base.casefold()] == 1:
            room.label = base
        else:
            room.label = f"{base}（{room.server.addr}:{room.server.port}）"


def _missing_targets_message(config: dict[str, Any]) -> str:
    return "请在「服务器列表」中至少添加一项，并填写服务器 IP 和 1～65535 的有效端口。"


class MonitorCoordinator:
    """按全局规则找出所有匹配房间，按 host + 公网 IP + 端口去重后分别监测。"""

    def __init__(self, store: PluginStore) -> None:
        self.store = store
        self.monitors: dict[str, ServerMonitor] = {}
        self.labels: dict[str, str] = {}
        self.rule_rooms: dict[RuleKey, set[str]] = {}
        # 启动后第一次成功查询之前，新建的房间监测器只静默建立基线。
        self._bootstrapped = False

    async def _discover(
        self,
        targets: list[Target],
        client: LobbyClient,
        cache: LobbyCache,
    ) -> tuple[list[ResolvedRoom], dict, set, list[str]]:
        rooms: dict[str, ResolvedRoom] = {}
        rule_matches: dict[RuleKey, set[str]] = {}
        failed: set[RuleKey] = set()
        errors: list[str] = []
        semaphore = asyncio.Semaphore(RULE_MATCH_CONCURRENCY)

        async def match_target(
            target: Target,
        ) -> tuple[Target, list[LobbyServer], str]:
            async with semaphore:
                try:
                    matched, _ = await client.find_all_servers(
                        region=target.region,
                        platform=target.platform,
                        ip=target.ip,
                        port=target.port,
                        cache=cache,
                    )
                except LobbyError as exc:
                    return target, [], str(exc)
            return target, matched, ""

        results = await asyncio.gather(
            *(match_target(target) for target in targets)
        )
        for target, matched, error in results:
            if error:
                failed.add(target.key)
                errors.append(error)
                logger.warning(f"大厅查询失败：{error}")
                continue
            keys: set[str] = set()
            for server in matched:
                key = _room_key(server)
                keys.add(key)
                room = rooms.get(key)
                if room is None:
                    rooms[key] = ResolvedRoom(
                        key=key, server=server, token="", rules=[target]
                    )
                elif target not in room.rules:
                    room.rules.append(target)
            rule_matches[target.key] = keys

        for room in rooms.values():
            host = str(room.server.raw.get("host") or "")
            for target in room.rules:
                if (
                    target.token
                    and host
                    and _host_id(target.token)
                    and _host_id(target.token) == _host_id(host)
                ):
                    room.token = target.token
                    break
            if not room.token:
                for target in room.rules:
                    if target.token and len(rule_matches.get(target.key, ())) == 1:
                        room.token = target.token
                        break

        ordered = list(rooms.values())
        _label_rooms(ordered)
        logger.debug(
            f"大厅发现完成：规则 {len(targets)} 条，匹配房间 {len(ordered)} 个，"
            f"查询失败规则 {len(failed)} 条"
        )
        for room in ordered:
            logger.debug(
                f"匹配房间：{room.label}（{room.server.addr}:{room.server.port}，"
                f"region={room.server.region}，row_id={room.server.row_id}，"
                f"Token={'已配置' if room.token else '未配置'}）"
            )
        return ordered, rule_matches, failed, errors

    async def query(
        self, config: dict[str, Any], client: LobbyClient
    ) -> tuple[list[RoomView], str]:
        started = time.monotonic()
        try:
            targets = parse_targets(config)
        except TargetError as exc:
            logger.warning(f"查询配置有误：{exc}")
            return [], str(exc)
        if not targets:
            logger.warning("查询失败：服务器列表为空")
            return [], _missing_targets_message(config)
        cache: LobbyCache = {}
        rooms, _, _, errors = await self._discover(targets, client, cache)
        semaphore = asyncio.Semaphore(ROOM_DETAIL_CONCURRENCY)

        async def load_view(
            room: ResolvedRoom,
        ) -> tuple[RoomView | None, str]:
            async with semaphore:
                try:
                    result = await load_server_details(
                        room.server, room.token, client, self.store
                    )
                except Exception as exc:
                    logger.exception(f"读取房间「{room.label}」异常：{exc}")
                    return None, str(exc)
            return (
                RoomView(
                    key=room.key,
                    label=room.label,
                    server=result.server or room.server,
                    token_warning=result.token_warning,
                ),
                "",
            )

        results = await asyncio.gather(*(load_view(room) for room in rooms))
        views: list[RoomView] = []
        for view, error in results:
            if error:
                errors.append(error)
                continue
            if view is not None:
                views.append(view)
        if not views:
            message = (
                errors[0]
                if errors
                else "大厅里没找到匹配的房间，请检查 IP、端口、地区和平台。"
            )
            logger.warning(
                f"查询失败：规则 {len(targets)} 条，匹配房间 {len(rooms)} 个，"
                f"耗时 {(time.monotonic() - started) * 1000:.0f}ms：{message}"
            )
            return [], message
        elapsed = (time.monotonic() - started) * 1000
        labels = "、".join(view.label for view in views)
        logger.info(
            f"查询完成：返回 {len(views)} 个房间（{labels}），耗时 {elapsed:.0f}ms"
        )
        for view in views:
            if view.token_warning:
                logger.debug(
                    f"查询房间「{view.label}」提示：{view.token_warning}"
                )
        return views, ""

    async def poll(
        self, config: dict[str, Any], client: LobbyClient
    ) -> list[PushMessage]:
        started = time.monotonic()
        try:
            targets = parse_targets(config)
        except TargetError as exc:
            logger.warning(f"服务器配置有误，已暂停本轮监测：{exc}")
            return []
        if not targets:
            if self.monitors:
                logger.info("服务器列表为空，停止全部房间监测")
            self.rule_rooms.clear()
            self.monitors.clear()
            self.labels.clear()
            return []

        rule_keys = {target.key for target in targets}
        for key in list(self.rule_rooms):
            if key not in rule_keys:
                del self.rule_rooms[key]

        cache: LobbyCache = {}
        discover_started = time.monotonic()
        rooms, rule_matches, failed, _ = await self._discover(
            targets, client, cache
        )
        discover_ms = (time.monotonic() - discover_started) * 1000
        logger.info(
            f"轮询·大厅发现：规则 {len(targets)} 条，匹配房间 {len(rooms)} 个，"
            f"失败规则 {len(failed)} 条，耗时 {discover_ms:.0f}ms"
        )
        for key, room_keys in rule_matches.items():
            self.rule_rooms.setdefault(key, set()).update(room_keys)

        owners: dict[str, set] = {}
        for rule_key, room_keys in self.rule_rooms.items():
            if rule_key not in rule_keys:
                continue
            for room_key in room_keys:
                owners.setdefault(room_key, set()).add(rule_key)

        resolved = {room.key: room for room in rooms}
        many = len(set(owners) | set(resolved)) > 1
        messages: list[PushMessage] = []

        for key in list(self.monitors):
            if key in resolved:
                continue
            rule_owners = owners.get(key, set())
            if not rule_owners:
                label = self.labels.get(key, key)
                logger.info(f"停止监测房间：{label}（不再匹配任何规则）")
                del self.monitors[key]
                self.labels.pop(key, None)
                continue
            if rule_owners & failed:
                continue
            monitor = self.monitors[key]
            try:
                texts = await monitor.poll_missing(config)
            except Exception as exc:
                logger.exception(f"更新房间离开状态异常：{exc}")
                continue
            label = self.labels.get(key, key)
            if many:
                texts = [_tag_push(text, label) for text in texts]
            messages.extend(texts)

        semaphore = asyncio.Semaphore(ROOM_DETAIL_CONCURRENCY)

        async def update_room(room: ResolvedRoom) -> tuple[list[PushMessage], str]:
            monitor = self.monitors.get(room.key)
            if monitor is None:
                monitor = ServerMonitor(self.store, ready=self._bootstrapped)
                self.monitors[room.key] = monitor
                logger.info(
                    f"开始监测房间：{room.label}"
                    f"（{room.server.addr}:{room.server.port}，"
                    f"region={room.server.region}，"
                    f"Token={'已配置' if room.token else '未配置'}）"
                )
            self.labels[room.key] = room.label
            async with semaphore:
                try:
                    result = await load_server_details(
                        room.server, room.token, client, self.store
                    )
                    texts = await monitor.update(
                        result.server or room.server,
                        config,
                        token_warning=result.token_warning,
                    )
                except Exception as exc:
                    logger.exception(f"更新房间「{room.label}」异常：{exc}")
                    return [], str(exc)
            return texts, ""

        detail_started = time.monotonic()
        results = await asyncio.gather(*(update_room(room) for room in rooms))
        detail_ms = (time.monotonic() - detail_started) * 1000
        detail_failed = 0
        for room, (texts, error) in zip(rooms, results):
            if error:
                detail_failed += 1
                continue
            if many:
                texts = [_tag_push(text, room.label) for text in texts]
            messages.extend(texts)
        elapsed = (time.monotonic() - started) * 1000
        logger.info(
            f"轮询完成：匹配房间 {len(rooms)} 个，失败规则 {len(failed)} 条，"
            f"详情失败 {detail_failed} 个，生成推送 {len(messages)} 条，"
            f"耗时 {elapsed:.0f}ms"
            f"（大厅发现 {discover_ms:.0f}ms，房间详情 {detail_ms:.0f}ms）"
        )
        if len(failed) < len(targets):
            # 启动首轮只要不是全部规则失败，就算完成基线；之后新上线的房间要推送。
            self._bootstrapped = True
        return messages


def _tag_push(text: PushMessage, label: str) -> PushMessage:
    return PushMessage(
        tag_message(str(text), label), getattr(text, "kind", "status")
    )


def tag_message(text: str, label: str) -> str:
    escaped_label = md_escape(label)
    prefix = f"**[饥荒·{escaped_label}]**"
    tagged = text.replace("**[饥荒]**", prefix)
    if not tagged.startswith(prefix):
        return tagged

    # 多房间消息已带来源标签，去掉开头重复的「房间名」。
    rest = tagged[len(prefix) :]
    quoted = re.match(r"\s*「([^」]+)」", rest)
    if quoted:
        name = quoted.group(1)
        if escaped_label == name or escaped_label.startswith(name + "（"):
            rest = rest[quoted.end() :].lstrip()
            return f"{prefix}\n· {rest}" if rest else prefix

    roster_push = _format_roster_push(text)
    if roster_push is not None:
        return f"{prefix}\n{roster_push}"
    return tagged


def _format_roster_push(text: str) -> str | None:
    """把多房间玩家进出消息整理为逐行引用和 · 名单。"""
    marker = "**[饥荒]**"
    lines = [line.strip() for line in text.strip().splitlines()]
    if not lines:
        return None
    action_pattern = re.compile(
        r"^(.+?)\s+\*\*(进入服务器|离开服务器|进入后离开)\*\*$"
    )
    actions: list[str] = []
    index = 0
    while index < len(lines):
        line = lines[index]
        if line.startswith(marker):
            line = line[len(marker) :].strip()
        match = action_pattern.match(line)
        if not match:
            break
        actions.append(f"{match.group(1)} {match.group(2)}")
        index += 1
    if not actions:
        return None

    while index < len(lines) and not lines[index]:
        index += 1
    if index >= len(lines) or not lines[index].startswith("当前在线"):
        return None
    index += 1

    roster: list[str] = []
    for line in lines[index:]:
        item = re.sub(r"^\d+\.\s*", "", line)
        if item:
            roster.append(item)

    output: list[str] = []
    for action in actions:
        # 引用行开头的 +/- 会被 Markdown 当成列表标记，转义后按普通符号显示。
        if action.startswith(("+ ", "- ")):
            action = "\\" + action
        output.append(f"> {action}")
    output.extend(f"· {player}" for player in roster)
    return "\n".join(output)


def _already_tracked(
    player: LobbyPlayer,
    players: dict[str, LobbyPlayer],
    pending: dict[str, PendingJoin],
) -> bool:
    others = list(players.values()) + [item.player for item in pending.values()]
    return any(_same_identity(player, other) for other in others)


def _ids_conflict(left: LobbyPlayer, right: LobbyPlayer) -> bool:
    if left.userid and right.userid and left.userid != right.userid:
        return True
    return bool(left.netid and right.netid and left.netid != right.netid)


def _same_identity(left: LobbyPlayer, right: LobbyPlayer) -> bool:
    """KU_、网号或唯一昵称能对上，且账号标识不互相矛盾。"""
    if _ids_conflict(left, right):
        return False
    if left.userid and left.userid == right.userid:
        return True
    if left.netid and left.netid == right.netid:
        return True
    name_left = (left.name or "").strip().lower()
    name_right = (right.name or "").strip().lower()
    return bool(name_left and name_left == name_right)


def _merge_player(dst: LobbyPlayer, src: LobbyPlayer) -> None:
    if not (dst.prefab or "").strip() and (src.prefab or "").strip():
        dst.prefab = src.prefab
    if not dst.userid and src.userid:
        dst.userid = src.userid
    if not dst.netid and src.netid:
        dst.netid = src.netid
    if not (dst.name or "").strip() and (src.name or "").strip():
        dst.name = src.name


def _collapse_roster(players: list[LobbyPlayer]) -> list[LobbyPlayer]:
    """同一轮里同一个人被拆成两条时合成一条，避免紧接着一进一出。"""
    collapsed: list[LobbyPlayer] = []
    for player in players:
        if player.is_placeholder():
            continue
        if not (player.userid or player.netid or (player.name or "").strip()):
            continue
        target = next(
            (other for other in collapsed if _same_identity(player, other)), None
        )
        if target is None:
            collapsed.append(player)
        else:
            _merge_player(target, player)
    return collapsed


def _match_score(player: LobbyPlayer, previous: LobbyPlayer, prev_key: str) -> int:
    if player.userid and previous.userid and player.userid == previous.userid:
        return 30
    if player.userid and previous.userid and player.userid != previous.userid:
        return 0
    if player.netid and previous.netid and player.netid == previous.netid:
        return 20
    if player.netid and previous.netid and player.netid != previous.netid:
        return 0
    if player.key and player.key == prev_key:
        return 15
    name = (player.name or "").strip().lower()
    prev_name = (previous.name or "").strip().lower()
    if name and name == prev_name:
        return 10
    return 0


def _assign_previous(
    incoming: list[LobbyPlayer],
    pool: list[tuple[str, LobbyPlayer, str]],
) -> dict[int, tuple[str, LobbyPlayer, str]]:
    """每个上一轮的人最多对上一个当前玩家，优先 KU_，其次网号，最后才是昵称。"""
    names: dict[str, int] = {}
    for _key, previous, _kind in pool:
        name = (previous.name or "").strip().lower()
        if name:
            names[name] = names.get(name, 0) + 1
    pairs: list[tuple[int, int, int]] = []
    for new_index, player in enumerate(incoming):
        for old_index, (prev_key, previous, _kind) in enumerate(pool):
            score = _match_score(player, previous, prev_key)
            if score == 10 and names.get((player.name or "").strip().lower(), 0) > 1:
                continue
            if score:
                pairs.append((score, new_index, old_index))
    pairs.sort(key=lambda item: (-item[0], item[1], item[2]))
    used_new: set[int] = set()
    used_old: set[int] = set()
    assigned: dict[int, tuple[str, LobbyPlayer, str]] = {}
    for _score, new_index, old_index in pairs:
        if new_index in used_new or old_index in used_old:
            continue
        used_new.add(new_index)
        used_old.add(old_index)
        prev_key, previous, kind = pool[old_index]
        assigned[id(incoming[new_index])] = (prev_key, previous, kind)
    return assigned


def _brief_visit_line(server: LobbyServer, player: LobbyPlayer) -> str:
    return f"**[饥荒]** {_player_identity(player)} **进入后离开**"


def md_escape(text: str) -> str:
    return (
        str(text)
        .replace("\\", "\\\\")
        .replace("`", "\\`")
        .replace("*", "\\*")
    )


def _md_cell(text: str) -> str:
    return md_escape(str(text).replace("|", "｜").replace("\n", " "))


def _player_identity(player: LobbyPlayer, prefab_fallback: str = "") -> str:
    name = md_escape(player.name or "未知")
    character = md_escape(character_name(prefab_fallback or player.prefab))
    ku = player.display_id()
    suffix = f"-{ku}" if ku != "-" else ""
    return f"{name}({character}){suffix}"


def _player_list_lines(players: list[LobbyPlayer]) -> list[str]:
    return [
        f"{index}. {_player_identity(player)}"
        for index, player in enumerate(players, 1)
    ]


def _online_appearance(server: LobbyServer) -> str:
    lines = [
        f"**[饥荒]** 「{md_escape(server.name)}」**已上线**"
        f"（{server.player_count}/{server.max_connections or '?'}）。"
    ]
    if server.addr and server.port:
        lines.extend(
            [
                "```lua",
                f'c_connect("{server.addr}",{server.port})',
                "```",
            ]
        )
    players = server.real_players
    if players:
        lines.append("")
        lines.extend(_player_list_lines(players))
    elif server.player_count > 0:
        lines.append("玩家名单暂不可用")
    return "\n".join(lines)


def _online_digest(server: LobbyServer) -> list[str]:
    players = server.real_players
    if not players:
        if server.player_count > 0:
            return [
                f"当前在线 {server.player_count}/{server.max_connections or '?'}"
                "（名单暂不可用）"
            ]
        return ["当前在线：无人"]
    lines = [f"当前在线 {len(players)}/{server.max_connections or '?'}", ""]
    lines.extend(_player_list_lines(players))
    return lines


def _join_leave_line(
    server: LobbyServer,
    player: LobbyPlayer,
    joined: bool,
    prefab_fallback: str = "",
) -> str:
    sign = "+" if joined else "-"
    action = "进入服务器" if joined else "离开服务器"
    return (
        f"**[饥荒]** {sign} {_player_identity(player, prefab_fallback)} "
        f"**{action}**"
    )


def format_status(
    server: LobbyServer | None,
    *,
    error: str = "",
    token_warning: str = "",
    title: str | None = None,
    index: int | None = None,
) -> str:
    if error and not server:
        return f"**查询失败**\n\n{md_escape(error)}"
    if not server:
        return f"**饥荒状态**\n\n{md_escape(error or '还没有查到服务器。')}"

    shown_mode, shown_intent = status_mode_intent(server.mode, server.intent)
    head = md_escape(shown_mode)
    if shown_intent and shown_intent != "未知":
        head += f"-{md_escape(shown_intent)}"
    head += f"-{md_escape(season_name(server.season))}"
    progress = _status_progress(server)
    if progress:
        head += f"({md_escape(progress)})"
    flags: list[str] = []
    if server.paused:
        flags.append("已暂停")
    if server.has_password:
        flags.append("有密码")
    if server.pvp:
        flags.append("PvP")
    if flags:
        head += " · " + md_escape(" · ".join(flags))

    heading = md_escape(title if title is not None else server.name)
    heading_line = (
        f"{index}. **{heading}**" if index is not None else f"###### {heading}"
    )
    lines = [
        heading_line,
        f"> **[{head}]**",
        f"> **在线玩家( {server.player_count}/{server.max_connections or '?'} )**",
    ]
    players = server.real_players
    if players:
        names = "、".join(md_escape(player.name or "未知玩家") for player in players)
        lines.append(f"> - {names}")
    elif server.player_count > 0:
        lines.append("> - 名单暂不可用")
    else:
        lines.append("> - 无")

    enabled_mods = [mod for mod in server.mods_info if mod.enabled]
    if enabled_mods:
        lines.append(">")
        lines.append(f"> **模组( {len(enabled_mods)} )**")
        mod_names = "、".join(
            md_escape(mod.name or mod.workshop_id or "未知模组")
            for mod in enabled_mods
        )
        lines.append(f"> - {mod_names}")

    if server.addr and server.port:
        direct = f'c_connect("{server.addr}",{server.port})'
        lines.extend(["```lua", direct, "```"])
    elif server.addr or server.port:
        endpoint = f"{server.addr or '?'}:{server.port or '?'}"
        lines.append(f"> 大厅公布地址：`{_md_cell(endpoint)}`")
    if token_warning:
        lines.extend(["", md_escape(token_warning)])
    if error:
        lines.append(md_escape(error))
    return "\n".join(lines)


def _status_progress(server: LobbyServer) -> str:
    parts: list[str] = []
    if server.day is not None:
        parts.append(f"第 {server.day} 天")
    if server.days_left_in_season is not None:
        parts.append(f"本季剩 {server.days_left_in_season} 天")
    return "，".join(parts)
