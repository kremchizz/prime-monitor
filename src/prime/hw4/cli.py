"""Команды 
  weekly-report  недельный отчет: платежи + курс ЦБ; рубли показываются всегда
  compare-db     PostgreSQL и ClickHouse: сверка строк, время и пик памяти (отдельные процессы)
  check-cbr      четыре проверки загрузки курсов (503, догрузка, повтор без запросов, 403)
  fake-cbr       подменный сервер ЦБ для ручных проверок
  refresh-rate   перезагрузить курс за день, если ЦБ его скорректировал
  bench-one      (служебная) замер одной базы в текущем процессе
"""
from __future__ import annotations

import argparse
import logging
import os
import shutil
import sys
import time
from datetime import date, timedelta
from pathlib import Path

from . import bench
from .fake_cbr import FakeCbr, load_fixtures, parse_fail
from .rates import CBR_DAILY_URL, CbrClient, RateStore, RateUnavailable, ensure_rates, refresh_rate
from .report import WeeklyReport
from .safe_log import failure_record, setup_logging
from .week import DayStats, Week

log = logging.getLogger("prime.hw4")
ENGINES = ("postgres", "clickhouse", "sqlite", "duckdb")
FALLBACK = {"postgres": "clickhouse", "clickhouse": "postgres"}


def load_stats(week: Week, source: str, csv_path: str | None,
               fallback: bool = True) -> tuple[str, list[DayStats], list[dict]]:
    """Показатели по дням; при сбое основной базы — вторая, сбой записывается без пароля."""
    failures: list[dict] = []
    engines = [source] + ([FALLBACK[source]] if fallback and source in FALLBACK else [])
    for engine in engines:
        try:
            conn, fn, close = bench.open_engine(engine, csv_path)
            try:
                return engine, fn(conn, week).rows, failures
            finally:
                close()
        except SystemExit:
            raise
        except Exception as exc:
            failures.append(failure_record(engine, exc))
            log.error("%s недоступен: %s", engine, failures[-1]["error"])
    raise RuntimeError("ни одна база не ответила — отчёт не построен")


def make_report(week, engine, stats, failures, store: RateStore, client: CbrClient | None):
    rates = ensure_rates(store, client, week.currency, week.days)
    return WeeklyReport.build(week, engine, stats, rates, failures,
                              cbr_requests=client.total_requests if client else 0,
                              rate_records=store.count(week.currency))


#  weekly-report 

def cmd_weekly_report(args) -> int:
    week = Week.from_variant(args.variant)
    try:
        engine, stats, failures = load_stats(week, args.source, args.csv, args.fallback)
    except RuntimeError as exc:
        log.error("%s", exc)
        return 2
    store = RateStore(args.rates_db)
    client = None if args.offline_rates else CbrClient(args.cbr_url)
    report = make_report(week, engine, stats, failures, store, client)
    paths = report.write(Path(args.out))
    print(report.to_markdown())
    log.info("Отчёт: %s", ", ".join(map(str, paths.values())))
    return 0


# check-cbr: четыре ситуации 

