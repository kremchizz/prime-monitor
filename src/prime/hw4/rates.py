"""Курсы ЦБ для отчета. Запрашиваем XML_daily.asp на каждый день недели и кладем ответ в SQLite
Для каждого дня храним две даты: на какой день просили курс
и с какого дня он действует (из атрибута Date). В воскресенье это обычно суббота.
Дни, которые уже есть в базе, повторно не запрашиваем.
"""
from __future__ import annotations

import logging
import sqlite3
import time
import xml.etree.ElementTree as ET
from collections import Counter
from dataclasses import dataclass
from datetime import date, datetime, timezone
from decimal import Decimal
from pathlib import Path

import requests

log = logging.getLogger(__name__)

CBR_DAILY_URL = "https://www.cbr.ru/scripts/XML_daily.asp"
MAX_ATTEMPTS = 3                    # на дату включая первую
TIMEOUT = (5, 15)                   # (соединение, чтение), секунды
BACKOFF = 1.0                       # пауза 1с, 2с
RETRY_AFTER_CAP = 10.0


@dataclass(frozen=True)
class Rate:
    request_day: date
    currency: str
    rate_date: date
    nominal: int
    value: Decimal                  # рублей за Nominal единиц
    unit_rate: Decimal              # рублей за 1 единицу (VunitRate)


@dataclass(frozen=True)
class RateMiss:
    request_day: date
    currency: str
    reason: str


class RateUnavailable(Exception):
    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


def _dec(text: str | None) -> Decimal:
    if text is None:
        raise ValueError("пустое поле")
    return Decimal(text.strip().replace(",", "."))


def parse_daily(xml_bytes: bytes, currency: str, request_day: date) -> Rate:
    """Разбор ответа XML_daily: валюта по CharCode, курс за единицу, дата курса."""
    root = ET.fromstring(xml_bytes)
    if root.tag != "ValCurs" or "Date" not in root.attrib:
        raise ValueError("в ответе нет ValCurs/@Date")
    d, m, y = root.attrib["Date"].split(".")
    rate_date = date(int(y), int(m), int(d))
    for v in root.iter("Valute"):
        if (v.findtext("CharCode") or "").strip() == currency:
            nominal = int(v.findtext("Nominal").strip())
            value = _dec(v.findtext("Value"))
            if nominal <= 0 or value <= 0:
                raise ValueError(f"некорректный ответ: Nominal={nominal}, Value={value}")
            computed = value / nominal
            vunit = v.findtext("VunitRate")
            unit = _dec(vunit) if vunit is not None else computed
            if unit <= 0:
                raise ValueError(f"некорректный ответ: VunitRate={unit}")
            if abs(unit - computed) > Decimal("0.0001"):
                raise ValueError(f"VunitRate {unit} не согласуется с Value/Nominal {computed}")
            if rate_date > request_day:
                log.warning("Дата курса %s позже дня запроса %s", rate_date, request_day)
            return Rate(request_day, currency, rate_date, nominal, value, unit)
    raise ValueError(f"валюта {currency} не найдена в ответе")


# Локальная база курсов 

SCHEMA = """
CREATE TABLE IF NOT EXISTS cbr_rates (
    request_day TEXT NOT NULL,       -- день, на который запрашивали курс
    currency    TEXT NOT NULL,
    rate_date   TEXT NOT NULL,       -- ValCurs/@Date: когда этот курс установлен
    nominal     INTEGER NOT NULL,
    value       TEXT NOT NULL,       -- рублей за nominal единиц, как в XML
    unit_rate   TEXT NOT NULL,       -- рублей за 1 единицу
    fetched_at  TEXT NOT NULL,
    PRIMARY KEY (request_day, currency)
)
"""


class RateStore:
    def __init__(self, path: str | Path):
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(path)
        self.conn.execute(SCHEMA)

    def get(self, currency: str, days: list[date]) -> dict[date, Rate]:
        marks = ",".join("?" * len(days))
        cur = self.conn.execute(
            f"SELECT request_day, rate_date, nominal, value, unit_rate FROM cbr_rates "
            f"WHERE currency = ? AND request_day IN ({marks})",
            [currency, *(d.isoformat() for d in days)],
        )
        return {
            date.fromisoformat(rd): Rate(date.fromisoformat(rd), currency, date.fromisoformat(rt),
                                         nom, Decimal(val), Decimal(unit))
            for rd, rt, nom, val, unit in cur
        }

    def upsert(self, r: Rate) -> None:
        with self.conn:
            self.conn.execute(
                """INSERT INTO cbr_rates VALUES (?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT (request_day, currency) DO UPDATE SET
                     rate_date = excluded.rate_date, nominal = excluded.nominal,
                     value = excluded.value, unit_rate = excluded.unit_rate,
                     fetched_at = excluded.fetched_at""",
                (r.request_day.isoformat(), r.currency, r.rate_date.isoformat(), r.nominal,
                 str(r.value), str(r.unit_rate),
                 datetime.now(timezone.utc).isoformat(timespec="seconds")),
            )

    def count(self, currency: str | None = None) -> int:
        if currency:
            return self.conn.execute("SELECT count(*) FROM cbr_rates WHERE currency = ?",
                                     (currency,)).fetchone()[0]
        return self.conn.execute("SELECT count(*) FROM cbr_rates").fetchone()[0]

    def close(self) -> None:
        self.conn.close()


