"""不连接 Klei 的多种匹配模式与多房间监测测试。"""

from __future__ import annotations

import ast
import asyncio
import json
import sys
import types
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))


def _stub_missing_dependencies() -> None:
    try:
        import aiohttp  # noqa: F401
    except ModuleNotFoundError:
        aiohttp = types.ModuleType("aiohttp")

        class ClientError(Exception):
            pass

        class ClientTimeout:
            def __init__(self, **kwargs):
                pass

        aiohttp.ClientError = ClientError
        aiohttp.ClientTimeout = ClientTimeout
        aiohttp.ClientSession = object
        sys.modules["aiohttp"] = aiohttp

    try:
        import astrbot.api  # noqa: F401
    except ModuleNotFoundError:
        astrbot = types.ModuleType("astrbot")
        api = types.ModuleType("astrbot.api")
        quiet = lambda *args, **kwargs: None  # noqa: E731
        api.logger = types.SimpleNamespace(
            warning=quiet, info=quiet, exception=quiet
        )
        astrbot.api = api
        sys.modules["astrbot"] = astrbot
        sys.modules["astrbot.api"] = api


_stub_missing_dependencies()

from dst.lobby import (  # noqa: E402
    LobbyClient,
    LobbyError,
    LobbyPlayer,
    LobbyServer,
    match_servers,
)
from dst.monitor import (  # noqa: E402
    MonitorCoordinator,
    _brief_visit_line,
    _join_leave_line,
    _online_appearance,
    _online_digest,
    format_online_players,
    format_status,
)
from dst.targets import TargetError, parse_targets, select_targets  # noqa: E402


class Store:
    async def record_players(self, players, joined=True):
        pass

    def enrich_players(self, players):
        pass

    def adopt_rename(self, player):
        return ""


class ListClient(LobbyClient):
    def __init__(self) -> None:
        super().__init__()
        self.misses = 0

    async def fetch_list(self, region, platform, cache=None):
        await asyncio.sleep(0)
        key = (region, platform)
        if cache is not None and key in cache:
            return cache[key]
        self.misses += 1
        rows = [
            LobbyServer(name="A", addr="1.1.1.1", port=1),
            LobbyServer(name="B", addr="1.1.1.1", port=2),
        ]
        if cache is not None:
            cache[key] = rows
        return rows


def _server(
    row_id: str,
    name: str,
    addr: str = "1.1.1.1",
    port: int = 18000,
    host: str = "",
) -> LobbyServer:
    raw = {"host": host} if host else {}
    return LobbyServer(
        row_id=row_id,
        name=name,
        addr=addr,
        port=port,
        max_connections=6,
        raw=raw,
    )


def _player(name: str, ku: str) -> dict[str, str]:
    return {"name": name, "userid": ku, "prefab": "wilson"}


