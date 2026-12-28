"""不连接 Klei 的 IP + 端口匹配与多房间监测测试。"""

from __future__ import annotations

import ast
import asyncio
import json
import logging
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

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
            debug=quiet, warning=quiet, info=quiet, exception=quiet
        )
        api.AstrBotConfig = dict
        astrbot.api = api
        sys.modules["astrbot"] = astrbot
        sys.modules["astrbot.api"] = api

        event = types.ModuleType("astrbot.api.event")

        class AstrMessageEvent:
            pass

        class MessageChain:
            def __init__(self) -> None:
                self.text = ""

            def message(self, text):
                self.text = text
                return self

            def use_markdown(self, flag=True):
                return self

        class _Filter:
            class PermissionType:
                ADMIN = "admin"

            @staticmethod
            def command(*args, **kwargs):
                return lambda func: func

            @staticmethod
            def permission_type(*args, **kwargs):
                return lambda func: func

        event.AstrMessageEvent = AstrMessageEvent
        event.MessageChain = MessageChain
        event.filter = _Filter()
        api.event = event
        sys.modules["astrbot.api.event"] = event

        star = types.ModuleType("astrbot.api.star")

        class Context:
            pass

        class Star:
            def __init__(self, context=None) -> None:
                self.context = context

        def register(*args, **kwargs):
            return lambda cls: cls

        star.Context = Context
        star.Star = Star
        star.register = register
        api.star = star
        sys.modules["astrbot.api.star"] = star


_stub_missing_dependencies()

from dst.lobby import (  # noqa: E402
    LobbyClient,
    LobbyError,
    LobbyMod,
    LobbyPlayer,
    LobbyServer,
    apply_details,
    match_servers,
    parse_mods_info,
)
from dst.monitor import (  # noqa: E402
    MonitorCoordinator,
    _brief_visit_line,
    _join_leave_line,
    _online_appearance,
    _online_digest,
    _room_key,
    format_status,
    tag_message,
)
from dst.targets import TargetError, parse_targets, select_targets  # noqa: E402
from dst.store import PluginStore, Subscription, canonical_umo  # noqa: E402
from main import Main  # noqa: E402


class Store:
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


class RegionListClient(LobbyClient):
    """按地区返回列表或抛错，用于测试地区回退与 403 处理。"""

    def __init__(self, rows_by_region, failing_regions=()):
        super().__init__()
        self.rows_by_region = rows_by_region
        self.failing_regions = set(failing_regions)
        self.calls: list[str] = []

    async def fetch_list(self, region, platform, cache=None):
        self.calls.append(region)
        if region in self.failing_regions:
            raise LobbyError(f"大厅列表 HTTP 403（{region}）")
        return list(self.rows_by_region.get(region, []))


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
                    "ip": "1.1.1.1",
                    "port": 18000,
                    "token": "primary-token",
                },
                {
                    "ip": "2.2.2.2",
                    "port": 18001,
                    "token": "second",
                },
                {
                    "ip": "1.1.1.1",
                    "port": 18000,
                    "token": "primary-token",
                },
                {},
            ],
            "region": "ap-east-1",
            "platform": "Steam",
        }
        targets = parse_targets(config)
        self.assertEqual(
            [target.label for target in targets],
            ["1.1.1.1:18000", "2.2.2.2:18001"],
        )
        self.assertEqual(targets[1].token, "second")
        self.assertEqual(targets[1].region, "ap-east-1")
        self.assertEqual(targets[1].platform, "Steam")

    def test_legacy_config_fallback(self) -> None:
        config = {
            "server_ip": "1.1.1.1",
            "server_port": 18000,
            "klei_token": "primary-token",
            "region": "ap-east-1",
            "platform": "Steam",
            "extra_servers": [{"ip": "2.2.2.2", "port": 18001}],
        }
        targets = parse_targets(config)
        self.assertEqual(
            [target.label for target in targets],
            ["1.1.1.1:18000", "2.2.2.2:18001"],
        )
        self.assertEqual(targets[0].token, "primary-token")

    def test_legacy_match_mode_is_ignored(self) -> None:
        for mode in ("name", "mixed", "unknown"):
            with self.subTest(mode=mode):
                targets = parse_targets(
                    {
                        "match_mode": mode,
                        "servers": [{"ip": "1.1.1.1", "port": 18000}],
                    }
                )
                self.assertEqual(len(targets), 1)
                self.assertEqual(targets[0].label, "1.1.1.1:18000")

    def test_ip_and_port_are_required(self) -> None:
        invalid_items = [
            {"name": "只有名字"},
            {"ip": "1.1.1.1"},
            {"ip": "1.1.1.1", "port": 0},
            {"ip": "1.1.1.1", "port": 70000},
            {"ip": "not-an-ip", "port": 18000},
        ]
        for item in invalid_items:
            with self.subTest(item=item), self.assertRaises(TargetError):
                parse_targets({"servers": [item]})

    def test_name_is_ignored_for_matching_and_deduplication(self) -> None:
        targets = parse_targets(
            {
                "servers": [
                    {"name": "旧名字", "ip": "1.1.1.1", "port": 18000},
                    {"name": "新名字", "ip": "1.1.1.1", "port": 18000},
                ]
            }
        )
        self.assertEqual(len(targets), 1)
        self.assertEqual(targets[0].label, "1.1.1.1:18000")

    def test_same_endpoint_with_different_tokens_is_kept(self) -> None:
        targets = parse_targets(
            {
                "servers": [
                    {"ip": "1.1.1.1", "port": 18000, "token": "token-a"},
                    {"ip": "1.1.1.1", "port": 18000, "token": "token-b"},
                ]
            }
        )
        self.assertEqual(len(targets), 2)
        self.assertEqual({target.token for target in targets}, {"token-a", "token-b"})

    def test_invalid_values_raise_clear_errors(self) -> None:
        with self.assertRaises(TargetError):
            parse_targets({"servers": [{"ip": "1.1.1.1", "port": 18000, "region": "mars"}]})
        with self.assertRaises(TargetError):
            parse_targets({"servers": [{"ip": "1.1.1.1", "port": 18000, "platform": "N64"}]})
        with self.assertRaises(TargetError):
            parse_targets({"servers": [{"ip": "not-an-ip", "port": 18000}]})

    def test_same_endpoint_in_different_regions_is_kept(self) -> None:
        targets = parse_targets(
            {
                "servers": [
                    {"ip": "1.1.1.1", "port": 18000, "region": "ap-east-1"},
                    {"ip": "1.1.1.1", "port": 18000, "region": "ap-southeast-1"},
                ]
            }
        )
        self.assertEqual(len(targets), 2)
        self.assertNotEqual(targets[0].key, targets[1].key)

    def test_select_by_index_or_ip(self) -> None:
        targets = parse_targets(
            {
                "servers": [
                    {"ip": "1.1.1.1", "port": 18000},
                    {"ip": "2.2.2.2", "port": 18001},
                ]
            }
        )
        self.assertEqual(select_targets(targets, "2")[0].label, "2.2.2.2:18001")
        self.assertEqual(select_targets(targets, "2.2.2.2")[0].label, "2.2.2.2:18001")
        self.assertEqual(
            select_targets(targets, "2.2.2.2:18001")[0].label, "2.2.2.2:18001"
        )
        with self.assertRaises(TargetError):
            select_targets(targets, "不存在")

    def test_schema_uses_ip_port_only(self) -> None:
        schema = json.loads(
            (ROOT / "_conf_schema.json").read_text(encoding="utf-8")
        )
        self.assertNotIn("match_mode", schema)
        self.assertNotIn("server_name", schema)
        self.assertNotIn("server_ip", schema)
        self.assertNotIn("server_port", schema)
        self.assertNotIn("klei_token", schema)
        self.assertNotIn("extra_servers", schema)
        self.assertEqual(schema["servers"]["type"], "template_list")
        items = schema["servers"]["templates"]["server"]["items"]
        self.assertNotIn("name", items)
        self.assertIn("ip", items)
        self.assertIn("port", items)
        self.assertIn("options", items["region"])
        self.assertIn("options", items["platform"])
        self.assertEqual(schema["subscriptions"]["type"], "template_list")
        sub_items = schema["subscriptions"]["templates"]["subscription"]["items"]
        self.assertEqual(set(sub_items), {"target", "status", "join"})


