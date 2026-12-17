"""不连接 Klei 的多种匹配模式与多房间监测测试。"""

from __future__ import annotations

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
    def test_primary_and_extra_servers(self) -> None:
        config = {
            "server_name": "早八",
            "server_ip": "1.1.1.1",
            "server_port": 18000,
            "klei_token": "primary-token",
            "region": "ap-east-1",
            "platform": "Steam",
            "extra_servers": [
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
                    "token": "duplicate",
                },
                {"name": "", "ip": ""},
            ],
        }
        targets = parse_targets(config)
        self.assertEqual([target.label for target in targets], ["早八", "夜猫"])
        self.assertEqual(targets[1].token, "second")
        self.assertEqual(targets[1].region, "ap-east-1")
        self.assertEqual(targets[1].platform, "Steam")

    def test_global_modes_require_different_fields(self) -> None:
        base = {
            "server_name": "早八",
            "server_ip": "1.1.1.1",
            "server_port": 18000,
        }
        name_targets = parse_targets(dict(base, match_mode="name"))
        self.assertEqual(len(name_targets), 1)
        self.assertEqual(name_targets[0].mode, "name")

        ip_targets = parse_targets(
            dict(base, match_mode="ip", server_name="")
        )
        self.assertEqual(len(ip_targets), 1)
        self.assertEqual(ip_targets[0].mode, "ip")
        self.assertEqual(ip_targets[0].label, "1.1.1.1:18000")
        self.assertEqual(parse_targets(dict(base, match_mode="ip", server_ip="")), [])

        self.assertEqual(
            parse_targets(dict(base, match_mode="mixed", server_ip="")), []
        )
        self.assertEqual(
            parse_targets(dict(base, match_mode="mixed", server_name="")), []
        )
        mixed = parse_targets(dict(base, match_mode="mixed"))
        self.assertEqual(len(mixed), 1)

    def test_same_rule_in_different_regions_is_kept(self) -> None:
        targets = parse_targets(
            {
                "match_mode": "name",
                "server_name": "早八",
                "region": "ap-east-1",
                "extra_servers": [
                    {"name": "早八", "region": "ap-southeast-1"},
                ],
            }
        )
        self.assertEqual(len(targets), 2)
        self.assertNotEqual(targets[0].key, targets[1].key)

    def test_select_by_index_or_name(self) -> None:
        targets = parse_targets(
            {
                "server_name": "早八",
                "server_ip": "1.1.1.1",
                "extra_servers": [{"name": "夜猫", "ip": "2.2.2.2"}],
            }
        )
        self.assertEqual(select_targets(targets, "2")[0].label, "夜猫")
        self.assertEqual(select_targets(targets, "夜")[0].label, "夜猫")
        with self.assertRaises(TargetError):
            select_targets(targets, "不存在")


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
            server_name="246810",
            server_ip="",
            server_port=0,
            klei_token="pds-g^KU_d^primary",
            extra_servers=[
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
                # 与第一个规则匹配到同一批房间，应去重。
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

    async def test_ip_mode_monitors_all_ports_on_ip(self) -> None:
        rows = [
            _server("r1", "一档", "1.1.1.1", 10999),
            _server("r2", "二档", "1.1.1.1", 20999),
            _server("r3", "三档", "2.2.2.2", 10999),
        ]
        config = dict(
            BASE_CONFIG,
            match_mode="ip",
            server_name="",
            server_ip="1.1.1.1",
            server_port=0,
            extra_servers=[],
        )
        client = FakeClient(rows)
        coordinator = MonitorCoordinator(Store())
        views, error = await coordinator.query(config, client)
        self.assertEqual(error, "")
        self.assertEqual([view.server.row_id for view in views], ["r1", "r2"])
        views, _ = await coordinator.query(
            dict(config, server_port=20999), client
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
            server_name="早八",
            server_ip="1.1.1.1",
            server_port=0,
            extra_servers=[
                {"name": "早八的世界", "ip": "1.1.1.1", "port": 10999}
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
            server_name="早八",
            klei_token="pds-g^KU_a^secret",
            extra_servers=[],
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
            server_name="A",
            klei_token="pds-g^KU_a^one",
            extra_servers=[],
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
            server_name="A",
            server_ip="1.1.1.1",
            extra_servers=[{"name": "B", "ip": "2.2.2.2"}],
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
        self.assertIn("已离开大厅", second[0])
        self.assertFalse(coordinator.monitors["id:r2"].snapshot.found)

    async def test_status_shows_published_endpoint(self) -> None:
        server = LobbyServer(
            name="room", addr="1.2.3.4", port=18000, max_connections=6
        )
        text = format_status(server)
        self.assertIn("1.2.3.4:18000", text)
        self.assertIn('c_connect("1.2.3.4",18000)', text)

    def test_online_players_shows_only_current_roster(self) -> None:
        server = LobbyServer(
            name="room",
            connected=1,
            max_connections=6,
            players=[LobbyPlayer(name="Alice", prefab="wilson", userid="KU_alice")],
        )
        text = format_online_players(server)
        self.assertIn("**当前在线** · 1/6", text)
        self.assertIn("| 1 | Alice | 威尔逊 | `KU_alice` |", text)
        self.assertNotIn("季节", text)

    def test_online_players_empty_room(self) -> None:
        server = LobbyServer(name="room", max_connections=6)
        self.assertIn("当前无人在线", format_online_players(server))


if __name__ == "__main__":
    unittest.main()
