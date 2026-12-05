"""Small helpers shared by the workshop service."""
from __future__ import annotations

import re
from datetime import datetime, timezone, timedelta

ISO_RE = re.compile(
    r"^(\d{4})-(\d{2})-(\d{2})[T ](\d{2}):(\d{2})(?::(\d{2})(?:\.(\d{1,6}))?)?"
    r"(Z|[+-]\d{2}:?\d{2})?$"
)


class DomainError(Exception):
    """An error that should be reported to the client with a status code."""

    def __init__(self, status, message, details=None):
        super().__init__(message)
        self.status = status
        self.message = message
        self.details = details or []


def parse_dt(value, field="time"):
    if isinstance(value, datetime):
        return value.replace(tzinfo=None) if value.tzinfo else value
    if not isinstance(value, str):
        raise DomainError(400, f"{field} must be an ISO-8601 timestamp")
    m = ISO_RE.match(value.strip())
    if not m:
        raise DomainError(400, f"{field} is not a valid ISO-8601 timestamp: {value!r}")
    y, mo, d, h, mi = (int(m.group(i)) for i in range(1, 6))
    s = int(m.group(6) or 0)
    us = int((m.group(7) or "0").ljust(6, "0"))
    tz = m.group(8)
    dt = datetime(y, mo, d, h, mi, s, us)
    if tz and tz != "Z":
        sign = 1 if tz[0] == "+" else -1
        tz = tz[1:].replace(":", "")
        dt -= sign * timedelta(hours=int(tz[:2]), minutes=int(tz[2:]))
    return dt


def fmt_dt(dt):
    if dt is None:
        return None
    if isinstance(dt, str):  # already formatted (e.g. after a JSON round trip)
        return dt
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def now():
    return datetime.now(timezone.utc).replace(tzinfo=None, microsecond=0)


def overlaps(a_start, a_end, b_start, b_end):
    """Half-open interval overlap: [a_start, a_end) vs [b_start, b_end)."""
    return a_start < b_end and b_start < a_end


def gap_free(start, end, segments):
    """True when the segments tile [start, end) without gaps or overlaps."""
    cursor = start
    for s_start, s_end in sorted(segments):
        if s_start > cursor or s_start < cursor:
            return False
        cursor = s_end
        if cursor > end:
            return False
    return cursor == end


def normalize_time(value, field="time"):
    return parse_dt(value, field)