class TargetTests(unittest.TestCase):
    def test_server_list(self) -> None:
        config = {
            "servers": [
                {
                    "name": "早八",
                    "ip": "1.1.1.1",
                    "port": 18000,
                    "token": "primary-token",
                },
                {
                    "name": "夜猫",
                    "ip": "2.2.2.2",
                    "port": 18001,
                    "token": "second",
                },
                {
                    "name": "早八",
                    "ip": "1.1.1.1",
                    "port": 18000,
                    "token": "primary-token",
                },
                {"name": "", "ip": ""},
            ],
            "region": "ap-east-1",
            "platform": "Steam",
        }
        targets = parse_targets(config)
        self.assertEqual([target.label for target in targets], ["早八", "夜猫"])
        self.assertEqual(targets[1].token, "second")
        self.assertEqual(targets[1].region, "ap-east-1")
        self.assertEqual(targets[1].platform, "Steam")

    def test_legacy_config_fallback(self) -> None:
        config = {
            "server_name": "早八",
            "server_ip": "1.1.1.1",
            "server_port": 18000,
            "klei_token": "primary-token",
            "region": "ap-east-1",
            "platform": "Steam",
            "extra_servers": [{"name": "夜猫", "ip": "2.2.2.2"}],
        }
        targets = parse_targets(config)
        self.assertEqual([target.label for target in targets], ["早八", "夜猫"])
        self.assertEqual(targets[0].token, "primary-token")

    def test_global_modes_require_different_fields(self) -> None:
        base = {
            "servers": [{"name": "早八", "ip": "1.1.1.1", "port": 18000}],
        }
        name_targets = parse_targets(dict(base, match_mode="name"))
        self.assertEqual(len(name_targets), 1)
        self.assertEqual(name_targets[0].mode, "name")

        ip_targets = parse_targets(dict(base, match_mode="ip"))
        self.assertEqual(len(ip_targets), 1)
        self.assertEqual(ip_targets[0].mode, "ip")
        self.assertEqual(ip_targets[0].label, "1.1.1.1:18000")
        with self.assertRaises(TargetError):
            parse_targets(
                {
                    "match_mode": "ip",
                    "servers": [{"name": "早八"}],
                }
            )

        with self.assertRaises(TargetError):
            parse_targets(
                {
                    "match_mode": "mixed",
                    "servers": [{"name": "早八"}],
                }
            )
        with self.assertRaises(TargetError):
            parse_targets(
                {
                    "match_mode": "mixed",
                    "servers": [{"ip": "1.1.1.1"}],
                }
            )
        mixed = parse_targets(dict(base, match_mode="mixed"))
        self.assertEqual(len(mixed), 1)

    def test_mode_ignores_irrelevant_fields_when_deduplicating(self) -> None:
        by_name = parse_targets(
            {
                "match_mode": "name",
                "servers": [
                    {"name": "早八", "ip": "1.1.1.1", "port": 18000},
                    {"name": "早八", "ip": "2.2.2.2", "port": 19000},
                ],
            }
        )
        self.assertEqual(len(by_name), 1)

        by_ip = parse_targets(
            {
                "match_mode": "ip",
                "servers": [
                    {"name": "旧名字", "ip": "1.1.1.1", "port": 18000},
                    {"name": "新名字", "ip": "1.1.1.1", "port": 18000},
                ],
            }
        )
        self.assertEqual(len(by_ip), 1)

    def test_same_rule_with_different_tokens_is_kept(self) -> None:
        targets = parse_targets(
            {
                "match_mode": "name",
                "servers": [
                    {"name": "早八", "token": "token-a"},
                    {"name": "早八", "token": "token-b"},
                ],
            }
        )
        self.assertEqual(len(targets), 2)
        self.assertEqual({target.token for target in targets}, {"token-a", "token-b"})

    def test_invalid_values_raise_clear_errors(self) -> None:
        with self.assertRaises(TargetError):
            parse_targets({"match_mode": "unknown", "servers": [{"name": "A"}]})
        with self.assertRaises(TargetError):
            parse_targets({"servers": [{"name": "早八", "region": "mars"}]})
        with self.assertRaises(TargetError):
            parse_targets({"servers": [{"name": "早八", "platform": "N64"}]})
        with self.assertRaises(TargetError):
            parse_targets(
                {
                    "match_mode": "mixed",
                    "servers": [{"name": "早八", "ip": "1.1.1.1", "port": 70000}],
                }
            )
        with self.assertRaises(TargetError):
            parse_targets(
                {
                    "match_mode": "ip",
                    "servers": [{"ip": "not-an-ip"}],
                }
            )

    def test_same_rule_in_different_regions_is_kept(self) -> None:
        targets = parse_targets(
            {
                "match_mode": "name",
                "servers": [
                    {"name": "早八", "region": "ap-east-1"},
                    {"name": "早八", "region": "ap-southeast-1"},
                ],
            }
        )
        self.assertEqual(len(targets), 2)
        self.assertNotEqual(targets[0].key, targets[1].key)

    def test_select_by_index_or_name(self) -> None:
        targets = parse_targets(
            {
                "servers": [
                    {"name": "早八", "ip": "1.1.1.1"},
                    {"name": "夜猫", "ip": "2.2.2.2"},
                ],
            }
        )
        self.assertEqual(select_targets(targets, "2")[0].label, "夜猫")
        self.assertEqual(select_targets(targets, "夜")[0].label, "夜猫")
        with self.assertRaises(TargetError):
            select_targets(targets, "不存在")

    def test_schema_uses_one_server_list_and_dropdowns(self) -> None:
        schema = json.loads(
            (ROOT / "_conf_schema.json").read_text(encoding="utf-8")
        )
        self.assertNotIn("server_name", schema)
        self.assertNotIn("server_ip", schema)
        self.assertNotIn("server_port", schema)
        self.assertNotIn("klei_token", schema)
        self.assertNotIn("extra_servers", schema)
        self.assertEqual(schema["servers"]["type"], "template_list")
        items = schema["servers"]["templates"]["server"]["items"]
        self.assertIn("options", items["region"])
        self.assertIn("options", items["platform"])
        self.assertEqual(schema["match_mode"]["options"], ["name", "ip", "mixed"])


