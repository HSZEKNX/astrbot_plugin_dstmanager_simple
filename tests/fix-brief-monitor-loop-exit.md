# 修复任务：后台轮询因共享 aiohttp 会话关闭与 CancelledError 静默退出而永久停止

- 仓库：`E:\code\other\astrbot_plugin_dstmanager_simple`
- 分支：`release/v1.6.0`，基线提交 `b1d9466`
- 插件版本：`astrbot_plugin_dst` 1.7.3
- 性质：线上故障分析后的修复交接说明（两个相关缺陷，建议同一次修复解决）

## 1. 现象

AstrBot 日志中，插件每约 30 秒输出一次：

```text
[astrbot_plugin_dst] [INFO] 轮询完成：匹配房间 4 个，失败规则 0 条，生成推送 0 条，耗时 1752ms
```

但 2026-12-28 04:31:31 之后，日志中再也没有出现「轮询完成」或「饥荒监测循环异常」，后台监测完全停止：

```text
04:28:55 [INFO] 轮询完成：匹配房间 4 个，失败规则 0 条，生成推送 0 条，耗时 1752ms
04:29:27 [INFO] 轮询完成：匹配房间 4 个，失败规则 0 条，生成推送 0 条，耗时 1822ms
04:29:58 [INFO] 轮询完成：匹配房间 4 个，失败规则 0 条，生成推送 0 条，耗时 1580ms
04:30:49 [WARN] 大厅列表超时或请求失败，将重试一次：ap-southeast-1/Steam：Connection timeout to host https://lobby-v2-cdn.klei.com/ap-southeast-1-Steam.json.gz
04:31:10 [WARN] 大厅列表请求最终失败：ap-southeast-1/Steam：Connection timeout to host https://lobby-v2-cdn.klei.com/ap-southeast-1-Steam.json.gz
04:31:10 [WARN] 查询大厅 ap-southeast-1 失败：大厅列表超时或请求失败：Connection timeout to host https://lobby-v2-cdn.klei.com/ap-southeast-1-Steam.json.gz
04:31:31 [WARN] 大厅列表超时或请求失败，将重试一次：ap-southeast-1/Steam：Connection timeout to host https://lobby-v2-cdn.klei.com/ap-southeast-1-Steam.json.gz
04:31:31 [WARN] 大厅列表超时或请求失败，将重试一次：ap-east-1/Steam：Connection timeout to host https://lobby-v2-cdn.klei.com/ap-east-1-Steam.json.gz
# 此后没有任何 [astrbot_plugin_dst] 日志
```

但 08:38 和 08:39 用户手动执行 `/dst_status` 时，插件仍然成功返回 4 个房间，耗时约 1938ms。说明手动查询路径正常，只有后台 `_monitor_loop` 那个 asyncio Task 已经死掉，并且没有留下异常日志。

## 2. 已确认根因

两个缺陷叠加导致：

### 缺陷一：单次请求网络异常时关闭整个共享 `aiohttp.ClientSession`，误取消其他并发请求

相关代码在 `dst/lobby.py`：

- `LobbyClient` 只有一个共享会话 `self._session`（`LobbyClient.__init__` / `_session_get`，约 134-151 行）。
- 每轮 `MonitorCoordinator.poll()`（`dst/monitor.py:625`）通过 `asyncio.gather` 并发执行 4 条规则查询（`_discover`，`dst/monitor.py:476`），以及并发读取多个房间详情（`update_room`，`dst/monitor.py:690`），所有这些请求全部复用 `LobbyClient` 上的同一个 `ClientSession`。
- `fetch_list` 在捕获 `_NETWORK_ERRORS`（`aiohttp.ClientError`、`asyncio.TimeoutError`、`TimeoutError`）时会调用：

  ```python
  # dst/lobby.py，约 193-205 行
  except _NETWORK_ERRORS as exc:
      last_exc = exc
      await self.close()
      if attempt == 0:
          logger.warning(f"大厅列表超时或请求失败，将重试一次：{region}/{platform}：{exc}")
          continue
      logger.warning(f"大厅列表请求最终失败：{region}/{platform}：{exc}")
      raise LobbyError(f"大厅列表超时或请求失败：{exc}") from exc
  ```

- `fetch_details` 中也有同样的 `await self.close()`（约 292-294 行）。
- `LobbyClient.close()`（约 140-143 行）会 `await self._session.close()`，把整个共享会话关闭。

在网络抖动、连接超时期间，这会造成：A 请求超时 → `close()` 关闭当前会话的 connector → aiohttp 的 `TCPConnector._close()` 取消所有正在进行的 DNS 解析任务和连接等待队列 → 同一会话上仍在正常等待的 B/C/D 请求直接收到裸的 `asyncio.CancelledError`。

日志中 `04:31:31.101` 与 `04:31:31.104` 仅相隔 3 毫秒就出现同一个 `ap-southeast-1` 的第二次“将重试一次”，以及同时出现的 `ap-east-1` 重试，正是这种多规则并发、共享会话被反复关闭重建的竞态表现（一次正常的 20 秒连接超时不可能 3 毫秒走完一次尝试）。

### 缺陷二：`_monitor_loop` 捕获到 `asyncio.CancelledError` 后原样抛出，监测任务静默死亡

相关代码在 `main.py`：

```python
# main.py，约 95-112 行
async def _monitor_loop(self):
    round_no = 0
    while True:
        interval = 45
        round_no += 1
        try:
            interval = max(15, int(self.config.get("poll_interval") or 45))
            logger.debug(f"开始第 {round_no} 轮轮询")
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
```

