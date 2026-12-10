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


MAX_DAYS_OUT = 60  # keep in sync with thresholds.max_days_out in health.yaml


def note_far(scraper, event_date, today) -> None:
    """Count a date the scraper is about to drop that is implausibly far from today
    (e.g. a wrong-year parse), so the health check can still see it.

    Only scrapers with INFERS_YEAR = True are counted: the others read full dates from the
    source, so a far date is just a long archive/lookahead, not a wrong-year parse."""
    if not getattr(scraper, "INFERS_YEAR", False):
        return
    d = event_date.date() if isinstance(event_date, datetime) else event_date
    t = today.date() if isinstance(today, datetime) else today
    if abs((d - t).days) > MAX_DAYS_OUT:
        scraper.dropped_far = getattr(scraper, "dropped_far", 0) + 1
