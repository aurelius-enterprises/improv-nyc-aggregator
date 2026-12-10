#!/usr/bin/env python3
"""Generate the weekly NYC improv & sketch newsletter.

Usage:
    python scripts/generate_newsletter.py              # default 7 days
    python scripts/generate_newsletter.py 14           # next 14 days
    python scripts/generate_newsletter.py --send       # send via email
    python scripts/generate_newsletter.py dev          # shorter scrape window

The newsletter window starts *tomorrow* by default, or today with --from-today
(the Monday-morning send: Mon..Sun), and runs for ``future_days`` days from there.
"""

import sys
import os
import glob
import re
import json
import signal
import html as html_lib
from contextlib import contextmanager
from datetime import date, datetime, timedelta

sys.path.append(os.path.abspath(os.path.join(os.path.dirname(__file__), '..')))

from dotenv import load_dotenv
load_dotenv()

from src.scrapers.pit import PitScraper
from src.scrapers.magnet import MagnetScraper
from src.scrapers.bcc import BccScraper
from src.scrapers.ucb import UcbScraper
from src.scrapers.secondcity import SecondCityScraper
from src.scrapers.caveat import CaveatScraper
from src.scrapers.therat import TheRatScraper
from src.scrapers.base import normalize_text
from src.venues import lookup as venue_lookup

SUMMARY_FILE = os.path.join(os.path.dirname(__file__), '..', 'last_newsletter.txt')
HTML_FILE = os.path.join(os.path.dirname(__file__), '..', 'last_newsletter.html')
ARCHIVE_DIR = os.path.join(os.path.dirname(__file__), '..', 'docs', 'archive')

# State written by the --instagram (generate) step and consumed by the
# --post-instagram (publish) step, so posting doesn't have to re-scrape.
CAROUSEL_STATE_FILE = os.path.join(os.path.dirname(__file__), '..', 'last_carousel.json')
# Public repo that hosts the carousel images for Instagram to fetch by URL.
from src.config import IG_IMAGE_REPO, SITE_URL  # noqa: E402
# Branch the images are pushed to (override for branch-based dry-runs).
IG_IMAGE_BRANCH = os.getenv("CAROUSEL_IMAGE_BRANCH", "main")

# Wall-clock cap (seconds) for the performer-enrichment step, which makes one slow
# Gemini+Search call per performer. Overridable via env.
PERFORMER_ENRICH_BUDGET_SEC = int(os.getenv("PERFORMER_ENRICH_BUDGET_SEC", "180"))


class _EnrichmentTimeout(BaseException):
    """Raised when enrichment exceeds its budget. Subclasses BaseException (not
    Exception) on purpose, so callees' broad `except Exception` can't swallow it."""


@contextmanager
def _time_budget(seconds: int, label: str):
    """Cap a block's wall-clock time with SIGALRM. No-op where SIGALRM is
    unavailable (e.g. Windows) or we're not on the main thread."""
    if seconds <= 0 or not hasattr(signal, "SIGALRM"):
        yield
        return

    def _handler(signum, frame):
        raise _EnrichmentTimeout(f"{label} exceeded {seconds}s budget")

    try:
        old = signal.signal(signal.SIGALRM, _handler)
    except ValueError:
        # signal only works in the main thread; run unguarded elsewhere
        yield
        return

    signal.alarm(seconds)
    try:
        yield
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, old)


# Raw per-scraper results of the last scrape_all call ({name: (events|None, error|None, dropped_far, infers_year)}),
# used by the pre-send health gate.
LAST_SCRAPE: dict = {}


def coverage_gap(events, curated) -> set:
    """Scraped venue names (normalised, deduped) with no show in the curated output."""
    scraped = {normalize_text(e.venue) for e in events if e.venue}
    curated_venues = {
        normalize_text(show.get("venue"))
        for day in (curated.get("days") or [])
        for show in (day.get("shows") or [])
    }
    return scraped - curated_venues


def apply_gate(report: dict, send: bool, draft: bool, instagram: bool):
    """Pre-send gate: on any failing venue, downgrade send/instagram to a Buttondown draft.

    Returns (send, draft, instagram, gated). Draft-only runs are unchanged.
    """
    if report.get("status") != "fail" or draft and not instagram:
        return send, draft, instagram, False
    if not (send or instagram):
        return send, draft, instagram, False
    return True, True, False, True


