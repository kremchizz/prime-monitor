"""Логирование сбоев без секретов: время, движок, тип ошибки, текст с вырезанными паролями."""
from __future__ import annotations

import logging
import os
import re
from datetime import datetime, timezone

SECRET_ENV = ("PRIME_DSN", "CH_PASSWORD")
_PATTERNS = [
    (re.compile(r"(://[^:/@\s]+:)[^@\s]+(@)"), r"\1***\2"),                      # user:PASS@host
    (re.compile(r"(password\s*=\s*)('[^']*'|[^\s&]+)", re.IGNORECASE), r"\1***"),  # password=PASS
]


def redact(text: str) -> str:
    for name in SECRET_ENV:
        value = os.environ.get(name)
        if value:
            text = text.replace(value, f"<{name}>")
    for pat, repl in _PATTERNS:
        text = pat.sub(repl, text)
    return text


class RedactingFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        record.msg = redact(record.getMessage())
        record.args = ()
        return True


def setup_logging(level: int = logging.INFO, logfile: str | None = None) -> None:
    handlers: list[logging.Handler] = [logging.StreamHandler()]
    if logfile:
        os.makedirs(os.path.dirname(logfile) or ".", exist_ok=True)
        handlers.append(logging.FileHandler(logfile, encoding="utf-8"))
    for h in handlers:
        h.addFilter(RedactingFilter())
        h.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    logging.basicConfig(level=level, handlers=handlers, force=True)


def failure_record(engine: str, exc: BaseException) -> dict:
    """Запись о сбое сервера для отчёта: UTC-время и ошибка без пароля."""
    return {
        "engine": engine,
        "at_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "error": f"{type(exc).__name__}: {redact(str(exc))}",
    }
