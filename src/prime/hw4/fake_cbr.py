"""Подменный сервер ЦБ (как получить 503 или 403, когда настоящий сайт работает)

Сервер слушает localhost и отвечает на /scripts/XML_daily.asp?date_req=ДД/ММ/ГГГГ
  1. если дата в --fail — отдает этот код (503, 403, 429 …)
  2. если в --xml-dir есть файл ГГГГ-ММ-ДД.xml — отдает его (тестовая копия XML)
  3. если есть --fixtures (JSON) — собирает XML из него
  4. иначе, если задан --upstream проксирует настоящий ответ ЦБ

Отчет направляется сюда параметром --cbr-url http://127.0.0.1:8765/scripts/XML_daily.asp

  python -m prime.hw4 fake-cbr --upstream https://www.cbr.ru/scripts/XML_daily.asp \\
         --fail 2025-04-12=503
"""
from __future__ import annotations

import json
import logging
import threading
from collections import Counter
from datetime import date, datetime
from decimal import Decimal
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

log = logging.getLogger(__name__)
PATH = "/scripts/XML_daily.asp"


def build_xml(rate_date: date, valutes: dict[str, tuple[int, Decimal]]) -> bytes:
    """XML в формате ЦБ: запятая как разделитель, VunitRate = Value / Nominal."""
    def comma(x: Decimal, digits: int) -> str:
        return f"{x:.{digits}f}".replace(".", ",")

    items = "".join(
        f'<Valute ID="X{code}"><NumCode>000</NumCode><CharCode>{code}</CharCode>'
        f"<Nominal>{nominal}</Nominal><Name>{code}</Name>"
        f"<Value>{comma(Decimal(value), 4)}</Value>"
        f"<VunitRate>{comma(Decimal(value) / nominal, 6)}</VunitRate></Valute>"
        for code, (nominal, value) in valutes.items()
    )
    xml = (f'<?xml version="1.0" encoding="windows-1251"?>'
           f'<ValCurs Date="{rate_date:%d.%m.%Y}" name="Foreign Currency Market">{items}</ValCurs>')
    return xml.encode("cp1251")


def load_fixtures(path: str | Path) -> dict[date, dict[str, tuple[int, Decimal]]]:
    """{"2025-04-12": {"JPY": [100, "57.1234"], ...}} — даты установки курса."""
    raw = json.loads(Path(path).read_text(encoding="utf-8"))
    return {date.fromisoformat(d): {c: (int(n), Decimal(v)) for c, (n, v) in vals.items()}
            for d, vals in raw.items()}


class FakeCbr:
    def __init__(self, *, fail: dict[date, int] | None = None, xml_dir: str | None = None,
                 fixtures: dict | None = None, upstream: str | None = None,
                 host: str = "127.0.0.1", port: int = 0):
        self.fail = dict(fail or {})
        self.xml_dir = Path(xml_dir) if xml_dir else None
        self.fixtures = fixtures or {}
        self.upstream = upstream
        self.hits: Counter[date] = Counter()
        self.server = ThreadingHTTPServer((host, port), self._handler())
        self._thread: threading.Thread | None = None

    @property
    def url(self) -> str:
        host, port = self.server.server_address[:2]
        return f"http://{host}:{port}{PATH}"

    def _respond(self, day: date) -> tuple[int, bytes]:
        if day in self.fail:
            return self.fail[day], b"fake failure"
        if self.xml_dir and (self.xml_dir / f"{day}.xml").exists():
            return 200, (self.xml_dir / f"{day}.xml").read_bytes()
        if self.fixtures:
            known = [d for d in self.fixtures if d <= day]
            if not known:
                return 404, b"no fixture"
            rate_date = max(known)               # курс действует до следующей установки
            return 200, build_xml(rate_date, self.fixtures[rate_date])
        if self.upstream:
            import requests
            r = requests.get(self.upstream, params={"date_req": f"{day:%d/%m/%Y}"}, timeout=(5, 15))
            return r.status_code, r.content
        return 404, b"no data"

    def _handler(self):
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                url = urlsplit(self.path)
                try:
                    raw = parse_qs(url.query)["date_req"][0]
                    day = datetime.strptime(raw, "%d/%m/%Y").date()
                except (KeyError, ValueError):
                    self.send_error(400, "date_req=DD/MM/YYYY")
                    return
                fake.hits[day] += 1
                code, body = fake._respond(day)
                log.info("fake-cbr %s → %d", day, code)
                self.send_response(code)
                self.send_header("Content-Type", "application/xml; charset=windows-1251")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):  # тишина в stderr, логируем сами
                pass

        return Handler

    def start(self) -> "FakeCbr":
        self._thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self._thread.start()
        return self

    def stop(self) -> None:
        self.server.shutdown()
        self.server.server_close()

    def __enter__(self):
        return self.start()

    def __exit__(self, *exc):
        self.stop()


def parse_fail(items: list[str] | None) -> dict[date, int]:
    out = {}
    for item in items or []:
        d, code = item.split("=")
        out[date.fromisoformat(d)] = int(code)
    return out
