"""订阅会话与 KU_ 昵称对照，写到 AstrBot data 目录。"""

from __future__ import annotations

import asyncio
import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .lobby import KU_ID, LobbyPlayer
from .log import logger

PLUGIN_NAME = "astrbot_plugin_dst"
PLUGIN_DIR = Path(__file__).resolve().parent.parent
_KU_LINE = re.compile(rf"^({KU_ID})\s*=\s*(.+?)\s*$")


@dataclass(frozen=True)
class Subscription:
    """一个会话的订阅设置：status=房间上下线，join=玩家进出。"""

    target: str
    status: bool = True
    join: bool = True

    def wants(self, kind: str) -> bool:
        if kind == "status":
            return self.status
        if kind == "join":
            return self.join
        return True


def _to_bool(value: Any, default: bool = True) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        text = value.strip().lower()
        if text in {"true", "1", "yes", "on"}:
            return True
        if text in {"false", "0", "no", "off"}:
            return False
    return default


def canonical_umo(umo: str) -> str:
    """群推送统一成「平台:GroupMessage:群号」。"""
    text = (umo or "").strip()
    parts = text.split(":", 2)
    if len(parts) != 3:
        return text
    platform, message_type, session_id = parts
    if message_type == "GroupMessage" and "_" in session_id:
        session_id = session_id.rsplit("_", 1)[-1]
    if not platform or not message_type or not session_id:
        return text
    return f"{platform}:{message_type}:{session_id}"


def _data_dir() -> Path:
    try:
        from astrbot.api.star import StarTools

        return Path(StarTools.get_data_dir(PLUGIN_NAME))
    except Exception:
        fallback = Path(__file__).resolve().parent.parent / "runtime_data"
        fallback.mkdir(parents=True, exist_ok=True)
        logger.warning(f"无法使用 StarTools 数据目录，回退到 {fallback}")
        return fallback


