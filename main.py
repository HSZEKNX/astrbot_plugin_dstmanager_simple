import asyncio

from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import AstrMessageEvent, MessageChain, filter
from astrbot.api.star import Context, Star, register

try:
    from dst.lobby import LobbyClient
    from dst.monitor import (
        MonitorCoordinator,
        format_online_players,
        format_status,
        md_escape,
    )
    from dst.store import PluginStore
    from dst.targets import TargetError, select_targets
except ImportError:  # AstrBot 把插件当包加载时
    from .dst.lobby import LobbyClient
    from .dst.monitor import (
        MonitorCoordinator,
        format_online_players,
        format_status,
        md_escape,
    )
    from .dst.store import PluginStore
    from .dst.targets import TargetError, select_targets


HELP_MARKDOWN = """**饥荒助手**

| 指令 | 权限 | 说明 |
| --- | --- | --- |
| `/帮助`、`/dst_help` | 所有人 | 显示本说明 |
| `/饥荒状态`、`/dst_status` | 所有人 | 房间状态、当前在线、连接地址和直连代码 |
| `/饥荒玩家`、`/dst_players` | 所有人 | 只查看当前在线人员 |
| `/饥荒订阅`、`/dst_subscribe` | 管理员 | 订阅当前群或私聊的进出推送 |
| `/饥荒取消订阅`、`/dst_unsubscribe` | 管理员 | 取消当前会话推送 |

多房间时，`/饥荒状态` 和 `/饥荒玩家` 可追加序号、IP 或 `IP:端口`；不填则查看全部房间。
"""

_QUERY_COMMAND_ALIASES = {
    "饥荒状态": ("饥荒状态", "dst_status"),
    "饥荒玩家": ("饥荒玩家", "dst_players"),
}


