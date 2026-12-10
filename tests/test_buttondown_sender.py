from unittest.mock import MagicMock, patch

from src.emailer import buttondown_sender


def test_draft_prints_direct_link_and_summary(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("BUTTONDOWN_API_KEY", "secret-key")
    summary = tmp_path / "summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    resp = MagicMock(ok=True)
    resp.json.return_value = {"id": "abc-123"}
    with patch.object(buttondown_sender.requests, "post", return_value=resp):
        buttondown_sender.send_newsletter("s", "b", "<p>h</p>", draft=True)
    out = capsys.readouterr().out
    assert "https://buttondown.com/emails/abc-123" in out
    assert "secret-key" not in out
    assert "https://buttondown.com/emails/abc-123" in summary.read_text()