class CommandAliasTests(unittest.TestCase):
    def test_english_command_aliases_are_registered(self) -> None:
        tree = ast.parse((ROOT / "main.py").read_text(encoding="utf-8"))
        commands: dict[str, set[str]] = {}
        for node in ast.walk(tree):
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            for decorator in node.decorator_list:
                if not (
                    isinstance(decorator, ast.Call)
                    and isinstance(decorator.func, ast.Attribute)
                    and decorator.func.attr == "command"
                    and decorator.args
                ):
                    continue
                name = ast.literal_eval(decorator.args[0])
                aliases: set[str] = set()
                for keyword in decorator.keywords:
                    if keyword.arg == "alias":
                        aliases = set(ast.literal_eval(keyword.value))
                commands[name] = aliases
        self.assertIn("dst_status", commands["饥荒状态"])
        self.assertIn("dst_help", commands["帮助"])
        self.assertIn("dst_players", commands["饥荒玩家"])
        self.assertIn("dst_subscribe", commands["饥荒订阅"])
        self.assertIn("dst_unsubscribe", commands["饥荒取消订阅"])


class LobbyTests(unittest.IsolatedAsyncioTestCase):
    def test_port_filter(self) -> None:
        server = LobbyServer(name="room", addr="1.1.1.1", port=18000)
        self.assertTrue(match_servers([server], name="room", port=18000))
        self.assertTrue(match_servers([server], name="room", port=0))
        self.assertFalse(match_servers([server], name="room", port=18001))

    def test_match_modes_return_all_matches(self) -> None:
        rooms = [
            LobbyServer(name="早八的世界", addr="1.1.1.1", port=18000),
            LobbyServer(name="早八的洞穴", addr="1.1.1.1", port=18001),
            LobbyServer(name="早八二号", addr="2.2.2.2", port=18000),
            LobbyServer(name="夜猫", addr="1.1.1.1", port=18002),
        ]
        by_name = match_servers(rooms, name="早八", ip="9.9.9.9", mode="name")
        self.assertEqual(len(by_name), 3)
        by_ip = match_servers(
            rooms, name="完全无关", ip="1.1.1.1", port=0, mode="ip"
        )
        self.assertEqual(len(by_ip), 3)
        by_ip_port = match_servers(
            rooms, name="", ip="1.1.1.1", port=18000, mode="ip"
        )
        self.assertEqual([s.name for s in by_ip_port], ["早八的世界"])
        mixed = match_servers(
            rooms, name="早八", ip="1.1.1.1", port=0, mode="mixed"
        )
        self.assertEqual(len(mixed), 2)
        self.assertTrue(all(s.addr == "1.1.1.1" for s in mixed))

    async def test_list_fetched_once_per_cycle(self) -> None:
        client = ListClient()
        cache = {}
        a, _ = await client.find_all_servers(
            region="ap-east-1",
            platform="Steam",
            name="",
            ip="1.1.1.1",
            mode="ip",
            cache=cache,
        )
        b, _ = await client.find_all_servers(
            region="ap-east-1",
            platform="Steam",
            name="A",
            mode="name",
            cache=cache,
        )
        self.assertEqual(len(a), 2)
        self.assertEqual(len(b), 1)
        self.assertEqual(client.misses, 1)

    async def test_concurrent_list_requests_share_cache(self) -> None:
        client = ListClient()
        cache = {}
        results = await asyncio.gather(
            client.find_all_servers(
                region="ap-east-1",
                platform="Steam",
                name="A",
                mode="name",
                cache=cache,
            ),
            client.find_all_servers(
                region="ap-east-1",
                platform="Steam",
                name="B",
                mode="name",
                cache=cache,
            ),
        )
        self.assertEqual([len(rows) for rows, _ in results], [1, 1])
        self.assertEqual(client.misses, 1)