@register(
    "astrbot_plugin_dst",
    "Kur0Ai1uro",
    "饥荒联机版助手：多房间监测、并发查询、玩家进出推送",
    "1.7.2",
)
class Main(Star):
    def __init__(self, context: Context, config: AstrBotConfig):
        super().__init__(context)
        self.config = config
        self.store = PluginStore()
        self.monitor = MonitorCoordinator(self.store)
        self._client: LobbyClient | None = None
        self._client_proxy = ""
        self._task: asyncio.Task | None = None

    async def initialize(self):
        self._task = asyncio.create_task(self._monitor_loop())
        logger.info("饥荒助手已启动监测任务")

    async def terminate(self):
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None
        if self._client:
            await self._client.close()
            self._client = None

    async def _ensure_client(self) -> LobbyClient:
        proxy = str(self.config.get("http_proxy") or "").strip()
        if self._client is None or self._client_proxy != proxy:
            if self._client is not None:
                await self._client.close()
            self._client = LobbyClient(proxy)
            self._client_proxy = proxy
        return self._client

    async def _monitor_loop(self):
        while True:
            interval = 45
            try:
                interval = max(15, int(self.config.get("poll_interval") or 45))
                messages = await self.monitor.poll(
                    self.config, await self._ensure_client()
                )
                for text in messages:
                    await self._broadcast(text)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.exception(f"饥荒监测循环异常：{exc}")
            await asyncio.sleep(interval)

    async def _broadcast(self, text: str):
        sessions = self.store.list_subscriptions()
        if not sessions:
            return
        for umo in sessions:
            try:
                # 每个会话单独建一条链，避免适配器消费后影响后面的会话。
                chain = MessageChain().message(text)
                if hasattr(chain, "use_markdown"):
                    chain.use_markdown(True)
                sent = await self.context.send_message(umo, chain)
                if sent is False:
                    logger.warning(f"订阅会话没有对应的消息平台，推送被跳过：{umo}")
            except Exception as exc:
                logger.warning(f"向订阅会话推送失败：{umo}：{exc}")

    def _selector(self, event: AstrMessageEvent, first: str, command: str) -> str:
        raw = (getattr(event, "message_str", "") or "").strip()
        raw = raw.lstrip("/／").strip()
        for prefix in _QUERY_COMMAND_ALIASES.get(command, (command,)):
            if raw.startswith(prefix):
                return raw[len(prefix) :].strip() or (first or "").strip()
        return (first or raw).strip()

    async def _query_selected(self, event: AstrMessageEvent, first: str, command: str):
        client = await self._ensure_client()
        rooms, error = await self.monitor.query(self.config, client)
        if error:
            return rooms, [], error
        try:
            selected = select_targets(rooms, self._selector(event, first, command))
        except TargetError as exc:
            return rooms, [], str(exc)
        return rooms, selected, ""

    def _section(self, label: str, text: str, show_label: bool) -> str:
        if not show_label:
            return text
        return f"### {md_escape(label)}\n\n{text}"

    @filter.command("帮助", alias={"饥荒帮助", "dst帮助", "dst_help"})
    async def cmd_help(self, event: AstrMessageEvent):
        """查看饥荒助手可用指令"""
        yield self._md(event, HELP_MARKDOWN)

    @filter.command("饥荒状态", alias={"dst_status"})
    async def cmd_status(self, event: AstrMessageEvent, room: str = ""):
        """查看房间状态与当前在线"""
        rooms, selected, error = await self._query_selected(
            event, room, "饥荒状态"
        )
        if error:
            yield self._md(event, f"**无法查询**\n\n{md_escape(error)}")
            return
        sections = []
        for view in selected:
            sections.append(
                format_status(
                    view.server,
                    token_warning=view.token_warning,
                    title=view.label if len(rooms) > 1 else None,
                )
            )
        yield self._md(event, "\n\n".join(sections))

    @filter.command("饥荒玩家", alias={"dst_players"})
    async def cmd_players(self, event: AstrMessageEvent, room: str = ""):
        """查看当前房间在线人员"""
        rooms, selected, error = await self._query_selected(
            event, room, "饥荒玩家"
        )
        if error:
            yield self._md(event, f"**无法查询**\n\n{md_escape(error)}")
            return
        sections = []
        for view in selected:
            text = format_online_players(
                view.server,
                token_warning=view.token_warning,
            )
            sections.append(self._section(view.label, text, len(rooms) > 1))
        yield self._md(event, "\n\n".join(sections))

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("饥荒订阅", alias={"dst_subscribe"})
    async def cmd_subscribe(self, event: AstrMessageEvent):
        """管理员：订阅本会话的进出推送"""
        status = await self.store.bind_subscription(
            _subscription_target(event), str(event.unified_msg_origin or "")
        )
        if status == "added":
            yield self._md(event, "**已订阅**\n\n进出变化会推到这个会话。")
        elif status == "rebound":
            yield self._md(
                event,
                "**已重新绑定**\n\n这个会话之前记下的推送目标已经失效，进出现在会推到这里。",
            )
        else:
            yield self._md(event, "**已订阅**\n\n这个会话已经订阅过了。")

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("饥荒取消订阅", alias={"dst_unsubscribe"})
    async def cmd_unsubscribe(self, event: AstrMessageEvent):
        """管理员：取消当前群的推送"""
        removed = await self.store.remove_subscription(
            _subscription_target(event), str(event.unified_msg_origin or "")
        )
        if removed:
            yield self._md(event, "**已取消订阅**")
        else:
            yield self._md(event, "**未订阅**\n\n这个会话本来就没有订阅。")

    @staticmethod
    def _md(event: AstrMessageEvent, text: str):
        result = event.plain_result(text)
        if hasattr(result, "use_markdown"):
            result.use_markdown(True)
        return result


def _subscription_target(event) -> str:
    """推送目标用群号或私聊对象，不用隔离对话改写后的会话号。"""
    platform_id = ""
    get_platform = getattr(event, "get_platform_id", None)
    if callable(get_platform):
        platform_id = str(get_platform() or "")
    message_type = ""
    get_type = getattr(event, "get_message_type", None)
    if callable(get_type):
        kind = get_type()
        message_type = str(getattr(kind, "value", "") or kind or "")
    group_id = ""
    get_group = getattr(event, "get_group_id", None)
    if callable(get_group):
        group_id = str(get_group() or "")
    if platform_id and message_type and group_id:
        return f"{platform_id}:{message_type}:{group_id}"
    raw = str(getattr(event, "unified_msg_origin", "") or "")
    if group_id and raw.count(":") >= 2:
        platform, kind, _session = raw.split(":", 2)
        if platform and kind:
            return f"{platform}:{kind}:{group_id}"
    return raw