def _blocked_venue_fallback(name, result, start_date, future_days, cfg=None) -> list:
    """For a known_blocked venue with 0 events or an error, use the VM-filled cache (window only).

    LAST_SCRAPE is left untouched so the health gate still reports the venue as degraded.
    """
    events, error = result[0], result[1]
    if events and not error:
        return []
    from scripts.health_check import load_config
    from src.venue_cache import fetch_cached_events
    cfg = cfg if cfg is not None else load_config()
    if name.lower() not in {v.lower() for v in cfg.get("known_blocked", [])}:
        return []
    end_date = start_date + timedelta(days=future_days - 1)
    return fetch_cached_events(name, start_date, end_date, label=name)


def scrape_all(future_days: int, start_date):
    """Run all scrapers and return events filtered to >= start_date."""
    LAST_SCRAPE.clear()
    scrapers = [
        ("PIT", PitScraper()),
        ("Magnet", MagnetScraper()),
        ("BCC", BccScraper()),
        ("UCB", UcbScraper()),
        ("Second City", SecondCityScraper()),
        ("Caveat", CaveatScraper()),
        ("The Rat", TheRatScraper()),
    ]

    # Scrapers count their window from "today", so to cover an N-day window
    # starting tomorrow we ask for N+1 days and drop today's events below.
    scrape_days = future_days + 1

    all_events = []
    for name, scraper in scrapers:
        print(f"\n⏳ Scraping {name}...")
        try:
            events = scraper.fetch(future_days=scrape_days)
            LAST_SCRAPE[name] = (events, None, getattr(scraper, "dropped_far", 0),
                                getattr(scraper, "INFERS_YEAR", False))
            print(f"  ✅ {len(events)} events from {name}")
            if not events:
                print(f"⚠️ {name}: 0 events")
            all_events.extend(events)
        except Exception as e:
            LAST_SCRAPE[name] = (None, f"{type(e).__name__}: {e}", getattr(scraper, "dropped_far", 0),
                                getattr(scraper, "INFERS_YEAR", False))
            print(f"  ❌ {name} failed: {e}")
        all_events.extend(_blocked_venue_fallback(name, LAST_SCRAPE[name], start_date, future_days))

    # Drop events before start_date (i.e., today)
    all_events = [
        e for e in all_events
        if e.start_time and e.start_time.date() >= start_date
    ]

    all_events.sort(key=lambda e: e.start_time or datetime.max)

    EXCLUDED_FORMATS = {"class_show", "jam", "open_mic"}
    extras = [e for e in all_events if e.show_format in EXCLUDED_FORMATS]
    newsletter_events = [e for e in all_events if e.show_format not in EXCLUDED_FORMATS]
    if extras:
        from collections import Counter
        fmt_counts = Counter(e.show_format for e in extras)
        parts = [f"{count} {fmt}" for fmt, count in sorted(fmt_counts.items())]
        print(f"  📚 Extras (class shows / jams / open mics): {', '.join(parts)}")

    return newsletter_events, extras


# ---------------------------------------------------------------------------
# HTML rendering
# ---------------------------------------------------------------------------

def _esc(s) -> str:
    return html_lib.escape(str(s) if s is not None else "")


def render_day_table(day: dict) -> str:
    """Render one day as stacked show cards (mobile-friendly, single-column)."""
    label = _esc(day.get("label", ""))
    emoji = _esc(day.get("emoji", ""))
    date_iso = day.get("date_iso", "")
    shows = day.get("shows", []) or []

    anchor = f' id="day-{_esc(date_iso)}"' if date_iso else ""
    header = (
        f'<tr><td{anchor} style="background-color: #8B0000; color: #FFD700; padding: 12px 14px; '
        'text-align: left; font-size: 16px; letter-spacing: 1px; '
        f'border-bottom: 3px solid #FFD700;">{label} &nbsp; {emoji}</td></tr>'
    )

    cards: list[str] = []
    for show in shows:
        time_s = _esc(show.get("time", ""))
        venue = show.get("venue", "")
        title = show.get("title", "")
        url = show.get("url", "")
        starred = bool(show.get("starred"))
        details = _esc(show.get("details", ""))

        neighborhood, maps_url = venue_lookup(venue)

        star = "&#9733; " if starred else ""
        venue_html = (
            f'<a href="{_esc(maps_url)}" '
            f'style="color: #FFD700; text-decoration: none;">{_esc(venue)}</a>'
        )
        title_html = (
            f'<a href="{_esc(url)}" '
            f'style="color: #FF6B6B; text-decoration: underline; font-weight: bold; '
            f'font-size: 16px;">{_esc(title)}</a>'
        )

        card = (
            '<tr><td style="padding: 14px 16px; border-bottom: 1px solid #2a2238;">'
            f'<p style="margin: 0 0 4px 0; font-size: 13px; color: #FFD700;">'
            f'{star}{time_s} &middot; {venue_html} ({_esc(neighborhood)})</p>'
            f'<p style="margin: 0 0 6px 0;">{title_html}</p>'
            f'<p style="margin: 0; font-size: 14px; line-height: 1.5; color: #d4ccd0;">'
            f'{details}</p>'
            '</td></tr>'
        )
        cards.append(card)

    return (
        '<table width="100%" cellpadding="0" cellspacing="0" '
        'style="background-color: #1e1e2a; border-radius: 8px; '
        'overflow: hidden; margin: 0 0 24px 0; border-collapse: collapse;">'
        + header
        + "".join(cards)
        + "</table>"
    )


