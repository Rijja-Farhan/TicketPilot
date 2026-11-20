"""Optional staff notices to an incoming webhook (spec-live 'Staff alerts'). Off unless the operator sets the URL.

The URL is a secret (a Slack webhook URL lets anyone post), so it comes only from the environment, is never logged or audited, and
a failure records only the kind of error. Messages are built by code from counts, a category and a time: no event ids, customer
ids or ticket text. Only staff are notified; nothing here reaches a customer. A failed post never raises."""
import os
from datetime import datetime, timezone

import httpx

ENV_URL = "TICKETPILOT_ALERT_WEBHOOK_URL"
TIMEOUT_S = 5.0


def url_from_env(env=None) -> str | None:
    url = (os.environ if env is None else env).get(ENV_URL, "").strip()
    if not url:
        return None
    if not url.startswith("https://"):
        raise ValueError(f"{ENV_URL} must be an https:// URL")
    return url


def alert_text(alert, *, holding_reply_waiting: bool) -> str:
    """The external alert: numbers, category and time only. (The in-app text lists sample event ids; those stay inside.)"""
    when = datetime.fromtimestamp(alert.bucket_ts, timezone.utc).strftime("%H:%M")
    top = f" Most of it is {alert.category} ({alert.category_count} tickets)." if alert.category else ""
    tail = " An incident is open and a holding reply is waiting for approval." if holding_reply_waiting else " An incident is open; no automatic holding reply for this category."
    return f"Ticket volume alert: {alert.count} new tickets in the 5 minutes from {when} UTC, about {alert.expected:.1f} expected.{top}{tail}"


class Notifier:
    def __init__(self, url: str | None, audit, transport: httpx.AsyncBaseTransport | None = None):
        self._url, self.audit, self._transport = url, audit, transport
        self.pending: list[tuple[str, str]] = []

    @property
    def enabled(self) -> bool:
        return self._url is not None

    def queue(self, kind: str, text: str) -> None:
        if self._url:
            self.pending.append((kind, text))

    async def flush(self) -> None:
        batch, self.pending = self.pending, []
        if not batch:
            return
        async with httpx.AsyncClient(timeout=TIMEOUT_S, transport=self._transport) as client:
            for kind, text in batch:
                try:
                    r = await client.post(self._url, json={"text": text})
                    ok, reason = r.status_code < 300, f"http_{r.status_code}"
                except Exception as e:  # noqa: BLE001  - a notice must never break the scheduler
                    ok, reason = False, type(e).__name__          # the exception text can contain the URL, so only its type is kept
                self.audit.append(None, "notify", "sent" if ok else "failed", tier="auto", actor="notifier", recipient="alert-webhook",
                                  reason="" if ok else reason, kind=kind)