def cmd_check_cbr(args) -> int:
    week = Week.from_variant(args.variant)
    day = date.fromisoformat(args.day) if args.day else week.first_day + timedelta(
        days=(2 - week.first_day.weekday()) % 7)            # по умолчанию — среда недели
    if day not in week.days:
        raise SystemExit(f"{day} не входит в неделю {week.first_day}…{week.last_day}")
    engine, stats, failures = load_stats(week, args.source, args.csv)   # платежи читаем один раз

    work = Path(args.out) / "cbr_checks"
    shutil.rmtree(work, ignore_errors=True)
    work.mkdir(parents=True)
    fixtures = load_fixtures(args.fixtures) if args.fixtures else None
    upstream = None if fixtures else args.upstream

    def run(db: Path, fail: dict) -> tuple[WeeklyReport, CbrClient]:
        with FakeCbr(fail=fail, fixtures=fixtures, upstream=upstream) as fake:
            store = RateStore(db)
            client = CbrClient(fake.url)
            rep = make_report(week, engine, stats, failures, store, client)
            store.close()
        return rep, client

    db1, db2 = work / "rates_check_1-3.sqlite", work / "rates_check_4.sqlite"
    log.info("Проверка 1: пустая база, %s → 503", day)
    r1, c1 = run(db1, {day: 503})
    log.info("Проверка 2: обычный ответ, та же база")
    r2, c2 = run(db1, {})
    log.info("Проверка 3: повторный запуск")
    r3, c3 = run(db1, {})
    log.info("Проверка 4: новая база, %s → 403", day)
    r4, c4 = run(db2, {day: 403})

    def rub_ok(r):  # рубли за все 7 дней на месте
        return len(r.rows) == 7 and [x.stats for x in r.rows] == stats

    def missing(r):
        return [x.stats.day for x in r.rows if x.rate is None]

    def per_day(c):
        return ", ".join(f"{d:%d.%m}×{n}" for d, n in sorted(c.requests_by_day.items())) or "—"

    checks = [
        ("1. Пустая база, за выбранный день 503",
         "после повторов один пропущенный курс, выручка за 7 дней видна",
         c1, r1, c1.requests_by_day[day] == 3 and missing(r1) == [day] and rub_ok(r1)
         and c1.total_requests == 9),
        ("2. Обычный ответ ЦБ, та же база",
         "запрошен только пропущенный день, появилась сумма в валюте",
         c2, r2, dict(c2.requests_by_day) == {day: 1} and not missing(r2)),
        ("3. Еще один запуск",
         "0 запросов, отчёт и число записей прежние",
         c3, r3, c3.total_requests == 0 and r3.to_dict()["days"] == r2.to_dict()["days"]
         and r3.rate_records == r2.rate_records),
        ("4. Новая база, за выбранный день 403",
         "за этот день один запрос, рубли остались",
         c4, r4, c4.requests_by_day[day] == 1 and missing(r4) == [day] and rub_ok(r4)),
    ]

    md = [f"# Проверки загрузки курса ЦБ: вариант {args.variant}, {week.currency}, "
          f"выбранный день {day} ({'пн вт ср чт пт сб вс'.split()[day.weekday()]})", "",
          f"Подменный сервер ЦБ на localhost; остальные дни — "
          f"{'фикстуры ' + args.fixtures if fixtures else 'настоящий ответ ' + upstream}. "
          f"Повторы: до 3 попыток на дату, паузы 1 с и 2 с, тайм-аут (5 с, 15 с).", "",
          "| Проверка | Ожидание | Запросов всего | Запросы по дням | Записей в базе | "
          "Без курса | Рубли за 7 дней | Итог |",
          "|---|---|---:|---|---:|---|---|---|"]
    for name, expect, c, r, ok in checks:
        md.append(f"| {name} | {expect} | {c.total_requests} | {per_day(c)} | {r.rate_records} | "
                  f"{', '.join(f'{d:%d.%m}' for d in missing(r)) or '—'} | "
                  f"{'да' if rub_ok(r) else 'нет'} | {'✅' if ok else '❌'} |")
    for (name, *_), r in zip(checks, (r1, r2, r3, r4)):
        md += ["", f"## {name}", "", r.to_markdown().split("\n", 2)[2]]
    out = Path(args.out) / f"cbr_checks_{week.first_day}_{week.currency}.md"
    out.write_text("\n".join(md), encoding="utf-8")
    print("\n".join(md[:len(checks) + 6]))
    log.info("Проверки записаны: %s (журнал запросов — %s)", out, args.log_file)
    return 0 if all(c[-1] for c in checks) else 1


# fake-cbr 

def cmd_fake_cbr(args) -> int:
    fake = FakeCbr(fail=parse_fail(args.fail), xml_dir=args.xml_dir,
                   fixtures=load_fixtures(args.fixtures) if args.fixtures else None,
                   upstream=args.upstream, port=args.port).start()
    print(f"Подменный ЦБ: {fake.url}  (Ctrl+C — остановить)")
    try:
        while True:
            time.sleep(3600)
    except KeyboardInterrupt:
        fake.stop()
    return 0


#  refresh-rate (исследование: ЦБ скорректировал курс) 

def cmd_refresh_rate(args) -> int:
    week = Week.from_variant(args.variant)
    day = date.fromisoformat(args.day)
    if day not in week.days:        # проверяем до запроса к ЦБ и записи в базу
        raise SystemExit(f"{day} не входит в неделю {week.first_day}…{week.last_day}")
    engine, stats, failures = load_stats(week, args.source, args.csv)
    store = RateStore(args.rates_db)
    before = make_report(week, engine, stats, failures, store, None)
    key_before = store.count(week.currency)
    try:
        old, new = refresh_rate(store, CbrClient(args.cbr_url), week.currency, day)
    except RateUnavailable as exc:
        log.error("Обновить курс за %s не удалось: %s — старая запись не тронута", day, exc.reason)
        return 2
    after = make_report(week, engine, stats, failures, store, None)
    b = {r.stats.day: r for r in before.rows}
    a = {r.stats.day: r for r in after.rows}
    same_other = all(b[d].revenue_foreign == a[d].revenue_foreign and b[d].stats == a[d].stats
                     for d in week.days if d != day)
    same_rub = all(b[d].stats == a[d].stats for d in week.days)
    n_day = store.conn.execute("SELECT count(*) FROM cbr_rates WHERE request_day=? AND currency=?",
                               (str(day), week.currency)).fetchone()[0]
    print(f"Курс {week.currency} за {day}: {old.unit_rate if old else '—'} (дата {old.rate_date if old else '—'})"
          f" → {new.unit_rate} (дата {new.rate_date})")
    print(f"Выручка в {week.currency} за {day}: {b[day].revenue_foreign} → {a[day].revenue_foreign}")
    print(f"Записей за {day}: {n_day}; всего {week.currency}: {key_before} → {store.count(week.currency)}")
    print(f"Рублёвая выручка за все дни не изменилась: {'да' if same_rub else 'НЕТ'}; "
          f"остальные дни не изменились: {'да' if same_other else 'НЕТ'}")
    print("\n## До\n" + before.to_markdown().split("\n", 2)[2])
    print("\n## После\n" + after.to_markdown().split("\n", 2)[2])
    return 0


