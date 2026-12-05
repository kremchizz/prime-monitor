"""Недельный отчет: рубли — всегда, валюта если есть курс, иначе пусто и причина"""
from __future__ import annotations

import csv
import json
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path

from .rates import Rate, RateMiss
from .week import DayStats, Week

CENT = Decimal("0.01")
WEEKDAYS = ("пн", "вт", "ср", "чт", "пт", "сб", "вс")
THIN = " "


@dataclass
class ReportRow:
    stats: DayStats
    currency: str
    rate: Rate | None
    miss_reason: str | None

    @property
    def revenue_rub(self) -> Decimal:
        return Decimal(self.stats.revenue_kopecks) / 100

    @property
    def revenue_foreign(self) -> Decimal | None:
        """revenue_kopecks / 100 / курс, до двух знаков."""
        if self.rate is None:
            return None
        return (self.revenue_rub / self.rate.unit_rate).quantize(CENT, rounding=ROUND_HALF_UP)


@dataclass
class WeeklyReport:
    week: Week
    engine: str
    rows: list[ReportRow]
    failures: list[dict] = field(default_factory=list)
    cbr_requests: int | None = None
    rate_records: int | None = None
    generated_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))

    @classmethod
    def build(cls, week: Week, engine: str, stats: list[DayStats],
              rates: dict, failures=(), cbr_requests=None, rate_records=None) -> "WeeklyReport":
        rows = []
        for s in stats:
            r = rates.get(s.day)
            if isinstance(r, Rate):
                rows.append(ReportRow(s, week.currency, r, None))
            else:
                reason = r.reason if isinstance(r, RateMiss) else "курс не загружался"
                rows.append(ReportRow(s, week.currency, None, reason))
        return cls(week, engine, rows, list(failures), cbr_requests, rate_records)

    def totals(self) -> dict:
        fx = [r.revenue_foreign for r in self.rows]
        return {
            "attempts": sum(r.stats.attempts for r in self.rows),
            "successful": sum(r.stats.successful for r in self.rows),
            "revenue_kopecks": sum(r.stats.revenue_kopecks for r in self.rows),
            "revenue_foreign": None if any(v is None for v in fx) else sum(fx),
            "missing_rates": sum(v is None for v in fx),
        }

    def to_markdown(self) -> str:
        w, cur = self.week, self.week.currency
        lines = [
            f"# Выручка ПРАЙМ: {w.first_day:%d.%m.%Y} – {w.last_day:%d.%m.%Y}, вариант {w.variant}",
            "",
            f"- Платежи: **{self.engine}**, сутки по UTC, `[{w.start_utc:%Y-%m-%d %H:%M}; "
            f"{w.end_utc:%Y-%m-%d %H:%M})` UTC",
            f"- Валюта партнёра: **{cur}**; курс ЦБ — рублей за 1 {cur} (VunitRate)",
            f"- Выручка в валюте = revenue_kopecks / 100 / курс, округление до 0.01",
            "",
            f"| День | Попытки | Успешные | revenue_kopecks | Выручка, ₽ | Валюта | Дата курса | ₽ за 1 {cur} "
            f"| Выручка, {cur} | Примечание |",
            "|---|---:|---:|---:|---:|---|---|---:|---:|---|",
        ]
        for r in self.rows:
            s = r.stats
            day = f"{WEEKDAYS[s.day.weekday()]} {s.day:%d.%m}"
            if r.rate:
                fx = (cur, f"{r.rate.rate_date:%d.%m} ({WEEKDAYS[r.rate.rate_date.weekday()]})",
                      str(r.rate.unit_rate), _num(r.revenue_foreign, 2), "")
            else:
                fx = ("", "", "", "", f"курс недоступен: {r.miss_reason}")
            lines.append(f"| {day} | {_num(s.attempts)} | {_num(s.successful)} | {s.revenue_kopecks} | "
                         f"{_num(r.revenue_rub, 2)} | " + " | ".join(fx) + " |")
        t = self.totals()
        tfx = _num(t["revenue_foreign"], 2) if t["revenue_foreign"] is not None \
            else f"нет курса за {t['missing_rates']} дн."
        lines.append(f"| **Итого** | **{_num(t['attempts'])}** | **{_num(t['successful'])}** | "
                     f"{t['revenue_kopecks']} | **{_num(Decimal(t['revenue_kopecks']) / 100, 2)}** | "
                     f"{cur} | | | **{tfx}** | |")
        lines.append("")
        if self.cbr_requests is not None:
            lines.append(f"Запросов к ЦБ в этом запуске: **{self.cbr_requests}**; "
                         f"записей в базе курсов ({cur}): **{self.rate_records}**.")
        if self.failures:
            lines += ["", "**Сбои баз:**"] + \
                     [f"- {f['at_utc']} — {f['engine']}: {f['error']}" for f in self.failures]
        lines += ["", f"_Сформировано {self.generated_at:%Y-%m-%d %H:%M} UTC._", ""]
        return "\n".join(lines)

    def to_dict(self) -> dict:
        return {
            "variant": self.week.variant, "first_day": str(self.week.first_day),
            "last_day": str(self.week.last_day), "currency": self.week.currency,
            "engine": self.engine, "cbr_requests": self.cbr_requests,
            "rate_records": self.rate_records,
            "days": [{
                "day": str(r.stats.day), "attempts": r.stats.attempts,
                "successful": r.stats.successful, "revenue_kopecks": r.stats.revenue_kopecks,
                "currency": r.currency if r.rate else None,
                "rate_date": str(r.rate.rate_date) if r.rate else None,
                "rub_per_unit": str(r.rate.unit_rate) if r.rate else None,
                "revenue_foreign": str(r.revenue_foreign) if r.rate else None,
                "rate_missing_reason": r.miss_reason,
            } for r in self.rows],
            "failures": self.failures,
            "generated_at": self.generated_at.isoformat(timespec="seconds"),
        }

    def write(self, out_dir: Path) -> dict[str, Path]:
        out_dir.mkdir(parents=True, exist_ok=True)
        stem = f"week_{self.week.first_day}_{self.week.currency}"
        paths = {k: out_dir / f"{stem}.{k}" for k in ("md", "csv", "json")}
        paths["md"].write_text(self.to_markdown(), encoding="utf-8")
        data = self.to_dict()
        with paths["csv"].open("w", newline="", encoding="utf-8") as f:
            wr = csv.DictWriter(f, fieldnames=list(data["days"][0]))
            wr.writeheader()
            wr.writerows(data["days"])
        paths["json"].write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        return paths


def _num(v, digits: int = 0) -> str:
    if v is None:
        return "—"
    return f"{v:,.{digits}f}".replace(",", THIN)
