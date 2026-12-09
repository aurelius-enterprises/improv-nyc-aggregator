from __future__ import annotations
from dataclasses import dataclass
from datetime import datetime

from src.scrapers.base import normalize_text

@dataclass
class Event:
    title: str
    venue: str
    start_time: datetime | None
    description: str
    url: str
    source: str
    time_known: bool = True
    is_class_show: bool = False
    show_format: str | None = None  # "class_show", "jam", "open_mic", or None
    price: str | None = None

    def __post_init__(self):
        # Central clean-up so every scraper (and the coverage check) sees
        # names without U+FEFF / zero-width characters.
        self.title = normalize_text(self.title)
        self.venue = normalize_text(self.venue)
