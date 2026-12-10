"""Scraper health check: runs the 7 scrapers (no Gemini/Buttondown/Instagram) and
evaluates each venue. Also imported by generate_newsletter.py as the pre-send gate.

Usage: python scripts/health_check.py [--days N] [--out health.json]
Writes JSON, appends a markdown table to $GITHUB_STEP_SUMMARY, prints one
`HEALTH_FAIL venue=<v> check=<c> detail=<...>` line per failing check, exits 1 on any fail.

Note: Event has no weekday field, so the weekday/date mismatch check is not possible;
wrong-year detection uses the date range only.
"""
from __future__ import annotations

import json
import os
import re
import sys
from datetime import date, datetime, timedelta
from pathlib import Path

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

import yaml

CONFIG_PATH = Path(__file__).resolve().parent.parent / "health.yaml"
_INVISIBLE = re.compile("[﻿​‌‍⁠ ]")
RANK = {"pass": 0, "degraded": 1, "fail": 2}


def load_config(path=CONFIG_PATH) -> dict:
    with open(path, encoding="utf-8") as f:
        return yaml.safe_load(f)


def scraper_list():
    from src.scrapers.pit import PitScraper
    from src.scrapers.magnet import MagnetScraper
    from src.scrapers.bcc import BccScraper
    from src.scrapers.ucb import UcbScraper
    from src.scrapers.secondcity import SecondCityScraper
    from src.scrapers.caveat import CaveatScraper
    from src.scrapers.therat import TheRatScraper
    return [("PIT", PitScraper()), ("Magnet", MagnetScraper()), ("BCC", BccScraper()),
            ("UCB", UcbScraper()), ("Second City", SecondCityScraper()),
            ("Caveat", CaveatScraper()), ("The Rat", TheRatScraper())]


def in_holiday_window(today: date, cfg: dict) -> bool:
    (sm, sd), (em, ed) = cfg["holiday_window"]["start"], cfg["holiday_window"]["end"]
    md = (today.month, today.day)
    if (sm, sd) <= (em, ed):
        return (sm, sd) <= md <= (em, ed)
    return md >= (sm, sd) or md <= (em, ed)  # wraps the new year


def _check(name, status, detail=""):
    return {"name": name, "status": status, "detail": detail}


_BLOCK_STATUS = re.compile(r"\b(401|403|429)\b")


def _blocked_detail(error):
    """Error class + status when `error` (exception or "Class: msg" string) looks like a block, else None."""
    if error is None or error == "":
        return None
    if isinstance(error, BaseException):
        cls = type(error).__name__
        resp = getattr(error, "response", None)
        code = getattr(resp, "status_code", None)
        names = [c.__name__ for c in type(error).__mro__]
        text = f"{cls}: {error}"
    else:
        text = str(error)
        cls = text.split(":", 1)[0].strip()
        code, names = None, [cls]
    if code is None:
        m = _BLOCK_STATUS.search(text)
        code = int(m.group(1)) if m else None
    http = any(n == "HTTPError" or n.startswith("Cloudflare") for n in names)
    if http and code in (401, 403, 429):
        return f"{cls} {code}"
    if any(n in ("ConnectionError", "Timeout", "ConnectTimeout", "ReadTimeout") for n in names):
        return cls
    return None


