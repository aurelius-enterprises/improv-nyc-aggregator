"""Blocked-venue cache, Monday window and schedule resolution. No network."""
import io, json, os, sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import yaml
from src.models import Event
from src import venue_cache
from scripts import generate_newsletter as gn
from scripts import cache_blocked_venues as cbv

NOW = datetime(2026, 12, 14, 12, 0, tzinfo=timezone.utc)
MON = date(2026, 12, 14)
CFG = {"known_blocked": ["ucb"]}


def ev(day, venue="UCB"):
    return Event(title="Show", venue=venue, start_time=datetime(2026, 12, day, 20, 0),
                 description="d", url="http://x", source="ucb", price="$5")


def payload(fetched=NOW - timedelta(hours=2), events=None, venue="UCB"):
    return {"venue": venue, "fetched_at": fetched.isoformat(),
            "events": [e.to_dict() for e in (events if events is not None else [ev(15), ev(25)])]}



class _Ctx(io.BytesIO):
    def __enter__(self): return self
    def __exit__(self, *a): return False


def fake(data):
    body = data if isinstance(data, bytes) else json.dumps(data).encode()
    return mock.patch("urllib.request.urlopen", side_effect=lambda *a, **k: _Ctx(body))


def test_event_roundtrip():
    e = ev(15)
    assert Event.from_dict(json.loads(json.dumps(e.to_dict()))) == e


def test_fresh_cache_used_and_filtered(capsys):
    with fake(payload()):
        got = venue_cache.fetch_cached_events("ucb", MON, MON + timedelta(days=6), now=NOW)
    assert [e.start_time.day for e in got] == [15]  # Dec 25 outside Mon..Sun
    assert "using VM cache" in capsys.readouterr().out


def test_stale_cache_ignored(capsys):
    with fake(payload(fetched=NOW - timedelta(hours=37))):
        assert venue_cache.fetch_cached_events("ucb", MON, MON + timedelta(days=6), now=NOW) == []
    assert "⚠️" in capsys.readouterr().out


def test_malformed_cache_ignored():
    for bad in [b"not json", b"[]", json.dumps({"venue": "UCB"}).encode(),
                json.dumps(payload(events=[])| {"events": [{"title": 1}]}).encode(),
                json.dumps(payload(venue="Other")).encode()]:
        with fake(bad):
            assert venue_cache.fetch_cached_events("ucb", MON, MON + timedelta(days=6), now=NOW) == []


def test_event_cap():
    many = [ev(15)] * 600
    _, events = venue_cache.parse_payload(payload(events=many), "ucb", NOW)
    assert len(events) == 500


def test_non_blocked_venue_never_reads_cache():
    with mock.patch("urllib.request.urlopen") as u:
        assert gn._blocked_venue_fallback("PIT", ([], None, 0), MON, 7, CFG) == []
        assert gn._blocked_venue_fallback("PIT", (None, "boom", 0), MON, 7, CFG) == []
        u.assert_not_called()


def test_blocked_with_events_skips_cache_and_zero_uses_it():
    with mock.patch("urllib.request.urlopen") as u:
        assert gn._blocked_venue_fallback("UCB", ([ev(15)], None, 0), MON, 7, CFG) == []
        u.assert_not_called()
    with fake(payload(fetched=datetime.now(timezone.utc))):
        got = gn._blocked_venue_fallback("UCB", (None, "403", 0), date.today(), 7, CFG)
    assert isinstance(got, list)  # real dates differ; shape only


def test_cache_blocked_venues_writes_json(tmp_path):
    class S:
        def fetch(self, future_days): self.d = future_days; return [ev(15)]
    class Z:
        def fetch(self, future_days): raise AssertionError("non-blocked must not run")
    s = S()
    counts = cbv.cache_venues(tmp_path, 14, scrapers=[("UCB", s), ("PIT", Z())], cfg=CFG)
    assert counts == {"UCB": 1} and s.d == 14
    data = json.loads((tmp_path / "ucb.json").read_text())
    assert data["venue"] == "UCB" and data["events"][0]["title"] == "Show"
    datetime.fromisoformat(data["fetched_at"])
    assert not (tmp_path / "pit.json").exists()