def _build_jump_nav(days: list[dict]) -> str:
    """Render a visual table-of-contents showing which days are covered."""
    if not days:
        return ""
    items = []
    for d in days:
        label = d.get("label", "")
        short = label.split(",")[0].strip() if "," in label else label
        emoji = d.get("emoji", "")
        if short:
            items.append(
                f'<span style="white-space: nowrap;">{_esc(emoji)} {_esc(short)}</span>'
            )
    if not items:
        return ""
    return (
        '<p style="margin: 0 0 6px 0; font-size: 13px; letter-spacing: 1px; '
        'text-transform: uppercase; color: #ffecb3; text-align: center;">'
        'Scroll down for shows every day this week &darr;</p>'
        '<p style="margin: 0; font-size: 14px; line-height: 2.2; '
        'color: #FFD700; text-align: center;">'
        + ' &nbsp;&middot;&nbsp; '.join(items)
        + '</p>'
    )


def render_extras_section(extras: list) -> str:
    """Render a compact 'Class shows, jams & open mics' section."""
    if not extras:
        return ""

    from collections import defaultdict
    by_day: dict[str, list] = defaultdict(list)
    for e in sorted(extras, key=lambda x: x.start_time or datetime.max):
        key = e.start_time.strftime("%A, %B %-d") if e.start_time else "TBA"
        by_day[key].append(e)

    rows = ""
    for day_label, events in by_day.items():
        rows += (
            f'<tr><td style="padding: 6px 12px 2px 12px; font-size: 12px; '
            f'letter-spacing: 1px; color: #9d8fa6; text-transform: uppercase;">'
            f'{_esc(day_label)}</td></tr>'
        )
        for e in events:
            time_s = e.start_time.strftime("%-I:%M %p") if e.start_time else "TBA"
            fmt_label = {"class_show": "Class Show", "jam": "Jam", "open_mic": "Open Mic"}.get(
                e.show_format or "", e.show_format or ""
            )
            neighborhood, maps_url = venue_lookup(e.venue or "")
            venue_html = (
                f'<a href="{_esc(maps_url)}" style="color: #b8a0c8; text-decoration: none;">'
                f'{_esc(e.venue)}</a>'
            )
            title_html = (
                f'<a href="{_esc(e.url or "")}" style="color: #c8b8d8; text-decoration: none;">'
                f'{_esc(e.title)}</a>'
            ) if e.url else _esc(e.title)
            rows += (
                f'<tr><td style="padding: 3px 12px 3px 20px; font-size: 13px; color: #b8b0c4;">'
                f'{_esc(time_s)} &middot; {venue_html} &middot; {title_html}'
                f' <span style="color: #7a6a8a; font-size: 11px;">({_esc(fmt_label)})</span>'
                f'</td></tr>'
            )

    return (
        '<table width="100%" cellpadding="0" cellspacing="0" '
        'style="background-color: #17141f; border-radius: 6px; '
        'overflow: hidden; margin: 0 0 24px 0; border-collapse: collapse; '
        'border: 1px solid #2a2238;">'
        '<tr><td style="padding: 10px 12px 6px 12px; background-color: #1e1828; '
        'font-size: 12px; letter-spacing: 1.5px; text-transform: uppercase; color: #9d8fa6; '
        'border-bottom: 1px solid #2a2238;">'
        'Also this week &mdash; class shows, jams &amp; open mics'
        '</td></tr>'
        + rows
        + '</table>'
    )


def render_extras_plaintext(extras: list) -> str:
    """Plain-text version of the extras section."""
    if not extras:
        return ""
    from collections import defaultdict
    by_day: dict[str, list] = defaultdict(list)
    for e in sorted(extras, key=lambda x: x.start_time or datetime.max):
        key = e.start_time.strftime("%A, %B %-d") if e.start_time else "TBA"
        by_day[key].append(e)

    lines = ["", "ALSO THIS WEEK — CLASS SHOWS, JAMS & OPEN MICS", "-" * 40]
    for day_label, events in by_day.items():
        lines.append(day_label)
        for e in events:
            time_s = e.start_time.strftime("%-I:%M %p") if e.start_time else "TBA"
            lines.append(f"  {time_s} — {e.venue} — {e.title}")
    return "\n".join(lines)


