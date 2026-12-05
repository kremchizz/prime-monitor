import csv
import json
from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest
import requests

from prime.hw4 import rates as R
from prime.hw4.cli import main
from prime.hw4.fake_cbr import FakeCbr, build_xml, load_fixtures
from prime.hw4.report import WeeklyReport
from prime.hw4.safe_log import redact
from prime.hw4.sources import sqlite_daily, sqlite_load
from prime.hw4.week import Week, fill_week, first_mismatch

FIXTURES = str(Path(__file__).parent / "fixtures" / "cbr_rates_TEST.json")
WEEK = Week.from_variant(3)                 # 09–15.04.2025, JPY
WED = date(2025, 4, 9)


@pytest.fixture(autouse=True)
def no_sleep(monkeypatch):
    monkeypatch.setattr(R.time, "sleep", lambda s: None)


def client(url):
    return R.CbrClient(url, sleep=lambda s: None)


def test_variant_mapping():
    assert (WEEK.first_day, WEEK.last_day, WEEK.currency) == (date(2025, 4, 9), date(2025, 4, 15), "JPY")
    assert Week.from_variant(1).currency == "USD" and Week.from_variant(2).currency == "CNY"
    assert WEEK.end_utc.isoformat() == "2025-04-16T00:00:00+00:00"
    assert len(Week.from_variant(3, 30).days) == 30


#  разбор XML ЦБ 

REAL_SHAPE = """<?xml version="1.0" encoding="windows-1251"?>
<ValCurs Date="12.04.2025" name="Foreign Currency Market">
<Valute ID="R01235"><NumCode>840</NumCode><CharCode>USD</CharCode><Nominal>1</Nominal><Name>Доллар США</Name><Value>84,9858</Value><VunitRate>84,9858</VunitRate></Valute>
<Valute ID="R01820"><NumCode>392</NumCode><CharCode>JPY</CharCode><Nominal>100</Nominal><Name>Иен</Name><Value>58,1234</Value><VunitRate>0,581234</VunitRate></Valute>
</ValCurs>""".encode("cp1251")


def test_parse_daily_sunday_has_saturday_rate():
    r = R.parse_daily(REAL_SHAPE, "JPY", date(2025, 4, 13))
    assert (r.request_day, r.rate_date, r.nominal) == (date(2025, 4, 13), date(2025, 4, 12), 100)
    assert r.unit_rate == Decimal("0.581234") == r.value / r.nominal


def test_parse_daily_rejects_inconsistent_and_missing():
    bad = REAL_SHAPE.replace(b"0,581234", b"0,600000")
    with pytest.raises(ValueError):
        R.parse_daily(bad, "JPY", date(2025, 4, 13))
    with pytest.raises(ValueError):
        R.parse_daily(REAL_SHAPE, "CNY", date(2025, 4, 13))


#  повторы 

class Session:
    """Отдаёт заранее заданные ответы и считает вызовы."""
    def __init__(self, *responses):
        self.responses, self.calls = list(responses), 0

    def get(self, url, params, timeout):
        assert timeout                      # тайм-аут задан всегда
        self.calls += 1
        item = self.responses.pop(0)
        if isinstance(item, Exception):
            raise item
        resp = requests.Response()
        resp.status_code, resp._content = item
        return resp


@pytest.mark.parametrize("first", [requests.Timeout("t"), requests.ConnectionError("c"),
                                   (429, b""), (500, b""), (503, b"")])
def test_retry_then_success(first):
    s = Session(first, (200, REAL_SHAPE))
    c = R.CbrClient(session=s, sleep=lambda x: None)
    assert c.fetch(date(2025, 4, 13), "USD").unit_rate == Decimal("84.9858")
    assert s.calls == 2


def test_three_attempts_max_and_403_once():
    s = Session((503, b""), (503, b""), (503, b""), (200, REAL_SHAPE))
    with pytest.raises(R.RateUnavailable, match="503"):
        R.CbrClient(session=s, sleep=lambda x: None).fetch(WED, "JPY")
    assert s.calls == 3
    s = Session((403, b""), (200, REAL_SHAPE))
    with pytest.raises(R.RateUnavailable, match="403"):
        R.CbrClient(session=s, sleep=lambda x: None).fetch(WED, "JPY")
    assert s.calls == 1


def test_pauses_grow():
    pauses = []
    s = Session((503, b""), (503, b""), (503, b""))
    with pytest.raises(R.RateUnavailable):
        R.CbrClient(session=s, sleep=pauses.append).fetch(WED, "JPY")
    assert pauses == [1.0, 2.0]


#  четыре ситуации задания (через настоящий HTTP на localhost) 

