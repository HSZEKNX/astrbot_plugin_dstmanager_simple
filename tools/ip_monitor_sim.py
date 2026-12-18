#!/usr/bin/env python3
"""独立模拟饥荒插件的 IP 房间监听，不依赖 AstrBot。

默认行为与插件一致：
- 只按公网 IP + 精确端口匹配，端口必须为 1～65535；
- 默认 Steam、自动地区；
- 首次发现房间只建立基线，不推送上线；
- 连续 offline_threshold 次找不到才判定下线；
- 房间以 host + 公网 IP + 端口为身份，重启更换大厅 row_id 时延续监听状态；
- 房间重新出现后推送上线。

Token 只从环境变量或本地文件读取，不写入命令行参数和仓库。
"""

from __future__ import annotations

import argparse
import asyncio
import copy
import gzip
import json
import logging
import os
import sys
import time
import types
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlparse
from urllib.request import ProxyHandler, Request, build_opener

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))


def _install_import_stubs() -> None:
    """让脚本能复用 dst.monitor，但不要求安装 AstrBot/aiohttp。"""
    try:
        import astrbot.api  # noqa: F401
    except ModuleNotFoundError:
        astrbot = types.ModuleType("astrbot")
        api = types.ModuleType("astrbot.api")
        api.logger = logging.getLogger("ip-monitor-sim")
        astrbot.api = api
        sys.modules["astrbot"] = astrbot
        sys.modules["astrbot.api"] = api

    try:
        import aiohttp  # noqa: F401
    except ModuleNotFoundError:
        aiohttp = types.ModuleType("aiohttp")

        class ClientError(Exception):
            pass

        class ClientTimeout:
            def __init__(self, **kwargs: Any) -> None:
                pass

        class ClientSession:
            pass

        aiohttp.ClientError = ClientError
        aiohttp.ClientTimeout = ClientTimeout
        aiohttp.ClientSession = ClientSession
        sys.modules["aiohttp"] = aiohttp


_install_import_stubs()

from dst.lobby import LobbyServer, apply_details, _server_from_list_item  # noqa: E402
from dst.monitor import ServerMonitor, _host_id, _room_key  # noqa: E402

REGIONS = ("ap-east-1", "ap-southeast-1", "us-east-1", "eu-central-1")
LIST_URL = "https://lobby-v2-cdn.klei.com/{region}-{platform}.json.gz"
DETAIL_URL = "https://lobby-v2-{region}.klei.com/lobby/read"


class FetchError(Exception):
    """大厅列表或详情请求失败。"""


class SimStore:
    """模拟器不需要持久化，只提供 ServerMonitor 需要的接口。"""

    def enrich_players(self, players: list[Any]) -> list[Any]:
        return players

    def adopt_rename(self, player: Any) -> str:
        return ""

    async def record_players(self, players: list[Any], joined: bool | None) -> None:
        return None