def evaluate_venue(venue: str, events, error, today: date, cfg: dict, dropped_far: int = 0,
                   infers_year: bool = True) -> dict:
    """events: list[Event] (or None if the scraper raised `error`).

    dropped_far: dates the scraper dropped as > max_days_out from today (wrong-year parses);
    they count as out-of-range events for wrong_year, which is never softened for holidays."""
    th = cfg["thresholds"]
    blocked = venue.lower() in {v.lower() for v in cfg.get("known_blocked", [])}
    if not infers_year:
        dropped_far = 0  # full source dates: judge only the dates actually returned
    events = events or []
    n = len(events)
    checks = []

    # zero events / scraper error
    floor = cfg["expected_min"].get(venue, 1)
    if error or n == 0:
        soft = floor < cfg["fail_on_zero_min"] or in_holiday_window(today, cfg)
        what = f"scraper raised: {error}" if error else "0 events"
        bd = _blocked_detail(error)
        if bd:
            checks.append(_check("blocked", "degraded" if soft else "fail",
                                 f"{bd}: {what} (expected_min {floor})"))
        else:
            checks.append(_check("zero_events", "degraded" if soft else "fail",
                                 f"{what} (expected_min {floor})"))
    elif n < floor and in_holiday_window(today, cfg):
        checks.append(_check("zero_events", "degraded", f"{n} events < expected_min {floor} (holiday window)"))
    else:
        checks.append(_check("zero_events", "pass", f"{n} events"))

    # wrong year / out-of-range dates
    if n or dropped_far:
        total = n + dropped_far
        lo = datetime.combine(today - timedelta(days=1), datetime.min.time())
        hi = datetime.combine(today + timedelta(days=th["max_days_out"]), datetime.max.time())
        bad = [e for e in events if e.start_time is None or e.start_time < lo or e.start_time > hi]
        nbad = len(bad) + dropped_far
        frac = nbad / total
        if frac > th["wrong_year_fraction"]:
            ex = (bad[0].start_time.date().isoformat() if bad[0].start_time else "no date") if bad else "dropped by scraper"
            checks.append(_check("wrong_year", "fail", f"{nbad}/{total} events out of range (e.g. {ex})"))
        else:
            checks.append(_check("wrong_year", "pass", f"{nbad}/{total} out of range"))

    if n:
        # format break
        # scrapers that can't read a time fall back to midnight with time_known=True
        tba = sum(1 for e in events if not getattr(e, "time_known", True)
                  or (e.start_time is not None and e.start_time.hour == 0 and e.start_time.minute == 0))
        blank = sum(1 for e in events if not _INVISIBLE.sub("", e.title or "").strip())
        if blank or tba / n > th["tba_fraction"]:
            checks.append(_check("format_break", "fail", f"{tba}/{n} TBA times, {blank} blank titles"))
        else:
            checks.append(_check("format_break", "pass", f"{tba}/{n} TBA times"))

    status = max((c["status"] for c in checks), key=RANK.get, default="pass")
    if blocked and status == "fail":
        status = "degraded"
        for c in checks:
            if c["status"] == "fail":
                c["status"] = "degraded"
                c["detail"] += " (known blocked)"
    elif blocked and n == 0:
        status = "degraded"
    return {"venue": venue, "status": status, "checks": checks}


def evaluate(results: dict, today: date, cfg: dict | None = None) -> dict:
    """results: {venue: (events|None, error|None[, dropped_far[, infers_year]])}."""
    cfg = cfg or load_config()
    venues = [evaluate_venue(v, r[0], r[1], today, cfg, r[2] if len(r) > 2 else 0,
                          r[3] if len(r) > 3 else True)
              for v, r in results.items()]
    overall = max((v["status"] for v in venues), key=RANK.get, default="pass")
    return {"date": today.isoformat(), "status": overall, "venues": venues}


def _slug(name: str) -> str:
    """Lowercase a_z0_9 slug (the eng loop's smoke reader parses `venue=` / `check=` with that charset)."""
    return re.sub(r"[^a-z0-9]+", "_", str(name).lower()).strip("_")[:32] or "unknown"


def failing_lines(report: dict) -> list[str]:
    return [f"HEALTH_FAIL venue={_slug(v['venue'])} check={_slug(c['name'])} detail={c['detail']}"
            for v in report["venues"] for c in v["checks"] if c["status"] == "fail"]


def markdown(report: dict) -> str:
    rows = ["| Venue | Status | Checks |", "|---|---|---|"]
    for v in report["venues"]:
        det = "; ".join(f"{c['name']}={c['status']} ({c['detail']})" for c in v["checks"])
        rows.append(f"| {v['venue']} | {v['status']} | {det} |")
    return f"## Scraper health: {report['status']} ({report['date']})\n\n" + "\n".join(rows) + "\n"


def scrape(days: int = 14) -> dict:
    results = {}
    for name, scraper in scraper_list():
        try:
            results[name] = (scraper.fetch(future_days=days), None, getattr(scraper, "dropped_far", 0),
                              getattr(scraper, "INFERS_YEAR", False))
        except Exception as e:  # noqa: BLE001
            results[name] = (None, f"{type(e).__name__}: {e}", getattr(scraper, "dropped_far", 0),
                              getattr(scraper, "INFERS_YEAR", False))
    return results


def main(argv=None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    days = int(argv[argv.index("--days") + 1]) if "--days" in argv else 14
    out = argv[argv.index("--out") + 1] if "--out" in argv else "scraper-health.json"
    report = evaluate(scrape(days), datetime.now().date())
    text = json.dumps(report, indent=2)
    Path(out).write_text(text, encoding="utf-8")
    print(text)
    summary = os.getenv("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as f:
            f.write(markdown(report))
    for line in failing_lines(report):
        print(f"::error::{line}")
    return 1 if report["status"] == "fail" else 0


if __name__ == "__main__":
    sys.exit(main())