def build_newsletter_html(curated: dict, date_range: str, extras: list | None = None) -> str:
    """Wrap the per-day tables in a full HTML email template."""
    days = curated.get("days", []) or []
    body_html = "".join(render_day_table(d) for d in days)
    extras_html = render_extras_section(extras or [])
    jump_nav = _build_jump_nav(days)
    if not body_html:
        body_html = (
            '<p style="color: #e8e0d4;">No standout shows surfaced this week. '
            "Check the venues directly.</p>"
        )

    return f"""\
<!DOCTYPE html>
<html>
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>This Week in NYC Improv &amp; Sketch</title>
</head>
<body style="margin: 0; padding: 0; background-color: #1a1117; font-family: 'Trebuchet MS', 'Lucida Grande', Verdana, sans-serif;">
<table width="100%" cellpadding="0" cellspacing="0" style="background-color: #1a1117; padding: 20px 0;">
<tr><td align="center">
<table width="680" cellpadding="0" cellspacing="0" style="background-color: #1e1e2a; border-radius: 8px; overflow: hidden;">

  <!-- Header -->
  <tr>
    <td style="background-color: #8B0000; color: #FFD700; padding: 32px 40px; text-align: center; border-bottom: 4px solid #FFD700;">
      <p style="margin: 0 0 6px 0; font-size: 12px; letter-spacing: 4px; text-transform: uppercase; color: #ffecb3;">
        &#9733; NOW SHOWING &#9733;
      </p>
      <h1 style="margin: 0; font-size: 24px; font-weight: bold; letter-spacing: 2px; text-transform: uppercase;">
        This Week in NYC Improv &amp; Sketch
      </h1>
      <p style="margin: 10px 0 0 0; font-size: 14px; color: #ffecb3;">
        {_esc(date_range)}
      </p>
    </td>
  </tr>

  <!-- Greeting -->
  <tr>
    <td style="padding: 28px 32px 12px 32px;">
      <p style="margin: 0 0 12px 0; font-size: 16px; line-height: 1.6; color: #e8e0d4;">
        Hey there,
      </p>
      <p style="margin: 0 0 20px 0; font-size: 16px; line-height: 1.6; color: #e8e0d4;">
        Here's a curated digest of what caught our eye on NYC improv &amp; sketch stages this week. Just the stuff we'd actually tell a friend about.
      </p>
      <p style="margin: 0 0 20px 0; font-size: 14px; line-height: 1.6; color: #b8b0b4;">
        Forwarded this? <a href="{SITE_URL}" style="color: #FFD700;">Subscribe here</a> so you don't miss next week.
      </p>
    </td>
  </tr>

  <!-- Jump to -->
  <tr>
    <td style="padding: 0 32px 16px 32px;">
      {jump_nav}
    </td>
  </tr>

  <!-- Body (per-day tables) -->
  <tr>
    <td style="padding: 0 32px;">
      {body_html}
      {extras_html}
    </td>
  </tr>

  <!-- Signoff -->
  <tr>
    <td style="padding: 16px 32px 16px 32px; border-top: 1px dashed #333344;">
      <p style="margin: 0 0 8px 0; font-size: 16px; line-height: 1.6; color: #e8e0d4;">
        That's the week. Go see something live &mdash; your couch will still be there when you get back.
      </p>
      <p style="margin: 0 0 12px 0; font-size: 16px; line-height: 1.6; color: #FFD700;">
        &mdash; The NYC Improv &amp; Sketch Digest crew &#127908;
      </p>
      <p style="margin: 0; font-size: 14px; line-height: 1.6; color: #b8b0b4;">
        Know someone who'd like this? Send them to <a href="{SITE_URL}" style="color: #FFD700;">ourscene</a>.
      </p>
    </td>
  </tr>

  <!-- Footer -->
  <tr>
    <td style="background-color: #8B0000; padding: 20px 40px; text-align: center; font-size: 12px; color: #ffecb3; border-top: 3px solid #FFD700;">
      <p style="margin: 0; font-size: 11px; color: #ffcc80; margin-bottom: 6px;">Venues we follow</p>
      <p style="margin: 0; letter-spacing: 1px;">
        &#127902; THE PIT &middot; MAGNET &middot; BCC &middot; UCB &middot; SECOND CITY &middot; CAVEAT &middot; THE RAT &#127902;
      </p>
      <p style="margin: 10px 0 0 0; color: #ffcc80;">
        Running a show worth seeing? Reply to this email or DM
        <a href="https://instagram.com/ourscenenyc" style="color: #FFD700;">@ourscenenyc</a>
        to get it in front of our readers.
      </p>
      <p style="margin: 8px 0 0 0; font-size: 11px; color: #ffcc80;">
        <a href="{SITE_URL}" style="color: #FFD700; text-decoration: none;">ourscene &middot; NYC</a>
      </p>
    </td>
  </tr>

</table>
</td></tr>
</table>
</body>
</html>"""


