"""订阅会话与 KU_ 昵称对照，写到 AstrBot data 目录。"""

from __future__ import annotations

import asyncio
import json
import re
from pathlib import Path
from typing import Any

from astrbot.api import logger

from .lobby import KU_ID, LobbyPlayer

PLUGIN_NAME = "astrbot_plugin_dst"
PLUGIN_DIR = Path(__file__).resolve().parent.parent
_KU_LINE = re.compile(rf"^({KU_ID})\s*=\s*(.+?)\s*$")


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
        raw_subs = self._load_json(self._subs_path, {"sessions": []})
        sessions = raw_subs.get("sessions", []) if isinstance(raw_subs, dict) else []
        self.subscriptions: list[str] = [
            str(item) for item in sessions if isinstance(item, str) and item
        ]
        self._migrate_subscriptions()
        self.ku_by_name: dict[str, str] = {}
        self._load_ku_maps()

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

    def _migrate_subscriptions(self) -> None:
        folded: list[str] = []
        seen: set[str] = set()
        changed = False
        for item in self.subscriptions:
            canon = canonical_umo(item)
            if canon != item:
                changed = True
            if not canon or canon in seen:
                changed = True
                continue
            seen.add(canon)
            folded.append(canon)
        if not changed:
            return
        self.subscriptions = folded
        try:
            self._subs_path.write_text(
                json.dumps({"sessions": folded}, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
        except OSError as exc:
            logger.warning(f"整理订阅会话失败：{exc}")

    def list_subscriptions(self) -> list[str]:
        seen: set[str] = set()
        result: list[str] = []
        for item in self.subscriptions:
            canon = canonical_umo(item)
            if not canon or canon in seen:
                continue
            seen.add(canon)
            result.append(canon)
        return result

    async def bind_subscription(self, target: str, obsolete: str = "") -> str:
        """把推送绑到当前群或私聊。返回 added、rebound、already。"""
        target = canonical_umo(target)
        obsolete = (obsolete or "").strip()
        if not target:
            return "already"
        async with self._lock:
            had_stale = any(
                item != target
                and canonical_umo(item) != target
                and (
                    item == obsolete
                    or (
                        obsolete
                        and canonical_umo(item) == canonical_umo(obsolete)
                    )
                )
                for item in self.subscriptions
            )
            before = list(self.subscriptions)
            before_keys = {canonical_umo(item) for item in before}
            folded: list[str] = []
            seen: set[str] = set()
            for item in before:
                canon = canonical_umo(item)
                drop = canon == target or item == target
                if obsolete and (
                    item == obsolete or canon == canonical_umo(obsolete)
                ):
                    drop = True
                if drop or not canon or canon in seen:
                    continue
                seen.add(canon)
                folded.append(canon)
            if target not in seen:
                folded.append(target)
            if folded != before:
                self.subscriptions = folded
                await self._write_json(
                    self._subs_path, {"sessions": self.subscriptions}
                )
            after_keys = set(folded)
            if target not in before_keys:
                return "rebound" if had_stale or (before_keys - after_keys) else "added"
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
                item
                for item in self.subscriptions
                if item not in keys and canonical_umo(item) not in keys
            ]
            if len(kept) == len(self.subscriptions):
                return False
            self.subscriptions = kept
            await self._write_json(
                self._subs_path, {"sessions": self.subscriptions}
            )
            return True
