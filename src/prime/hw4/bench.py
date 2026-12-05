"""Сравниваем PostgreSQL и ClickHouse по времени и памяти
Каждую базу замеряем в отдельном процессе Python. Если запустить обе
в одном, драйвер первой базы останется в памяти и испортит замер второй.

Команда compare-db по очереди запускает bench-one для каждой базы.
bench-one подключается, делает один разогревочный запрос, потом несколько
замеров и в конце смотрит пик памяти. compare-db собирает результаты,
сверяет строки и пишет таблицу
"""
from __future__ import annotations

import json
import logging
import platform
import statistics
import subprocess
import sys
from datetime import datetime
from pathlib import Path

from . import sources
from .safe_log import failure_record
from .week import DayStats, Week, first_mismatch

log = logging.getLogger(__name__)


def peak_mib() -> float:
    """Пик резидентной памяти текущего процесса за всё время его работы, МиБ (функция из С10)."""
    if sys.platform == "win32":
        import psutil

        return psutil.Process().memory_info().peak_wset / 2**20

    import resource

    peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return peak / (2**20 if sys.platform == "darwin" else 2**10)


def open_engine(engine: str, csv_path: str | None):
    if engine == "postgres":
        conn = sources.pg_connect()
        return conn, sources.pg_daily, conn.close
    if engine == "clickhouse":
        client = sources.ch_connect()
        return client, sources.ch_daily, client.close
    if not csv_path:
        raise SystemExit(f"для {engine} нужен --csv (снимок data/s9_s10/payments.csv)")
    if engine == "sqlite":
        conn = sources.sqlite_load(csv_path)
        return conn, sources.sqlite_daily, conn.close
    conn = sources.duckdb_load(csv_path)
    return conn, sources.duckdb_daily, conn.close


def bench_one(engine: str, week: Week, runs: int, csv_path: str | None) -> dict:
    started = datetime.now().astimezone()
    conn, fn, close = open_engine(engine, csv_path)
    try:
        warmup = fn(conn, week)                       # прогрев: не входит в повторы
        results = [fn(conn, week) for _ in range(runs)]
    finally:
        close()
    finished = datetime.now().astimezone()
    timings = [r.seconds * 1000 for r in results]
    return {
        "engine": engine,
        "where": sources.where(engine),
        "first_day": str(week.first_day), "last_day": str(week.last_day), "days": week.length,
        "warmup_ms": round(warmup.seconds * 1000, 2),
        "timings_ms": [round(t, 2) for t in timings],
        "median_ms": round(statistics.median(timings), 2),
        "peak_rss_mib": round(peak_mib(), 1),         # после замеров, как требует задание
        "started_at": started.isoformat(timespec="seconds"),
        "finished_at": finished.isoformat(timespec="seconds"),
        "python": f"{platform.python_implementation()} {platform.python_version()}",
        "platform": platform.platform(terse=True),
        "rows": [[str(r.day), r.attempts, r.successful, r.revenue_kopecks] for r in results[-1].rows],
    }


def run_child(engine: str, variant: int, days: int, runs: int, csv_path: str | None,
              log_file: str) -> dict:
    cmd = [sys.executable, "-m", "prime.hw4", "--log-file", log_file, "bench-one",
           "--engine", engine, "--variant", str(variant), "--days", str(days), "--runs", str(runs)]
    if csv_path:
        cmd += ["--csv", csv_path]
    proc = subprocess.run(cmd, stdout=subprocess.PIPE, text=True)   # stderr (логи) — в консоль
    if proc.returncode != 0:
        raise RuntimeError(f"процесс замера {engine} завершился с кодом {proc.returncode}")
    return json.loads(proc.stdout.strip().splitlines()[-1])


def _rows(data: dict) -> list[DayStats]:
    from datetime import date
    return [DayStats(date.fromisoformat(d), a, s, r) for d, a, s, r in data["rows"]]