def build_plaintext_newsletter(curated: dict, date_range: str, extras: list | None = None) -> str:
    days = curated.get("days", []) or []
    lines: list[str] = []
    lines.append("THIS WEEK IN NYC IMPROV & SKETCH")
    lines.append(date_range)
    lines.append("=" * 40)
    lines.append("")
    lines.append("Hey there,")
    lines.append("")
    lines.append(
        "Here's a curated digest of what caught our eye on NYC improv & "
        "sketch stages this week. Just the stuff we'd actually tell a "
        "friend about."
    )
    lines.append("")
    lines.append(
        f"Forwarded this? Subscribe at {SITE_URL}"
    )
    lines.append("")

    for day in days:
        label = day.get("label", "")
        emoji = day.get("emoji", "")
        lines.append(f"{label}  {emoji}".rstrip())
        lines.append("-" * 40)
        for show in day.get("shows", []) or []:
            star = "* " if show.get("starred") else ""
            time_s = show.get("time", "")
            venue = show.get("venue", "")
            neighborhood, _ = venue_lookup(venue)
            title = show.get("title", "")
            url = show.get("url", "")
            details = show.get("details", "")
            lines.append(f"{star}{time_s} — {venue} ({neighborhood}) — {title}")
            if details:
                lines.append(f"    {details}")
            if url:
                lines.append(f"    {url}")
            lines.append("")
        lines.append("")

    if extras:
        lines.append(render_extras_plaintext(extras))
        lines.append("")

    lines.append(
        "That's the week. Go see something live — your couch will still "
        "be there when you get back."
    )
    lines.append("")
    lines.append("— The NYC Improv & Sketch Digest crew")
    lines.append("")
    lines.append(f"Know someone who'd like this? Send them to {SITE_URL}")
    lines.append("")
    lines.append("---")
    lines.append("Venues we follow: The PIT · Magnet · BCC · UCB · Second City NY · Caveat · The Rat")
    lines.append("Got a tip or want to be featured? Reply to this email.")
    lines.append(f"ourscene · NYC — {SITE_URL}")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Archive (writes static issue pages and an index into docs/archive)
# ---------------------------------------------------------------------------

_ARCHIVE_NAV = (
    '<div style="background-color: #1a1117; padding: 14px 20px; '
    'text-align: center; border-bottom: 1px solid #2a2238;">'
    '<a href="../" style="color: #FFD700; text-decoration: none; '
    'font-family: \'Trebuchet MS\', sans-serif; font-size: 14px; '
    'letter-spacing: 0.04em;">&larr; Back to Our Scene</a>'
    '</div>'
)


def _wrap_for_archive(email_html: str) -> str:
    """Inject a navigation banner at the top of an archived issue page."""
    return re.sub(r"(<body[^>]*>)", r"\1" + _ARCHIVE_NAV, email_html, count=1)


def _format_archive_label(date_iso: str) -> str:
    """'2026-04-28' -> 'Week of April 28, 2026'."""
    dt = datetime.strptime(date_iso, "%Y-%m-%d").date()
    return f"Week of {dt.strftime('%B %-d, %Y')}"


def _list_archive_issues() -> list[tuple[str, str]]:
    """Return [(YYYY-MM-DD, filename)] for each archived issue, newest first."""
    pattern = os.path.join(ARCHIVE_DIR, "[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9].html")
    issues = []
    for path in glob.glob(pattern):
        fname = os.path.basename(path)
        date_iso = fname[:10]
        try:
            datetime.strptime(date_iso, "%Y-%m-%d")
        except ValueError:
            continue
        issues.append((date_iso, fname))
    issues.sort(reverse=True)
    return issues


