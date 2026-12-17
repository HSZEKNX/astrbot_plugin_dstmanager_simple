"""不连接 Klei 的多房间监测测试。"""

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


class ListClient(LobbyClient):
    def __init__(self) -> None:
        super().__init__()
        self.misses = 0

    async def fetch_list(self, region, platform, cache=None):
        key = (region, platform)
        if cache is not None and key in cache:
            return cache[key]
        self.misses += 1
        rows = [LobbyServer(name="A", port=1), LobbyServer(name="B", port=2)]
        if cache is not None:
            cache[key] = rows
        return rows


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

    async def test_list_fetched_once_per_cycle(self) -> None:
        client = ListClient()
        cache = {}
        a, _ = await client.find_servers(
            region="ap-east-1", platform="Steam", name="A", cache=cache
        )
        b, _ = await client.find_servers(
            region="ap-east-1", platform="Steam", name="B", cache=cache
        )
        self.assertTrue(a and b)
        self.assertEqual(client.misses, 1)


class FakeClient:
    def __init__(self) -> None:
        self.players = {"A": [], "B": []}
        self.fail = set()

    async def find_servers(self, *, region, platform, name, ip="", port=0, cache=None):
        if name in self.fail:
            raise LobbyError("boom")
        server = LobbyServer(
            row_id=name, name=name, addr="1.1.1.1", port=port or 18000
        )
        return [server], region

    async def fetch_details(self, region, row_id, token):
        players = self.players[row_id]
        return {
            "players": players,
            "connected": len(players),
            "maxconnections": 6,
        }


def _player(name: str, ku: str) -> dict[str, str]:
    return {"name": name, "userid": ku, "prefab": "wilson"}


BASE_CONFIG = {
    "notify_join_leave": True,
    "notify_online_offline": True,
    "offline_threshold": 3,
    "poll_interval": 45,
    "region": "ap-east-1",
    "platform": "Steam",
}


class MonitorTests(unittest.IsolatedAsyncioTestCase):
    async def test_rooms_are_independent_and_labeled(self) -> None:
        config = dict(
            BASE_CONFIG,
            server_name="A",
            server_ip="1.1.1.1",
            server_port=18000,
            klei_token="one",
            extra_servers=[
                {"name": "B", "ip": "2.2.2.2", "port": 18001, "token": "two"}
            ],
        )
        client = FakeClient()
        coordinator = MonitorCoordinator(Store())
        self.assertEqual(await coordinator.poll(config, client), [])

        client.players["A"] = [_player("Alice", "KU_alice")]
        messages = await coordinator.poll(config, client)
        self.assertEqual(len(messages), 1)
        self.assertIn("**[饥荒·A]**", messages[0])
        self.assertIn("Alice", messages[0])
        self.assertNotIn("饥荒·B", messages[0])
        target_b = parse_targets(config)[1]
        self.assertEqual(coordinator.monitors[target_b.key].snapshot.players, {})

        client.fail.add("B")
        client.players["A"].append(_player("Bob", "KU_bob"))
        messages = await coordinator.poll(config, client)
        self.assertTrue(messages)
        self.assertIn("Bob", messages[0])
        self.assertTrue(coordinator.monitors[target_b.key].last_error)

    async def test_single_room_keeps_message_format(self) -> None:
        config = dict(
            BASE_CONFIG,
            server_name="A",
            server_ip="1.1.1.1",
            server_port=18000,
            klei_token="one",
            extra_servers=[],
        )
        client = FakeClient()
        coordinator = MonitorCoordinator(Store())
        self.assertEqual(await coordinator.poll(config, client), [])
        client.players["A"] = [_player("Alice", "KU_alice")]
        messages = await coordinator.poll(config, client)
        self.assertEqual(len(messages), 1)
        self.assertTrue(messages[0].startswith("**[饥荒]**"))
        self.assertNotIn("饥荒·", messages[0])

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
