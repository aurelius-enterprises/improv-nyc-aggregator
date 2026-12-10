"""Fallback cache for venues whose sites block GitHub's runners (health.yaml known_blocked).

The VM scrapes those venues and pushes cache/<venue>.json to the `venue-cache` branch;
the weekly run reads it back when the live scrape of that venue returned nothing.
The file is data only: strictly validated, never executed.
"""
from __future__ import annotations

import json
import urllib.request
from urllib.parse import urlparse
from datetime import date, datetime, timedelta, timezone

from src.config import GITHUB_REPO
from src.models import Event

CACHE_BRANCH = "venue-cache"
MAX_AGE = timedelta(hours=36)
MAX_EVENTS = 500
MAX_BYTES = 5_000_000


def cache_url(venue: str) -> str:
    return f"https://raw.githubusercontent.com/{GITHUB_REPO}/{CACHE_BRANCH}/cache/{venue.lower()}.json"


def build_payload(venue: str, events: list, now: datetime | None = None) -> dict:
    now = now or datetime.now(timezone.utc)
    return {"venue": venue, "fetched_at": now.isoformat(), "events": [e.to_dict() for e in events]}


def _safe_url(u: str) -> bool:
    """Empty is allowed (scrapers can produce it); anything else must be http(s)."""
    return u == "" or urlparse(u).scheme in ("http", "https")


def _event_ok(e: Event, venue: str) -> bool:
    """Cache files are unreviewed data: the event must belong to this venue and carry only http(s) URLs."""
    v = venue.lower()
    if e.source.lower() != v or not e.venue.lower().startswith(v):
        return False
    return _safe_url(e.url)


def parse_payload(data, venue: str, now: datetime | None = None):
    """Return (fetched_at, events) or raise ValueError. Enforces shape, age and the 500-event cap."""
    now = now or datetime.now(timezone.utc)
    try:
        if not isinstance(data, dict) or data.get("venue", "").lower() != venue.lower():
            raise ValueError("venue mismatch")
        fetched = datetime.fromisoformat(data["fetched_at"])
        if fetched.tzinfo is None:
            raise ValueError("fetched_at has no timezone")
        raw = data["events"]
        if not isinstance(raw, list):
            raise ValueError("events is not a list")
        if now - fetched > MAX_AGE:
            raise ValueError(f"stale (fetched {fetched.isoformat()})")
        if fetched - now > timedelta(minutes=10):
            raise ValueError("fetched_at is in the future")
        events = []
        for d in raw[:MAX_EVENTS]:
            try:
                e = Event.from_dict(d)
            except (KeyError, TypeError, ValueError, AttributeError):
                continue
            if _event_ok(e, venue):
                events.append(e)
        return fetched, events
    except (KeyError, TypeError, AttributeError) as e:
        raise ValueError(f"malformed cache: {e}") from e


def fetch_cached_events(venue: str, start_date: date, end_date: date, now: datetime | None = None, label: str | None = None):
    """Events for `venue` from the VM cache within [start_date, end_date], or [] (with a warning)."""
    label = label or venue
    try:
        with urllib.request.urlopen(cache_url(venue), timeout=20) as r:
            body = r.read(MAX_BYTES + 1)
        if len(body) > MAX_BYTES:
            raise ValueError("cache file too large")
        fetched, events = parse_payload(json.loads(body), venue, now)
    except Exception as e:  # noqa: BLE001 - any failure means "no cache", never a crash
        print(f"⚠️ {label}: VM cache unusable ({type(e).__name__}: {e}); carrying on with 0")
        return []
    events = [e for e in events if e.start_time and start_date <= e.start_time.date() <= end_date]
    print(f"ℹ️ {label}: using VM cache from {fetched.strftime('%Y-%m-%d %H:%M UTC')} ({len(events)} events)")
    return events