def test_four_scenarios(tmp_path):
    fx = load_fixtures(FIXTURES)
    stats = fill_week(WEEK, [(d, 10, 8, 100000 + i) for i, d in enumerate(WEEK.days)])

    def run(db, fail):
        with FakeCbr(fail=fail, fixtures=fx) as fake:
            store, c = R.RateStore(db), client(fake.url)
            rates = R.ensure_rates(store, c, "JPY", WEEK.days)
            rep = WeeklyReport.build(WEEK, "test", stats, rates, cbr_requests=c.total_requests,
                                     rate_records=store.count("JPY"))
            return rep, c, fake

    db = tmp_path / "rates.sqlite"
    r1, c1, f1 = run(db, {WED: 503})
    assert c1.requests_by_day[WED] == 3 and f1.hits[WED] == 3 and c1.total_requests == 9
    assert [r.stats.day for r in r1.rows if r.rate is None] == [WED]
    assert r1.rate_records == 6 and all(r.revenue_rub > 0 for r in r1.rows)
    assert "курс недоступен: HTTP 503" in r1.to_markdown()

    r2, c2, _ = run(db, {})
    assert dict(c2.requests_by_day) == {WED: 1}
    assert all(r.revenue_foreign is not None for r in r2.rows) and r2.rate_records == 7

    r3, c3, f3 = run(db, {})
    assert c3.total_requests == 0 and sum(f3.hits.values()) == 0
    assert r3.to_dict()["days"] == r2.to_dict()["days"] and r3.rate_records == 7

    r4, c4, _ = run(tmp_path / "new.sqlite", {WED: 403})
    assert c4.requests_by_day[WED] == 1
    row = next(r for r in r4.rows if r.stats.day == WED)
    assert row.rate is None and row.revenue_rub == Decimal("1000.00") and "403" in row.miss_reason


def test_sunday_row_keeps_both_dates(tmp_path):
    with FakeCbr(fixtures=load_fixtures(FIXTURES)) as fake:
        store = R.RateStore(tmp_path / "r.sqlite")
        rates = R.ensure_rates(store, client(fake.url), "JPY", WEEK.days)
    sun = rates[date(2025, 4, 13)]
    assert sun.rate_date == date(2025, 4, 12)          # воскресенье — субботний курс
    assert rates[date(2025, 4, 14)].rate_date == date(2025, 4, 12)   # понедельник — тоже
    row = store.conn.execute("SELECT request_day, rate_date FROM cbr_rates WHERE request_day='2025-04-13'").fetchall()
    assert row == [("2025-04-13", "2025-04-12")]


def test_revenue_foreign_two_digits():
    stats = fill_week(WEEK, [(WED, 2, 1, 19999)])
    rate = R.Rate(WED, "JPY", WED, 100, Decimal("58.1234"), Decimal("0.581234"))
    rep = WeeklyReport.build(WEEK, "t", stats, {WED: rate})
    assert rep.rows[0].revenue_foreign == Decimal("344.08")   # 199.99 / 0.581234
    assert rep.rows[1].revenue_foreign is None and rep.rows[1].revenue_rub == 0


#  корректировка курса (исследование) 

def test_refresh_rate_updates_single_record(tmp_path):
    fx = load_fixtures(FIXTURES)
    xml_dir = tmp_path / "xml"; xml_dir.mkdir()
    store = R.RateStore(tmp_path / "r.sqlite")
    with FakeCbr(fixtures=fx) as fake:
        R.ensure_rates(store, client(fake.url), "JPY", WEEK.days)
    (xml_dir / "2025-04-10.xml").write_bytes(
        build_xml(date(2025, 4, 10), {"JPY": (100, Decimal("60.0000"))}))
    with FakeCbr(xml_dir=str(xml_dir), fixtures=fx) as fake:
        old, new = R.refresh_rate(store, client(fake.url), "JPY", date(2025, 4, 10))
    assert old.unit_rate != new.unit_rate == Decimal("0.6")
    assert store.count("JPY") == 7
    assert store.get("JPY", [date(2025, 4, 11)])[date(2025, 4, 11)].unit_rate == \
        fx[date(2025, 4, 11)]["JPY"][1] / 100


# платежи и сверка 

