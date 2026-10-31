"""Parsers for HTML pages of the lk.cometa.ru web cabinet.

The cabinet is a server-rendered Django site without a JSON API, so all data is
scraped from HTML. This module has no Home Assistant / aiohttp dependencies, so
it can be tested on saved pages.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta
import re
from typing import Any
from zoneinfo import ZoneInfo

TZ = ZoneInfo("Europe/Moscow")

_MONTHS = {
    "января": 1,
    "февраля": 2,
    "марта": 3,
    "апреля": 4,
    "мая": 5,
    "июня": 6,
    "июля": 7,
    "августа": 8,
    "сентября": 9,
    "октября": 10,
    "ноября": 11,
    "декабря": 12,
}

TARIFF_TOTAL = "Сумма"


class ParseError(Exception):
    """Raised when a page does not have the expected structure."""


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #
def to_float(value: Any) -> float | None:
    """Convert "22,053" / "0,0" / "-" / "239,00 В" to float (None if empty)."""
    if value is None:
        return None
    text = str(value).replace("\xa0", " ").strip()
    match = re.search(r"-?\d+(?:[.,]\d+)?", text)
    if not match or text in ("-", "—", ""):
        return None
    return float(match.group(0).replace(",", "."))


def _text(html: str) -> str:
    """Strip tags from a fragment and normalise whitespace."""
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", html)).strip()


def _parse_date_label(label: str, now: datetime) -> datetime | None:
    """Parse the row label of a report table into an aware datetime.

    Supported: "01.09.2026", "07.2026", "1 октября 00:00 - 00:30".
    """
    label = label.strip()

    match = re.fullmatch(r"(\d{2})\.(\d{2})\.(\d{4})", label)
    if match:
        d, m, y = map(int, match.groups())
        return datetime(y, m, d, tzinfo=TZ)

    match = re.fullmatch(r"(\d{2})\.(\d{4})", label)
    if match:
        m, y = map(int, match.groups())
        return datetime(y, m, 1, tzinfo=TZ)

    match = re.match(r"(\d{1,2})\s+([а-яё]+)\s+(\d{1,2}):(\d{2})", label, re.I)
    if match and match.group(2).lower() in _MONTHS:
        d = int(match.group(1))
        m = _MONTHS[match.group(2).lower()]
        hh, mm = int(match.group(3)), int(match.group(4))
        year = now.year
        candidate = datetime(year, m, d, hh, mm, tzinfo=TZ)
        # the page shows no year; never put a slot more than ~6 months ahead
        if candidate - now > timedelta(days=180):
            candidate = candidate.replace(year=year - 1)
        return candidate

    return None


# --------------------------------------------------------------------------- #
# electricity widgets / reports
# --------------------------------------------------------------------------- #
def parse_last_usage(html: str) -> dict[str, Any]:
    """Parse the "Показания на начало суток" widget.

    Returns {"as_of": aware datetime, "values": {"Сумма": 53.331, ...}}.
    """
    stamp = re.search(r"(\d{2})\.(\d{2})\.(\d{4})\s+(\d{2}):(\d{2})", html)
    pairs = re.findall(
        r'<div class="data">\s*(.*?)\s*</div>\s*<div class="description">\s*(.*?)\s*</div>',
        html,
        re.S,
    )
    values: dict[str, float | None] = {}
    for raw_value, raw_desc in pairs:
        name = _text(raw_desc).split(",")[0].strip()
        if name:
            values[name] = to_float(raw_value)
    if not stamp or not values:
        raise ParseError("last-usage-data: no timestamp or values found")
    d, m, y, hh, mm = map(int, stamp.groups())
    return {"as_of": datetime(y, m, d, hh, mm, tzinfo=TZ), "values": values}


def parse_report_table(
    html: str, now: datetime
) -> list[tuple[datetime, dict[str, float | None]]]:
    """Parse a report table (hh-hours, hh-days, hh-months, dd-days, dd-months).

    Returns rows as (datetime, {column name: value}). Column names are tariff
    names ("Сумма", "День", "Ночь") or the measurement type ("A+") for hourly data.
    """
    table = re.search(r"<table[^>]*usage-report[^>]*>(.*?)</table>", html, re.S)
    if not table:
        raise ParseError("report table not found")
    body = table.group(1)

    head = re.search(r"<thead>(.*?)</thead>", body, re.S)
    if not head:
        raise ParseError("report table header not found")
    head_rows = re.findall(r"<tr[^>]*>(.*?)</tr>", head.group(1), re.S)
    columns = [
        _text(c).split(",")[0].strip()
        for c in re.findall(r"<th[^>]*>(.*?)</th>", head_rows[-1], re.S)
    ]

    rows: list[tuple[datetime, dict[str, float | None]]] = []
    tbody = re.search(r"<tbody>(.*?)</tbody>", body, re.S)
    for tr in re.findall(r"<tr[^>]*>(.*?)</tr>", tbody.group(1) if tbody else "", re.S):
        cells = [_text(c) for c in re.findall(r"<td[^>]*>(.*?)</td>", tr, re.S)]
        if len(cells) < 2:
            continue
        stamp = _parse_date_label(cells[0], now)
        if stamp is None:
            continue
        values = cells[1:]
        rows.append(
            (
                stamp,
                {
                    name: to_float(values[i]) if i < len(values) else None
                    for i, name in enumerate(columns)
                },
            )
        )
    if not rows:
        raise ParseError("report table has no rows")
    return rows


# --------------------------------------------------------------------------- #
# power quality
# --------------------------------------------------------------------------- #
def _parse_pq_time(label: str, now: datetime) -> datetime | None:
    label = label.strip()
    match = re.match(r"(Сегодня|Вчера),?\s+(\d{1,2}):(\d{2})(?::(\d{2}))?", label)
    if match:
        day = now.date() - timedelta(days=1 if match.group(1) == "Вчера" else 0)
        return datetime(
            day.year,
            day.month,
            day.day,
            int(match.group(2)),
            int(match.group(3)),
            int(match.group(4) or 0),
            tzinfo=TZ,
        )
    match = re.match(
        r"(\d{1,2})\s+([а-яё]+)(?:\s+(\d{4}))?,?\s+(\d{1,2}):(\d{2})(?::(\d{2}))?",
        label,
        re.I,
    )
    if match and match.group(2).lower() in _MONTHS:
        year = int(match.group(3)) if match.group(3) else now.year
        stamp = datetime(
            year,
            _MONTHS[match.group(2).lower()],
            int(match.group(1)),
            int(match.group(4)),
            int(match.group(5)),
            int(match.group(6) or 0),
            tzinfo=TZ,
        )
        if not match.group(3) and stamp - now > timedelta(days=1):
            stamp = stamp.replace(year=year - 1)
        return stamp
    return None


def parse_power_quality(html: str, now: datetime) -> list[dict[str, Any]]:
    """Parse the "Качество сети" table, newest measurement first.

    Each item: {"time": dt, "voltage": {1: 239.0}, "current": {1: 0.03},
    "frequency": 49.99}.
    """
    table = re.search(r'<table class="list report">(.*?)</table>', html, re.S)
    if not table:
        raise ParseError("power quality table not found")
    items: list[dict[str, Any]] = []
    tbody = re.search(r"<tbody>(.*?)</tbody>", table.group(1), re.S)
    for tr in re.findall(r"<tr[^>]*>(.*?)</tr>", tbody.group(1) if tbody else "", re.S):
        cells = re.findall(r"<td([^>]*)>(.*?)</td>", tr, re.S)
        if len(cells) < 4:
            continue
        stamp = _parse_pq_time(_text(cells[0][1]), now)
        if stamp is None:
            continue

        def per_phase(cell_html: str) -> dict[int, float | None]:
            return {
                int(p): to_float(v)
                for p, v in re.findall(
                    r"Фаза\s*(\d+)\s*</nobr>\s*:\s*<nobr>\s*([^<]+?)\s*</nobr>",
                    cell_html,
                )
            }

        items.append(
            {
                "time": stamp,
                "voltage": per_phase(cells[1][1]),
                "current": per_phase(cells[2][1]),
                "frequency": to_float(_text(cells[3][1])),
            }
        )
    items.sort(key=lambda x: x["time"], reverse=True)
    return items


# --------------------------------------------------------------------------- #
# device list / info
# --------------------------------------------------------------------------- #
def parse_device_ids(html: str) -> list[str]:
    """Find device ids (24 hex chars) linked from /user/devices/my/."""
    seen: list[str] = []
    for dev in re.findall(r"/user/(?:devices|reports)/([0-9a-f]{24})/", html):
        if dev not in seen:
            seen.append(dev)
    return seen


def extract_device_id(text: str) -> str | None:
    """Find a 24-hex device id in free text (id itself or a pasted page URL)."""
    match = re.search(r"(?<![0-9a-f])[0-9a-f]{24}(?![0-9a-f])", text.lower())
    return match.group(0) if match else None


def find_device_candidates(html: str, serial: str, per_hit: int = 3) -> list[str]:
    """Device ids linked near an occurrence of the serial number, nearest first.

    The layout of the device list is not known exactly, so this only proposes
    candidates; the caller must confirm each one on the device's info page.
    """
    pattern = re.compile(rf"(?<![0-9A-Za-z]){re.escape(serial)}(?![0-9A-Za-z])")
    links = [
        (m.start(), m.group(1))
        for m in re.finditer(r"/user/(?:devices|reports)/([0-9a-f]{24})/", html)
    ]
    out: list[str] = []
    for hit in pattern.finditer(html):
        near = sorted((abs(hit.start() - pos), dev) for pos, dev in links)
        taken = 0
        for dist, dev in near:
            if dist > 3000 or taken >= per_hit:
                break
            if dev not in out:
                out.append(dev)
            taken += 1
    return out


def parse_info(html: str) -> dict[str, Any]:
    """Parse optional device info. Never raises; missing fields are None."""
    text = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", "|", html))
    out: dict[str, Any] = {"serial": None, "manufacturer": None, "tariffs": None}
    m = re.search(r"Серийный номер:[\s|]*([0-9A-Za-z-]+)", text)
    if m:
        out["serial"] = m.group(1)
    m = re.search(r"Производитель:\s*([^|]+?)\s*\|", text)
    if m:
        out["manufacturer"] = m.group(1)
    m = re.search(r"Количество тарифов:[\s|]*(\d+)", text)
    if m:
        out["tariffs"] = int(m.group(1))
    return out


# --------------------------------------------------------------------------- #
# derived values
# --------------------------------------------------------------------------- #
def estimate_current_readings(
    last_usage: dict[str, Any] | None,
    usage_days: list[tuple[datetime, dict[str, float | None]]] | None,
) -> dict[str, float] | None:
    """Estimate current meter readings.

    The cabinet only publishes readings "at the start of the day" (usually with
    a lag of about a day). Estimate = last official reading + consumption of all
    days since then (from the half-hour data). Intervals the meter has not yet
    delivered are missing, so the estimate can be slightly low.
    """
    if not last_usage or not usage_days:
        return None
    base_day = last_usage["as_of"].date()
    first_day = min(d.date() for d, _ in usage_days)
    if base_day < first_day:
        return None  # history window does not reach the last reading
    result: dict[str, float] = {}
    for name, base in last_usage["values"].items():
        if base is None:
            continue
        extra = sum(
            (vals.get(name) or 0.0) for d, vals in usage_days if d.date() >= base_day
        )
        result[name] = round(base + extra, 3)
    return result or None


def find_by_day(
    rows: list[tuple[datetime, dict[str, float | None]]], day: date
) -> dict[str, float | None] | None:
    """Return the row for the given calendar day."""
    for stamp, vals in rows:
        if stamp.date() == day:
            return vals
    return None


def find_by_month(
    rows: list[tuple[datetime, dict[str, float | None]]], year: int, month: int
) -> dict[str, float | None] | None:
    """Return the row for the given month."""
    for stamp, vals in rows:
        if stamp.year == year and stamp.month == month:
            return vals
    return None

