"""插件日志：统一输出到 AstrBot 日志，不额外写本地文件。"""

from __future__ import annotations

import logging
from typing import Any

LOGGER_NAME = "astrbot_plugin_dst"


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


def _build_logger() -> logging.Logger:
    logger = logging.getLogger(LOGGER_NAME)
    if getattr(logger, "_dst_configured", False):
        return logger
    logger.setLevel(logging.DEBUG)
    logger.propagate = False
    handler = _AstrBotForwardHandler()
    handler.setFormatter(logging.Formatter("%(message)s"))
    logger.addHandler(handler)
    logger._dst_configured = True  # type: ignore[attr-defined]
    return logger


logger = _build_logger()