# --- Клиент ЦБ ------------------------------------------------------------------

class CbrClient:
    """Считает запросы по дням — это и есть доказательство для четырех проверок."""

    def __init__(self, base_url: str = CBR_DAILY_URL, *, session=None, timeout=TIMEOUT,
                 attempts: int = MAX_ATTEMPTS, backoff: float = BACKOFF, sleep=time.sleep):
        self.base_url = base_url
        self.session = session or requests.Session()
        self.timeout, self.attempts, self.backoff, self.sleep = timeout, attempts, backoff, sleep
        self.requests_by_day: Counter[date] = Counter()

    @property
    def total_requests(self) -> int:
        return sum(self.requests_by_day.values())

    def fetch(self, day: date, currency: str) -> Rate:
        params = {"date_req": day.strftime("%d/%m/%Y")}
        reason = ""
        for attempt in range(1, self.attempts + 1):
            self.requests_by_day[day] += 1
            pause = self.backoff * 2 ** (attempt - 1)
            try:
                resp = self.session.get(self.base_url, params=params, timeout=self.timeout)
            except requests.Timeout:
                reason = "тайм-аут"
            except requests.ConnectionError as exc:
                reason = f"обрыв связи ({type(exc).__name__})"
            else:
                code = resp.status_code
                if code == 403:
                    log.error("ЦБ %s: HTTP 403 — доступ запрещён, повтор не поможет", day)
                    raise RateUnavailable("HTTP 403: сервер ЦБ отказал в доступе")
                if code == 429 or code >= 500:
                    reason = f"HTTP {code}"
                    retry_after = resp.headers.get("Retry-After", "")
                    if retry_after.isdigit():
                        pause = min(float(retry_after), RETRY_AFTER_CAP)
                elif code != 200:
                    raise RateUnavailable(f"HTTP {code}: неожиданный ответ")
                else:
                    try:
                        return parse_daily(resp.content, currency, day)
                    except (ET.ParseError, ValueError, AttributeError, ArithmeticError) as exc:                        raise RateUnavailable(f"некорректный ответ ЦБ: {exc}") from exc
            log.warning("ЦБ %s: попытка %d/%d — %s", day, attempt, self.attempts, reason)
            if attempt < self.attempts:
                self.sleep(pause)
        raise RateUnavailable(f"{reason}, {self.attempts} попытки без ответа")


def ensure_rates(store: RateStore, client: CbrClient | None, currency: str,
                 days: list[date]) -> dict[date, Rate | RateMiss]:
    """Курсы на каждый день: из базы, а недостающие — из ЦБ (client=None — без сети)."""
    have = store.get(currency, days)
    missing = [d for d in days if d not in have]
    log.info("Курсы %s: в базе %d из %d дней, запрашиваем %s", currency, len(have), len(days),
             ", ".join(map(str, missing)) or "ничего не нужно")
    result: dict[date, Rate | RateMiss] = dict(have)
    for day in missing:
        if client is None:
            result[day] = RateMiss(day, currency, "нет в локальной базе, загрузка отключена")
            continue
        try:
            rate = client.fetch(day, currency)
        except RateUnavailable as exc:
            log.error("Курс %s за %s не получен: %s", currency, day, exc.reason)
            result[day] = RateMiss(day, currency, exc.reason)
        else:
            store.upsert(rate)             # сохраняем только корректный ответ
            result[day] = rate
    return result


def refresh_rate(store: RateStore, client: CbrClient, currency: str,
                 day: date) -> tuple[Rate | None, Rate]:
    """Перезагрузить курс за день (ЦБ скорректировал). Запись остаётся одна — upsert по ключу."""
    old = store.get(currency, [day]).get(day)
    new = client.fetch(day, currency)
    store.upsert(new)
    return old, new
