from __future__ import annotations
from dataclasses import dataclass, asdict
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

    def to_dict(self) -> dict:
        d = asdict(self)
        d["start_time"] = self.start_time.isoformat() if self.start_time else None
        return d

    @classmethod
    def from_dict(cls, d: dict) -> "Event":
        """Strict inverse of to_dict; raises ValueError/TypeError/KeyError on bad shape."""
        if not isinstance(d, dict):
            raise TypeError("event must be an object")
        st = d["start_time"]
        if st is not None and not isinstance(st, str):
            raise TypeError("start_time must be a string or null")
        for k in ("title", "venue", "description", "url", "source"):
            if not isinstance(d[k], str):
                raise TypeError(f"{k} must be a string")
        for k in ("show_format", "price"):
            if d.get(k) is not None and not isinstance(d[k], str):
                raise TypeError(f"{k} must be a string or null")
        return cls(
            title=d["title"], venue=d["venue"],
            start_time=datetime.fromisoformat(st) if st else None,
            description=d["description"], url=d["url"], source=d["source"],
            time_known=bool(d.get("time_known", True)),
            is_class_show=bool(d.get("is_class_show", False)),
            show_format=d.get("show_format"), price=d.get("price"),
        )
