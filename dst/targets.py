"""把插件配置整理成要监测的房间。"""

from __future__ import annotations

import ipaddress
from dataclasses import dataclass
from typing import Any, Iterable

REGION_OPTIONS = (
    "auto",
    "ap-east-1",
    "ap-southeast-1",
    "us-east-1",
    "eu-central-1",
)
PLATFORM_OPTIONS = ("Steam", "Rail")
INHERIT = "inherit"
RuleKey = tuple[str, int, str, str, str]


class TargetError(ValueError):
    """无法从配置或命令参数确定房间。"""


@dataclass(frozen=True)
class Target:
    ip: str
    port: int
    token: str
    region: str
    platform: str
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
    message = f"{label}必须填写 1～65535 的整数。"
    if value in (None, ""):
        raise TargetError(message)
    if isinstance(value, bool):
        raise TargetError(message)
    if isinstance(value, int):
        port = value
    elif isinstance(value, str) and value.strip().isdigit():
        port = int(value.strip())
    else:
        raise TargetError(message)
    if not 1 <= port <= 65535:
        raise TargetError(message)
    return port


def _ip(value: Any, label: str) -> str:
    text = _text(value)
    try:
        return str(ipaddress.ip_address(text))
    except ValueError as exc:
        raise TargetError(f"{label}格式不正确：`{text}`。") from exc


def _spec(
    item: dict[str, Any],
    index: int,
    default_region: str,
    default_platform: str,
) -> Target | None:
    label = f"服务器列表第 {index} 项"
    ip = _text(item.get("ip"))
    if not any(_text(item.get(key)) for key in ("name", "ip", "port", "token")):
        return None
    if not ip:
        raise TargetError(f"{label}：必须填写服务器 IP。")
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
        ip=ip,
        port=port,
        token=token,
        region=region,
        platform=platform,
        key=(ip, port, region.casefold(), platform.casefold(), token),
        label=f"{ip}:{port}",
    )


def _with_label(target: Target, label: str) -> Target:
    return Target(
        ip=target.ip,
        port=target.port,
        token=target.token,
        region=target.region,
        platform=target.platform,
        key=target.key,
        label=label,
    )


def _label_targets(targets: list[Target]) -> list[Target]:
    counts: dict[str, int] = {}
    for target in targets:
        counts[target.label] = counts.get(target.label, 0) + 1

    labeled: list[Target] = []
    used: set[str] = set()
    for index, target in enumerate(targets, 1):
        label = target.label
        if counts[label] > 1:
            label = f"{label}（{target.region}/{target.platform}）"
            if label in used:
                label = f"{label}#{index}"
        used.add(label)
        labeled.append(_with_label(target, label))
    return labeled


def _legacy_items(config: dict[str, Any]) -> list[dict[str, Any]]:
    """兼容旧版主房间字段和 extra_servers，升级时不会丢失已有配置。"""
    items: list[dict[str, Any]] = []
    if any(
        _text(config.get(key))
        for key in ("server_ip", "server_port", "klei_token")
    ):
        items.append(
            {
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
        target = _spec(item, index, default_region, default_platform)
        if target is None or target.key in seen:
            continue
        seen.add(target.key)
        targets.append(target)
    return _label_targets(targets)


def select_targets(targets: Iterable[Any], query: str) -> list[Any]:
    """不填就看全部；填序号、IP 或 IP:端口 只看一个。"""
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
        if wanted in {target.label.casefold(), target.ip.casefold()}
    ]
    if len(exact) == 1:
        return exact
    matches = [
        target
        for target in ordered
        if wanted in target.label.casefold() or wanted in target.ip.casefold()
    ]
    if len(matches) == 1:
        return matches
    if matches:
        labels = "、".join(target.label for target in matches)
        raise TargetError(f"「{text}」匹配到多个房间：{labels}。请用序号指定。")
    raise TargetError(f"没有找到房间「{text}」。不带参数可查看全部房间。")