class StoreTests(unittest.TestCase):
    def test_enrich_players_updates_ku_mapping(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = PluginStore.__new__(PluginStore)
            store._dir = Path(tmp)
            store.ku_by_name = {}
            player = LobbyPlayer(name="Alice", userid="KU_alice")
            store.enrich_players([player])
            self.assertEqual(store.ku_by_name, {"Alice": "KU_alice"})
            self.assertEqual(
                (store._dir / "player.txt").read_text(encoding="utf-8"),
                "KU_alice=Alice\n",
            )

            missing_id = LobbyPlayer(name="Alice")
            store.enrich_players([missing_id])
            self.assertEqual(missing_id.userid, "KU_alice")

    def test_adopt_rename_updates_ku_mapping(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = PluginStore.__new__(PluginStore)
            store._dir = Path(tmp)
            store.ku_by_name = {"Alice": "KU_alice"}
            player = LobbyPlayer(name="Alicia", userid="KU_alice")
            self.assertEqual(store.adopt_rename(player), "Alice")
            self.assertEqual(store.ku_by_name, {"Alicia": "KU_alice"})

    def test_canonical_umo_folds_group_session(self) -> None:
        self.assertEqual(
            canonical_umo("platform:GroupMessage:user_123"),
            "platform:GroupMessage:123",
        )


class SubscriptionStoreTests(unittest.IsolatedAsyncioTestCase):
    async def test_subscription_modes_are_saved_per_session(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = PluginStore.__new__(PluginStore)
            store._dir = Path(tmp)
            store._subs_path = store._dir / "subscriptions.json"
            store._lock = asyncio.Lock()
            store.subscriptions = []

            self.assertEqual(
                await store.bind_subscription(
                    "platform:GroupMessage:1", status=True, join=False
                ),
                "added",
            )
            self.assertEqual(
                await store.bind_subscription(
                    "platform:GroupMessage:2", status=True, join=True
                ),
                "added",
            )
            self.assertEqual(
                await store.bind_subscription(
                    "platform:GroupMessage:3", status=False, join=True
                ),
                "added",
            )
            settings = {
                sub.target: (sub.status, sub.join)
                for sub in store.list_subscription_settings()
            }
            self.assertEqual(
                settings,
                {
                    "platform:GroupMessage:1": (True, False),
                    "platform:GroupMessage:2": (True, True),
                    "platform:GroupMessage:3": (False, True),
                },
            )

            self.assertEqual(
                await store.bind_subscription(
                    "platform:GroupMessage:1", status=False, join=True
                ),
                "updated",
            )
            self.assertEqual(
                await store.bind_subscription(
                    "platform:GroupMessage:1", status=False, join=True
                ),
                "already",
            )
            data = json.loads(
                (Path(tmp) / "subscriptions.json").read_text(encoding="utf-8")
            )
            self.assertEqual(len(data["sessions"]), 3)
            self.assertEqual(
                data["sessions"][0],
                {
                    "target": "platform:GroupMessage:1",
                    "status": False,
                    "join": True,
                },
            )

    async def test_old_subscription_list_migrates_to_all(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "subscriptions.json"
            path.write_text(
                json.dumps({"sessions": ["platform:GroupMessage:user_123"]}),
                encoding="utf-8",
            )
            store = PluginStore.__new__(PluginStore)
            store._dir = Path(tmp)
            store._subs_path = path
            store._lock = asyncio.Lock()
            store.subscriptions = []
            store._load_subscriptions()
            settings = store.list_subscription_settings()
            self.assertEqual(len(settings), 1)
            self.assertEqual(settings[0].target, "platform:GroupMessage:123")
            self.assertTrue(settings[0].status)
            self.assertTrue(settings[0].join)
            data = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(
                data["sessions"],
                [
                    {
                        "target": "platform:GroupMessage:123",
                        "status": True,
                        "join": True,
                    }
                ],
            )

    async def test_replace_subscriptions_from_config(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = PluginStore.__new__(PluginStore)
            store._dir = Path(tmp)
            store._subs_path = store._dir / "subscriptions.json"
            store._lock = asyncio.Lock()
            store.subscriptions = []
            await store.replace_subscriptions(
                [
                    Subscription(
                        "platform:GroupMessage:1", status=True, join=False
                    ),
                    Subscription(
                        "platform:GroupMessage:2", status=False, join=True
                    ),
                ],
                config_synced=True,
            )
            self.assertTrue(store.config_synced)
            self.assertEqual(
                [(s.target, s.status, s.join) for s in store.list_subscription_settings()],
                [
                    ("platform:GroupMessage:1", True, False),
                    ("platform:GroupMessage:2", False, True),
                ],
            )
            data = json.loads(
                (Path(tmp) / "subscriptions.json").read_text(encoding="utf-8")
            )
            self.assertTrue(data["config_synced"])
            self.assertEqual(len(data["sessions"]), 2)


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
        self.assertNotIn("饥荒玩家", commands)
        self.assertNotIn("dst_players", {a for aliases in commands.values() for a in aliases})
        self.assertIn("dst_subscribe", commands["饥荒订阅"])
        self.assertIn("dst_unsubscribe", commands["饥荒取消订阅"])


class LobbyTests(unittest.IsolatedAsyncioTestCase):
    def test_exact_ip_and_port_filter(self) -> None:
        server = LobbyServer(name="room", addr="1.1.1.1", port=18000)
        self.assertEqual(match_servers([server], ip="1.1.1.1", port=18000), [server])
        self.assertEqual(match_servers([server], ip="2.2.2.2", port=18000), [])
        self.assertEqual(match_servers([server], ip="1.1.1.1", port=18001), [])
        self.assertEqual(match_servers([server], ip="1.1.1.1", port=0), [])

    def test_room_key_uses_host_ip_and_port(self) -> None:
        old = _server("old-row", "room", "1.1.1.1", 10999)
        restarted = _server("new-row", "room", "1.1.1.1", 10999)
        other_port = _server("other-port", "room", "1.1.1.1", 10998)
        other_ip = _server("other-ip", "room", "2.2.2.2", 10999)
        self.assertEqual(_room_key(old), "net:1.1.1.1:10999")
        self.assertEqual(_room_key(restarted), _room_key(old))
        self.assertNotEqual(_room_key(other_port), _room_key(old))
        self.assertNotEqual(_room_key(other_ip), _room_key(old))

        hosted_old = _server(
            "hosted-old", "room", "1.1.1.1", 10999, host="pds-g^KU_room^"
        )
        hosted_restarted = _server(
            "hosted-new", "room", "1.1.1.1", 10999, host="pds-g^KU_room^"
        )
        hosted_other_ip = _server(
            "hosted-other-ip", "room", "2.2.2.2", 10999, host="pds-g^KU_room^"
        )
        self.assertEqual(
            _room_key(hosted_old), "host:KU_room|net:1.1.1.1:10999"
        )
        self.assertEqual(_room_key(hosted_restarted), _room_key(hosted_old))
        self.assertNotEqual(_room_key(hosted_other_ip), _room_key(hosted_old))

        # 配置端口 0 已禁止；大厅自身缺失端口时才回退 row_id。
        missing_port = _server("missing-port-row", "room", "1.1.1.1", 0)
        self.assertEqual(_room_key(missing_port), "id:missing-port-row")

    def test_exact_ip_port_matching(self) -> None:
        rooms = [
            LobbyServer(name="早八的世界", addr="1.1.1.1", port=18000),
            LobbyServer(name="早八的洞穴", addr="1.1.1.1", port=18001),
            LobbyServer(name="早八二号", addr="2.2.2.2", port=18000),
            LobbyServer(name="夜猫", addr="1.1.1.1", port=18002),
        ]
        by_ip_port = match_servers(rooms, ip="1.1.1.1", port=18000)
        self.assertEqual([s.name for s in by_ip_port], ["早八的世界"])
        same_port_other_ip = match_servers(rooms, ip="2.2.2.2", port=18000)
        self.assertEqual([s.name for s in same_port_other_ip], ["早八二号"])
        self.assertEqual(match_servers(rooms, ip="1.1.1.1", port=0), [])

    async def test_list_fetched_once_per_cycle(self) -> None:
        client = ListClient()
        cache = {}
        a, _ = await client.find_all_servers(
            region="ap-east-1",
            platform="Steam",
            ip="1.1.1.1",
            port=1,
            cache=cache,
        )
        b, _ = await client.find_all_servers(
            region="ap-east-1",
            platform="Steam",
            ip="1.1.1.1",
            port=2,
            cache=cache,
        )
        self.assertEqual(len(a), 1)
        self.assertEqual(len(b), 1)
        self.assertEqual(client.misses, 1)

    async def test_concurrent_list_requests_share_cache(self) -> None:
        client = ListClient()
        cache = {}
        results = await asyncio.gather(
            client.find_all_servers(
                region="ap-east-1",
                platform="Steam",
                ip="1.1.1.1",
                port=1,
                cache=cache,
            ),
            client.find_all_servers(
                region="ap-east-1",
                platform="Steam",
                ip="1.1.1.1",
                port=2,
                cache=cache,
            ),
        )
        self.assertEqual([len(rows) for rows, _ in results], [1, 1])
        self.assertEqual(client.misses, 1)

    def test_parse_mods_info_groups_of_five(self) -> None:
        mods = parse_mods_info(
            [
                "workshop-1",
                "Show Me (中文)",
                "1.0.0",
                "1.0.0",
                True,
                "workshop-2",
                "布酱冰箱",
                "2.1.0",
                "2.1.0",
                False,
                "tail",
            ]
        )
        self.assertEqual(len(mods), 2)
        self.assertEqual(mods[0].workshop_id, "workshop-1")
        self.assertEqual(mods[0].name, "Show Me (中文)")
        self.assertEqual(mods[0].version, "1.0.0")
        self.assertTrue(mods[0].enabled)
        self.assertFalse(mods[1].enabled)

        server = LobbyServer()
        apply_details(
            server,
            {
                "mods_info": [
                    "workshop-3",
                    "永恒新界-核心",
                    "0.9.60",
                    "0.9.60",
                    True,
                ]
            },
        )
        self.assertEqual([mod.name for mod in server.mods_info], ["永恒新界-核心"])
        self.assertTrue(server.mods)

    async def test_primary_region_failure_is_not_treated_as_not_found(self) -> None:
        client = RegionListClient(
            {"ap-southeast-1": [], "us-east-1": [], "eu-central-1": []},
            failing_regions={"ap-east-1"},
        )
        with self.assertRaises(LobbyError):
            await client.find_all_servers(
                region="ap-east-1",
                platform="Steam",
                ip="1.1.1.1",
                port=18000,
                cache={},
            )

    async def test_auto_region_partial_failure_without_match_raises(self) -> None:
        client = RegionListClient(
            {"ap-southeast-1": [], "us-east-1": [], "eu-central-1": []},
            failing_regions={"ap-east-1"},
        )
        with self.assertRaises(LobbyError):
            await client.find_all_servers(
                region="auto",
                platform="Steam",
                ip="1.1.1.1",
                port=18000,
                cache={},
            )

    async def test_primary_region_ok_without_match_returns_empty(self) -> None:
        client = RegionListClient(
            {"ap-east-1": []},
            failing_regions={"ap-southeast-1", "us-east-1", "eu-central-1"},
        )
        rows, _ = await client.find_all_servers(
            region="ap-east-1",
            platform="Steam",
            ip="1.1.1.1",
            port=18000,
            cache={},
        )
        self.assertEqual(rows, [])

    async def test_fallback_region_still_finds_room_when_primary_fails(self) -> None:
        room = LobbyServer(name="A", addr="1.1.1.1", port=18000)
        client = RegionListClient(
            {"ap-southeast-1": [room]},
            failing_regions={"ap-east-1"},
        )
        rows, region = await client.find_all_servers(
            region="ap-east-1",
            platform="Steam",
            ip="1.1.1.1",
            port=18000,
            cache={},
        )
        self.assertEqual(rows, [room])
        self.assertEqual(region, "ap-southeast-1")


class FakeClient:
    def __init__(self, rows: list[LobbyServer]) -> None:
        self.rows = rows
        self.players: dict[str, list[dict[str, str]]] = {}
        self.fail_endpoints: set[tuple[str, int]] = set()
        self.detail_calls: list[tuple[str, str, str]] = []

    async def find_all_servers(
        self,
        *,
        region,
        platform,
        ip,
        port,
        cache=None,
    ):
        if (ip, port) in self.fail_endpoints:
            raise LobbyError("boom")
        matched = match_servers(self.rows, ip=ip, port=port)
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
    "notify_join_leave": True,
    "notify_online_offline": True,
    "offline_threshold": 3,
    "poll_interval": 45,
    "region": "ap-east-1",
    "platform": "Steam",
}


class ModeMonitorTests(unittest.IsolatedAsyncioTestCase):
    async def test_ip_port_monitors_all_and_deduplicates(self) -> None:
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
                    "ip": "192.0.2.10",
                    "port": 10999,
                    "token": "pds-g^KU_a^a",
                },
                {
                    "ip": "192.0.2.10",
                    "port": 20999,
                    "token": "pds-g^KU_b^b",
                },
                {
                    "ip": "198.51.100.20",
                    "port": 10999,
                    "token": "pds-g^KU_d^primary",
                },
                # 完全重复的规则应在房间层面去重。
                {
                    "ip": "192.0.2.10",
                    "port": 10999,
                    "token": "pds-g^KU_a^a",
                },
            ],
        )
        client = FakeClient(rows)
        coordinator = MonitorCoordinator(Store())
        self.assertEqual(await coordinator.poll(config, client), [])
        self.assertEqual(
            set(coordinator.monitors),
            {
                "host:KU_a|net:192.0.2.10:10999",
                "host:KU_b|net:192.0.2.10:20999",
                "host:KU_d|net:198.51.100.20:10999",
            },
        )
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
        self.assertIn(
            "\n> \\+ Alice(威尔逊)-KU_alice 进入服务器",
            messages[0],
        )
        self.assertNotIn("当前在线 1/6**", messages[0])
        self.assertIn("\n· Alice(威尔逊)-KU_alice", messages[0])
        self.assertIn("Alice", messages[0])
        self.assertEqual(
            coordinator.monitors["host:KU_b|net:192.0.2.10:20999"].snapshot.players,
            {},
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

        client = ConcurrentClient(
            [_server("r1", "A", port=18001), _server("r2", "B", port=18002)]
        )
        coordinator = MonitorCoordinator(Store())
        config = dict(
            BASE_CONFIG,
            servers=[
                {"ip": "1.1.1.1", "port": 18001},
                {"ip": "1.1.1.1", "port": 18002},
            ],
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

        client = ConcurrentDetailClient(
            [_server("r1", "A", port=18001), _server("r2", "B", port=18002)]
        )
        coordinator = MonitorCoordinator(Store())
        config = dict(
            BASE_CONFIG,
            servers=[
                {"ip": "1.1.1.1", "port": 18001, "token": "token-a"},
                {"ip": "1.1.1.1", "port": 18002, "token": "token-b"},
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

        client = ConcurrentDetailClient(
            [_server("r1", "A", port=18001), _server("r2", "B", port=18002)]
        )
        coordinator = MonitorCoordinator(Store())
        config = dict(
            BASE_CONFIG,
            servers=[
                {"ip": "1.1.1.1", "port": 18001, "token": "token-a"},
                {"ip": "1.1.1.1", "port": 18002, "token": "token-b"},
            ],
        )
        await coordinator.poll(config, client)
        self.assertGreaterEqual(client.max_active, 2)

    async def test_ip_port_monitors_exact_endpoints(self) -> None:
        rows = [
            _server("r1", "一档", "1.1.1.1", 10999),
            _server("r2", "二档", "1.1.1.1", 20999),
            _server("r3", "三档", "2.2.2.2", 10999),
        ]
        config = dict(
            BASE_CONFIG,
            servers=[
                {"ip": "1.1.1.1", "port": 10999},
                {"ip": "1.1.1.1", "port": 20999},
            ],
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

    async def test_exact_port_filters_and_deduplicates(self) -> None:
        rows = [
            _server("r1", "早八的世界", "1.1.1.1", 10999),
            _server("r2", "早八的洞穴", "1.1.1.1", 10998),
            _server("r3", "早八的世界", "2.2.2.2", 10999),
        ]
        config = dict(
            BASE_CONFIG,
            servers=[
                {"ip": "1.1.1.1", "port": 10999},
                {"ip": "1.1.1.1", "port": 10998},
                {"ip": "1.1.1.1", "port": 10999},
            ],
        )
        client = FakeClient(rows)
        coordinator = MonitorCoordinator(Store())
        self.assertEqual(await coordinator.poll(config, client), [])
        self.assertEqual(
            set(coordinator.monitors),
            {"net:1.1.1.1:10999", "net:1.1.1.1:10998"},
        )
        self.assertEqual(client.detail_calls, [])

    async def test_tokens_are_used_for_exact_endpoints(self) -> None:
        rows = [
            _server("r1", "早八一档", port=18001, host="pds-g^KU_a^"),
            _server("r2", "早八二档", port=18002, host="pds-g^KU_b^"),
        ]
        config = dict(
            BASE_CONFIG,
            servers=[
                {
                    "ip": "1.1.1.1",
                    "port": 18001,
                    "token": "pds-g^KU_a^secret",
                },
                {
                    "ip": "1.1.1.1",
                    "port": 18002,
                    "token": "pds-g^KU_b^secret",
                },
            ],
        )
        client = FakeClient(rows)
        coordinator = MonitorCoordinator(Store())
        views, error = await coordinator.query(config, client)
        self.assertEqual(error, "")
        self.assertEqual(len(views), 2)
        self.assertTrue(all(not view.token_warning for view in views))
        self.assertEqual(
            [(row_id, token) for _, row_id, token in client.detail_calls],
            [
                ("r1", "pds-g^KU_a^secret"),
                ("r2", "pds-g^KU_b^secret"),
            ],
        )

    async def test_single_room_keeps_message_format(self) -> None:
        rows = [_server("r1", "A", host="pds-g^KU_a^")]
        config = dict(
            BASE_CONFIG,
            servers=[
                {
                    "ip": "1.1.1.1",
                    "port": 18000,
                    "token": "pds-g^KU_a^one",
                }
            ],
        )
        client = FakeClient(rows)
        coordinator = MonitorCoordinator(Store())
        self.assertEqual(await coordinator.poll(config, client), [])
        client.players["r1"] = [_player("Alice", "KU_alice")]
        messages = await coordinator.poll(config, client)
        self.assertEqual(len(messages), 1)
        self.assertTrue(messages[0].startswith("**[饥荒]**"))
        self.assertNotIn("饥荒·", messages[0])

    async def test_push_messages_carry_kind(self) -> None:
        rows = [_server("r1", "A", "1.1.1.1", 18001, host="pds-g^KU_a^")]
        client = FakeClient(rows)
        config = dict(
            BASE_CONFIG,
            offline_threshold=1,
            servers=[
                {
                    "ip": "1.1.1.1",
                    "port": 18001,
                    "token": "pds-g^KU_a^one",
                }
            ],
        )
        coordinator = MonitorCoordinator(Store())
        await coordinator.poll(config, client)
        client.players["r1"] = [_player("Alice", "KU_alice")]
        join_messages = await coordinator.poll(config, client)
        self.assertTrue(join_messages)
        self.assertTrue(all(msg.kind == "join" for msg in join_messages))
        client.rows = []
        offline_messages = await coordinator.poll(config, client)
        self.assertEqual(len(offline_messages), 1)
        self.assertEqual(offline_messages[0].kind, "status")

    async def test_failed_rule_does_not_confirm_offline(self) -> None:
        rows = [
            _server("r1", "A", port=18001),
            _server("r2", "B", port=18002),
        ]
        config = dict(
            BASE_CONFIG,
            servers=[
                {"ip": "1.1.1.1", "port": 18001},
                {"ip": "1.1.1.1", "port": 18002},
            ],
            offline_threshold=2,
        )
        client = FakeClient(rows)
        coordinator = MonitorCoordinator(Store())
        self.assertEqual(await coordinator.poll(config, client), [])

        client.fail_endpoints.add(("1.1.1.1", 18002))
        await coordinator.poll(config, client)
        await coordinator.poll(config, client)
        await coordinator.poll(config, client)
        self.assertTrue(coordinator.monitors["net:1.1.1.1:18002"].snapshot.found)

        client.fail_endpoints.clear()
        client.rows = [rows[0]]
        first = await coordinator.poll(config, client)
        self.assertEqual(first, [])
        second = await coordinator.poll(config, client)
        self.assertEqual(len(second), 1)
        self.assertIn("**[饥荒·B]**", second[0])
        self.assertIn("\n· **已下线**", second[0])
        self.assertIn("已下线", second[0])
        self.assertNotIn("「B」", second[0])
        self.assertFalse(coordinator.monitors["net:1.1.1.1:18002"].snapshot.found)

    async def test_list_403_does_not_mark_room_offline(self) -> None:
        room = _server("r1", "A", "1.1.1.1", 18000)
        client = RegionListClient({"ap-east-1": [room]})
        config = dict(
            BASE_CONFIG,
            offline_threshold=2,
            servers=[{"ip": "1.1.1.1", "port": 18000}],
        )
        coordinator = MonitorCoordinator(Store())
        await coordinator.poll(config, client)
        key = next(iter(coordinator.monitors))
        self.assertTrue(coordinator.monitors[key].snapshot.found)

        client.failing_regions.add("ap-east-1")
        client.rows_by_region = {}
        for _ in range(3):
            self.assertEqual(await coordinator.poll(config, client), [])
        self.assertTrue(coordinator.monitors[key].snapshot.found)

    async def test_detail_403_keeps_snapshot_and_resumes_pushes(self) -> None:
        class DetailFailClient(FakeClient):
            def __init__(self, rows):
                super().__init__(rows)
                self.fail_details = False

            async def fetch_details(self, region, row_id, token):
                if self.fail_details:
                    raise LobbyError("无法读取房间详情：大厅详情 HTTP 403")
                return await super().fetch_details(region, row_id, token)

        rows = [_server("r1", "A", "1.1.1.1", 18000, host="pds-g^KU_a^")]
        rows[0].connected = 1
        client = DetailFailClient(rows)
        client.players["r1"] = [_player("Alice", "KU_alice")]
        config = dict(
            BASE_CONFIG,
            servers=[
                {
                    "ip": "1.1.1.1",
                    "port": 18000,
                    "token": "pds-g^KU_a^one",
                }
            ],
        )
        coordinator = MonitorCoordinator(Store())
        await coordinator.poll(config, client)
        key = next(iter(coordinator.monitors))
        self.assertEqual(
            set(coordinator.monitors[key].snapshot.players), {"KU_alice"}
        )

        client.fail_details = True
        client.players["r1"] = [
            _player("Alice", "KU_alice"),
            _player("Bob", "KU_bob"),
        ]
        self.assertEqual(await coordinator.poll(config, client), [])
        self.assertEqual(
            set(coordinator.monitors[key].snapshot.players), {"KU_alice"}
        )

        client.fail_details = False
        messages = await coordinator.poll(config, client)
        self.assertTrue(
            any("Bob" in text and "进入服务器" in text for text in messages)
        )

    async def test_restart_with_new_row_id_reuses_host_ip_port_monitor(self) -> None:
        config = dict(
            BASE_CONFIG,
            servers=[{"ip": "1.1.1.1", "port": 10999}],
            offline_threshold=2,
        )
        client = FakeClient(
            [_server("old-row", "room", "1.1.1.1", 10999, host="pds-g^KU_room^")]
        )
        coordinator = MonitorCoordinator(Store())
        self.assertEqual(await coordinator.poll(config, client), [])

        client.rows = []
        self.assertEqual(await coordinator.poll(config, client), [])
        offline = await coordinator.poll(config, client)
        self.assertEqual(len(offline), 1)
        self.assertIn("已下线", offline[0])

        client.rows = [
            _server("new-row", "room", "1.1.1.1", 10999, host="pds-g^KU_room^")
        ]
        online = await coordinator.poll(config, client)
        self.assertEqual(len(online), 1)
        self.assertIn("已上线", online[0])
        key = "host:KU_room|net:1.1.1.1:10999"
        self.assertEqual(set(coordinator.monitors), {key})
        self.assertEqual(coordinator.monitors[key].last_server.row_id, "new-row")

    async def test_room_appearing_after_startup_pushes_online(self) -> None:
        row_a = _server("r1", "A", "1.1.1.1", 18001)
        row_b = _server("r2", "B", "1.1.1.1", 18002)
        client = FakeClient([row_a])
        config = dict(
            BASE_CONFIG,
            servers=[
                {"ip": "1.1.1.1", "port": 18001},
                {"ip": "1.1.1.1", "port": 18002},
            ],
        )
        coordinator = MonitorCoordinator(Store())
        # 启动首轮：A 已在线，静默建立基线；B 尚未上线。
        self.assertEqual(await coordinator.poll(config, client), [])
        self.assertEqual(len(coordinator.monitors), 1)

        # B 在启动之后才上线，应推送上线通知。
        client.rows = [row_a, row_b]
        messages = await coordinator.poll(config, client)
        self.assertEqual(len(messages), 1)
        self.assertIn("饥荒·B", messages[0])
        self.assertIn("已上线", messages[0])
        self.assertEqual(len(coordinator.monitors), 2)

    async def test_startup_all_rules_failed_keeps_baseline_for_first_success(
        self,
    ) -> None:
        rows = [_server("r1", "A", "1.1.1.1", 18001)]
        client = FakeClient(rows)
        config = dict(
            BASE_CONFIG,
            servers=[{"ip": "1.1.1.1", "port": 18001}],
        )
        client.fail_endpoints.add(("1.1.1.1", 18001))
        coordinator = MonitorCoordinator(Store())
        self.assertEqual(await coordinator.poll(config, client), [])
        self.assertEqual(coordinator.monitors, {})

        # 启动首轮全部失败，第一次成功查询仍应作为静默基线。
        client.fail_endpoints.clear()
        self.assertEqual(await coordinator.poll(config, client), [])
        self.assertEqual(len(coordinator.monitors), 1)

    async def test_invalid_config_is_reported_without_crashing(self) -> None:
        client = FakeClient([_server("r1", "A")])
        coordinator = MonitorCoordinator(Store())
        config = dict(
            BASE_CONFIG,
            servers=[{"ip": "1.1.1.1", "port": 0}],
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

    def test_online_appearance_includes_direct_connect(self) -> None:
        server = LobbyServer(
            name="room",
            addr="1.2.3.4",
            port=18000,
            max_connections=8,
        )
        text = _online_appearance(server)
        self.assertEqual(
            text,
            '**[饥荒]** 「room」**已上线**（0/8）。\n'
            "```lua\n"
            'c_connect("1.2.3.4",18000)\n'
            "```",
        )
        self.assertEqual(
            tag_message(text, "room"),
            "**[饥荒·room]**\n"
            "· **已上线**（0/8）。\n"
            "```lua\n"
            'c_connect("1.2.3.4",18000)\n'
            "```",
        )

    def test_multi_room_tag_removes_duplicate_room_name(self) -> None:
        offline = "**[饥荒]** 「room」**已下线**（可能关服、重启或未公开）。"
        self.assertEqual(
            tag_message(offline, "room"),
            "**[饥荒·room]**\n· **已下线**（可能关服、重启或未公开）。",
        )

        online = "**[饥荒]** 「room」**已上线**（2/6）。"
        self.assertEqual(
            tag_message(online, "room（1.1.1.1:10999）"),
            "**[饥荒·room（1.1.1.1:10999）]**\n· **已上线**（2/6）。",
        )

        join = (
            "**[饥荒]** + Alice(威尔逊)-KU_alice **进入服务器**\n"
            "当前在线 2/6\n\n"
            "1. Alice(威尔逊)-KU_alice\n"
            "2. Bob(WX-78)"
        )
        self.assertEqual(
            tag_message(join, "room"),
            "**[饥荒·room]**\n"
            "> \\+ Alice(威尔逊)-KU_alice 进入服务器\n"
            "· Alice(威尔逊)-KU_alice\n"
            "· Bob(WX-78)",
        )

        leave = (
            "**[饥荒]** - Bob(WX-78) **离开服务器**\n"
            "当前在线 1/6\n\n"
            "1. Alice(威尔逊)-KU_alice"
        )
        self.assertEqual(
            tag_message(leave, "room"),
            "**[饥荒·room]**\n"
            "> \\- Bob(WX-78) 离开服务器\n"
            "· Alice(威尔逊)-KU_alice",
        )

    def test_multi_room_multiple_actions_use_separate_quote_lines(self) -> None:
        text = (
            "**[饥荒]** + Xue(薇洛) **进入服务器**\n"
            "**[饥荒]** - Aymilan(沃利) **离开服务器**\n"
            "当前在线 7/8\n\n"
            "1. 翻斗牛爷爷(沃尔夫冈)\n"
            "2. Xue(薇洛)"
        )
        label = "萌新乐园四档欢迎来玩-原版！！群：566155366"
        self.assertEqual(
            tag_message(text, label),
            f"**[饥荒·{label}]**\n"
            "> \\+ Xue(薇洛) 进入服务器\n"
            "> \\- Aymilan(沃利) 离开服务器\n"
            "· 翻斗牛爷爷(沃尔夫冈)\n"
            "· Xue(薇洛)",
        )

    def test_push_action_lines_are_compact(self) -> None:
        server = LobbyServer(name="room", connected=1, max_connections=6)
        player = LobbyPlayer(name="Alice", prefab="wilson", userid="KU_alice")
        self.assertEqual(
            _join_leave_line(server, player, joined=True),
            "**[饥荒]** + Alice(威尔逊)-KU_alice **进入服务器**",
        )
        self.assertEqual(
            _join_leave_line(server, player, joined=False),
            "**[饥荒]** - Alice(威尔逊)-KU_alice **离开服务器**",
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
        self.assertTrue(text.startswith("###### room\n"))
        self.assertIn("> **[生存-冬天(第 28 天，本季剩 8 天)]**", text)
        self.assertIn("> **在线玩家( 0/6 )**", text)
        self.assertIn("> - 无", text)
        self.assertIn('```lua\nc_connect("1.2.3.4",18000)\n```', text)
        self.assertNotIn("| 项目 | 内容 |", text)
        self.assertNotIn("大厅公布地址", text)

        titled = format_status(server, title="room（1.2.3.4:18000）")
        self.assertTrue(titled.startswith("###### room（1.2.3.4:18000）"))
        self.assertNotIn("###### room\n", titled)

        numbered = format_status(server, title="room（1.2.3.4:18000）", index=2)
        self.assertTrue(numbered.startswith("2. **room（1.2.3.4:18000）**\n"))
        self.assertNotIn("######", numbered)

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
        self.assertIn("> **在线玩家( 2/6 )**", text)
        self.assertIn("> - 小白玩家、无网号", text)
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

    def test_status_lists_enabled_mods(self) -> None:
        server = LobbyServer(
            name="room",
            addr="1.2.3.4",
            port=18000,
            max_connections=8,
            mods_info=[
                LobbyMod(
                    workshop_id="workshop-1",
                    name="Show Me (中文)",
                    enabled=True,
                ),
                LobbyMod(
                    workshop_id="workshop-2",
                    name="布酱冰箱",
                    enabled=False,
                ),
                LobbyMod(
                    workshop_id="workshop-3",
                    name="永恒新界-核心",
                    enabled=True,
                ),
            ],
        )
        text = format_status(server)
        self.assertIn(">\n> **模组( 2 )**", text)
        self.assertIn("> - Show Me (中文)、永恒新界-核心", text)
        self.assertNotIn("布酱冰箱", text)


_LIST_BODY = json.dumps(
    {
        "GET": [
            {
                "__rowId": "r1",
                "name": "room",
                "__addr": "192.0.2.10",
                "port": 10999,
            }
        ]
    }
).encode("utf-8")


class _FakeResponse:
    def __init__(
        self, body: bytes = b"", status: int = 200, headers=None
    ) -> None:
        self.status = status
        self.headers = headers or {}
        self._body = body

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc_info):
        return False

    async def read(self) -> bytes:
        return self._body

    async def text(self) -> str:
        return self._body.decode("utf-8", errors="replace")


class _FakeRequest:
    def __init__(self, session: "_FakeSession", url: str) -> None:
        self._session = session
        self._url = url

    async def __aenter__(self):
        return await self._session.enter(self._url)

    async def __aexit__(self, *exc_info):
        return False


class _FakeSession:
    """模拟共享 aiohttp.ClientSession：close() 会取消所有未完成请求。"""

    def __init__(self, handler) -> None:
        self.closed = False
        self.close_calls = 0
        self._handler = handler
        self._pending: list[asyncio.Future] = []

    def get(self, url, proxy=None):
        return _FakeRequest(self, url)

    def post(self, url, json=None, proxy=None, headers=None):
        return _FakeRequest(self, url)

    async def enter(self, url):
        return await self._handler(self, url)

    async def close(self) -> None:
        self.close_calls += 1
        self.closed = True
        for future in self._pending:
            if not future.done():
                future.cancel()


class _FakeSessionClient(LobbyClient):
    """固定返回测试用共享会话，避免失败路径回落到真实网络请求。"""

    def __init__(self, session: _FakeSession) -> None:
        super().__init__()
        self._fake_session = session
        self._session = session

    async def _session_get(self):
        return self._fake_session


def _resolve_future(future: asyncio.Future) -> None:
    if not future.done():
        future.set_result(None)


class SharedSessionTests(unittest.IsolatedAsyncioTestCase):
    async def test_failing_list_request_does_not_close_shared_session(self) -> None:
        loop = asyncio.get_running_loop()
        failing_calls = 0

        async def handler(session, url):
            nonlocal failing_calls
            if "ap-east-1" in url:
                failing_calls += 1
                raise asyncio.TimeoutError()
            pending = loop.create_future()
            session._pending.append(pending)
            loop.call_later(0.02, _resolve_future, pending)
            await pending
            return _FakeResponse(body=_LIST_BODY)

        session = _FakeSession(handler)
        client = _FakeSessionClient(session)
        failed, ok = await asyncio.gather(
            client.fetch_list("ap-east-1", "Steam"),
            client.fetch_list("ap-southeast-1", "Steam"),
            return_exceptions=True,
        )
        self.assertIsInstance(failed, LobbyError)
        self.assertEqual(failing_calls, 2)
        self.assertIsInstance(ok, list)
        self.assertEqual([server.name for server in ok], ["room"])
        self.assertEqual(session.close_calls, 0)
        self.assertFalse(session.closed)

    async def test_failing_detail_request_does_not_close_shared_session(
        self,
    ) -> None:
        calls = 0

        async def handler(session, url):
            nonlocal calls
            calls += 1
            if calls == 1:
                raise asyncio.TimeoutError()
            return _FakeResponse(
                body=json.dumps(
                    {"GET": [{"__rowId": "r1", "name": "room"}]}
                ).encode("utf-8")
            )

        session = _FakeSession(handler)
        client = _FakeSessionClient(session)
        details = await client.fetch_details("ap-east-1", "r1", "token")
        self.assertEqual(details["name"], "room")
        self.assertEqual(calls, 2)
        self.assertEqual(session.close_calls, 0)
        self.assertFalse(session.closed)

    async def test_close_is_idempotent(self) -> None:
        async def handler(session, url):
            return _FakeResponse()

        session = _FakeSession(handler)
        client = LobbyClient()
        client._session = session
        await client.close()
        await client.close()
        self.assertEqual(session.close_calls, 1)
        self.assertTrue(session.closed)
        self.assertIsNone(client._session)


class _EmptyStore:
    config_synced = True

    def list_subscription_settings(self):
        return []


class _FakeLobbyClient:
    def __init__(self) -> None:
        self.closed = False

    async def close(self) -> None:
        self.closed = True


class _ListHandler(logging.Handler):
    def __init__(self) -> None:
        super().__init__(level=logging.WARNING)
        self.messages: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.messages.append(record.getMessage())


def _make_loop_main(monitor) -> Main:
    instance = Main.__new__(Main)
    instance.config = {"poll_interval": 15, "subscriptions": []}
    instance.store = _EmptyStore()
    instance.monitor = monitor
    instance._client = _FakeLobbyClient()
    instance._client_proxy = ""
    instance._task = None
    instance._stopping = False
    return instance


class MonitorLoopTests(unittest.IsolatedAsyncioTestCase):
    async def test_inner_cancelled_error_does_not_stop_loop(self) -> None:
        class FlakyMonitor:
            def __init__(self) -> None:
                self.calls = 0
                self.reached_second = asyncio.Event()

            async def poll(self, config, client):
                self.calls += 1
                if self.calls == 1:
                    raise asyncio.CancelledError()
                self.reached_second.set()
                return []

        monitor = FlakyMonitor()
        main = _make_loop_main(monitor)
        handler = _ListHandler()
        logger = logging.getLogger("astrbot_plugin_dst")
        logger.addHandler(handler)
        real_sleep = asyncio.sleep
        sleeps = 0

        async def fake_sleep(delay, result=None):
            nonlocal sleeps
            sleeps += 1
            if sleeps == 1:
                # 第一轮之后让轮询间隔立即通过，好尽快进入第二轮。
                await real_sleep(0)
                return result
            # 第二轮之后的 sleep 挂起，等待测试取消任务。
            await asyncio.Event().wait()

        try:
            with mock.patch.object(asyncio, "sleep", fake_sleep):
                task = asyncio.create_task(main._monitor_loop())
                try:
                    await asyncio.wait_for(
                        monitor.reached_second.wait(), timeout=2
                    )
                finally:
                    main._stopping = True
                    task.cancel()
                    with self.assertRaises(asyncio.CancelledError):
                        await task
        finally:
            logger.removeHandler(handler)
        self.assertEqual(monitor.calls, 2)
        self.assertTrue(
            any("非主动取消" in message for message in handler.messages),
            handler.messages,
        )

    async def test_terminate_cancels_loop_cleanly(self) -> None:
        class BlockingMonitor:
            def __init__(self) -> None:
                self.started = asyncio.Event()

            async def poll(self, config, client):
                self.started.set()
                await asyncio.Event().wait()

        monitor = BlockingMonitor()
        main = _make_loop_main(monitor)
        client = main._client
        handler = _ListHandler()
        logger = logging.getLogger("astrbot_plugin_dst")
        logger.addHandler(handler)
        try:
            main._task = asyncio.create_task(main._monitor_loop())
            await asyncio.wait_for(monitor.started.wait(), timeout=2)
            await main.terminate()
        finally:
            logger.removeHandler(handler)
        self.assertTrue(main._stopping)
        self.assertIsNone(main._task)
        self.assertTrue(client.closed)
        self.assertEqual(handler.messages, [])


if __name__ == "__main__":
    unittest.main()
