"""Mocked-network tests for Instagram hardening (no real requests)."""

import json
import sys

import pytest
import requests

import src.instagram.poster as poster
import src.instagram.insights as insights
from scripts import generate_newsletter as gn
from scripts import refresh_instagram_token as refresh


class R:
    def __init__(self, payload, ok=True, status_code=200):
        self._p, self.ok, self.status_code = payload, ok, status_code
        self.text = json.dumps(payload)

    def json(self):
        return self._p

    def raise_for_status(self):
        if not self.ok:
            raise requests.HTTPError(str(self.status_code))


@pytest.fixture
def ig_env(monkeypatch):
    monkeypatch.setenv("INSTAGRAM_ACCESS_TOKEN", "T")
    monkeypatch.setenv("INSTAGRAM_ACCOUNT_ID", "999")


def test_wait_for_all_urls_checks_every_slide(monkeypatch):
    seen = []
    monkeypatch.setattr(gn, "_wait_for_url", lambda u, timeout=0, interval=0: seen.append(u) or True)
    assert gn._wait_for_all_urls(["a", "b", "c"])
    assert seen == ["a", "b", "c"]


def test_wait_for_all_urls_fails_if_late_slide_missing(monkeypatch):
    monkeypatch.setattr(gn, "_wait_for_url", lambda u, timeout=0, interval=0: u != "c")
    assert not gn._wait_for_all_urls(["a", "b", "c"])


def test_9004_retried_once_then_succeeds(ig_env, monkeypatch):
    monkeypatch.setattr(poster.time, "sleep", lambda s: None)
    calls = []

    def fake_post(url, data=None, timeout=None):
        calls.append(url)
        if len(calls) == 1:
            return R({"error": {"code": 9004, "message": "media could not be fetched"}}, ok=False, status_code=400)
        return R({"id": "c1"})

    monkeypatch.setattr(poster.requests, "post", fake_post)
    assert poster._create_container("b", "1", "t", image_url="u") == "c1"
    assert len(calls) == 2


def test_9004_twice_raises_and_other_errors_not_retried(ig_env, monkeypatch):
    monkeypatch.setattr(poster.time, "sleep", lambda s: None)
    calls = []

    def fake_post(url, data=None, timeout=None):
        calls.append(1)
        return R({"error": {"code": 9004}}, ok=False, status_code=400)

    monkeypatch.setattr(poster.requests, "post", fake_post)
    with pytest.raises(RuntimeError):
        poster._create_container("b", "1", "t")
    assert len(calls) == 2

    calls.clear()
    monkeypatch.setattr(poster.requests, "post",
                        lambda *a, **k: calls.append(1) or R({"error": {"code": 190}}, ok=False, status_code=400))
    with pytest.raises(RuntimeError):
        poster._create_container("b", "1", "t")
    assert len(calls) == 1


def _run_refresh(monkeypatch, resp, capsys):
    monkeypatch.setenv("INSTAGRAM_ACCESS_TOKEN", "old")
    monkeypatch.setattr(refresh.requests, "get", lambda *a, **k: resp)
    return pytest.raises(SystemExit)


def test_refresh_fails_when_token_nearly_expired(monkeypatch, capsys):
    ctx = _run_refresh(monkeypatch, R({"access_token": "n", "expires_in": 5 * 86400}), capsys)
    with ctx as e:
        refresh.main()
    assert e.value.code == 1
    assert "days left" in capsys.readouterr().err


def test_refresh_fails_on_http_error_and_missing_expiry(monkeypatch, capsys):
    with _run_refresh(monkeypatch, R({}, ok=False, status_code=400), capsys) as e:
        refresh.main()
    assert e.value.code == 1
    with _run_refresh(monkeypatch, R({"access_token": "n"}), capsys) as e:
        refresh.main()
    assert e.value.code == 1


def test_refresh_ok(monkeypatch, capsys):
    monkeypatch.setenv("INSTAGRAM_ACCESS_TOKEN", "old")
    monkeypatch.setattr(refresh.requests, "get",
                        lambda *a, **k: R({"access_token": "NEW", "expires_in": 60 * 86400}))
    refresh.main()
    assert capsys.readouterr().out.strip() == "NEW"


def test_insights_failure_is_non_fatal(ig_env, monkeypatch, tmp_path, capsys):
    def boom(*a, **k):
        raise requests.ConnectionError("down")

    monkeypatch.setattr(insights.requests, "get", boom)
    assert insights.collect_and_record("m1", out_dir=str(tmp_path)) is None
    assert "skipped" in capsys.readouterr().out


