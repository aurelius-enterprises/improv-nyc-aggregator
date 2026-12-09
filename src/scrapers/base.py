"""Shared helpers for scrapers."""
from __future__ import annotations

import re
from datetime import datetime

_INVISIBLE = re.compile("[\ufeff\u200b\u200c\u200d\u2060]")


def normalize_text(value):
    """Strip BOM / zero-width characters and collapse whitespace.

    Non-strings (None) are returned unchanged.
    """
    if not isinstance(value, str):
        return value
    return " ".join(_INVISIBLE.sub("", value).split())


def infer_year(month: int, now: datetime | None = None, day: int = 1) -> int:
    """Pick the year for a month/day published without one.

    Chooses from {y-1, y, y+1} the year that puts the date nearest to today.
    """
    now = now or datetime.now()
    best, best_gap = now.year, None
    for year in (now.year - 1, now.year, now.year + 1):
        try:
            gap = abs((datetime(year, month, day) - now).days)
        except ValueError:
            continue
        if best_gap is None or gap < best_gap:
            best, best_gap = year, gap
    return best
