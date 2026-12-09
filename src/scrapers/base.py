"""Shared helpers for scrapers."""
from __future__ import annotations

import re
from datetime import datetime

_INVISIBLE = re.compile(r"[﻿​‌‍⁠]")


def normalize_text(value):
    """Strip BOM / zero-width characters and collapse whitespace.

    Non-strings (None) are returned unchanged.
    """
    if not isinstance(value, str):
        return value
    return " ".join(_INVISIBLE.sub("", value).split())


def infer_year(month: int, now: datetime | None = None) -> int:
    """Pick the year for a month/day that was published without one.

    Calendars only show upcoming events, so a month that is more than one
    month *behind* the current month (e.g. January seen in December) belongs
    to next year.  A month one behind (early-month look-back) stays this year.
    """
    now = now or datetime.now()
    return now.year + 1 if month < now.month - 1 else now.year