@pytest.fixture
def csv_path(tmp_path):
    rows = [
        ("2025-04-08 23:59:59+00:00", "success", "999.00"),
        ("2025-04-09 02:00:00+03:00", "success", "500.00"),   # 08.04 23:00 UTC
        ("2025-04-09 00:00:00+00:00", "success", "199.99"),
        ("2025-04-09 10:00:00+00:00", "failed", "199.99"),
        ("2025-04-11 12:00:00+00:00", "success", "0.10"),
        ("2025-04-11 12:00:01+00:00", "success", "0.20"),
        ("2025-04-15 23:59:59+00:00", "success", "50.00"),
        ("2025-04-16 00:00:00+00:00", "success", "777.00"),
    ]
    p = tmp_path / "payments.csv"
    with p.open("w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["payment_id", "paid_at", "status", "amount"])
        w.writerows((i, *r) for i, r in enumerate(rows))
    return p


def test_sqlite_daily_utc_bounds_and_zero_days(csv_path):
    res = sqlite_daily(sqlite_load(str(csv_path)), WEEK)
    got = {str(r.day): (r.attempts, r.successful, r.revenue_kopecks) for r in res.rows}
    assert len(res.rows) == 7
    assert got["2025-04-09"] == (2, 1, 19999) and got["2025-04-10"] == (0, 0, 0)
    assert got["2025-04-11"] == (2, 2, 30) and got["2025-04-15"] == (1, 1, 5000)


def test_first_mismatch_stops_at_first_day():
    a = fill_week(WEEK, [(date(2025, 4, 10), 5, 3, 100), (date(2025, 4, 12), 1, 1, 1)])
    b = fill_week(WEEK, [(date(2025, 4, 10), 5, 3, 101), (date(2025, 4, 12), 2, 1, 1)])
    m = first_mismatch(a, b)
    assert (m.day, m.field) == (date(2025, 4, 10), "revenue_kopecks")
    assert first_mismatch(a, a) is None


def test_redact(monkeypatch):
    monkeypatch.setenv("CH_PASSWORD", "s3cr3t!")
    msg = redact("postgresql://stud:hunter2@db:5432/prime failed; password=s3cr3t! bad")
    assert "hunter2" not in msg and "s3cr3t!" not in msg


# CLI сквозь

def test_cli_check_cbr_all_green(csv_path, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    assert main(["check-cbr", "--variant", "3", "--source", "sqlite", "--csv", str(csv_path),
                 "--fixtures", FIXTURES, "--day", "2025-04-13"]) == 0
    md = (tmp_path / "reports" / "cbr_checks_2025-04-09_JPY.md").read_text()
    assert md.count("✅") == 4
    log = (tmp_path / "logs" / "hw4.log").read_text()
    assert "2025-04-13: попытка 1/3 — HTTP 503" in log and "HTTP 403" in log


def test_cli_compare_separate_processes(csv_path, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("PYTHONPATH", str(Path(__file__).parents[1] / "src"))
    assert main(["compare-db", "--variant", "3", "--left", "sqlite", "--right", "sqlite",
                 "--csv", str(csv_path), "--runs", "3", "--days", "7,14"]) == 0
    data = json.loads(next((tmp_path / "reports").glob("bench_*.json")).read_text())
    assert [d["days"] for d in data] == [7, 14]
    assert len(data[0]["sqlite"]["timings_ms"]) == 3 and data[0]["sqlite"]["peak_rss_mib"] > 0
    assert data[0]["sqlite"]["started_at"] and data[0]["sqlite#2"]["rows"] == data[0]["sqlite"]["rows"]


def test_cli_db_failure_logged_without_password(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    import prime.hw4.bench as bench
    def boom(engine, csv):
        raise ConnectionError("could not connect to postgresql://stud:hunter2@127.0.0.1:1/prime")
    monkeypatch.setattr(bench, "open_engine", boom)
    assert main(["weekly-report", "--variant", "3", "--offline-rates"]) == 2
    text = (tmp_path / "logs" / "hw4.log").read_text()
    assert "hunter2" not in text and "postgres" in text and "clickhouse" in text


def test_sqlalchemy_dsn_converted_for_psycopg():
    from prime.hw4.sources import libpq_dsn, where
    dsn = "postgresql+psycopg://stud:pw@2.56.240.205:5432/prime?sslmode=require"
    assert libpq_dsn(dsn) == "postgresql://stud:pw@2.56.240.205:5432/prime?sslmode=require"


BAD_NOMINAL = REAL_SHAPE.replace(b"<Nominal>100</Nominal>", b"<Nominal>0</Nominal>")
ZERO_RATE = REAL_SHAPE.replace(b"58,1234", b"0,0000").replace(b"0,581234", b"0,000000")

@pytest.mark.parametrize("bad", [BAD_NOMINAL, ZERO_RATE])
def test_invalid_rate_is_a_miss_and_not_saved(bad, tmp_path):
    store = R.RateStore(tmp_path / "r.sqlite")
    client = R.CbrClient(session=Session((200, bad)), sleep=lambda x: None)
    rates = R.ensure_rates(store, client, "JPY", [date(2025, 4, 13)])
    assert isinstance(rates[date(2025, 4, 13)], R.RateMiss)
    assert store.count() == 0


def test_refresh_rate_rejects_day_outside_week(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    with pytest.raises(SystemExit):
        main(["refresh-rate", "--variant", "3", "--day", "2025-05-01",
              "--rates-db", str(tmp_path / "r.sqlite")])
    assert not (tmp_path / "r.sqlite").exists()