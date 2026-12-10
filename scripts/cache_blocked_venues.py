#!/usr/bin/env python3
"""Scrape the health.yaml `known_blocked` venues (run from the VM, not GitHub) into cache/<venue>.json.

Usage: python scripts/cache_blocked_venues.py --out DIR [--days 14]
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

sys.path.append(os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from scripts.health_check import load_config, scraper_list
from src.venue_cache import build_payload


def cache_venues(out: Path, days: int = 14, scrapers=None, cfg=None) -> dict:
    """Write one JSON per blocked venue; returns {venue: event count}. Failed venues are skipped (old cache stays)."""
    cfg = cfg or load_config()
    blocked = {v.lower() for v in cfg.get("known_blocked", [])}
    out.mkdir(parents=True, exist_ok=True)
    counts = {}
    for name, scraper in (scrapers if scrapers is not None else scraper_list()):
        if name.lower() not in blocked:
            continue
        try:
            events = scraper.fetch(future_days=days)
        except Exception as e:  # noqa: BLE001
            print(f"❌ {name}: {type(e).__name__}: {e}")
            continue
        if not events:
            print(f"⚠️ {name}: 0 events, not writing cache")
            continue
        payload = build_payload(name, events)
        (out / f"{name.lower()}.json").write_text(json.dumps(payload, indent=1, ensure_ascii=False), encoding="utf-8")
        counts[name] = len(events)
        print(f"✅ {name}: {len(events)} events cached")
    return counts


def main(argv=None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if "--out" not in argv:
        print("usage: cache_blocked_venues.py --out DIR [--days N]")
        return 2
    out = Path(argv[argv.index("--out") + 1])
    days = int(argv[argv.index("--days") + 1]) if "--days" in argv else 14
    counts = cache_venues(out, days)
    return 0 if counts else 1


if __name__ == "__main__":
    sys.exit(main())
