import asyncio
import time

from astrbot.api import AstrBotConfig
from astrbot.api.event import AstrMessageEvent, MessageChain, filter
from astrbot.api.star import Context, Star, register

try:
    from dst.lobby import LobbyClient
    from dst.log import logger
    from dst.monitor import MonitorCoordinator, format_status, md_escape
    from dst.store import PluginStore, Subscription, canonical_umo
    from dst.targets import TargetError, select_targets
except ImportError:  # AstrBot 把插件当包加载时
    from .dst.lobby import LobbyClient
    from .dst.log import logger
    from .dst.monitor import MonitorCoordinator, format_status, md_escape
    from .dst.store import PluginStore, Subscription, canonical_umo
    from .dst.targets import TargetError, select_targets


HELP_MARKDOWN = """**饥荒助手**

| 指令 | 权限 | 说明 |
| --- | --- | --- |
| `/帮助`、`/dst_help` | 所有人 | 显示本说明 |
| `/饥荒状态`、`/dst_status` | 所有人 | 房间状态、当前在线、连接地址和直连代码 |
| `/饥荒订阅`、`/dst_subscribe` | 管理员 | 订阅本会话推送（全部 / 房间状态 / 玩家进出） |
| `/饥荒取消订阅`、`/dst_unsubscribe` | 管理员 | 取消当前会话推送 |

多房间时，`/饥荒状态` 可追加序号、IP 或 `IP:端口`；不填则查看全部房间。
订阅：`/饥荒订阅 全部`、`/饥荒订阅 房间状态`、`/饥荒订阅 玩家进出`，不带参数默认全部。
"""

_QUERY_COMMAND_ALIASES = {
    "饥荒状态": ("饥荒状态", "dst_status"),
}

_SUBSCRIBE_MODES = {
    "": ("all", "全部（房间状态 + 玩家进出）", True, True),
    "全部": ("all", "全部（房间状态 + 玩家进出）", True, True),
    "房间状态": ("status", "房间状态", True, False),
    "玩家进出": ("join", "玩家进出", False, True),
}

# 单轮查询 / 推送的最长等待秒数。超过就放弃这一轮，避免请求挂死时监测循环永久停摆。
ROUND_TIMEOUT_MIN = 180
# 关闭旧大厅客户端的等待上限，超时直接丢弃，避免被挂死的请求拖住。
CLIENT_CLOSE_TIMEOUT = 5


def _swallow_task_exception(task: asyncio.Task) -> None:
    """被放弃的任务稍后报错时取走异常，避免 asyncio 打印未处理异常。"""
    if task.cancelled():
        return
    try:
        task.exception()
    except Exception:
        pass


def _preview(text: str, limit: int = 60) -> str:
    """把推送正文压成单行短文本，便于复盘核对当时发了什么。"""
    flat = " ".join(str(text or "").split())
    return flat if len(flat) <= limit else flat[:limit] + "…"


