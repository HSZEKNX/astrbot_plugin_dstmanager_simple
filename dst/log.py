"""插件日志：同时输出到 AstrBot 日志和插件数据目录下的日志文件。

AstrBot 的日志级别、日志面板过滤可能让插件日志看不到；这里额外写一份
滚动日志文件，位置在插件数据目录（通常是
``data/plugin_data/astrbot_plugin_dst/dstmanager.log``），方便直接排查请求
失败、403、轮询耗时等问题。
"""

from __future__ import annotations

import logging
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any

PLUGIN_NAME = "astrbot_plugin_dst"
LOGGER_NAME = "astrbot_plugin_dst"
LOG_FILE_NAME = "dstmanager.log"
_FILE_MAX_BYTES = 2 * 1024 * 1024
_FILE_BACKUP_COUNT = 3


def plugin_log_dir() -> Path:
    """插件数据目录；拿不到 StarTools 时退回插件目录下的 runtime_data。"""
    try:
        from astrbot.api.star import StarTools

        return Path(StarTools.get_data_dir(PLUGIN_NAME))
    except Exception:
        return Path(__file__).resolve().parent.parent / "runtime_data"


def log_file_path() -> Path:
    return plugin_log_dir() / LOG_FILE_NAME


class _AstrBotForwardHandler(logging.Handler):
    """把插件日志转发到 AstrBot 的日志系统。"""

    def __init__(self) -> None:
        super().__init__(logging.DEBUG)
        try:
            from astrbot.api import logger as astrbot_logger

            self._target: Any = astrbot_logger
        except Exception:
            self._target = None

    def emit(self, record: logging.LogRecord) -> None:
        target = self._target
        if target is None:
            return
        try:
            message = self.format(record)
            method_name = {
                logging.DEBUG: "debug",
                logging.INFO: "info",
                logging.WARNING: "warning",
                logging.ERROR: "error",
                logging.CRITICAL: "critical",
            }.get(record.levelno, "info")
            method = getattr(target, method_name, None)
            if method is None:
                method = getattr(target, "warning", None) or getattr(
                    target, "info", None
                )
            if method is not None:
                method(message)
        except Exception:
            # 日志本身不能影响插件主流程。
            pass


class _LazyFileHandler(logging.Handler):
    """第一次写日志时才创建滚动文件，导入模块或跑测试时不落盘。"""

    def __init__(self) -> None:
        super().__init__(logging.DEBUG)
        self._handler: RotatingFileHandler | None = None
        self._failed = False

    def _ensure(self) -> RotatingFileHandler | None:
        if self._handler is not None or self._failed:
            return self._handler
        try:
            path = log_file_path()
            path.parent.mkdir(parents=True, exist_ok=True)
            handler = RotatingFileHandler(
                path,
                maxBytes=_FILE_MAX_BYTES,
                backupCount=_FILE_BACKUP_COUNT,
                encoding="utf-8",
            )
            handler.setLevel(logging.DEBUG)
            handler.setFormatter(
                logging.Formatter(
                    "%(asctime)s [%(levelname)s] %(filename)s:%(lineno)d %(message)s",
                    datefmt="%Y-%m-%d %H:%M:%S",
                )
            )
            self._handler = handler
        except Exception:
            self._failed = True
        return self._handler

    def emit(self, record: logging.LogRecord) -> None:
        handler = self._ensure()
        if handler is None:
            return
        try:
            handler.handle(record)
        except Exception:
            pass

    def close(self) -> None:
        try:
            if self._handler is not None:
                self._handler.close()
                self._handler = None
        finally:
            super().close()


def _build_logger() -> logging.Logger:
    logger = logging.getLogger(LOGGER_NAME)
    if getattr(logger, "_dst_configured", False):
        return logger
    logger.setLevel(logging.DEBUG)
    logger.propagate = False

    astrbot_handler = _AstrBotForwardHandler()
    astrbot_handler.setFormatter(logging.Formatter("%(message)s"))
    logger.addHandler(astrbot_handler)

    file_handler = _LazyFileHandler()
    logger.addHandler(file_handler)

    logger._dst_configured = True  # type: ignore[attr-defined]
    return logger


logger = _build_logger()