class LobbyHttp:
    def __init__(self, proxy: str = "") -> None:
        self.proxy = proxy.strip()
        if self.proxy:
            parsed = urlparse(self.proxy)
            if parsed.scheme not in {"http", "https"} or not parsed.netloc:
                raise ValueError("代理格式应为 http://host:port 或 https://host:port")
            self.opener = build_opener(ProxyHandler({"http": self.proxy, "https": self.proxy}))
        else:
            # 与插件默认行为一致，不读取系统代理环境变量。
            self.opener = build_opener(ProxyHandler({}))

    def _request(self, url: str, payload: dict[str, Any] | None = None) -> bytes:
        headers = {
            "User-Agent": "dst-ip-monitor-sim/1.0",
            "Accept": "application/json, application/octet-stream, */*",
        }
        data = None
        if payload is not None:
            data = json.dumps(payload).encode("utf-8")
            headers["Content-Type"] = "application/json"
        request = Request(url, data=data, headers=headers)
        try:
            with self.opener.open(request, timeout=90) as response:
                return response.read()
        except HTTPError as exc:
            raise FetchError(f"大厅 HTTP {exc.code}（{url}）") from exc
        except (URLError, TimeoutError, OSError) as exc:
            raise FetchError(f"大厅请求失败：{exc}") from exc

    def fetch_list(self, region: str, platform: str) -> list[LobbyServer]:
        # 与插件一致：网络超时/连接失败时重试一次，HTTP 错误不重试。
        for attempt in range(2):
            try:
                raw = self._request(LIST_URL.format(region=region, platform=platform))
                break
            except FetchError as exc:
                cause = exc.__cause__
                retryable = isinstance(cause, (URLError, TimeoutError, OSError)) and not isinstance(
                    cause, HTTPError
                )
                if attempt == 0 and retryable:
                    continue
                raise
        try:
            if raw[:2] == b"\x1f\x8b":
                raw = gzip.decompress(raw)
            payload = json.loads(raw.decode("utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise FetchError(f"大厅列表解析失败（{region}）：{exc}") from exc
        rows = payload.get("GET", payload) if isinstance(payload, dict) else payload
        if not isinstance(rows, list):
            raise FetchError(f"大厅列表格式异常（{region}）")
        return [
            _server_from_list_item(item, region, platform)
            for item in rows
            if isinstance(item, dict)
        ]

    def fetch_details(self, region: str, row_id: str, token: str) -> dict[str, Any]:
        payloads = [
            {
                "__gameId": "DontStarveTogether",
                "__token": token,
                "query": {"__rowId": row_id},
            },
            {
                "gameId": "DontStarveTogether",
                "token": token,
                "query": {"rowId": row_id},
            },
        ]
        last_error = "未知错误"
        for payload in payloads:
            try:
                raw = self._request(DETAIL_URL.format(region=region), payload)
                data = json.loads(raw.decode("utf-8"))
            except FetchError as exc:
                last_error = str(exc)
                continue
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                last_error = str(exc)
                continue
            if isinstance(data, dict) and data.get("error"):
                last_error = str(data.get("error"))
                if "TOKEN" in last_error.upper() or "AUTH" in last_error.upper():
                    raise FetchError(
                        f"Token 无效或过期（{last_error}）。请检查 cluster_token.txt。"
                    )
                continue
            rows = data.get("GET") if isinstance(data, dict) else None
            if isinstance(rows, list) and rows and isinstance(rows[0], dict):
                return rows[0]
            last_error = "详情返回为空"
        raise FetchError(f"无法读取房间详情：{last_error}")


def _now() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _log(message: str) -> None:
    print(f"[{_now()}] {message}", flush=True)


def _print_push(texts: list[str]) -> None:
    for text in texts:
        for line in text.splitlines():
            _log(f"PUSH | {line}")


def _port(value: str) -> int:
    try:
        port = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("端口必须是 1～65535 的整数") from exc
    if not 1 <= port <= 65535:
        raise argparse.ArgumentTypeError("端口必须在 1～65535 之间")
    return port


def _regions(region: str) -> list[str]:
    return list(REGIONS) if region == "auto" else [region]


def discover(
    client: LobbyHttp,
    *,
    ip: str,
    port: int,
    platform: str,
    region: str,
) -> tuple[list[LobbyServer], list[str]]:
    """按插件 find_all_servers 的顺序查找，并按房间 key 去重。"""
    warnings: list[str] = []
    successes = 0
    collected: dict[str, LobbyServer] = {}

    def match(rows: list[LobbyServer]) -> list[LobbyServer]:
        return [
            server
            for server in rows
            if server.addr == ip and server.port == port
        ]

    if region == "auto":
        for current in REGIONS:
            try:
                rows = client.fetch_list(current, platform)
            except FetchError as exc:
                warnings.append(str(exc))
                continue
            successes += 1
            for server in match(rows):
                collected.setdefault(_room_key(server), server)
    else:
        ordered = [region, *(item for item in REGIONS if item != region)]
        for current in ordered:
            try:
                rows = client.fetch_list(current, platform)
            except FetchError as exc:
                warnings.append(str(exc))
                continue
            successes += 1
            matched = match(rows)
            if matched:
                for server in matched:
                    collected.setdefault(_room_key(server), server)
                # 指定地区优先；只在指定地区找不到时才回退其他地区。
                break

    if successes == 0:
        raise FetchError("；".join(warnings) or "所有大厅地区均请求失败")
    return list(collected.values()), warnings


def _token_for(server: LobbyServer, token: str, room_count: int) -> str:
    if not token:
        return ""
    host = str(server.raw.get("host") or "")
    if host and _host_id(token) and _host_id(token) == _host_id(host):
        return token
    if room_count == 1:
        return token
    return ""


async def load_details(
    server: LobbyServer,
    token: str,
    client: LobbyHttp,
    store: SimStore,
) -> tuple[LobbyServer, str]:
    server = copy.deepcopy(server)
    warning = ""
    if token and server.row_id:
        try:
            details = client.fetch_details(server.region, server.row_id, token)
            apply_details(server, details)
            store.enrich_players(server.players)
        except FetchError as exc:
            warning = str(exc)
    elif not token:
        warning = "未配置 Token，无法显示玩家详情和谁进谁出。"
    return server, warning


def _room_label(server: LobbyServer) -> str:
    return (
        f"{server.name or '未命名房间'} "
        f"row_id={server.row_id or '-'} {server.addr}:{server.port or '?'}"
    )


def _player_summary(server: LobbyServer) -> str:
    names = [
        f"{player.name or '未知'}({player.prefab or '未选角色'})"
        for player in server.real_players
    ]
    return ", ".join(names) if names else "-"


async def run(args: argparse.Namespace, token: str) -> int:
    config = {
        "notify_join_leave": True,
        "notify_online_offline": True,
        "offline_threshold": args.offline_threshold,
    }
    client = LobbyHttp(args.proxy)
    store = SimStore()
    monitors: dict[str, ServerMonitor] = {}
    poll_number = 0
    started = time.monotonic()

    _log(
        f"START ip={args.ip} port={args.port} platform={args.platform} "
        f"region={args.region} interval={args.interval}s "
        f"offline_threshold={args.offline_threshold} token={'loaded' if token else 'missing'}"
    )
    if not token:
        _log("WARN | 未提供 Token：只模拟房间上下线和人数，不模拟玩家进出。")

    while True:
        poll_number += 1
        _log(f"POLL #{poll_number}")
        fetch_failed = False
        try:
            rooms, warnings = discover(
                client,
                ip=args.ip,
                port=args.port,
                platform=args.platform,
                region=args.region,
            )
        except FetchError as exc:
            fetch_failed = True
            rooms = []
            warnings = [str(exc)]
            _log(f"FETCH_ERROR | {exc}")

        for warning in warnings:
            _log(f"WARN | {warning}")

        if not fetch_failed:
            current = {_room_key(server): server for server in rooms}

            # 与 MonitorCoordinator.poll 一致：先处理消失的旧房间，再更新当前房间。
            for key in list(monitors):
                if key in current:
                    continue
                monitor = monitors[key]
                texts = await monitor.poll_missing(config)
                snapshot = monitor.snapshot
                if snapshot.found:
                    _log(
                        f"MISSING | {key} "
                        f"{snapshot.missing_streak}/{args.offline_threshold}"
                    )
                else:
                    _log(f"ABSENT | {key} 已处于下线状态")
                _print_push(texts)

            for key, server in current.items():
                monitor = monitors.get(key)
                is_new = monitor is None
                if monitor is None:
                    monitor = ServerMonitor(store)
                    monitors[key] = monitor

                token_for_room = _token_for(server, token, len(current))
                loaded, warning = await load_details(
                    server, token_for_room, client, store
                )
                texts = await monitor.update(
                    loaded, config, token_warning=warning
                )
                roster = "known" if loaded.roster_known else "unknown"
                _log(
                    f"ONLINE | {_room_label(loaded)} "
                    f"players={loaded.player_count}/{loaded.max_connections or '?'} "
                    f"roster={roster} missing={monitor.snapshot.missing_streak}"
                )
                _log(f"ROSTER | {_player_summary(loaded)}")
                if is_new:
                    _log("BASELINE | 首次发现房间，只建立基线，不推送上线。")
                if warning:
                    _log(f"DETAIL_WARNING | {warning}")
                _print_push(texts)

            if not rooms and not monitors:
                _log("NO_MATCH | 当前大厅列表中没有匹配该 IP/端口的房间。")

        if args.once:
            if fetch_failed:
                return 1
            return 0 if rooms else 2

        elapsed = time.monotonic() - started
        if args.duration and elapsed >= args.duration:
            _log(f"STOP | 已运行 {elapsed:.1f} 秒")
            return 0
        sleep_for = args.interval
        if args.duration:
            sleep_for = min(sleep_for, max(0.0, args.duration - elapsed))
        try:
            time.sleep(sleep_for)
        except KeyboardInterrupt:
            _log("STOP | 用户中断")
            return 130


def _read_token(args: argparse.Namespace) -> str:
    if args.token_file:
        try:
            return args.token_file.read_text(encoding="utf-8-sig").strip()
        except OSError as exc:
            raise ValueError(f"无法读取 Token 文件：{exc}") from exc
    return os.environ.get(args.token_env, "").strip()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="模拟饥荒插件的 IP 房间上下线监听"
    )
    parser.add_argument("--ip", required=True, help="要监听的服务器公网 IP")
    parser.add_argument(
        "--port", type=_port, required=True, help="公开游戏端口，范围 1～65535"
    )
    parser.add_argument("--platform", choices=("Steam", "Rail"), default="Steam")
    parser.add_argument("--region", choices=("auto", *REGIONS), default="auto")
    parser.add_argument(
        "--interval", type=int, default=45, help="轮询间隔秒数，最小 15 秒"
    )
    parser.add_argument(
        "--offline-threshold", type=int, default=3, help="连续找不到几次算下线"
    )
    parser.add_argument("--proxy", default="", help="可选 HTTP 代理")
    parser.add_argument(
        "--token-env",
        default="DST_KLEI_TOKEN",
        help="Token 环境变量名，默认 DST_KLEI_TOKEN",
    )
    parser.add_argument(
        "--token-file",
        type=Path,
        help="从本地 cluster_token.txt 等文件读取 Token，优先于环境变量",
    )
    parser.add_argument("--once", action="store_true", help="只查询一轮后退出")
    parser.add_argument(
        "--duration", type=float, default=0, help="运行指定秒数后退出；0 表示一直运行"
    )
    return parser


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()
    args.interval = max(15, args.interval)
    args.offline_threshold = max(1, args.offline_threshold)
    if args.duration < 0:
        parser.error("--duration 不能小于 0")
    try:
        token = _read_token(args)
        return asyncio.run(run(args, token))
    except ValueError as exc:
        parser.error(str(exc))
    except KeyboardInterrupt:
        _log("STOP | 用户中断")
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
