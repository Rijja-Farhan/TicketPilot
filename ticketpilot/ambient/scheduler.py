"""Scheduled triggers for live mode (spec-live 'Live mode'): the volume detector and overdue-approval escalation, on wall-clock time.

`replay` runs the detector on event time; a live `serve` has no replay loop, so without this nothing would ever fire an alert or
escalate an unanswered approval. The detector's parameters are the A7 calibrated ones, unchanged."""
import asyncio
import logging
import time

from ticketpilot.ambient import anomaly, notify, stats

log = logging.getLogger("ticketpilot.ambient")
ESCALATE_EVERY_S = 60.0
SUMMARY_EVERY_S = 3600.0


class Scheduler:
    def __init__(self, store, audit, approvals, *, params: anomaly.Params = anomaly.Params(), clock=time.time, incidents=None, notifier=None):
        """`incidents`: opens an incident per alert and gathers its tickets. `notifier`: optional staff notices (off unless configured)."""
        self.store, self.audit, self.approvals, self.params, self.clock = store, audit, approvals, params, clock
        self.incidents, self.notifier = incidents, notifier
        first = store.admitted_tickets()[:1]                       # state kept across a restart keeps its history
        self.start = anomaly.live_start(first[0][0] if first else None, clock())
        self._last_escalation = float("-inf")
        self._last_summary = clock()                                  # the first summary is an hour after start, not at start

    def step(self) -> dict:
        """One pass: alert on any bucket that has closed, and escalate overdue approvals about once a minute."""
        now = self.clock()
        alerts = anomaly.tick(self.store, self.audit, self.start, now, self.params)
        opened: list[int] = []
        for a in alerts:
            made = self.incidents.on_alert(a) if self.incidents else None
            if made:
                opened.append(made[0])
            if self.notifier:
                self.notifier.queue("alert", notify.alert_text(a, holding_reply_waiting=bool(made and made[1])))
        if self.incidents:
            self.incidents.sync()
        if now - self._last_summary >= SUMMARY_EVERY_S:
            self._last_summary = now
            text = stats.shift_summary(self.store, now)
            self.audit.append(None, "shift_summary", "recorded", tier="auto", actor="scheduler", text=text)
            if self.notifier:
                self.notifier.queue("summary", text)
        moved: list[int] = []
        if now - self._last_escalation >= ESCALATE_EVERY_S:
            self._last_escalation = now
            moved = self.approvals.escalate_overdue()
        return {"alerts": alerts, "escalated": moved, "incidents": opened}

    async def run(self, interval: float = 15.0) -> None:
        while True:
            try:
                self.step()
                if self.notifier:
                    await self.notifier.flush()
            except Exception:  # noqa: BLE001  - a failed tick must not end the loop; the next pass retries
                log.exception("scheduler step failed")
            await asyncio.sleep(interval)