def _build_archive_index(issues: list[tuple[str, str]]) -> str:
    """Render docs/archive/index.html listing every archived issue."""
    if issues:
        items = "\n".join(
            f'      <li><a href="{_esc(fname)}">{_esc(_format_archive_label(date_iso))}</a></li>'
            for date_iso, fname in issues
        )
        body = f"<ul class=\"issues\">\n{items}\n    </ul>"
    else:
        body = '<p class="empty">No issues archived yet — check back after Sunday.</p>'

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <title>Past issues — Our Scene</title>
  <style>
    * {{ margin: 0; padding: 0; box-sizing: border-box; }}
    body {{
      background-color: #1a1117; color: #e8e0e4; min-height: 100vh;
      font-family: 'Trebuchet MS', 'Lucida Grande', Verdana, sans-serif;
    }}
    .hero {{
      background-color: #8B0000; border-bottom: 4px solid #FFD700;
      text-align: center; padding: 48px 24px;
    }}
    .hero h1 {{ color: #FFD700; font-size: 2.4rem; letter-spacing: 0.04em; }}
    .hero .tagline {{ color: #ffecb3; margin-top: 6px; font-size: 1rem; }}
    .hero a.back {{
      display: inline-block; margin-top: 16px; color: #FFD700;
      text-decoration: none; font-size: 0.9rem;
      border-bottom: 1px solid transparent;
    }}
    .hero a.back:hover {{ border-bottom-color: #FFD700; }}
    main {{ max-width: 620px; margin: 0 auto; padding: 48px 24px; }}
    .issues {{ list-style: none; }}
    .issues li {{
      background-color: #1e1e2a; border-radius: 8px; margin-bottom: 12px;
    }}
    .issues a {{
      display: block; padding: 18px 24px; color: #FFD700;
      text-decoration: none; font-size: 1.05rem;
      border: 1px solid transparent; border-radius: 8px; transition: border-color 0.2s;
    }}
    .issues a:hover {{ border-color: #FFD700; }}
    .empty {{ color: #b8b0b4; text-align: center; }}
  </style>
</head>
<body>
  <header class="hero">
    <h1>Past issues</h1>
    <p class="tagline">Every week we've covered, in one place.</p>
    <a class="back" href="../">&larr; Back to Our Scene</a>
  </header>
  <main>
    {body}
  </main>
</body>
</html>
"""


def archive_issue(issue_date: date, html: str) -> None:
    """Save a dated copy of the issue and rebuild the archive index."""
    os.makedirs(ARCHIVE_DIR, exist_ok=True)
    date_iso = issue_date.strftime("%Y-%m-%d")
    issue_path = os.path.join(ARCHIVE_DIR, f"{date_iso}.html")
    with open(issue_path, "w", encoding="utf-8") as f:
        f.write(_wrap_for_archive(html))
    print(f"🗄  Archived issue to docs/archive/{date_iso}.html")

    index_path = os.path.join(ARCHIVE_DIR, "index.html")
    with open(index_path, "w", encoding="utf-8") as f:
        f.write(_build_archive_index(_list_archive_issues()))
    print(f"🗄  Rebuilt archive index")


# ---------------------------------------------------------------------------
# Instagram posting (separate step — runs AFTER images are pushed public)
# ---------------------------------------------------------------------------

def _wait_for_url(url: str, timeout: int = 120, interval: int = 5) -> bool:
    """Poll a public URL until it returns HTTP 200.

    raw.githubusercontent.com can lag a few seconds behind a push; this avoids
    a flaky failure when Instagram tries to fetch an image that isn't live yet.
    """
    import time
    import requests

    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            if requests.head(url, timeout=15, allow_redirects=True).status_code == 200:
                return True
        except requests.RequestException:
            pass
        time.sleep(interval)
    return False


def _wait_for_all_urls(urls: list[str], total_timeout: int = 300, interval: int = 5) -> bool:
    """Wait for every URL to return 200 within one bounded total budget (default 5 min)."""
    import time
    deadline = time.time() + total_timeout
    for url in urls:
        remaining = max(int(deadline - time.time()), 0)
        if not _wait_for_url(url, timeout=max(remaining, 1), interval=interval):
            print(f"  ⚠️  Not reachable within the wait budget: {url}")
            return False
    return True


def post_instagram_from_state(dry_run: bool = False) -> None:
    """Publish (or dry-run) the carousel using state saved by a prior --instagram run.

    Image URLs point at the committed-and-pushed copies on the public repo, so
    this must run only AFTER those images are pushed (see the GitHub Actions
    workflow ordering).
    """
    if not (os.getenv("INSTAGRAM_ACCESS_TOKEN") and os.getenv("INSTAGRAM_ACCOUNT_ID")):
        print("  ⚠️  INSTAGRAM_ACCESS_TOKEN / INSTAGRAM_ACCOUNT_ID not set — cannot post.")
        sys.exit(1)
    if not os.path.exists(CAROUSEL_STATE_FILE):
        print(f"❌ No carousel state at {CAROUSEL_STATE_FILE}. Run with --instagram first.")
        sys.exit(1)

    with open(CAROUSEL_STATE_FILE, encoding="utf-8") as f:
        state = json.load(f)

    week_slug = state["week_slug"]
    base_url = (
        f"https://raw.githubusercontent.com/{IG_IMAGE_REPO}/{IG_IMAGE_BRANCH}"
        f"/docs/instagram/{week_slug}"
    )
    img_urls = [f"{base_url}/{name}" for name in state["slide_filenames"]]

    label = "DRY RUN — " if dry_run else ""
    print(f"\n📸 {label}Posting carousel ({len(img_urls)} slides) from '{IG_IMAGE_BRANCH}'")

    # Make sure EVERY slide is live before handing URLs to Instagram (a late
    # slide 3 caused a 9004 on Sep 27). One shared deadline bounds the total wait.
    if not _wait_for_all_urls(img_urls):
        print("❌ Carousel image(s) not reachable (see above).")
        print("   (Are the images committed + pushed to the public repo/branch?)")
        sys.exit(1)

    from src.instagram.poster import post_carousel
    try:
        media_id = post_carousel(image_urls=img_urls, caption=state["caption"], dry_run=dry_run)
    except Exception as e:
        print(f"❌ Instagram carousel {'dry-run' if dry_run else 'post'} failed: {e}")
        sys.exit(1)

    if not dry_run:
        # Best-effort numbers; never fails the run.
        try:
            from src.instagram.insights import collect_and_record
            collect_and_record(media_id)
        except Exception as e:
            print(f"  ⚠️  Instagram insights skipped: {type(e).__name__}")


def main(future_days: int = 7, send: bool = False, draft: bool = False,
         instagram: bool = False, no_tags: bool = False, from_today: bool = False):
    today = datetime.now().date()
    start_date = today if from_today else today + timedelta(days=1)
    end_date = start_date + timedelta(days=future_days - 1)
    date_range = f"{start_date.strftime('%b %d')} – {end_date.strftime('%b %d, %Y')}"

    # 1. Scrape all venues, dropping anything before tomorrow
    events, extras = scrape_all(future_days, start_date)
    print(f"\n📅 Total: {len(events)} curated-eligible + {len(extras)} extras events in window")

    # Pre-send health gate: a failing venue means no send and no Instagram post, draft only.
    gated = False
    if send or instagram:
        from scripts.health_check import evaluate, failing_lines
        report = evaluate(dict(LAST_SCRAPE), today)
        for line in failing_lines(report):
            print(f"::error::{line}")
        send, draft, instagram, gated = apply_gate(report, send, draft, instagram)
        if gated:
            print("🚫 Scraper health check FAILED: not sending or posting. "
                  "Saving a Buttondown draft only, then exiting non-zero.")

    if not events:
        print("❌ No events found across any venue.")
        if gated:
            sys.exit(1)
        return

    # 2. Extract performers from descriptions and enrich handles (non-blocking).
    #    Enrichment makes one slow Gemini+Search call per performer, so cap the whole
    #    step with a wall-clock budget — a slow or hung lookup must never stall (or
    #    hang) the newsletter. Results persist per-performer, so a cut-off run simply
    #    continues where it left off next week.
    try:
        from src.agents.performer_extractor import extract_performers_from_events
        from src.agents.performer_enricher import enrich_performers
        with _time_budget(PERFORMER_ENRICH_BUDGET_SEC, "Performer enrichment"):
            extract_performers_from_events(events + extras)
            enrich_performers(limit=15)
    except _EnrichmentTimeout as e:
        print(f"  ⏱️  Performer enrichment hit its time budget — continuing: {e}")
    except Exception as e:
        print(f"  ⚠️  Performer enrichment skipped: {e}")

    # 3. Curate via LLM into structured per-day JSON
    print("\n🪄 Curating newsletter with Gemini...")
    from src.agents.summarizer import curate_events_json
    curated = curate_events_json(events, days=future_days, date_range=date_range)
    day_count = len(curated.get("days", []) or [])
    show_count = sum(len(d.get("shows", []) or []) for d in curated.get("days", []) or [])
    print(f"  📋 {day_count} days, {show_count} curated shows")
    if curated.get("fallback"):
        print("  ⚠️  Using the uncurated fallback listing (Gemini curation failed).")

    # Validate that every scraped venue made it into the curated output.
    missing = coverage_gap(events, curated)
    if missing:
        print(f"\n  ⚠️  Venue coverage gap — not in curated output: {', '.join(sorted(missing))}")

    # 3. Build full newsletter (plain text + HTML)
    plaintext = build_plaintext_newsletter(curated, date_range, extras=extras)
    html = build_newsletter_html(curated, date_range, extras=extras)

    # 4. Save to files
    with open(SUMMARY_FILE, "w", encoding="utf-8") as f:
        f.write(plaintext)
    print(f"\n💾 Plain text saved to last_newsletter.txt")

    with open(HTML_FILE, "w", encoding="utf-8") as f:
        f.write(html)
    print(f"💾 HTML saved to last_newsletter.html")

    # Fail closed: if venues returned events but curation produced nothing (Gemini 429/503,
    # truncated JSON), the issue would go out as extras only under "No standout shows".
    # Stop here so nothing is sent or posted; a draft is still allowed for inspection.
    if events and show_count == 0 and not draft:
        print(f"❌ Curation returned 0 shows from {len(events)} scraped events; "
              "refusing to send or post. Re-run once Gemini curation succeeds.")
        sys.exit(1)

    # 5. Optionally send
    if send:
        subject = f"This Week in NYC Improv & Sketch 🎭 ({date_range})"

        if os.getenv("BUTTONDOWN_API_KEY"):
            from src.emailer.buttondown_sender import send_newsletter
            try:
                send_newsletter(subject=subject, body=plaintext, html=html, draft=draft)
            except Exception as e:
                print(f"❌ Buttondown {'draft' if draft else 'send'} failed: {e}")
                sys.exit(1)
            if not draft:
                archive_issue(start_date, html)
        else:
            # Legacy SMTP fallback for local testing
            to = os.getenv("NEWSLETTER_RECIPIENT")
            if not to:
                print("⚠️  NEWSLETTER_RECIPIENT not set — skipping email send.")
                return
            try:
                from src.emailer.smtp_sender import send_email
                send_email(to=to, subject=subject, body=plaintext, html=html)
            except Exception as e:
                print(f"❌ Email send failed: {e}")
                print("   Make sure GMAIL_ADDRESS and GMAIL_APP_PASSWORD are set.")
                sys.exit(1)

    if gated:
        print("🚫 Draft saved; exiting non-zero because the scraper health gate failed.")
        sys.exit(1)

    # 6. Optionally generate the Instagram carousel.
    #    GENERATION ONLY — publishing happens in a separate step (--post-instagram)
    #    AFTER the images are committed + pushed, so Instagram can fetch them by
    #    public URL. (Instagram fetches image_url server-side; if we posted here,
    #    before the push, the raw.githubusercontent URLs would 404.)
    if instagram:
        print("\n📸 Generating Instagram carousel...")
        from src.instagram.image_generator import generate_carousel
        from src.instagram.caption import build_caption

        week_slug    = start_date.strftime("%Y-%m-%d")
        carousel_dir = os.path.join(os.path.dirname(__file__), '..', 'docs', 'instagram', week_slug)
        slide_paths  = generate_carousel(curated, date_range, carousel_dir)
        caption      = build_caption(curated, date_range, include_tags=not no_tags)

        state = {
            "week_slug": week_slug,
            "slide_filenames": [os.path.basename(p) for p in slide_paths],
            "caption": caption,
            "date_range": date_range,
        }
        with open(CAROUSEL_STATE_FILE, "w", encoding="utf-8") as f:
            json.dump(state, f, indent=2)
        print(f"  💾 Carousel state saved to {os.path.basename(CAROUSEL_STATE_FILE)} "
              f"({len(slide_paths)} slides)")
        print(f"  📝 Caption preview:\n{caption[:300]}…")
        print("  ➡️  Commit/push the images, then run with --post-instagram to publish.")


if __name__ == "__main__":
    # Posting is a standalone step (no scraping): publish the carousel that a
    # prior --instagram run generated and that has since been pushed public.
    if "--post-instagram" in sys.argv:
        post_instagram_from_state(dry_run="--dry-run" in sys.argv)
        sys.exit(0)

    future_days = 7
    send_mode      = "--send"      in sys.argv
    draft_mode     = "--draft"     in sys.argv
    instagram_mode  = "--instagram"  in sys.argv
    no_tags_mode    = "--no-tags"    in sys.argv
    from_today_mode = "--from-today" in sys.argv
    dev_mode        = "dev"          in sys.argv

    for arg in sys.argv[1:]:
        if arg.isdigit():
            future_days = int(arg)
            break

    if dev_mode and future_days == 7:
        future_days = 3

    main(future_days=future_days, send=send_mode, draft=draft_mode,
         instagram=instagram_mode, no_tags=no_tags_mode, from_today=from_today_mode)
