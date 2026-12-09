"""Offline tests: PIT year rollover, text normaliser, Magnet/UCB parsing, models."""
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from src.models import Event
from src.scrapers import magnet as magnet_mod
from src.scrapers import ucb as ucb_mod
from src.scrapers.base import infer_year, normalize_text
from src.scrapers.pit import PitScraper

FIX = Path(__file__).parent / "fixtures"


class _FrozenDT(datetime):
    @classmethod
    def now(cls, tz=None):
        return cls(2026, 12, 9, 12, 0)


@pytest.fixture
def no_store(monkeypatch):
    for mod in (magnet_mod, ucb_mod):
        monkeypatch.setattr(mod.store, "init_db", lambda: None)
        monkeypatch.setattr(mod.store, "get_show", lambda url: None)
        monkeypatch.setattr(mod.store, "upsert_show", lambda **kw: 1)
        monkeypatch.setattr(mod.store, "upsert_occurrence", lambda *a, **k: None)
        monkeypatch.setattr(mod, "datetime", _FrozenDT)
    monkeypatch.setattr(magnet_mod.time, "sleep", lambda s: None)


# --- PIT year rollover -----------------------------------------------------

def test_pit_january_seen_in_december_is_next_year():
    d = PitScraper._parse_day_date("Jan", "3", now=datetime(2026, 12, 20))
    assert d == datetime(2027, 1, 3)


def test_pit_december_seen_in_december_stays_this_year():
    d = PitScraper._parse_day_date("Dec", "28", now=datetime(2026, 12, 20))
    assert d == datetime(2026, 12, 28)


def test_infer_year_small_lookback_stays_this_year():
    assert infer_year(1, datetime(2027, 2, 1)) == 2027
    assert infer_year(11, datetime(2026, 12, 1)) == 2026
    assert infer_year(10, datetime(2026, 12, 1)) == 2026  # past, filtered by caller


def test_infer_year_nearest_to_today():
    assert infer_year(1, datetime(2026, 12, 20), 3) == 2027
    assert infer_year(12, datetime(2027, 1, 5), 30) == 2026
    assert infer_year(6, datetime(2026, 6, 10), 15) == 2026


def test_pit_december_seen_in_january_is_last_year():
    d = PitScraper._parse_day_date("Dec", "30", now=datetime(2027, 1, 5))
    assert d == datetime(2026, 12, 30)


def test_pit_bad_date_returns_none():
    assert PitScraper._parse_day_date("Xyz", "3") is None


# --- normaliser ------------------------------------------------------------

def test_normalize_text_strips_invisible_and_collapses():
    assert normalize_text("T\ufeffhe  BCC\u200b Pig\u2060  Pen ") == "The BCC Pig Pen"
    assert normalize_text(None) is None


def test_event_cleans_title_and_venue():
    e = Event(title="A\u200dB  show", venue="BCC T\ufeffhe BCC Pig Pen", start_time=None,
              description="", url="", source="bcc")
    assert e.title == "AB show"
    assert e.venue == "BCC The BCC Pig Pen"


# --- UCB -------------------------------------------------------------------

def test_ucb_parses_time_with_zone_suffix():
    s = ucb_mod.UcbScraper.__new__(ucb_mod.UcbScraper)
    dt0, known0 = s._parse_card_datetime("Wednesday, December 9, 2026 @ 7:00 PM")
    assert known0 and dt0.hour == 19
    dt, known = s._parse_card_datetime("Wednesday, December 9, 2026 @ 7:00 PM EST")
    assert known and dt == datetime(2026, 12, 9, 19, 0)


def test_ucb_fetch_from_fixture(no_store):
    html = (FIX / "ucb_shows_today.html").read_text()
    s = ucb_mod.UcbScraper()
    s._make_request = lambda url: SimpleNamespace(text=html)
    events = s.fetch(future_days=2)
    assert len(events) == 2  # LA card skipped
    assert all(e.time_known for e in events)
    assert events[0].start_time == datetime(2026, 12, 9, 19, 0)
    assert events[0].venue.startswith("UCB NY")


# --- Magnet ----------------------------------------------------------------

def test_magnet_week_urls_include_next_week():
    urls = magnet_mod.MagnetScraper.__new__(magnet_mod.MagnetScraper)._get_week_urls(3)
    assert len(urls) == 2 and "?date=" in urls[1]


def test_magnet_fetch_from_fixture(no_store):
    html = (FIX / "magnet_week.html").read_text()
    s = magnet_mod.MagnetScraper()
    s._make_request = lambda url, headers=None, **kw: SimpleNamespace(text=html)
    events = s.fetch(future_days=1)
    assert len(events) >= 4
    first = events[0]
    assert first.title.startswith("Magnet Community Mixer")
    assert first.start_time == datetime(2026, 12, 9, 18, 0)
    assert first.price == "$5"


def test_magnet_retries_with_backoff(monkeypatch):
    import requests
    monkeypatch.setattr(magnet_mod.store, "init_db", lambda: None)
    sleeps = []
    monkeypatch.setattr(magnet_mod.time, "sleep", sleeps.append)
    s = magnet_mod.MagnetScraper()
    calls = {"n": 0}

    class _Sess:
        headers = {}
        def get(self, *a, **k):
            calls["n"] += 1
            if calls["n"] < 3:
                raise requests.exceptions.ConnectionError("boom")
            return SimpleNamespace(raise_for_status=lambda: None, text="ok")

    monkeypatch.setattr(magnet_mod.requests, "Session", _Sess)
    s.session = _Sess()
    assert s._make_request("http://x").text == "ok"
    assert len(sleeps) == 2 and sleeps[1] > sleeps[0]