# замеры 

def cmd_bench_one(args) -> int:
    import json
    week = Week.from_variant(args.variant, args.days)
    print(json.dumps(bench.bench_one(args.engine, week, args.runs, args.csv), ensure_ascii=False))
    return 0


def cmd_compare_db(args) -> int:
    days = [int(x) for x in args.days.split(",")]
    if args.runs < 3:
        raise SystemExit("нужно минимум 3 повтора")
    return bench.compare(args.left, args.right, args.variant, days, args.runs, args.csv,
                         Path(args.out), args.log_file)


# разбор аргументов 

def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="python -m prime.hw4", description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--log-file", default="logs/hw4.log")
    sub = p.add_subparsers(dest="command", required=True)

    base = argparse.ArgumentParser(add_help=False)
    base.add_argument("--variant", type=int, required=True, help="номер варианта")
    base.add_argument("--csv", help="снимок платежей для sqlite/duckdb (отладка)")
    base.add_argument("--out", default="reports")

    src = argparse.ArgumentParser(add_help=False)
    src.add_argument("--source", choices=ENGINES, default="postgres")

    rates = argparse.ArgumentParser(add_help=False)
    rates.add_argument("--rates-db", default=os.environ.get("RATES_DB", "data/cbr_rates.sqlite"))
    rates.add_argument("--cbr-url", default=os.environ.get("CBR_URL", CBR_DAILY_URL))

    w = sub.add_parser("weekly-report", parents=[base, src, rates], help="недельный отчёт")
    w.add_argument("--no-fallback", dest="fallback", action="store_false")
    w.add_argument("--offline-rates", action="store_true", help="не обращаться к ЦБ")
    w.set_defaults(func=cmd_weekly_report)

    c = sub.add_parser("check-cbr", parents=[base, src], help="четыре проверки курса")
    c.add_argument("--day", help="выбранный день недели, ГГГГ-ММ-ДД (по умолчанию среда)")
    c.add_argument("--upstream", default=CBR_DAILY_URL, help="настоящий ЦБ для остальных дней")
    c.add_argument("--fixtures", help="JSON с курсами вместо настоящего ЦБ (офлайн)")
    c.set_defaults(func=cmd_check_cbr)

    f = sub.add_parser("fake-cbr", help="подменный сервер ЦБ")
    f.add_argument("--port", type=int, default=8765)
    f.add_argument("--fail", action="append", help="ГГГГ-ММ-ДД=КОД, можно несколько")
    f.add_argument("--xml-dir", help="папка с тестовыми копиями XML: ГГГГ-ММ-ДД.xml")
    f.add_argument("--fixtures")
    f.add_argument("--upstream", default=CBR_DAILY_URL)
    f.set_defaults(func=cmd_fake_cbr)

    r = sub.add_parser("refresh-rate", parents=[base, src, rates], help="обновить курс за день")
    r.add_argument("--day", required=True)
    r.set_defaults(func=cmd_refresh_rate)

    b = sub.add_parser("bench-one", parents=[base])
    b.add_argument("--engine", choices=ENGINES, required=True)
    b.add_argument("--days", type=int, default=7)
    b.add_argument("--runs", type=int, default=5)
    b.set_defaults(func=cmd_bench_one)

    cmp = sub.add_parser("compare-db", parents=[base], help="сверка и замеры двух баз")
    cmp.add_argument("--left", choices=ENGINES, default="postgres")
    cmp.add_argument("--right", choices=ENGINES, default="clickhouse")
    cmp.add_argument("--runs", type=int, default=5)
    cmp.add_argument("--days", default="7", help="длина периода; список через запятую: 7,30,90")
    cmp.set_defaults(func=cmd_compare_db)
    return p


def main(argv: list[str] | None = None) -> int:
    try:
        from dotenv import load_dotenv
        load_dotenv()
    except ImportError:
        pass
    args = build_parser().parse_args(argv)
    setup_logging(logfile=args.log_file)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
