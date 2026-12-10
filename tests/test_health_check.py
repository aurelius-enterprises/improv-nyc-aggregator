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
    assert any(l.startswith("HEALTH_FAIL venue=PIT check=wrong_year") for l in failing_lines(r))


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