def test_insights_written_and_summarised(ig_env, monkeypatch, tmp_path):
    def fake_get(url, params=None, timeout=None):
        if url.endswith("/insights"):
            return R({"data": [{"name": "reach", "values": [{"value": 42}]},
                               {"name": "saved", "values": [{"value": 3}]}]})
        if url.endswith("/m1"):
            return R({"like_count": 7, "comments_count": 1})
        return R({"followers_count": 100, "media_count": 12})

    summary = tmp_path / "sum.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    monkeypatch.setattr(insights.requests, "get", fake_get)
    data = insights.collect_and_record("m1", out_dir=str(tmp_path))
    assert data["reach"] == 42 and data["followers_count"] == 100
    assert json.loads((tmp_path / "instagram_insights.json").read_text())["like_count"] == 7
    assert "100 followers" in summary.read_text()


def test_test_mode_dry_run_never_publishes(ig_env, monkeypatch, tmp_path):
    state = tmp_path / "state.json"
    state.write_text(json.dumps({"week_slug": "w", "slide_filenames": ["1.jpg", "2.jpg"], "caption": "c"}))
    monkeypatch.setattr(gn, "CAROUSEL_STATE_FILE", str(state))
    monkeypatch.setattr(gn, "_wait_for_url", lambda *a, **k: True)
    posts = []

    def fake_post(url, data=None, timeout=None):
        posts.append(url)
        return R({"id": "CAROUSEL" if (data or {}).get("media_type") == "CAROUSEL" else "child"})

    monkeypatch.setattr(poster.requests, "post", fake_post)
    monkeypatch.setattr(poster.requests, "get", lambda *a, **k: R({"status_code": "FINISHED"}))
    called = []
    monkeypatch.setattr(insights, "collect_and_record", lambda *a, **k: called.append(1))
    gn.post_instagram_from_state(dry_run=True)
    assert posts and not any(u.endswith("/media_publish") for u in posts)
    assert not called


def test_refresh_missing_expiry_does_not_print_token(monkeypatch, capsys):
    monkeypatch.setenv("INSTAGRAM_ACCESS_TOKEN", "old")
    monkeypatch.setattr(refresh.requests, "get", lambda *a, **k: R({"access_token": "SECRETNEW"}))
    with pytest.raises(SystemExit):
        refresh.main()
    cap = capsys.readouterr()
    assert "SECRETNEW" not in cap.out + cap.err
    assert "access_token" in cap.err


def test_insights_failure_output_has_no_token(ig_env, monkeypatch, tmp_path, capsys):
    def boom(*a, **k):
        raise requests.ConnectionError("https://graph.instagram.com/x?access_token=SECRETTOK")

    monkeypatch.setattr(insights.requests, "get", boom)
    assert insights.collect_and_record("m1", out_dir=str(tmp_path)) is None
    cap = capsys.readouterr()
    assert "SECRETTOK" not in cap.out + cap.err
    assert "ConnectionError" in cap.out


def test_post_publish_import_failure_is_non_fatal(monkeypatch, tmp_path):
    state = tmp_path / "state.json"
    state.write_text(json.dumps({"week_slug": "w", "slide_filenames": ["a.png"], "caption": "c"}))
    monkeypatch.setenv("INSTAGRAM_ACCESS_TOKEN", "T")
    monkeypatch.setenv("INSTAGRAM_ACCOUNT_ID", "1")
    monkeypatch.setattr(gn, "CAROUSEL_STATE_FILE", str(state))
    monkeypatch.setattr(gn, "_wait_for_all_urls", lambda urls: True)
    monkeypatch.setattr(poster, "post_carousel", lambda **k: "m1")

    def bad(*a, **k):
        raise RuntimeError("boom")

    monkeypatch.setattr(insights, "collect_and_record", bad)
    gn.post_instagram_from_state()  # must not raise
    monkeypatch.setitem(sys.modules, "src.instagram.insights", None)  # import failure
    gn.post_instagram_from_state()


def test_wait_for_all_urls_checks_once_after_budget_spent(monkeypatch):
    timeouts = []
    monkeypatch.setattr(gn, "_wait_for_url",
                        lambda u, timeout=0, interval=0: timeouts.append(timeout) or True)
    assert gn._wait_for_all_urls(["a", "b"], total_timeout=0)
    assert timeouts == [1, 1]