`CancelledError` 是 `BaseException`，不会进入下面的 `except Exception`。当 aiohttp 并发关闭误把 `CancelledError` 抛给 `poll()` 时，`_monitor_loop` 直接 `raise`，整个后台任务结束：

- 不打印任何日志（没有 `logger.exception`）。
- 不进入下一轮 `await asyncio.sleep(interval)`。
- `terminate()` 从未被调用，插件配置也没变，所以进程层面没有报错。
- 手动 `/dst_status` 是另一个协程路径，且 `_ensure_client()` 发现会话已关闭会重建新会话，因此手动查询正常，掩盖了后台已死亡。

## 3. 已完成的验证

- 当前 48 个测试全部通过：`python -m unittest discover -s tests -v`。
- 现有测试没有覆盖共享会话并发关闭竞态。`tests/test_multi_server.py` 中的 `ListClient` / `RegionListClient` 重写了 `fetch_list`，没有走真实 `ClientSession` 路径。
- 已在本地（Python 3.14.6 + aiohttp 3.14.5）用模拟挂起 DNS 的 resolver 复现：
  - 4 条并发规则共用同一个 `LobbyClient`；
  - 某条规则超时触发 `close()` 时，其他仍在 `aiohttp` 连接流程中的规则会收到 `CancelledError`；
  - 异常调用栈停在 `dst/lobby.py` 的 `find_all_servers → fetch_list → session.get → _request → connector.connect → _resolve_host → asyncio.shield`；
  - 复现脚本同时观测到大量 `Unclosed client session` 警告，说明关闭/重建共享会话本身也在泄漏会话对象。

## 4. 修复要求（建议）

### 4.1 缺陷一：不要让单次请求关闭共享会话

核心原则：`LobbyClient.close()` 只应在以下时机调用：

- 插件 `terminate()` 卸载时（`main.py:78-80`）；
- 代理配置变化 `_ensure_client()` 重建客户端时（`main.py:86-87`）。

`fetch_list` 和 `fetch_details` 的网络异常处理中不应再调用 `await self.close()`。建议：

1. 删除 `dst/lobby.py:195`、`dst/lobby.py:293` 两处 `await self.close()`。
2. `aiohttp` 在连接/读取失败时自身会丢弃坏连接，不需要手动关闭整个 session；重试时直接重新 `session.get(...)` / `session.post(...)` 即可，或按需通过 connector 层处理，不要动共享 `ClientSession`。
3. 如果担心关闭旧会话会残留，可考虑显式使用 `aiohttp.TCPConnector(force_close=True)` 或为每次失败只重建连接器，但这属于可选优化；首要目标是保证并发请求互不取消、不抛 `CancelledError`。
4. 检查 `close()` 的幂等性和重复调用行为，避免多个请求同时触发关闭时产生会话泄漏。

### 4.2 缺陷二：`_monitor_loop` 区分“主动取消”和“内部误抛的 CancelledError”

修复目标：

- 插件卸载/停止（例如 `terminate()` 调用了 `self._task.cancel()`，或显式设置了停止标志）时，`CancelledError` 正常退出，不记录错误，这是预期行为。
- 非主动停止场景下，`CancelledError` 不应让监测任务静默消失：至少记录错误日志，并让下一轮继续执行（如重建 client、进入 sleep 循环），避免后台轮询永久停摆。

建议实现方向：

- 增加显式 `self._stopping` / `self._stopped` 标志，`terminate()` 中先置位再 cancel。
- 在 `_monitor_loop` 中，只有确认是主动停止时才重新抛出 `CancelledError`；其他情况把它视为一次轮询异常，打日志并继续下一轮。
- 或为 `asyncio.CancelledError` 增加单独分支记录明确日志（如“监测任务收到取消信号，但并非卸载流程，继续运行”），然后走正常下一轮逻辑。
- 注意：修复后仍要保证 AstrBot 卸载插件时任务可以正常退出，不要吞掉真正的取消信号。

### 4.3 建议补充测试

至少补充以下自动化测试（建议采用 `unittest.IsolatedAsyncioTestCase`，沿用 `tests/test_multi_server.py` 风格）：

1. **共享会话不误取消并发请求**：
   - 构造 `LobbyClient` 实例，mock/替换 `fetch_list` 或使用本地慢响应服务端；
   - 让一条规则请求超时，同时另一条规则请求正常进行；
   - 断言正常请求收到正常结果或自身超时的 `LobbyError`，不会收到 `asyncio.CancelledError`。
2. **`_monitor_loop` 不静默退出**：
   - 让 `monitor.poll` 第一次抛出 `asyncio.CancelledError`（且未设置停止标志），第二次正常返回；
   - 断言循环继续执行到第二轮并正常结束/被显式取消，且记录了日志。
3. **主动取消仍然有效**：
   - `terminate()` 后任务正常结束，不额外打印“监测异常”类错误。
4. 回归现有行为：现有 48 个测试必须继续全部通过。

## 5. 验收标准

- 在出现一处大厅请求超时后，同轮其它并发请求不会被 `CancelledError` 打断；下一轮轮询日志继续正常输出。
- 后台 `_monitor_loop` 在非主动停止场景下不会无日志消失；若发生内部异常，日志中明确可见。
- `terminate()` / 插件卸载仍能干净取消监测任务并关闭客户端。
- `python -m unittest discover -s tests -v` 通过，新增测试覆盖上述场景。
- 不引入新的 `Unclosed client session` 警告（至少修复路径不新增）。
