"""
Push notifications via ntfy.sh.

Opt-in: set NTFY_TOPIC in .env.public (or environment).
If the variable is absent or empty, all calls are silent no-ops.

Usage:
    from app.notify import notify
    notify("Watering started", "60s cycle triggered by scheduler", priority="default")

ntfy.sh is a free, open-source pub/sub notification service — no account needed
for public topics, or self-host for private ones.  Messages are delivered to the
ntfy mobile app, desktop app, or any HTTP subscriber.

Priority levels: min | low | default | high | urgent
"""
import os
import logging
import threading
import requests

logger = logging.getLogger(__name__)

_NTFY_BASE = "https://ntfy.sh"


def _get_topic() -> str | None:
    return os.environ.get("NTFY_TOPIC", "").strip() or None


def notify(title: str, message: str = "", priority: str = "default", tags: list[str] | None = None) -> None:
    """
    Send a push notification.  Fire-and-forget in a daemon thread so it never
    blocks the caller — ESP commands and scheduler jobs must not stall waiting
    for an HTTP response to a notification server.

    Args:
        title:    Short subject line shown in notification banner.
        message:  Optional body text shown on expand.
        priority: ntfy priority string (min/low/default/high/urgent).
        tags:     Optional list of emoji shortcodes shown as icons, e.g. ["droplet"].
    """
    topic = _get_topic()
    if not topic:
        return  # notifications disabled — env var not set

    def _send():
        url = f"{_NTFY_BASE}/{topic}"
        headers = {
            "Title":    title,
            "Priority": priority,
            "Content-Type": "text/plain",
        }
        if tags:
            headers["Tags"] = ",".join(tags)
        try:
            resp = requests.post(url, data=message.encode(), headers=headers, timeout=8)
            if not resp.ok:
                logger.warning(f"notify: ntfy.sh returned {resp.status_code} for topic '{topic}'")
        except requests.exceptions.RequestException as e:
            logger.warning(f"notify: failed to send notification — {e}")

    t = threading.Thread(target=_send, daemon=True)
    t.start()