@register(
    "astrbot_plugin_dst",
    "Kur0Ai1uro",
    "饥荒联机版助手：多房间监测、并发查询、玩家进出推送",
    "1.7.3",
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
        self._stopping = False

    async def initialize(self):
        await self._sync_subscriptions_from_config()
        self._stopping = False
        self._task = asyncio.create_task(self._monitor_loop())
        interval = max(15, int(self.config.get("poll_interval") or 45))
        threshold = max(1, int(self.config.get("offline_threshold") or 3))
        proxy = str(self.config.get("http_proxy") or "").strip()
        servers = self.config.get("servers")
        server_count = len(servers) if isinstance(servers, list) else 0
        logger.info(
            f"饥荒助手已启动监测任务：服务器 {server_count} 个，"
            f"订阅会话 {len(self.store.list_subscription_settings())} 个，"
            f"轮询间隔 {interval} 秒，离线阈值 {threshold} 次，"
            f"推送上下线={'开' if self.config.get('notify_online_offline', True) else '关'}，"
            f"推送进出={'开' if self.config.get('notify_join_leave', True) else '关'}，"
            f"代理={'已配置' if proxy else '未使用'}"
        )

    async def terminate(self):
        self._stopping = True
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
        logger.info("饥荒助手已停止监测任务")

    def _config_subscriptions(self) -> list[Subscription] | None:
        raw = self.config.get("subscriptions")
        if not isinstance(raw, list):
            return None
        entries: list[Subscription] = []
        seen: set[str] = set()
        for item in raw:
            if not isinstance(item, dict):
                continue
            target = str(item.get("target") or "").strip()
            if not target:
                continue
            canon = canonical_umo(target)
            if not canon or canon in seen:
                continue
            seen.add(canon)
            entries.append(
                Subscription(
                    canon,
                    status=_config_bool(item.get("status"), True),
                    join=_config_bool(item.get("join"), True),
                )
            )
        return entries

    @staticmethod
    def _subscription_snapshot(
        entries: list[Subscription],
    ) -> list[tuple[str, bool, bool]]:
        return [(sub.target, sub.status, sub.join) for sub in entries]

    async def _sync_subscriptions_from_config(self) -> None:
        config_entries = self._config_subscriptions()
        if config_entries is None:
            return
        store_entries = self.store.list_subscription_settings()
        if not self.store.config_synced:
            if config_entries:
                await self.store.replace_subscriptions(
                    config_entries, config_synced=True
                )
                logger.info(
                    f"已从 AstrBot 配置载入 {len(config_entries)} 个会话订阅"
                )
            else:
                await self.store.replace_subscriptions(
                    store_entries, config_synced=True
                )
                if store_entries:
                    logger.info(
                        f"已把 {len(store_entries)} 个已有订阅同步到 AstrBot 配置"
                    )
        elif self._subscription_snapshot(
            config_entries
        ) != self._subscription_snapshot(store_entries):
            await self.store.replace_subscriptions(
                config_entries, config_synced=True
            )
            logger.info(
                f"已从 AstrBot 配置更新会话订阅：{len(config_entries)} 个"
            )
        await self._save_subscriptions_to_config()

    async def _save_subscriptions_to_config(self) -> None:
        entries = self.store.list_subscription_settings()
        desired = [
            {
                "__template_key": "subscription",
                "target": sub.target,
                "status": sub.status,
                "join": sub.join,
            }
            for sub in entries
        ]
        if self.config.get("subscriptions") == desired:
            return
        self.config["subscriptions"] = desired
        save = getattr(self.config, "save_config", None)
        if not callable(save):
            return
        try:
            result = save()
            if asyncio.iscoroutine(result):
                await result
        except Exception as exc:
            logger.warning(f"保存订阅到 AstrBot 配置失败：{exc}")

    async def _ensure_client(self) -> LobbyClient:
        proxy = str(self.config.get("http_proxy") or "").strip()
        if self._client is None or self._client_proxy != proxy:
            if self._client is not None:
                await self._client.close()
            self._client = LobbyClient(proxy)
            self._client_proxy = proxy
            logger.info(
                f"大厅客户端已创建：代理={'已配置' if proxy else '未使用'}"
            )
        return self._client

    async def _guarded(
        self,
        coro,
        timeout: float,
        label: str,
        default,
        *,
        reset_client: bool = False,
    ):
        """限时执行；超时后放弃任务并继续，不等它返回。

        挂死的请求可能卡在无法取消的系统调用里，wait_for 会一直等取消生效，
        所以这里用 asyncio.wait，超时后直接丢弃任务。
        """
        task = asyncio.create_task(coro)
        task.add_done_callback(_swallow_task_exception)
        try:
            done, _pending = await asyncio.wait({task}, timeout=timeout)
        except BaseException:
            task.cancel()
            raise
        if task in done:
            return task.result()
        task.cancel()
        logger.warning(
            f"{label}超过 {timeout:.0f} 秒仍未返回，已放弃本轮"
            f"（{'同时重建大厅客户端' if reset_client else '保留当前客户端'}）"
        )
        if reset_client:
            await self._reset_client()
        return default

    async def _reset_client(self) -> None:
        """丢弃可能已经挂死的大厅客户端：新建实例才有全新的会话和地区锁。"""
        client = self._client
        self._client = None
        self._client_proxy = ""
        if client is None:
            return
        closer = asyncio.create_task(client.close())
        closer.add_done_callback(_swallow_task_exception)
        try:
            await asyncio.wait({closer}, timeout=CLIENT_CLOSE_TIMEOUT)
        except Exception as exc:
            logger.warning(f"关闭旧大厅客户端失败：{exc}")
        if not closer.done():
            closer.cancel()
            logger.warning("旧大厅客户端关闭超时，已直接丢弃")
        else:
            logger.info("旧大厅客户端已关闭，下一轮将新建会话与地区锁")

    async def _monitor_loop(self):
        round_no = 0
        while True:
            interval = 45
            round_no += 1
            try:
                interval = max(15, int(self.config.get("poll_interval") or 45))
                try:
                    await self._sync_subscriptions_from_config()
                except Exception as exc:
                    logger.warning(f"同步订阅配置失败：{exc}")
                logger.debug(f"开始第 {round_no} 轮轮询")
                budget = max(ROUND_TIMEOUT_MIN, interval * 4)
                messages = await self._guarded(
                    self.monitor.poll(self.config, await self._ensure_client()),
                    budget,
                    f"第 {round_no} 轮轮询",
                    [],
                    reset_client=True,
                )
                for message in messages:
                    await self._guarded(
                        self._broadcast(message, getattr(message, "kind", "status")),
                        budget,
                        f"第 {round_no} 轮推送",
                        None,
                    )
            except asyncio.CancelledError:
                task = asyncio.current_task()
                cancelling = getattr(task, "cancelling", None)
                if self._stopping or (cancelling is not None and cancelling()):
                    # 插件卸载或外部主动取消，按预期退出。
                    raise
                # 并发请求等内部流程误抛的取消信号不能让监测任务静默死亡。
                logger.warning(
                    f"监测任务在第 {round_no} 轮收到非主动取消信号，"
                    "记录后继续下一轮轮询"
                )
            except Exception as exc:
                logger.exception(f"饥荒监测循环异常：{exc}")
            await asyncio.sleep(interval)

    async def _broadcast(self, text: str, kind: str = "status"):
        sessions = self.store.list_subscription_settings()
        if not sessions:
            logger.info(
                f"有推送消息（类型={kind}）但没有已订阅的会话，跳过发送："
                f"{_preview(text)}"
            )
            return
        sent = skipped = failed = 0
        for sub in sessions:
            if not sub.wants(kind):
                logger.info(f"订阅会话不接收此类推送（{kind}）：{sub.target}")
                skipped += 1
                continue
            umo = sub.target
            try:
                # 每个会话单独建一条链，避免适配器消费后影响后面的会话。
                chain = MessageChain().message(text)
                if hasattr(chain, "use_markdown"):
                    chain.use_markdown(True)
                result = await self.context.send_message(umo, chain)
                if result is False:
                    logger.warning(f"订阅会话没有对应的消息平台，推送被跳过：{umo}")
                    failed += 1
                else:
                    logger.info(
                        f"已推送消息到订阅会话：{umo}（类型={kind}，"
                        f"send_message 返回={_preview(repr(result), 40)}）："
                        f"{_preview(text)}"
                    )
                    sent += 1
            except Exception as exc:
                logger.warning(
                    f"向订阅会话推送失败：{umo}："
                    f"{type(exc).__name__}：{exc}"
                )
                failed += 1
        logger.info(
            f"推送完成（类型={kind}）：成功 {sent}，跳过 {skipped}，失败 {failed}，"
            f"订阅会话 {len(sessions)} 个"
        )

    def _command_arg(self, event: AstrMessageEvent, first: str, names) -> str:
        raw = (getattr(event, "message_str", "") or "").strip()
        raw = raw.lstrip("/／").strip()
        for prefix in names:
            if raw.startswith(prefix):
                return raw[len(prefix) :].strip() or (first or "").strip()
        return (first or raw).strip()

    def _selector(self, event: AstrMessageEvent, first: str, command: str) -> str:
        raw = (getattr(event, "message_str", "") or "").strip()
        raw = raw.lstrip("/／").strip()
        for prefix in _QUERY_COMMAND_ALIASES.get(command, (command,)):
            if raw.startswith(prefix):
                return raw[len(prefix) :].strip() or (first or "").strip()
        return (first or raw).strip()

    async def _query_selected(self, event: AstrMessageEvent, first: str, command: str):
        started = time.monotonic()
        selector = self._selector(event, first, command)
        logger.info(f"收到查询指令：{command}（房间参数：{selector or '全部'}）")
        client = await self._ensure_client()
        rooms, error = await self.monitor.query(self.config, client)
        if error:
            logger.info(
                f"查询指令 {command} 失败，耗时 "
                f"{(time.monotonic() - started) * 1000:.0f}ms：{error}"
            )
            return rooms, [], error
        try:
            selected = select_targets(rooms, selector)
        except TargetError as exc:
            logger.info(f"查询指令 {command} 参数无法匹配房间：{exc}")
            return rooms, [], str(exc)
        logger.debug(
            f"查询指令 {command} 选中 {len(selected)}/{len(rooms)} 个房间："
            f"{'、'.join(view.label for view in selected)}"
        )
        return rooms, selected, ""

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
        multi = len(rooms) > 1
        room_index = {view.key: i for i, view in enumerate(rooms, 1)}
        for view in selected:
            sections.append(
                format_status(
                    view.server,
                    token_warning=view.token_warning,
                    title=view.label if multi else None,
                    index=room_index.get(view.key) if multi else None,
                )
            )
        yield self._md(event, "\n\n---\n\n".join(sections))

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("饥荒订阅", alias={"dst_subscribe"})
    async def cmd_subscribe(self, event: AstrMessageEvent, mode: str = ""):
        """管理员：订阅本会话推送（全部 / 房间状态 / 玩家进出）"""
        arg = self._command_arg(event, mode, ("饥荒订阅", "dst_subscribe"))
        choice = _SUBSCRIBE_MODES.get(arg)
        if choice is None:
            yield self._md(
                event,
                "**用法**\n\n`/饥荒订阅 全部`\n`/饥荒订阅 房间状态`\n"
                "`/饥荒订阅 玩家进出`\n\n不带参数默认订阅全部。",
            )
            return
        _, label, want_status, want_join = choice
        target = _subscription_target(event)
        status = await self.store.bind_subscription(
            target,
            str(event.unified_msg_origin or ""),
            status=want_status,
            join=want_join,
        )
        logger.info(f"订阅请求：{target}（内容：{label}，结果：{status}）")
        await self._save_subscriptions_to_config()
        if status == "added":
            yield self._md(event, f"**已订阅**\n\n订阅内容：{label}")
        elif status == "updated":
            yield self._md(event, f"**已更新订阅**\n\n订阅内容：{label}")
        elif status == "rebound":
            yield self._md(
                event,
                f"**已重新绑定**\n\n这个会话之前记下的推送目标已经失效，"
                f"现在改为推到这里。\n\n订阅内容：{label}",
            )
        else:
            yield self._md(event, f"**已订阅**\n\n订阅内容：{label}（未变化）")

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("饥荒取消订阅", alias={"dst_unsubscribe"})
    async def cmd_unsubscribe(self, event: AstrMessageEvent):
        """管理员：取消当前群的推送"""
        target = _subscription_target(event)
        removed = await self.store.remove_subscription(
            target, str(event.unified_msg_origin or "")
        )
        logger.info(f"取消订阅请求：{target}（结果：{'已取消' if removed else '本来未订阅'}）")
        if removed:
            await self._save_subscriptions_to_config()
            yield self._md(event, "**已取消订阅**")
        else:
            yield self._md(event, "**未订阅**\n\n这个会话本来就没有订阅。")

    @staticmethod
    def _md(event: AstrMessageEvent, text: str):
        result = event.plain_result(text)
        if hasattr(result, "use_markdown"):
            result.use_markdown(True)
        return result


def _config_bool(value, default: bool = True) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        text = value.strip().lower()
        if text in {"true", "1", "yes", "on"}:
            return True
        if text in {"false", "0", "no", "off"}:
            return False
    return default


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
