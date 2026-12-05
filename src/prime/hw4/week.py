"""неделя и валюта варианта, плюс модель строки отчета."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone

BASE_DAY = date(2025, 4, 7)
CURRENCIES = ("USD", "CNY", "JPY")


@dataclass(frozen=True)
class Week:
    variant: int
    first_day: date
    last_day: date
    currency: str

    @classmethod
    def from_variant(cls, variant: int, length: int = 7) -> "Week":
        """Неделя варианта; length > 7 — более длинный период с того же дня (исследование)."""
        if variant < 1:
            raise ValueError("номер варианта должен быть >= 1")
        if length < 1:
            raise ValueError("длина периода должна быть >= 1")
        first = BASE_DAY + timedelta(days=variant - 1)
        return cls(variant, first, first + timedelta(days=length - 1), CURRENCIES[(variant - 1) % 3])

    @property
    def length(self) -> int:
        return (self.last_day - self.first_day).days + 1

    @property
    def days(self) -> list[date]:
        return [self.first_day + timedelta(days=i) for i in range(self.length)]

    @property
    def start_utc(self) -> datetime:
        """Полночь первого дня по UTC, включительно."""
        return datetime.combine(self.first_day, time.min, tzinfo=timezone.utc)

    @property
    def end_utc(self) -> datetime:
        """Полночь дня после последнего, не включая."""
        return datetime.combine(self.last_day + timedelta(days=1), time.min, tzinfo=timezone.utc)


VARIANT_SQL = """
SELECT variant::int
FROM prime.hw3_variants
WHERE login = current_user
"""


def variant_from_db(conn) -> int:
    """Номер варианта из учебной PostgreSQL (по текущему логину)."""
    with conn.cursor() as cur:
        cur.execute(VARIANT_SQL)
        row = cur.fetchone()
    if row is None:
        raise LookupError("для текущего логина вариант не найден — напишите преподавателю")
    return int(row[0])


@dataclass(frozen=True)
class DayStats:
    day: date
    attempts: int
    successful: int
    revenue_kopecks: int


def fill_week(week: Week, rows) -> list[DayStats]:
    """Ровно 7 строк по порядку; дни без платежей — нули."""
    by_day: dict[date, DayStats] = {}
    for day, attempts, successful, revenue in rows:
        if isinstance(day, datetime):
            day = day.date()
        elif isinstance(day, str):
            day = date.fromisoformat(day[:10])
        by_day[day] = DayStats(day, int(attempts), int(successful), int(revenue or 0))
    return [by_day.get(d, DayStats(d, 0, 0, 0)) for d in week.days]


@dataclass(frozen=True)
class Mismatch:
    day: date
    field: str
    left: int
    right: int


def first_mismatch(left: list[DayStats], right: list[DayStats]) -> Mismatch | None:
    """Сверка трёх показателей по датам; останавливается на первом расхождении."""
    for a, b in zip(left, right, strict=True):
        if a.day != b.day:
            return Mismatch(a.day, "day", a.day.toordinal(), b.day.toordinal())
        for field in ("attempts", "successful", "revenue_kopecks"):
            if getattr(a, field) != getattr(b, field):
                return Mismatch(a.day, field, getattr(a, field), getattr(b, field))
    return None
