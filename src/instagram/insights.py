"""Best-effort post-publish numbers (followers, media count, reach/likes/saves).

Uses the same Instagram Login token as the poster. Results are written to a JSON
file in the run's temp dir (never committed) and a one-line summary goes to
$GITHUB_STEP_SUMMARY when set. Nothing here may fail the run: every error is a
logged warning.
"""

from __future__ import annotations

import json
import os
import tempfile

import requests

from src.instagram.poster import _base_url, _credentials


def fetch_insights(media_id: str) -> dict:
    """Return account + media numbers; individual failures leave keys out."""
    token, account_id = _credentials()
    base = _base_url()
    out: dict = {"media_id": media_id}

    r = requests.get(
        f"{base}/{account_id}",
        params={"fields": "followers_count,media_count", "access_token": token},
        timeout=30,
    )
    r.raise_for_status()
    acct = r.json()
    out["followers_count"] = acct.get("followers_count")
    out["media_count"] = acct.get("media_count")

    r = requests.get(
        f"{base}/{media_id}",
        params={"fields": "like_count,comments_count", "access_token": token},
        timeout=30,
    )
    if r.ok:
        out["like_count"] = r.json().get("like_count")
        out["comments_count"] = r.json().get("comments_count")

    r = requests.get(
        f"{base}/{media_id}/insights",
        params={"metric": "reach,saved", "access_token": token},
        timeout=30,
    )
    if r.ok:
        for item in r.json().get("data", []):
            vals = item.get("values") or [{}]
            out[item.get("name")] = vals[0].get("value")
    else:
        print(f"  ⚠️  Media insights unavailable ({r.status_code})")
    return out


def collect_and_record(media_id: str, out_dir: str | None = None) -> dict | None:
    """Fetch, save to JSON and summarise. Never raises."""
    try:
        data = fetch_insights(media_id)
        d = out_dir or os.getenv("RUNNER_TEMP") or tempfile.gettempdir()
        path = os.path.join(d, "instagram_insights.json")
        with open(path, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)
        line = (
            f"Instagram: {data.get('followers_count')} followers, "
            f"{data.get('media_count')} posts; new post reach={data.get('reach')} "
            f"likes={data.get('like_count')} saves={data.get('saved')}"
        )
        print(f"  📊 {line} (saved {path})")
        summary = os.getenv("GITHUB_STEP_SUMMARY")
        if summary:
            with open(summary, "a", encoding="utf-8") as f:
                f.write(line + "\n")
        return data
    except Exception as e:  # insights are best-effort
        # Never print the exception text: requests errors embed the URL with ?access_token=.
        status = getattr(getattr(e, "response", None), "status_code", None)
        extra = f" (HTTP {status})" if isinstance(e, requests.HTTPError) and status else ""
        print(f"  ⚠️  Instagram insights skipped: {type(e).__name__}{extra}")
        return None
