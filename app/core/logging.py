"""轻量结构化日志：每条日志带 request_id，方便串联一次问答的完整链路。"""
from __future__ import annotations

import contextvars
import logging
import sys

request_id_var: contextvars.ContextVar[str] = contextvars.ContextVar("request_id", default="-")
user_id_var: contextvars.ContextVar[str] = contextvars.ContextVar("user_id", default="-")


class ContextFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:  # noqa: A003
        record.request_id = request_id_var.get()
        record.user_id = user_id_var.get()
        return True


def setup_logging(level: str = "INFO") -> None:
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(
        logging.Formatter(
            "%(asctime)s | %(levelname)-7s | rid=%(request_id)s user=%(user_id)s | %(name)s | %(message)s",
            datefmt="%H:%M:%S",
        )
    )
    handler.addFilter(ContextFilter())

    root = logging.getLogger()
    root.handlers.clear()
    root.addHandler(handler)
    root.setLevel(level.upper())

    # 降低第三方库噪声
    for noisy in ("httpx", "httpx2", "httpcore", "httpcore2", "chromadb", "urllib3", "openai"):
        logging.getLogger(noisy).setLevel(logging.WARNING)


def set_request_context(request_id: str, user_id: str = "-") -> None:
    request_id_var.set(request_id)
    user_id_var.set(user_id)


def get_logger(name: str) -> logging.Logger:
    return logging.getLogger(name)