class FakeClient:
    def __init__(self, rows: list[LobbyServer]) -> None:
        self.rows = rows
        self.players: dict[str, list[dict[str, str]]] = {}
        self.fail_names: set[str] = set()
        self.detail_calls: list[tuple[str, str, str]] = []

    async def find_all_servers(
        self,
        *,
        region,
        platform,
        name,
        ip="",
        port=0,
        mode="auto",
        cache=None,
    ):
        if name in self.fail_names:
            raise LobbyError("boom")
        matched = match_servers(
            self.rows, name=name, ip=ip, port=port, mode=mode
        )
        return matched, region

    async def fetch_details(self, region, row_id, token):
        self.detail_calls.append((region, row_id, token))
        self.players.setdefault(row_id, [])
        return {
            "players": self.players[row_id],
            "connected": len(self.players[row_id]),
            "maxconnections": 6,
        }


BASE_CONFIG = {
    "match_mode": "name",
    "notify_join_leave": True,
    "notify_online_offline": True,
    "offline_threshold": 3,
    "poll_interval": 45,
    "region": "ap-east-1",
    "platform": "Steam",
}


class ModeMonitorTests(unittest.IsolatedAsyncioTestCase):
    async def test_name_mode_monitors_all_and_deduplicates(self) -> None:
        rows = [
            _server(
                "r1",
                "测试服一档 246810",
                "192.0.2.10",
                10999,
                "pds-g^KU_a^",
            ),
            _server(
                "r2",
                "测试服二档 246810",
                "192.0.2.10",
                20999,
                "pds-g^KU_b^",
            ),
            _server(
                "r4",
                "测试服四档 246810",
                "198.51.100.20",
                10999,
                "pds-g^KU_d^",
            ),
        ]
        config = dict(
            BASE_CONFIG,
            servers=[
                {
                    "name": "246810",
                    "token": "pds-g^KU_d^primary",
                },
                {
                    "name": "246810",
                    "ip": "192.0.2.10",
                    "token": "pds-g^KU_a^a",
                },
                {
                    "name": "二档",
                    "ip": "192.0.2.10",
                    "port": 20999,
                    "token": "pds-g^KU_b^b",
                },
                # 与第一个规则匹配到同一批房间，应在房间层面去重。
                {
                    "name": "测试服",
                    "ip": "192.0.2.10",
                    "port": 10999,
                    "token": "pds-g^KU_a^duplicate",
                },
            ],
        )
        client = FakeClient(rows)
        coordinator = MonitorCoordinator(Store())
        self.assertEqual(await coordinator.poll(config, client), [])
        self.assertEqual(set(coordinator.monitors), {"id:r1", "id:r2", "id:r4"})
        # 每个房间只读一次详情，并使用对应集群的 Token。
        calls = {row_id: token for _, row_id, token in client.detail_calls}
        self.assertEqual(
            calls,
            {
                "r1": "pds-g^KU_a^a",
                "r2": "pds-g^KU_b^b",
                "r4": "pds-g^KU_d^primary",
            },
        )
        self.assertEqual(len(client.detail_calls), 3)

        client.players["r1"] = [_player("Alice", "KU_alice")]
        messages = await coordinator.poll(config, client)
        self.assertEqual(len(messages), 1)
        self.assertIn("**[饥荒·测试服一档 246810]**", messages[0])
        self.assertIn("Alice", messages[0])
        self.assertEqual(
            coordinator.monitors["id:r2"].snapshot.players, {}
        )

    async def test_rule_matching_runs_concurrently(self) -> None:
        class ConcurrentClient(FakeClient):
            def __init__(self, rows):
                super().__init__(rows)
                self.active = 0
                self.max_active = 0

            async def find_all_servers(self, **kwargs):
                self.active += 1
                self.max_active = max(self.max_active, self.active)
                try:
                    await asyncio.sleep(0.01)
                    return await super().find_all_servers(**kwargs)
                finally:
                    self.active -= 1

        client = ConcurrentClient([_server("r1", "A"), _server("r2", "B")])
        coordinator = MonitorCoordinator(Store())
        config = dict(
            BASE_CONFIG,
            servers=[{"name": "A"}, {"name": "B"}],
        )
        views, error = await coordinator.query(config, client)
        self.assertEqual(error, "")
        self.assertEqual([view.server.row_id for view in views], ["r1", "r2"])
        self.assertGreaterEqual(client.max_active, 2)

    async def test_room_details_load_concurrently_in_query(self) -> None:
        class ConcurrentDetailClient(FakeClient):
            def __init__(self, rows):
                super().__init__(rows)
                self.active = 0
                self.max_active = 0

            async def fetch_details(self, region, row_id, token):
                self.active += 1
                self.max_active = max(self.max_active, self.active)
                try:
                    await asyncio.sleep(0.01)
                    return await super().fetch_details(region, row_id, token)
                finally:
                    self.active -= 1

        client = ConcurrentDetailClient([_server("r1", "A"), _server("r2", "B")])
        coordinator = MonitorCoordinator(Store())
        config = dict(
            BASE_CONFIG,
            servers=[
                {"name": "A", "token": "token-a"},
                {"name": "B", "token": "token-b"},
            ],
        )
        views, error = await coordinator.query(config, client)
        self.assertEqual(error, "")
        self.assertEqual([view.server.row_id for view in views], ["r1", "r2"])
        self.assertGreaterEqual(client.max_active, 2)

    async def test_room_details_load_concurrently_in_poll(self) -> None:
        class ConcurrentDetailClient(FakeClient):
            def __init__(self, rows):
                super().__init__(rows)
                self.active = 0
                self.max_active = 0

            async def fetch_details(self, region, row_id, token):
                self.active += 1
                self.max_active = max(self.max_active, self.active)
                try:
                    await asyncio.sleep(0.01)
                    return await super().fetch_details(region, row_id, token)
                finally:
                    self.active -= 1

        client = ConcurrentDetailClient([_server("r1", "A"), _server("r2", "B")])
        coordinator = MonitorCoordinator(Store())
        config = dict(
            BASE_CONFIG,
            servers=[
                {"name": "A", "token": "token-a"},
                {"name": "B", "token": "token-b"},
            ],
        )
        await coordinator.poll(config, client)
        self.assertGreaterEqual(client.max_active, 2)

    async def test_ip_mode_monitors_all_ports_on_ip(self) -> None:
        rows = [
            _server("r1", "一档", "1.1.1.1", 10999),
            _server("r2", "二档", "1.1.1.1", 20999),
            _server("r3", "三档", "2.2.2.2", 10999),
        ]
        config = dict(
            BASE_CONFIG,
            match_mode="ip",
            servers=[{"ip": "1.1.1.1", "port": 0}],
        )
        client = FakeClient(rows)
        coordinator = MonitorCoordinator(Store())
        views, error = await coordinator.query(config, client)
        self.assertEqual(error, "")
        self.assertEqual([view.server.row_id for view in views], ["r1", "r2"])
        views, _ = await coordinator.query(
            dict(
                config,
                servers=[{"ip": "1.1.1.1", "port": 20999}],
            ),
            client,
        )
        self.assertEqual([view.server.row_id for view in views], ["r2"])

    async def test_mixed_mode_requires_both_and_dedups(self) -> None:
        rows = [
            _server("r1", "早八的世界", "1.1.1.1", 10999),
            _server("r2", "早八的洞穴", "1.1.1.1", 10999),
            _server("r3", "早八的世界", "2.2.2.2", 10999),
        ]
        config = dict(
            BASE_CONFIG,
            match_mode="mixed",
            servers=[
                {"name": "早八", "ip": "1.1.1.1", "port": 0},
                {"name": "早八的世界", "ip": "1.1.1.1", "port": 10999},
            ],
        )
        client = FakeClient(rows)
        coordinator = MonitorCoordinator(Store())
        self.assertEqual(await coordinator.poll(config, client), [])
        self.assertEqual(set(coordinator.monitors), {"id:r1", "id:r2"})
        self.assertEqual(client.detail_calls, [])

    async def test_token_only_used_for_matching_host(self) -> None:
        rows = [
            _server("r1", "早八一档", host="pds-g^KU_a^"),
            _server("r2", "早八二档", host="pds-g^KU_b^"),
        ]
        config = dict(
            BASE_CONFIG,
            servers=[{"name": "早八", "token": "pds-g^KU_a^secret"}],
        )
        client = FakeClient(rows)
        coordinator = MonitorCoordinator(Store())
        views, error = await coordinator.query(config, client)
        self.assertEqual(error, "")
        self.assertEqual(len(views), 2)
        by_id = {view.server.row_id: view for view in views}
        self.assertEqual(by_id["r1"].token_warning, "")
        self.assertTrue(by_id["r2"].token_warning)
        self.assertEqual(
            [(row_id, token) for _, row_id, token in client.detail_calls],
            [("r1", "pds-g^KU_a^secret")],
        )

    async def test_single_room_keeps_message_format(self) -> None:
        rows = [_server("r1", "A", host="pds-g^KU_a^")]
        config = dict(
            BASE_CONFIG,
            servers=[{"name": "A", "token": "pds-g^KU_a^one"}],
        )
        client = FakeClient(rows)
        coordinator = MonitorCoordinator(Store())
        self.assertEqual(await coordinator.poll(config, client), [])
        client.players["r1"] = [_player("Alice", "KU_alice")]
        messages = await coordinator.poll(config, client)
        self.assertEqual(len(messages), 1)
        self.assertTrue(messages[0].startswith("**[饥荒]**"))
        self.assertNotIn("饥荒·", messages[0])

    async def test_failed_rule_does_not_confirm_offline(self) -> None:
        rows = [
            _server("r1", "A"),
            _server("r2", "B"),
        ]
        config = dict(
            BASE_CONFIG,
            servers=[
                {"name": "A", "ip": "1.1.1.1"},
                {"name": "B", "ip": "2.2.2.2"},
            ],
            offline_threshold=2,
        )
        client = FakeClient(rows)
        coordinator = MonitorCoordinator(Store())
        self.assertEqual(await coordinator.poll(config, client), [])

        client.fail_names.add("B")
        await coordinator.poll(config, client)
        await coordinator.poll(config, client)
        await coordinator.poll(config, client)
        self.assertTrue(coordinator.monitors["id:r2"].snapshot.found)

        client.fail_names.clear()
        client.rows = [rows[0]]
        first = await coordinator.poll(config, client)
        self.assertEqual(first, [])
        second = await coordinator.poll(config, client)
        self.assertEqual(len(second), 1)
        self.assertIn("已下线", second[0])
        self.assertFalse(coordinator.monitors["id:r2"].snapshot.found)

    async def test_invalid_config_is_reported_without_crashing(self) -> None:
        client = FakeClient([_server("r1", "A")])
        coordinator = MonitorCoordinator(Store())
        config = dict(
            BASE_CONFIG,
            match_mode="mixed",
            servers=[{"name": "A", "ip": "1.1.1.1", "port": 70000}],
        )
        views, error = await coordinator.query(config, client)
        self.assertEqual(views, [])
        self.assertIn("服务器列表第 1 项", error)
        self.assertEqual(await coordinator.poll(config, client), [])

    def test_push_lists_use_compact_ordered_items(self) -> None:
        server = LobbyServer(
            name="room",
            connected=2,
            max_connections=6,
            players=[
                LobbyPlayer(name="Alice", prefab="wilson", userid="KU_alice"),
                LobbyPlayer(name="Bob", prefab="wx78"),
            ],
        )
        digest = "\n".join(_online_digest(server))
        self.assertIn("当前在线 2/6", digest)
        self.assertIn("1. Alice(威尔逊)-KU_alice", digest)
        self.assertIn("2. Bob(WX-78)", digest)
        self.assertNotIn("| 序号 |", digest)

        appearance = _online_appearance(server)
        self.assertIn("**[饥荒]** 「room」**已上线**（2/6）。", appearance)
        self.assertIn("1. Alice(威尔逊)-KU_alice", appearance)
        self.assertNotIn("| 序号 |", appearance)

    def test_push_action_lines_are_compact(self) -> None:
        server = LobbyServer(name="room", connected=1, max_connections=6)
        player = LobbyPlayer(name="Alice", prefab="wilson", userid="KU_alice")
        self.assertEqual(
            _join_leave_line(server, player, joined=True),
            "**[饥荒]** Alice(威尔逊)-KU_alice **进入服务器**",
        )
        self.assertEqual(
            _join_leave_line(server, player, joined=False),
            "**[饥荒]** Alice(威尔逊)-KU_alice **离开服务器**",
        )
        self.assertEqual(
            _brief_visit_line(server, player),
            "**[饥荒]** Alice(威尔逊)-KU_alice **进入后离开**",
        )

    async def test_status_uses_mobile_layout_and_blockquote(self) -> None:
        server = LobbyServer(
            name="room",
            addr="1.2.3.4",
            port=18000,
            max_connections=6,
            season="winter",
            mode="survival",
            day=28,
            days_left_in_season=8,
        )
        text = format_status(server)
        self.assertIn("### room", text)
        self.assertIn("| 项目 | 内容 |", text)
        self.assertIn("| 人数 | 0/6 |", text)
        self.assertIn("| 模式 | 生存 |", text)
        self.assertIn("| 季节 | 冬天 |", text)
        self.assertIn("| 进度 | 第 28 天，本季剩余 8 天 |", text)
        self.assertIn("**人员**\n\n无", text)
        self.assertIn('> c_connect("1.2.3.4",18000)', text)
        self.assertNotIn("大厅公布地址", text)

    def test_status_lists_players_as_unordered_items(self) -> None:
        server = LobbyServer(
            name="room",
            connected=2,
            max_connections=6,
            players=[
                LobbyPlayer(name="小白玩家", prefab="wilson", userid="KU_xxxx"),
                LobbyPlayer(name="无网号", prefab="wx78"),
            ],
        )
        text = format_status(server)
        self.assertIn("| 人数 | 2/6 |", text)
        self.assertIn("- 小白玩家-KU_xxxx", text)
        self.assertIn("- 无网号", text)
        self.assertNotIn("- 无网号-", text)
        self.assertNotIn("| 序号 | 昵称 | 角色 | KU_ |", text)

    def test_status_does_not_list_mods(self) -> None:
        server = LobbyServer(
            name="room",
            max_connections=6,
            mods=True,
            raw={
                "tags": (
                    "WS:AA,简体中文 (simplified chinese),survival,投票,洞穴,"
                    "simple health bar 2.16,dyc,medal,能力勋章,棱镜"
                )
            },
        )
        text = format_status(server)
        self.assertNotIn("**模组**", text)
        self.assertNotIn("simple health bar", text)
        self.assertNotIn("medal", text)
        self.assertNotIn("棱镜", text)
        self.assertNotIn("有模组", text)

    def test_online_players_shows_only_current_roster(self) -> None:
        server = LobbyServer(
            name="room",
            connected=2,
            max_connections=6,
            players=[
                LobbyPlayer(name="Alice", prefab="wilson", userid="KU_alice"),
                LobbyPlayer(name="Bob", prefab="wx78"),
            ],
        )
        text = format_online_players(server)
        self.assertIn("**当前在线** · 2/6", text)
        self.assertIn("1. Alice(威尔逊)-KU_alice", text)
        self.assertIn("2. Bob(WX-78)", text)
        self.assertNotIn("2. Bob(WX-78)-", text)
        self.assertNotIn("| 序号 | 昵称 | 角色 | KU_ |", text)
        self.assertNotIn("季节", text)

    def test_online_players_empty_room(self) -> None:
        server = LobbyServer(name="room", max_connections=6)
        self.assertIn("当前无人在线", format_online_players(server))


if __name__ == "__main__":
    unittest.main()
