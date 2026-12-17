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


@register(
    "astrbot_plugin_dst",
    "Kur0Ai1uro",
    "饥荒联机版助手：大厅监测、玩家进出推送",
    "1.6.0",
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
        if raw.startswith(command):
            return raw[len(command) :].strip() or (first or "").strip()
        return (first or raw).strip()

    async def _query_selected(self, event: AstrMessageEvent, first: str, command: str):
        targets = self.monitor.sync(self.config)
        if not targets:
            return [], [], {}, "请先在 AstrBot 插件配置里填写房间名（或 IP）。"
        try:
            selected = select_targets(targets, self._selector(event, first, command))
        except TargetError as exc:
            return targets, [], {}, str(exc)
        client = await self._ensure_client()
        results = await self.monitor.refresh_many(selected, self.config, client)
        return targets, selected, results, ""

    def _section(self, label: str, text: str, show_label: bool) -> str:
        if not show_label:
            return text
        return f"### {md_escape(label)}\n\n{text}"

    @filter.command("饥荒状态")
    async def cmd_status(self, event: AstrMessageEvent, room: str = ""):
        """查看房间状态与当前在线"""
        targets, selected, results, error = await self._query_selected(
            event, room, "饥荒状态"
        )
        if error:
            yield self._md(event, f"**无法查询**\n\n{md_escape(error)}")
            return
        sections = []
        for target in selected:
            result = results[target.key]
            text = format_status(
                result.server,
                error=result.error,
                token_warning=result.token_warning,
                extra_matches=result.extra_matches,
            )
            sections.append(self._section(target.label, text, len(targets) > 1))
        yield self._md(event, "\n\n".join(sections))

    @filter.command("饥荒玩家")
    async def cmd_players(self, event: AstrMessageEvent, room: str = ""):
        """查看当前房间在线人员"""
        targets, selected, results, error = await self._query_selected(
            event, room, "饥荒玩家"
        )
        if error:
            yield self._md(event, f"**无法查询**\n\n{md_escape(error)}")
            return
        sections = []
        for target in selected:
            result = results[target.key]
            text = format_online_players(
                result.server,
                error=result.error,
                token_warning=result.token_warning,
            )
            sections.append(self._section(target.label, text, len(targets) > 1))
        yield self._md(event, "\n\n".join(sections))

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("饥荒订阅")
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
    @filter.command("饥荒取消订阅")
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
