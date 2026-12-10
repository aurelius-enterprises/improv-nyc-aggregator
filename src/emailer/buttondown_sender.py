import os

import requests
from dotenv import load_dotenv

load_dotenv()

BUTTONDOWN_API_URL = "https://api.buttondown.com/v1/emails"


def _announce_draft_link(response) -> None:
    """Print the direct dashboard URL of the new draft (and to $GITHUB_STEP_SUMMARY)."""
    try:
        email_id = response.json().get("id")
    except Exception:
        return
    if not email_id:
        return
    url = f"https://buttondown.com/emails/{email_id}"
    print(f"🔗 Draft: {url}")
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a") as fh:
            fh.write(f"### Buttondown draft\n\n[Review and send]({url})\n")


def send_newsletter(subject: str, body: str, html: str, draft: bool = False):
    """Send a newsletter to all Buttondown subscribers, or save as draft."""
    api_key = os.environ["BUTTONDOWN_API_KEY"]
    status = "draft" if draft else "about_to_send"

    response = requests.post(
        BUTTONDOWN_API_URL,
        headers={
            "Authorization": f"Token {api_key}",
            "X-Buttondown-Live-Dangerously": "true",
        },
        json={
            "subject": subject,
            "body": html,
            "status": status,
        },
    )

    if response.ok:
        if draft:
            print("📝 Newsletter saved as draft in Buttondown — review it in your dashboard")
            _announce_draft_link(response)
        else:
            print("📬 Newsletter sent via Buttondown")
    else:
        raise RuntimeError(
            f"Buttondown API error {response.status_code}: {response.text}"
        )
