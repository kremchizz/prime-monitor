"""Считаем показатели по дням в четырех базах.
Начало и конец недели передаём в SQL параметрами.
Выручку считаем в копейках: каждую успешную оплату умножаем на 100,
округляем и складываем. Поэтому PostgreSQL и ClickHouse дают одинаковое
целое число, хотя хранят суммы в разных типах.
"""
from __future__ import annotations

import os
import time
from dataclasses import dataclass
from datetime import datetime

from .week import DayStats, Week, fill_week

PG_SQL = """
SELECT paid_at::date                                              AS day,
       count(*)                                                   AS attempts,
       count(*) FILTER (WHERE status = 'success')                 AS successful,
       coalesce(sum(round(amount * 100)) FILTER (WHERE status = 'success'), 0)::bigint
                                                                  AS revenue_kopecks
FROM prime.payments
WHERE paid_at >= %(start)s AND paid_at < %(end)s
GROUP BY 1
ORDER BY 1
"""

CH_SQL = """
SELECT toDate(paid_at, 'UTC')                                     AS day,
       count()                                                    AS attempts,
       countIf(status = 'success')                                AS successful,
       sumIf(toInt64(round(amount * 100)), status = 'success')    AS revenue_kopecks
FROM prime.payments
WHERE paid_at >= {start:DateTime('UTC')} AND paid_at < {end:DateTime('UTC')}
GROUP BY day
ORDER BY day
"""

SQLITE_SQL = """
SELECT date(paid_at)                                              AS day,
       count(*)                                                   AS attempts,
       sum(status = 'success')                                    AS successful,
       coalesce(sum(CASE WHEN status = 'success'
                         THEN CAST(round(amount * 100) AS INTEGER) END), 0)
                                                                  AS revenue_kopecks
FROM payments
WHERE julianday(paid_at) >= julianday(:start) AND julianday(paid_at) < julianday(:end)
GROUP BY 1
ORDER BY 1
"""

DUCKDB_SQL = """
SELECT CAST(paid_at AS DATE)                                      AS day,
       count(*)                                                   AS attempts,
       count(*) FILTER (WHERE status = 'success')                 AS successful,
       coalesce(sum(CAST(round(amount * 100) AS BIGINT)) FILTER (WHERE status = 'success'), 0)
                                                                  AS revenue_kopecks
FROM payments
WHERE paid_at >= $start AND paid_at < $end
GROUP BY 1
ORDER BY 1
"""


@dataclass
class Result:
    engine: str
    rows: list[DayStats]
    seconds: float


def _naive_utc(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%d %H:%M:%S")


# --- PostgreSQL ---------------------------------------------------------------

def libpq_dsn(dsn: str) -> str:
    """В .env строка в формате SQLAlchemy (postgresql+psycopg://…); psycopg ждёт postgresql://…"""
    for prefix in ("postgresql+psycopg://", "postgresql+psycopg2://", "postgres://"):
        if dsn.startswith(prefix):
            return "postgresql://" + dsn[len(prefix):]
    return dsn


def pg_connect(dsn: str | None = None):
    import psycopg  # из шаблона

    conn = psycopg.connect(libpq_dsn(dsn or os.environ["PRIME_DSN"]), connect_timeout=10)
    conn.execute("SET TIME ZONE 'UTC'")  # paid_at::date считаем по UTC
    return conn


def pg_daily(conn, week: Week) -> Result:
    t0 = time.perf_counter()
    with conn.cursor() as cur:
        cur.execute(PG_SQL, {"start": week.start_utc, "end": week.end_utc})
        rows = cur.fetchall()
    elapsed = time.perf_counter() - t0          # от отправки SQL до всех строк в Python
    return Result("postgres", fill_week(week, rows), elapsed)


# --- ClickHouse ---------------------------------------------------------------

def ch_connect():
    import clickhouse_connect

    return clickhouse_connect.get_client(
        host=os.environ["CH_HOST"],
        port=int(os.environ["CH_PORT"]),
        username=os.environ["CH_USER"],
        password=os.environ["CH_PASSWORD"],
        database=os.environ.get("CH_DATABASE", "default"),
        secure=True,
        connect_timeout=10,
    )


def ch_daily(client, week: Week) -> Result:
    t0 = time.perf_counter()
    rows = client.query(CH_SQL, parameters={"start": week.start_utc, "end": week.end_utc}).result_rows
    elapsed = time.perf_counter() - t0
    return Result("clickhouse", fill_week(week, rows), elapsed)


# --- Локальная отладка на снимке data/s9_s10/payments.csv ---------------------

def sqlite_load(csv_path: str):
    import csv
    import sqlite3

    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE payments (paid_at TEXT, status TEXT, amount REAL)")
    with open(csv_path, newline="", encoding="utf-8") as f:
        batch = []
        for rec in csv.DictReader(f):
            batch.append((rec["paid_at"], rec["status"], float(rec["amount"])))
            if len(batch) == 10_000:  # пакетная вставка
                conn.executemany("INSERT INTO payments VALUES (?, ?, ?)", batch)
                batch.clear()
        conn.executemany("INSERT INTO payments VALUES (?, ?, ?)", batch)
    return conn


def sqlite_daily(conn, week: Week) -> Result:
    t0 = time.perf_counter()
    rows = conn.execute(
        SQLITE_SQL, {"start": _naive_utc(week.start_utc), "end": _naive_utc(week.end_utc)}
    ).fetchall()
    elapsed = time.perf_counter() - t0
    return Result("sqlite", fill_week(week, rows), elapsed)


def duckdb_load(csv_path: str):
    import duckdb

    conn = duckdb.connect()
    conn.execute("SET TimeZone = 'UTC'")
    conn.execute(
        "CREATE TABLE payments AS SELECT CAST(paid_at AS TIMESTAMPTZ) AS paid_at, status, amount "
        "FROM read_csv_auto($p)",
        {"p": csv_path},
    )
    return conn


def duckdb_daily(conn, week: Week) -> Result:
    t0 = time.perf_counter()
    rows = conn.execute(DUCKDB_SQL, {"start": week.start_utc, "end": week.end_utc}).fetchall()
    elapsed = time.perf_counter() - t0
    return Result("duckdb", fill_week(week, rows), elapsed)


def where(engine: str) -> str:
    """Где находится база — только хост и порт, без логина и пароля."""
    from urllib.parse import urlsplit

    if engine == "postgres":
        dsn = os.environ.get("PRIME_DSN", "")
        if "://" in dsn:
            u = urlsplit(dsn)
            return f"{u.hostname}:{u.port or 5432}"
        parts = dict(p.split("=", 1) for p in dsn.split() if "=" in p)
        return f"{parts.get('host', '?')}:{parts.get('port', 5432)}"
    if engine == "clickhouse":
        return f"{os.environ.get('CH_HOST', '?')}:{os.environ.get('CH_PORT', '?')} (TLS)"
    return "локальный файл, в памяти процесса"
