"""Health check + pre-send gate tests: fixtures, frozen date, no network."""
import sys, os
from datetime import date, datetime, timedelta

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from src.models import Event
from scripts.health_check import evaluate, failing_lines, load_config
from scripts.generate_newsletter import apply_gate

TODAY = date(2026, 3, 10)
CFG = load_config()


def ev(days, title="Show", known=True, year=None):
    t = datetime.combine(TODAY + timedelta(days=days), datetime.min.time()).replace(hour=20)
    if year:
        t = t.replace(year=year)
    return Event(title=title, venue="v", start_time=t, description="", url="u",
                 source="s", time_known=known)


def good(n):
    return [ev(1 + i % 14, f"Show {i}") for i in range(n)]


def full_week():
    return {"PIT": (good(25), None), "BCC": (good(20), None), "Magnet": (good(12), None),
            "UCB": (good(12), None), "Second City": (good(5), None),
            "Caveat": (good(4), None), "The Rat": (good(3), None)}


def status(report, venue):
    return next(v for v in report["venues"] if v["venue"] == venue)["status"]


def test_normal_week_passes():
    r = evaluate(full_week(), TODAY, CFG)
    assert r["status"] == "pass"
    assert failing_lines(r) == []


def test_pit_wrong_year_fails():
    res = full_week()
    res["PIT"] = ([ev(1 + i % 14, year=2025) for i in range(25)], None)
    r = evaluate(res, TODAY, CFG)
    assert status(r, "PIT") == "fail" and r["status"] == "fail"
    assert any(l.startswith("HEALTH_FAIL venue=pit check=wrong_year") for l in failing_lines(r))


def test_zero_with_high_expected_min_fails():
    res = full_week()
    res["BCC"] = ([], None)
    assert status(evaluate(res, TODAY, CFG), "BCC") == "fail"


def test_zero_low_expected_min_degraded():
    res = full_week()
    res["Caveat"] = ([], None)
    r = evaluate(res, TODAY, CFG)
    assert status(r, "Caveat") == "degraded" and r["status"] == "degraded"


def test_ucb_blocked_degraded_overall_not_fail():
    res = full_week()
    res["UCB"] = ([], None)
    r = evaluate(res, TODAY, CFG)
    assert status(r, "UCB") == "degraded"
    assert r["status"] != "fail"
    res["UCB"] = (None, "HTTPError: 403")
    assert status(evaluate(res, TODAY, CFG), "UCB") == "degraded"


def test_holiday_window_zero_degraded():
    res = full_week()
    res["PIT"] = ([], None)
    r = evaluate(res, date(2026, 12, 28), CFG)
    assert status(r, "PIT") == "degraded"
    assert evaluate(res, TODAY, CFG)["status"] == "fail"


def test_tba_over_10_percent_fails():
    res = full_week()
    res["Magnet"] = ([ev(1 + i % 14, known=(i > 3)) for i in range(12)], None)
    r = evaluate(res, TODAY, CFG)
    assert status(r, "Magnet") == "fail"
    assert any("check=format_break" in l for l in failing_lines(r))


def test_invisible_title_fails():
    res = full_week()
    e = good(12)
    e[0].title = "x"
    e[0].title = "​"
    res["Magnet"] = (e, None)
    assert status(evaluate(res, TODAY, CFG), "Magnet") == "fail"


def test_json_shape():
    v = evaluate(full_week(), TODAY, CFG)["venues"][0]
    assert set(v) == {"venue", "status", "checks"}
    assert set(v["checks"][0]) == {"name", "status", "detail"}


def test_gate_downgrades_send_to_draft():
    bad = {"status": "fail"}
    assert apply_gate(bad, True, False, True) == (True, True, False, True)
    assert apply_gate(bad, False, False, True) == (True, True, False, True)


def test_gate_leaves_draft_and_passing_alone():
    assert apply_gate({"status": "fail"}, True, True, False) == (True, True, False, False)
    assert apply_gate({"status": "pass"}, True, False, True) == (True, False, True, False)
    assert apply_gate({"status": "degraded"}, True, False, True)[3] is False


def test_dropped_far_makes_wrong_year_fail_even_with_no_events():
    res = full_week()
    res["PIT"] = ([], None, 25)  # scraper dropped 25 wrong-year dates
    for today in (date(2026, 12, 28), TODAY):  # holiday window never softens wrong_year
        r = evaluate(res, today, CFG)
        assert status(r, "PIT") == "fail"
        assert any(l.startswith("HEALTH_FAIL venue=pit check=wrong_year") for l in failing_lines(r))


def test_midnight_fallback_counts_as_tba():
    res = full_week()
    mid = good(12)
    for e in mid[:4]:  # time_known=True but 00:00 fallback
        e.start_time = e.start_time.replace(hour=0)
    res["Magnet"] = (mid, None)
    r = evaluate(res, TODAY, CFG)
    assert status(r, "Magnet") == "fail"
    assert any("check=format_break" in l for l in failing_lines(r))


def test_scraper_error_small_venue_and_holiday_degraded():
    res = full_week()
    res["Caveat"] = (None, "ValueError: boom")
    assert status(evaluate(res, TODAY, CFG), "Caveat") == "degraded"
    res = full_week()
    res["PIT"] = (None, "ValueError: boom")
    assert status(evaluate(res, TODAY, CFG), "PIT") == "fail"
    assert status(evaluate(res, date(2026, 12, 28), CFG), "PIT") == "degraded"


