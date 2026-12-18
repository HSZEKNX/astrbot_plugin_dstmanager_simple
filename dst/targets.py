"""把插件配置整理成要监测的房间。"""

from __future__ import annotations

import ipaddress
from dataclasses import dataclass
from typing import Any, Iterable

MATCH_MODES = ("name", "ip", "mixed")
REGION_OPTIONS = (
    "auto",
    "ap-east-1",
    "ap-southeast-1",
    "us-east-1",
    "eu-central-1",
)
PLATFORM_OPTIONS = ("Steam", "Rail")
INHERIT = "inherit"
RuleKey = tuple[str, str, int, str, str, str, str]


class TargetError(ValueError):
    """无法从配置或命令参数确定房间。"""


def match_mode(value: Any) -> str:
    mode = str(value or "").strip().lower()
    if not mode:
        return "name"
    if mode not in MATCH_MODES:
        raise TargetError("匹配模式只能是：name、ip、mixed。")
    return mode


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


def _text(value: Any) -> str:
    return str(value or "").strip()


def _choice(value: Any, allowed: tuple[str, ...], fallback: str, label: str) -> str:
    text = _text(value)
    if not text or text.lower() == INHERIT:
        return fallback
    lowered = text.casefold()
    for option in allowed:
        if option.casefold() == lowered:
            return option
    choices = "、".join(allowed)
    raise TargetError(f"{label}只能是：{choices}。")


def _port(value: Any, label: str) -> int:
    if value in (None, ""):
        return 0
    if isinstance(value, bool):
        raise TargetError(f"{label}必须是 0～65535 的整数。")
    if isinstance(value, int):
        port = value
    elif isinstance(value, str) and value.strip().isdigit():
        port = int(value.strip())
    else:
        raise TargetError(f"{label}必须是 0～65535 的整数。")
    if not 0 <= port <= 65535:
        raise TargetError(f"{label}必须是 0～65535 的整数。")
    return port


def _ip(value: Any, label: str) -> str:
    text = _text(value)
    try:
        return str(ipaddress.ip_address(text))
    except ValueError as exc:
        raise TargetError(f"{label}格式不正确：`{text}`。") from exc


def _spec(
    item: dict[str, Any],
    mode: str,
    index: int,
    default_region: str,
    default_platform: str,
) -> Target | None:
    label = f"服务器列表第 {index} 项"
    name = _text(item.get("name"))
    ip = _text(item.get("ip"))
    if not name and not ip:
        return None

    port = 0
    if mode == "name":
        if not name:
            raise TargetError(f"{label}：名称模糊查询模式需要填写房间名。")
        ip = ""
    elif mode == "ip":
        if not ip:
            raise TargetError(f"{label}：IP 配置模式需要填写服务器 IP。")
        name = ""
        ip = _ip(ip, f"{label}的 IP")
        port = _port(item.get("port"), f"{label}的端口")
    else:
        if not name or not ip:
            raise TargetError(f"{label}：混合模式需要同时填写房间名和服务器 IP。")
        ip = _ip(ip, f"{label}的 IP")
        port = _port(item.get("port"), f"{label}的端口")

    region = _choice(
        item.get("region"),
        REGION_OPTIONS,
        default_region,
        f"{label}的大厅地区",
    )
    platform = _choice(
        item.get("platform"),
        PLATFORM_OPTIONS,
        default_platform,
        f"{label}的平台",
    )
    token = _text(item.get("token"))
    return Target(
        name=name,
        ip=ip,
        port=port,
        token=token,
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
            token,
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


def _legacy_items(config: dict[str, Any]) -> list[dict[str, Any]]:
    """兼容旧版主房间字段和 extra_servers，升级时不会丢失已有配置。"""
    items: list[dict[str, Any]] = []
    if any(
        _text(config.get(key))
        for key in ("server_name", "server_ip", "klei_token")
    ):
        items.append(
            {
                "name": config.get("server_name"),
                "ip": config.get("server_ip"),
                "port": config.get("server_port"),
                "token": config.get("klei_token"),
            }
        )
    extra = config.get("extra_servers") or []
    if isinstance(extra, list):
        items.extend(item for item in extra if isinstance(item, dict))
    return items


def parse_targets(config: dict[str, Any]) -> list[Target]:
    """读取统一的服务器列表；旧版配置在没有新列表时自动回退。"""
    mode = match_mode(config.get("match_mode"))
    default_region = _choice(
        config.get("region"),
        REGION_OPTIONS,
        "ap-east-1",
        "默认大厅地区",
    )
    default_platform = _choice(
        config.get("platform"),
        PLATFORM_OPTIONS,
        "Steam",
        "默认平台",
    )

    raw = config.get("servers")
    if raw is None:
        items = _legacy_items(config)
    elif not isinstance(raw, list):
        raise TargetError("服务器列表格式不正确，应为列表。")
    elif raw:
        items = raw
    else:
        # AstrBot 为新字段补默认空列表时，仍读取旧版主房间配置。
        items = _legacy_items(config)

    targets: list[Target] = []
    seen: set[RuleKey] = set()
    for index, item in enumerate(items, 1):
        if not isinstance(item, dict):
            raise TargetError(f"服务器列表第 {index} 项格式不正确，应为对象。")
        target = _spec(
            item,
            mode,
            index,
            default_region,
            default_platform,
        )
        if target is None or target.key in seen:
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
        if wanted
        in {
            target.label.casefold(),
            target.name.casefold(),
            target.ip.casefold(),
        }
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
