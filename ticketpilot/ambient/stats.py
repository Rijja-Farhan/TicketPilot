"""Read-only views for the staff live view (spec-live 'Staff live view'): the inbox, the approval queue and the stats behind the charts.

Everything here is computed from the store by code, never by a model. The expected band is `anomaly.band`, the arithmetic the
detector itself fires on, so the chart shows where an alert would trigger."""
import json

from ticketpilot import config
from ticketpilot.ambient import anomaly
from ticketpilot.ambient.approvals import overdue_period

SHOWN_BUCKETS = 24
TEXT_PREVIEW = 600
STATUSES = ("pending", "processing", "done", "duplicate", "shed", "failed", "dead")
LLM_PATHS = ("llm", "classifier_fallback")


def inbox(store, limit: int = 50) -> list[dict]:
    """Newest events first, with what the agent decided and the approvals still waiting on them."""
    waiting: dict[str, list[dict]] = {}
    for a in store.approvals("pending"):
        waiting.setdefault(a["event_id"], []).append({"id": a["id"], "kind": a["kind"], "recipient": a["recipient"], "urgent": bool(a["urgent"])})
    out = []
    for r in store.recent_events(limit):
        ev, ann = json.loads(r["payload"]), r["annotation"] or {}
        out.append({"seq": r["seq"], "event_id": r["event_id"], "ts": ev["ts"], "source": ev.get("source"), "customer_id": r["customer_id"],
                    "subject": ev["subject"], "status": r["status"], "duplicate_of": r["duplicate_of"], "category": ann.get("category"),
                    "priority": ann.get("priority"), "quarantined": bool(ann.get("quarantined")), "classified_by": ann.get("classified_by"),
                    "approvals": waiting.get(r["event_id"], [])})
    return out


def pending_approvals(store, now: float, overdue_s: float | None = None) -> list[dict]:
    """The approval queue for the reviewer: what is proposed, the ticket it answers, and when it moves up if nobody decides."""
    period, out = overdue_period(overdue_s), []
    for a in store.approvals("pending"):
        row = store.event_row(a["event_id"])
        ev = json.loads(row["payload"]) if row else {}
        p = a["payload"]
        out.append({"id": a["id"], "event_id": a["event_id"], "kind": a["kind"], "recipient": a["recipient"], "urgent": bool(a["urgent"]),
                    "level": a["level"], "created_ts": a["created_ts"], "escalates_at": a["created_ts"] + (a["level"] + 1) * period,
                    "customer_id": ev.get("customer_id"), "subject": ev.get("subject"), "ticket_text": (ev.get("body") or "")[:TEXT_PREVIEW],
                    "reply": p.get("reply"), "reason": p.get("reason"), "flags": p.get("flags"),
                    "incident_id": p.get("incident_id"), "category": p.get("category"), "count": p.get("count")})
    return out


def shift_summary(store, now: float) -> str:
    """One plain sentence about the last hour, built from counts by code (spec-live 'Shift summary')."""
    c = store.summary_counts(now - 3600)
    alerts = sum(1 for a in store.alerts() if a["bucket_ts"] >= now - 3600)
    waiting = store.approvals("pending")
    oldest = f" The oldest has waited {int((now - min(a['created_ts'] for a in waiting)) // 60)} minutes." if waiting else ""
    open_inc = len(store.incidents("open"))
    return (f"Last hour: {c['admitted']} tickets ({c['quarantined']} quarantined, {c['duplicates']} linked as duplicates, {c['shed']} shed). "
            f"{alerts} volume alert{'s' if alerts != 1 else ''}, {open_inc} open incident{'s' if open_inc != 1 else ''}. "
            f"{len(waiting)} item{'s' if len(waiting) != 1 else ''} waiting for a person.{oldest}")


def _spend(usage) -> dict | None:
    if usage is None:
        return None
    prompt, completion = sum(usage.prompt.values()), sum(usage.completion.values())
    usd = (prompt * config.TOKEN_PRICE_PER_M[0] + completion * config.TOKEN_PRICE_PER_M[1]) / 1e6
    return {"calls": dict(usage.calls), "prompt_tokens": prompt, "completion_tokens": completion, "usd_estimate": round(usd, 4),
            "note": "since this process started; prices are placeholders (config.TOKEN_PRICE_PER_M)"}


def build(store, *, now: float, started_at: float, params: anomaly.Params = anomaly.Params(), usage=None, extra: dict | None = None) -> dict:
    """Queue state, 24 buckets of volume with the detector's band, alerts, the classifier/LLM split and spend."""
    points = store.admitted_tickets()
    end = (now // anomaly.BUCKET_S) * anomaly.BUCKET_S + anomaly.BUCKET_S          # the current, still filling bucket is the last one
    begin = end - (SHOWN_BUCKETS + params.window) * anomaly.BUCKET_S
    starts, buckets = anomaly.series(points, begin, end)
    counts = [len(b) for b in buckets]
    first = max(0, int((anomaly.live_start(points[0][0] if points else None, started_at) - begin) // anomaly.BUCKET_S))   # the detector's own first bucket
    alerts = store.alerts()
    alerted = {a["bucket_ts"] for a in alerts}
    volume = []
    for i in range(params.window, len(counts)):
        b = anomaly.band(counts[first:], i - first, params) if i >= first else None      # no bucket before the service started counts as history
        cats: dict[str, int] = {}
        for _, cat in buckets[i]:
            cats[cat] = cats.get(cat, 0) + 1
        volume.append({"ts": starts[i], "count": counts[i], "expected": round(b[0], 2) if b else None, "threshold": round(b[1], 2) if b else None,
                       "current": starts[i] == end - anomaly.BUCKET_S, "alert": starts[i] in alerted, "categories": cats})
    hour: dict[str, int] = {}
    for ts, _, cat in points:
        if ts >= now - 3600:
            hour[cat] = hour.get(cat, 0) + 1
    ann = store.annotations().values()

    def by(keys):
        return sum(1 for a in ann if a.get("classified_by") in keys)
    return {"now": now, "started_at": started_at,
            "queue": {"depth": store.depth(), **{s: store.count(s) for s in STATUSES}, "pending_approvals": len(store.approvals("pending"))},
            "volume": volume, "bucket_seconds": anomaly.BUCKET_S,
            "detector": {"k": params.k, "window": params.window, "min_count": params.min_count, "can_fire": any(v["expected"] is not None for v in volume)},
            "alerts": alerts[-10:], "categories_last_hour": hour,
            "paths": {"classifier": by(("classifier",)), "llm": by(LLM_PATHS), "withheld": sum(1 for a in ann if a.get("quarantined"))},
            "spend": _spend(usage), "summary": shift_summary(store, now), **(extra or {})}

