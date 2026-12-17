"""把插件配置整理成要监测的房间。"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Iterable

MATCH_MODES = ("name", "ip", "mixed")
RuleKey = tuple[str, str, int, str, str, str]


def match_mode(value: Any) -> str:
    mode = str(value or "").strip().lower()
    return mode if mode in MATCH_MODES else "name"


@dataclass(frozen=True)
class Target:
    name: str
    ip: str
    port: int
    token: str
    region: str
    platform: str
    mode: str
    key: RuleKey
    label: str


class TargetError(ValueError):
    """无法从配置或命令参数确定房间。"""


def _text(value: Any) -> str:
    return str(value or "").strip()


def _port(value: Any) -> int:
    try:
        port = int(value or 0)
    except (TypeError, ValueError):
        return 0
    return port if 0 <= port <= 65535 else 0


def _usable(target: Target) -> bool:
    if target.mode == "name":
        return bool(target.name)
    if target.mode == "ip":
        return bool(target.ip)
    return bool(target.name and target.ip)


def _spec(
    config: dict[str, Any], item: dict[str, Any], mode: str
) -> Target | None:
    name = _text(item.get("name"))
    ip = _text(item.get("ip"))
    if not name and not ip:
        return None
    port = _port(item.get("port"))
    region = _text(item.get("region")) or _text(config.get("region")) or "ap-east-1"
    platform = _text(item.get("platform")) or _text(config.get("platform")) or "Steam"
    return Target(
        name=name,
        ip=ip,
        port=port,
        token=_text(item.get("token")),
        region=region,
        platform=platform,
        mode=mode,
        key=(
            name.casefold(),
            ip,
            port,
            mode,
            region.casefold(),
            platform.casefold(),
        ),
        label="",
    )


def _with_label(target: Target, label: str) -> Target:
    return Target(
        name=target.name,
        ip=target.ip,
        port=target.port,
        token=target.token,
        region=target.region,
        platform=target.platform,
        mode=target.mode,
        key=target.key,
        label=label,
    )


def _base_label(target: Target) -> str:
    if target.mode != "ip" and target.name:
        return target.name
    if target.ip and target.port:
        return f"{target.ip}:{target.port}"
    return target.ip or target.name


def _label_targets(targets: list[Target]) -> list[Target]:
    counts: dict[str, int] = {}
    for target in targets:
        base = _base_label(target)
        counts[base.casefold()] = counts.get(base.casefold(), 0) + 1
    labeled: list[Target] = []
    for target in targets:
        base = _base_label(target)
        if counts[base.casefold()] == 1:
            labeled.append(_with_label(target, base))
            continue
        if target.ip and target.port:
            where = f"{target.ip}:{target.port}"
        elif target.port:
            where = str(target.port)
        elif target.ip:
            where = target.ip
        else:
            where = "未填地址"
        labeled.append(_with_label(target, f"{base}（{where}）"))
    return labeled


def parse_targets(config: dict[str, Any]) -> list[Target]:
    """现有单房间字段是第一个目标，extra_servers 里的每一项各是一个目标。"""
    mode = match_mode(config.get("match_mode"))
    primary = _spec(
        config,
        {
            "name": config.get("server_name"),
            "ip": config.get("server_ip"),
            "port": config.get("server_port"),
            "token": config.get("klei_token"),
        },
        mode,
    )
    items: list[dict[str, Any]] = []
    if primary is not None:
        items.append(
            {
                "name": primary.name,
                "ip": primary.ip,
                "port": primary.port,
                "token": primary.token,
                "region": primary.region,
                "platform": primary.platform,
            }
        )
    extra = config.get("extra_servers") or []
    if isinstance(extra, list):
        for item in extra:
            if isinstance(item, dict):
                items.append(item)

    targets: list[Target] = []
    seen: set[RuleKey] = set()
    for item in items:
        target = _spec(config, item, mode)
        if target is None or not _usable(target) or target.key in seen:
            continue
        seen.add(target.key)
        targets.append(target)
    return _label_targets(targets)


def select_targets(targets: Iterable[Any], query: str) -> list[Any]:
    """不填就看全部；填序号、房间名或地址只看一个。"""
    ordered = list(targets)
    text = _text(query)
    if not text:
        return ordered
    listed = text[1:] if text.startswith("#") else text
    if listed.isdigit():
        index = int(listed)
        if 1 <= index <= len(ordered):
            return [ordered[index - 1]]
        raise TargetError(f"没有第 {index} 个房间，当前共有 {len(ordered)} 个。")

    wanted = text.casefold()
    exact = [
        target
        for target in ordered
        if wanted in {target.label.casefold(), target.name.casefold(), target.ip.casefold()}
    ]
    if len(exact) == 1:
        return exact
    matches = [
        target
        for target in ordered
        if wanted in target.label.casefold()
        or wanted in target.name.casefold()
        or wanted in target.ip.casefold()
    ]
    if len(matches) == 1:
        return matches
    if matches:
        labels = "、".join(target.label for target in matches)
        raise TargetError(f"「{text}」匹配到多个房间：{labels}。请用序号指定。")
    raise TargetError(f"没有找到房间「{text}」。不带参数可查看全部房间。")