def test_main_gated_failing_week_drafts_and_exits_1(monkeypatch, tmp_path):
    import pytest
    import scripts.generate_newsletter as gn
    import src.emailer.buttondown_sender as bs
    import types
    summ = types.ModuleType("src.agents.summarizer")
    pe = types.ModuleType("src.agents.performer_extractor")
    penr = types.ModuleType("src.agents.performer_enricher")
    ig = types.ModuleType("src.instagram.image_generator")
    for name, mod in (("summarizer", summ), ("performer_extractor", pe),
                      ("performer_enricher", penr)):
        monkeypatch.setitem(sys.modules, f"src.agents.{name}", mod)
    monkeypatch.setitem(sys.modules, "src.instagram.image_generator", ig)

    e = Event(title="Show", venue="PIT", start_time=datetime.now() + timedelta(days=2),
              description="", url="u", source="s")

    def fake_scrape_all(days, start):
        gn.LAST_SCRAPE.clear()
        gn.LAST_SCRAPE["PIT"] = ([], None, 25)  # wrong-year drops -> fail
        return [e], []

    calls = {"send": [], "carousel": 0}
    monkeypatch.setattr(gn, "scrape_all", fake_scrape_all)
    monkeypatch.setattr(gn, "SUMMARY_FILE", str(tmp_path / "s.txt"))
    monkeypatch.setattr(gn, "HTML_FILE", str(tmp_path / "s.html"))
    monkeypatch.setattr(gn, "archive_issue", lambda *a, **k: None)
    pe.extract_performers_from_events = lambda *a, **k: None
    penr.enrich_performers = lambda *a, **k: None
    summ.curate_events_json = lambda *a, **k: {
        "days": [{"shows": [{"venue": "PIT", "title": "Show"}]}]}
    monkeypatch.setattr(bs, "send_newsletter", lambda **kw: calls["send"].append(kw))
    ig.generate_carousel = lambda *a, **k: calls.__setitem__("carousel", 1)
    monkeypatch.setenv("BUTTONDOWN_API_KEY", "x")

    with pytest.raises(SystemExit) as exc:
        gn.main(send=True, instagram=True)
    assert exc.value.code == 1
    assert len(calls["send"]) == 1 and calls["send"][0]["draft"] is True
    assert calls["carousel"] == 0


def _check_names(report, venue):
    v = next(v for v in report["venues"] if v["venue"] == venue)
    return {c["name"]: c["status"] for c in v["checks"]}


def test_http_403_is_blocked_fail():
    res = full_week()
    res["PIT"] = (None, "HTTPError: 403 Client Error: Forbidden")
    r = evaluate(res, TODAY, CFG)
    assert _check_names(r, "PIT") == {"blocked": "fail"}
    assert any("check=blocked" in l for l in failing_lines(r))


def test_connection_error_is_blocked():
    res = full_week()
    res["PIT"] = (None, "ConnectionError: refused")
    assert _check_names(evaluate(res, TODAY, CFG), "PIT") == {"blocked": "fail"}


def test_exception_object_429_is_blocked():
    import requests
    resp = requests.Response()
    resp.status_code = 429
    res = full_week()
    res["PIT"] = (None, requests.HTTPError("too many", response=resp))
    assert _check_names(evaluate(res, TODAY, CFG), "PIT") == {"blocked": "fail"}


def test_value_error_stays_zero_events():
    res = full_week()
    res["PIT"] = (None, "ValueError: boom")
    assert _check_names(evaluate(res, TODAY, CFG), "PIT") == {"zero_events": "fail"}


def test_known_blocked_403_degraded():
    res = full_week()
    res["UCB"] = (None, "HTTPError: 403 Forbidden")
    r = evaluate(res, TODAY, CFG)
    assert status(r, "UCB") == "degraded"
    assert _check_names(r, "UCB") == {"blocked": "degraded"}


def test_rat_like_far_past_drops_not_counted():
    res = full_week()
    res["The Rat"] = (good(7), None, 700, False)  # INFERS_YEAR False
    r = evaluate(res, TODAY, CFG)
    assert status(r, "The Rat") == "pass"


def test_pit_dropped_far_25_still_fails():
    res = full_week()
    res["PIT"] = (good(10), None, 25, True)
    assert status(evaluate(res, TODAY, CFG), "PIT") == "fail"


def test_second_city_like_returned_in_window_passes():
    res = full_week()
    res["Second City"] = (good(11), None, 13, False)
    assert status(evaluate(res, TODAY, CFG), "Second City") == "pass"


def test_returned_far_dates_still_fail_without_year_inference():
    res = full_week()
    res["The Rat"] = ([ev(1 + i % 14, year=2025) for i in range(10)], None, 0, False)
    assert status(evaluate(res, TODAY, CFG), "The Rat") == "fail"


def test_note_far_only_counts_for_infers_year():
    from src.scrapers.base import note_far
    from src.scrapers.pit import PitScraper
    from src.scrapers.therat import TheRatScraper
    assert PitScraper.INFERS_YEAR is True and TheRatScraper.INFERS_YEAR is False
    for cls, want in ((PitScraper, 1), (TheRatScraper, 0)):
        sc = cls.__new__(cls)
        note_far(sc, datetime(2020, 1, 1), datetime(2026, 3, 10))
        assert getattr(sc, "dropped_far", 0) == want


def test_coverage_gap_normalised_and_deduped():
    from scripts.generate_newsletter import coverage_gap
    mk = lambda v: Event(title="t", venue=v, start_time=datetime(2026, 3, 11, 20), description="",
                         url="u", source="s")
    events = [mk("BCC T﻿he BCC Pig Pen"), mk("BCC The BCC Pig Pen"), mk("Kept")]
    curated = {"days": [{"shows": [{"venue": "Kept"}]}]}
    assert coverage_gap(events, curated) == {"BCC The BCC Pig Pen"}
