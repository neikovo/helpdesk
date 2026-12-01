"""SLA clock: calendar time (24/7) or working hours with holidays (task 13).

All datetimes are aware (UTC in the database); working hours are evaluated in Europe/Sofia local time.
"""
from __future__ import annotations

from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

TZ = ZoneInfo("Europe/Sofia")
MAX_DAYS = 3 * 366  # safety bound for the loops


def parse_hhmm(text: str, default: time) -> time:
    try:
        hh, mm = (int(x) for x in str(text).strip().split(":"))
        return time(hh, mm)
    except (ValueError, TypeError):
        return default


def parse_holidays(lines) -> set[date]:
    """Accepts DD.MM.YYYY or YYYY-MM-DD, one per line / list item; anything else is ignored."""
    out = set()
    items = lines.splitlines() if isinstance(lines, str) else (lines or [])
    for raw in items:
        s = str(raw).strip().split("#")[0].strip()
        for fmt in ("%d.%m.%Y", "%Y-%m-%d"):
            try:
                out.add(datetime.strptime(s, fmt).date())
                break
            except ValueError:
                continue
    return out


class Clock24:
    """Plain calendar time."""
    business = False

    def add(self, start: datetime, seconds: float) -> datetime:
        return start + timedelta(seconds=seconds)

    def between(self, a: datetime, b: datetime) -> float:
        return max(0.0, (b - a).total_seconds())


class BusinessClock:
    """Counts only working time: chosen weekdays between start and end, excluding holidays."""
    business = True

    def __init__(self, days: list[int], start: time, end: time, holidays: set[date]):
        self.days = set(days)          # 0 = Monday ... 6 = Sunday
        self.start = start
        self.end = end
        self.holidays = holidays

    def _window(self, d: date) -> tuple[datetime, datetime] | None:
        if d.weekday() not in self.days or d in self.holidays or self.end <= self.start:
            return None
        return (datetime.combine(d, self.start, TZ), datetime.combine(d, self.end, TZ))

    def add(self, start: datetime, seconds: float) -> datetime:
        if not self.days or self.end <= self.start:
            return start + timedelta(seconds=seconds)
        cur = start.astimezone(TZ)
        left = float(seconds)
        d = cur.date()
        for _ in range(MAX_DAYS):
            w = self._window(d)
            if w:
                s, e = max(w[0], cur), w[1]
                if s < e:
                    avail = (e - s).total_seconds()
                    if left <= avail:
                        return (s + timedelta(seconds=left)).astimezone(timezone.utc)
                    left -= avail
            d += timedelta(days=1)
            cur = datetime.combine(d, time(0), TZ)
        return start + timedelta(seconds=seconds)  # misconfigured calendar: fall back

    def between(self, a: datetime, b: datetime) -> float:
        if b <= a:
            return 0.0
        a, b = a.astimezone(TZ), b.astimezone(TZ)
        total = 0.0
        d = a.date()
        for _ in range(MAX_DAYS):
            if d > b.date():
                break
            w = self._window(d)
            if w:
                s, e = max(w[0], a), min(w[1], b)
                if s < e:
                    total += (e - s).total_seconds()
            d += timedelta(days=1)
        return total


def clock_for(cfg, priority: str):
    """The clock that applies to a priority: working hours when enabled, unless that priority is 24/7."""
    bh = cfg["business_hours"]
    if not bh.get("enabled") or priority in (bh.get("always_on") or []):
        return Clock24()
    return BusinessClock(days=[int(x) for x in bh.get("days", [0, 1, 2, 3, 4])],
                         start=parse_hhmm(bh.get("start", "08:00"), time(8, 0)),
                         end=parse_hhmm(bh.get("end", "17:00"), time(17, 0)),
                         holidays=parse_holidays(bh.get("holidays", [])))