class PluginStore:
    def __init__(self) -> None:
        self._dir = _data_dir()
        self._subs_path = self._dir / "subscriptions.json"
        self._lock = asyncio.Lock()
        self.subscriptions: list[Subscription] = []
        self.config_synced = False
        self._load_subscriptions()
        self.ku_by_name: dict[str, str] = {}
        self._load_ku_maps()

    def _load_subscriptions(self) -> None:
        raw_subs = self._load_json(self._subs_path, {"sessions": []})
        self.config_synced = (
            _to_bool(raw_subs.get("config_synced"), False)
            if isinstance(raw_subs, dict)
            else False
        )
        sessions = raw_subs.get("sessions", []) if isinstance(raw_subs, dict) else []
        legacy = False
        loaded: list[Subscription] = []
        for item in sessions:
            if isinstance(item, str) and item:
                legacy = True
                loaded.append(Subscription(canonical_umo(item)))
            elif isinstance(item, dict):
                target = str(
                    item.get("target") or item.get("umo") or item.get("session") or ""
                ).strip()
                if not target:
                    continue
                loaded.append(
                    Subscription(
                        target=canonical_umo(target),
                        status=_to_bool(item.get("status"), True),
                        join=_to_bool(item.get("join"), True),
                    )
                )
        self.subscriptions = loaded
        self._migrate_subscriptions(force_write=legacy)

    def _load_json(self, path: Path, default: Any) -> Any:
        if not path.exists():
            return default
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            logger.warning(f"读取 {path} 失败，将使用默认值：{exc}")
            return default

    async def _write_json(self, path: Path, data: Any) -> None:
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_text(
            json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        tmp.replace(path)

    def _load_ku_maps(self) -> None:
        for path in (
            PLUGIN_DIR / "data" / "player.txt",
            self._dir / "player.txt",
        ):
            if not path.is_file():
                continue
            try:
                text = path.read_text(encoding="utf-8-sig")
            except OSError as exc:
                logger.warning(f"读取 {path} 失败：{exc}")
                continue
            loaded: list[tuple[str, str]] = []
            for raw in text.splitlines():
                match = _KU_LINE.match(raw.strip())
                if match:
                    name = match.group(2).strip()
                    if name:
                        loaded.append((name, match.group(1)))
            if not loaded:
                continue
            by_ku = {ku: name for name, ku in loaded}
            for old_name, old_ku in list(self.ku_by_name.items()):
                if old_ku in by_ku and old_name != by_ku[old_ku]:
                    self.ku_by_name.pop(old_name, None)
            for ku, name in by_ku.items():
                self._drop_ku_names(ku, keep=name)
                self.ku_by_name[name] = ku
            logger.info(f"已从 {path.name} 载入 {len(by_ku)} 条 KU_ 对照")

    def _write_player_txt(self) -> None:
        path = self._dir / "player.txt"
        ordered: list[str] = []
        if path.is_file():
            try:
                for raw in path.read_text(encoding="utf-8-sig").splitlines():
                    match = _KU_LINE.match(raw.strip())
                    if match:
                        ordered.append(match.group(2).strip())
            except OSError as exc:
                logger.warning(f"读取 {path} 失败：{exc}")
        by_ku: dict[str, str] = {}
        for name in [*ordered, *self.ku_by_name]:
            ku = self.ku_by_name.get(name)
            if name and ku:
                by_ku[ku] = name
        path.write_text(
            "\n".join(f"{ku}={name}" for ku, name in by_ku.items())
            + ("\n" if by_ku else ""),
            encoding="utf-8",
        )
        self.ku_by_name = {name: ku for ku, name in by_ku.items()}

    def _drop_ku_names(self, ku: str, keep: str) -> None:
        for name in [
            name
            for name, mapped in self.ku_by_name.items()
            if mapped == ku and name != keep
        ]:
            self.ku_by_name.pop(name, None)

    def _assign_ku(self, name: str, ku: str) -> bool:
        name = (name or "").strip()
        ku = (ku or "").strip()
        if ku.upper().startswith("KU_"):
            ku = "KU_" + ku[3:]
        if not name or not ku.startswith("KU_"):
            return False
        if self.ku_by_name.get(name) == ku and not any(
            old_name != name and mapped == ku
            for old_name, mapped in self.ku_by_name.items()
        ):
            return False
        self._drop_ku_names(ku, keep=name)
        self.ku_by_name[name] = ku
        return True

    def lookup_ku(self, name: str) -> str:
        key = (name or "").strip()
        if not key:
            return ""
        if key in self.ku_by_name:
            return self.ku_by_name[key]
        lowered = key.lower()
        for mapped_name, ku in self.ku_by_name.items():
            if mapped_name.lower() == lowered:
                return ku
        return ""

    def enrich_players(self, players: list[LobbyPlayer]) -> list[LobbyPlayer]:
        changed = False
        for player in players:
            if player.userid and player.userid.startswith("KU_"):
                changed = self._assign_ku(player.name, player.userid) or changed
                continue
            ku = self.lookup_ku(player.name)
            if ku:
                player.userid = ku
        if changed:
            self._write_player_txt()
        return players

    def adopt_rename(self, player: LobbyPlayer) -> str:
        """同一 KU_ 换了昵称时更新对照，并返回旧昵称。"""
        ku = str(player.userid or "").strip()
        new = (player.name or "").strip()
        if not ku.startswith("KU_") or not new:
            return ""
        old = next(
            (
                name
                for name, mapped in self.ku_by_name.items()
                if mapped == ku and name != new
            ),
            "",
        )
        if not old:
            return ""
        if self._assign_ku(new, ku):
            self._write_player_txt()
        return old

    def _serialize_subscriptions(self) -> list[dict[str, Any]]:
        return [
            {"target": sub.target, "status": sub.status, "join": sub.join}
            for sub in self.subscriptions
        ]

    def _subscriptions_payload(self) -> dict[str, Any]:
        return {
            "sessions": self._serialize_subscriptions(),
            "config_synced": getattr(self, "config_synced", False),
        }

    def _migrate_subscriptions(self, force_write: bool = False) -> None:
        folded: list[Subscription] = []
        index: dict[str, Subscription] = {}
        changed = force_write
        for sub in self.subscriptions:
            canon = canonical_umo(sub.target)
            if canon != sub.target:
                changed = True
            if not canon:
                changed = True
                continue
            if canon in index:
                changed = True
                old = index[canon]
                merged = Subscription(
                    canon,
                    status=old.status or sub.status,
                    join=old.join or sub.join,
                )
                index[canon] = merged
                folded[folded.index(old)] = merged
                continue
            item = Subscription(canon, status=sub.status, join=sub.join)
            index[canon] = item
            folded.append(item)
        self.subscriptions = folded
        if not changed:
            return
        try:
            self._subs_path.write_text(
                json.dumps(
                    self._subscriptions_payload(),
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )
        except OSError as exc:
            logger.warning(f"整理订阅会话失败：{exc}")

    async def replace_subscriptions(
        self, entries: list[Subscription], *, config_synced: bool = True
    ) -> None:
        """用配置里的订阅列表整体替换当前订阅。"""
        cleaned: list[Subscription] = []
        seen: set[str] = set()
        for sub in entries:
            canon = canonical_umo(sub.target)
            if not canon or canon in seen:
                continue
            seen.add(canon)
            cleaned.append(Subscription(canon, status=sub.status, join=sub.join))
        async with self._lock:
            self.subscriptions = cleaned
            self.config_synced = config_synced
            await self._write_json(self._subs_path, self._subscriptions_payload())

    def list_subscription_settings(self) -> list[Subscription]:
        seen: set[str] = set()
        result: list[Subscription] = []
        for sub in self.subscriptions:
            canon = canonical_umo(sub.target)
            if not canon or canon in seen:
                continue
            seen.add(canon)
            result.append(Subscription(canon, status=sub.status, join=sub.join))
        return result

    def list_subscriptions(self) -> list[str]:
        return [sub.target for sub in self.list_subscription_settings()]

    async def bind_subscription(
        self,
        target: str,
        obsolete: str = "",
        *,
        status: bool = True,
        join: bool = True,
    ) -> str:
        """把推送绑到当前群或私聊。返回 added、rebound、updated、already。"""
        target = canonical_umo(target)
        obsolete = (obsolete or "").strip()
        obsolete_canon = canonical_umo(obsolete) if obsolete else ""
        if not target:
            return "already"
        async with self._lock:
            before = [
                (canonical_umo(sub.target), sub.status, sub.join)
                for sub in self.subscriptions
            ]
            before_keys = {item[0] for item in before}
            had_stale = any(
                canon != target
                and obsolete
                and (canon == obsolete_canon or sub.target == obsolete)
                for (canon, _, _), sub in zip(before, self.subscriptions)
            )
            previous: Subscription | None = None
            folded: list[Subscription] = []
            seen: set[str] = set()
            for sub in self.subscriptions:
                canon = canonical_umo(sub.target)
                if canon == target or sub.target == target:
                    if previous is None:
                        previous = sub
                        folded.append(Subscription(target, status=status, join=join))
                    continue
                if obsolete and (
                    sub.target == obsolete or canon == obsolete_canon
                ):
                    continue
                if not canon or canon in seen:
                    continue
                seen.add(canon)
                folded.append(Subscription(canon, status=sub.status, join=sub.join))
            if previous is None:
                folded.append(Subscription(target, status=status, join=join))
            after_keys = {sub.target for sub in folded}
            changed = [
                (sub.target, sub.status, sub.join) for sub in folded
            ] != before
            self.subscriptions = folded
            if changed:
                await self._write_json(
                    self._subs_path,
                    self._subscriptions_payload(),
                )
            if previous is None:
                return "rebound" if had_stale or (before_keys - after_keys) else "added"
            if (previous.status, previous.join) != (status, join):
                return "updated"
            if had_stale or before_keys != after_keys:
                return "rebound"
            return "already"

    async def remove_subscription(self, target: str, obsolete: str = "") -> bool:
        target = canonical_umo(target)
        obsolete = canonical_umo(obsolete) if obsolete else ""
        keys = {item for item in (target, obsolete) if item}
        if not keys:
            return False
        async with self._lock:
            kept = [
                sub
                for sub in self.subscriptions
                if sub.target not in keys and canonical_umo(sub.target) not in keys
            ]
            if len(kept) == len(self.subscriptions):
                return False
            self.subscriptions = kept
            await self._write_json(
                self._subs_path,
                self._subscriptions_payload(),
            )
            return True