def compare(left: str, right: str, variant: int, days_list: list[int], runs: int,
            csv_path: str | None, out_dir: Path, log_file: str) -> int:
    out_dir.mkdir(parents=True, exist_ok=True)
    engines = {left: left, right: right}
    if left == right:                         # одна база против себя — проверка воспроизводимости
        right = f"{right}#2"
        engines = {left: left, right: left}
    sections, summary, code = [], [], 0
    for days in days_list:
        week = Week.from_variant(variant, days)
        results, failures = {}, []
        for label, engine in engines.items():
            try:
                results[label] = run_child(engine, variant, days, runs, csv_path, log_file)
                results[label]["engine"] = label
            except Exception as exc:
                failures.append(failure_record(label, exc))
                log.error("%s: %s", label, failures[-1]["error"])
        mismatch = None
        if len(results) == 2:
            mismatch = first_mismatch(_rows(results[left]), _rows(results[right]))
            if mismatch:
                print(f"РАСХОЖДЕНИЕ {mismatch.day}: {mismatch.field} — {left}={mismatch.left}, "
                      f"{right}={mismatch.right}. Сравнение остановлено.")
                code = 1
            else:
                print(f"{week.first_day}…{week.last_day}: все {days} строк совпали "
                      f"(attempts, successful, revenue_kopecks).")
        else:
            code = 2
        sections.append(_section(week, runs, results, failures, mismatch, left, right))
        if len(results) == 2:
            summary.append((days, results[left], results[right]))
        if mismatch:
            break

    md = [f"# Замеры {left} vs {right}, вариант {variant}", ""]
    if len(summary) > 1:
        md += [f"| Дней | Повторов | {left}: медиана, мс | {right}: медиана, мс | {left}: пик RSS, МиБ "
               f"| {right}: пик RSS, МиБ |", "|---:|---:|---:|---:|---:|---:|"]
        md += [f"| {d} | {runs} | {a['median_ms']} | {b['median_ms']} | {a['peak_rss_mib']} | "
               f"{b['peak_rss_mib']} |" for d, a, b in summary]
        md.append("")
    md += sections
    stem = f"bench_{left}_{right.replace('#', '')}_v{variant}_" + "-".join(map(str, days_list)) + f"d_{runs}r"
    path = out_dir / f"{stem}.md"
    path.write_text("\n".join(md), encoding="utf-8")
    (out_dir / f"{stem}.json").write_text(
        json.dumps([{"days": d, left: a, right: b} for d, a, b in summary], ensure_ascii=False,
                   indent=2), encoding="utf-8")
    print("\n".join(md))
    log.info("Замеры записаны: %s", path)
    return code


def _section(week, runs, results, failures, mismatch, left, right) -> str:
    lines = [f"## Период {week.first_day} – {week.last_day} ({week.length} дн.), {runs} повторов", "",
             "| Хранилище | Прогрев, мс | Время каждого повтора, мс | Медиана, мс | Мин–макс, мс "
             "| Пик RSS клиента, МиБ |",
             "|---|---:|---|---:|---:|---:|"]
    for r in results.values():
        t = r["timings_ms"]
        lines.append(f"| {r['engine']} | {r['warmup_ms']} | {', '.join(map(str, t))} | {r['median_ms']} | "
                     f"{min(t)}–{max(t)} | {r['peak_rss_mib']} |")
    lines.append("")
    if results:
        starts = min(r["started_at"] for r in results.values())
        ends = max(r["finished_at"] for r in results.values())
        any_r = next(iter(results.values()))
        lines.append(f"- Python запускался: {starts} – {ends} ({any_r['python']}, {any_r['platform']}), "
                     f"каждая база в отдельном процессе")
        for r in results.values():
            lines.append(f"- {r['engine']}: {r['where']}")
        lines.append("- Время — от отправки SQL до получения всех строк в Python; прогрев не входит. "
                     "Пик RSS — память процесса Python с драйвером, не сервера.")
    if len(results) == 2 and not mismatch:
        a, b = results[left], results[right]
        overlap = min(a["timings_ms"]) <= max(b["timings_ms"]) and min(b["timings_ms"]) <= max(a["timings_ms"])
        lines.append(f"- Сверка: все {week.length} строк совпали. Диапазоны повторов "
                     f"{'пересекаются' if overlap else 'не пересекаются'}.")
    if mismatch:
        lines.append(f"- **Расхождение {mismatch.day}** по `{mismatch.field}`: {left}={mismatch.left}, "
                     f"{right}={mismatch.right}. Сравнение остановлено.")
    for f in failures:
        lines.append(f"- Сбой {f['engine']} в {f['at_utc']}: {f['error']}")
    lines.append("")
    return "\n".join(lines)
