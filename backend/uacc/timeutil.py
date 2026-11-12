"""Local time for every schedule and every time shown. One place, so nothing drifts.

The wall clock is a fixed UTC offset from the instance settings (instance.utc_offset_minutes; default UTC). A fixed
offset is exact for zones without daylight saving time.
"""
from datetime import UTC, date, datetime, time, timedelta, timezone  # noqa: F401 (timedelta, timezone re-exported)

from . import instance

LOCAL_TZ = instance.get().tz
TZ_LABEL = instance.get().timezone_label


def now_utc() -> datetime:
    return datetime.now(UTC)


def to_local(dt: datetime | None = None) -> datetime:
    """`dt` (aware; default now) as local wall time."""
    return (dt or now_utc()).astimezone(LOCAL_TZ)


def local_date(dt: datetime | None = None) -> date:
    return to_local(dt).date()


def local_midnight(dt: datetime | None = None) -> datetime:
    """Start of the local day that contains `dt` (default now)."""
    return to_local(dt).replace(hour=0, minute=0, second=0, microsecond=0)


def at_local(day: date, hhmm: time) -> datetime:
    """The aware instant of local wall time `hhmm` on `day`."""
    return datetime.combine(day, hhmm, tzinfo=LOCAL_TZ)


def parse_hhmm(value: str) -> time:
    """'07:00' -> time(7, 0). Strict: two-digit hour 00-23 and minute 00-59."""
    if not isinstance(value, str) or len(value) != 5 or value[2] != ":" \
            or not (value[:2].isdigit() and value[3:].isdigit()):
        raise ValueError(f"expected HH:MM, got {value!r}")
    hh, mm = int(value[:2]), int(value[3:])
    if hh > 23 or mm > 59:
        raise ValueError(f"expected HH:MM, got {value!r}")
    return time(hh, mm)


def in_window(t: time, start: time, end: time) -> bool:
    """Is wall time `t` inside [start, end)? start > end crosses midnight; start == end is an empty window."""
    if start == end:
        return False
    if start < end:
        return start <= t < end
    return t >= start or t < end
