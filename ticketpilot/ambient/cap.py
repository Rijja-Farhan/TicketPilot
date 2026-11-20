"""Daily triage cap (spec-live 'Daily LLM cap'): the worker stops claiming events once N have been claimed today (UTC).

Every portal or simulator ticket spends model tokens (a drafted reply, and a classification when the classifier is unsure), so a
flood must not be able to use up the provider's quota. Past the cap, events stay `pending`: nothing is dropped, and work resumes at
UTC midnight or after a restart (free-tier state resets with the process, which also resets the count)."""
import os
import time

DEFAULT_CAP = 300
DAY_S = 86400
ENV_CAP = "TICKETPILOT_DAILY_TRIAGE_CAP"


def cap_from_env(env=None) -> int:
    """The configured cap. Zero or negative means no cap. A value that is not a number is an error, not silently unlimited."""
    raw = (os.environ if env is None else env).get(ENV_CAP, "")
    if not str(raw).strip():
        return DEFAULT_CAP
    try:
        return int(raw)
    except ValueError:
        raise ValueError(f"{ENV_CAP} must be a whole number, got {raw!r}") from None


class DailyCap:
    def __init__(self, store, audit, cap: int = DEFAULT_CAP, clock=time.time):
        self.store, self.audit, self.cap, self.clock = store, audit, cap, clock
        self._logged_day: int | None = None

    def _day_start(self) -> float:
        return (self.clock() // DAY_S) * DAY_S

    def used(self) -> int:
        return self.store.claimed_since(self._day_start())

    @property
    def paused(self) -> bool:
        return self.cap > 0 and self.used() >= self.cap

    def allow(self) -> bool:
        """The worker's gate, asked before each claim. Writes one audit entry per day when the cap is first hit."""
        if not self.paused:
            return True
        day = int(self._day_start())
        if self._logged_day != day:
            self._logged_day = day
            self.audit.append(None, "budget", "paused", tier="auto", actor="worker", reason="daily_cap", cap=self.cap, used=self.used())
        return False

    def status(self) -> dict:
        return {"cap": self.cap, "used": self.used(), "paused": self.paused}