def test_monday_window_is_mon_to_sun():
    captured = {}
    def fake_scrape(fd, start):
        captured["start"], captured["fd"] = start, fd
        raise SystemExit
    with mock.patch("scripts.generate_newsletter.datetime") as dt, \
         mock.patch("scripts.generate_newsletter.scrape_all", fake_scrape), \
         mock.patch("builtins.print"):
        dt.now.return_value = datetime(2026, 12, 14, 12, 0)
        try:
            gn.main(future_days=7, send=True, from_today=True)
        except SystemExit:
            pass
    assert captured["start"] == MON and captured["fd"] == 7
    end = MON + timedelta(days=6)
    assert end.weekday() == 6
    assert f"{MON.strftime('%b %d')} – {end.strftime('%b %d, %Y')}" == "Dec 14 – Dec 20, 2026"


def test_schedule_resolves_to_send_from_today():
    wf = yaml.safe_load(Path(".github/workflows/weekly-newsletter.yml").read_text())
    on = wf.get("on") or wf[True]
    assert on["schedule"] == [{"cron": "0 12 * * 1"}]
    env = wf["jobs"]["send-newsletter"]["env"]
    assert "github.event_name == 'schedule' && 'send'" in env["MODE"]
    assert "github.event_name == 'schedule' && 'true'" in env["FROM_TODAY_INPUT"]
    assert "github.event.inputs" not in Path(".github/workflows/weekly-newsletter.yml").read_text().split("steps:")[1]


def _parse(events, venue="UCB"):
    return venue_cache.parse_payload(payload(events=events, venue=venue), venue, NOW)[1]


def test_wrong_venue_or_source_rejected():
    other = ev(15, venue="Magnet")
    bad_src = ev(15); bad_src.source = "magnet"
    assert _parse([other, bad_src, ev(16, venue="UCB NY")]) == [ev(16, venue="UCB NY")]


def test_non_http_url_rejected():
    js = ev(15); js.url = "javascript:alert(1)"
    assert _parse([js, ev(16)]) == [ev(16)]


def test_good_event_kept():
    assert _parse([ev(15)]) == [ev(15)]


def test_real_scrape_all_with_four_tuple_results(monkeypatch):
    # scrape_all stores 4-tuples in LAST_SCRAPE and passes them to _blocked_venue_fallback; a stale 3-tuple unpack
    # there crashed every run (review of PR #30). Run the real scrape_all with stub scrapers, cache lookups off.
    today = date.today()

    class Stub:
        INFERS_YEAR = False
        dropped_far = 0

        def __init__(self, events=None, boom=False):
            self.events, self.boom = events or [], boom

        def fetch(self, future_days=7):
            if self.boom:
                raise RuntimeError("blocked")
            return list(self.events)

    ev = Event(title="Show", venue="PIT", start_time=datetime.combine(today + timedelta(days=1), datetime.min.time()).replace(hour=19),
               url="https://example.com/s", source="pit", description="")
    for cls in ("PitScraper", "MagnetScraper", "BccScraper", "SecondCityScraper", "CaveatScraper", "TheRatScraper"):
        monkeypatch.setattr(gn, cls, lambda ev=ev: Stub([ev]))
    monkeypatch.setattr(gn, "UcbScraper", lambda: Stub(boom=True))
    monkeypatch.setattr(venue_cache, "fetch_cached_events", lambda *a, **k: [])
    out = gn.scrape_all(7, today + timedelta(days=1))
    assert len(out) >= 1
    assert all(len(v) == 4 for v in gn.LAST_SCRAPE.values())
    assert gn.LAST_SCRAPE["UCB"][0] is None and gn.LAST_SCRAPE["UCB"][1].startswith("RuntimeError")
