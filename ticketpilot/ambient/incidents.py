"""Incidents (spec-live 'Incidents and staff alerts'): a detector alert becomes one incident that gathers the affected tickets and
asks a human to approve ONE holding reply for all of them.

Everything customer-facing is written by code from a fixed template, never by a model, and the batch action can only be created
here (policy.CODE_ONLY). Approving it goes through `Approvals`, which re-checks every member."""
import time

from ticketpilot.ambient import anomaly
from ticketpilot.ambient.triage import OWNERS

BATCH_KIND = "send_reply_batch"
KEY_PREFIX = "incident:"
WINDOW_BUCKETS = 6                     # an incident gathers tickets for 30 minutes from the alert's bucket
HOLDING_TEMPLATE = ("We're aware of a problem affecting {topic} and our team is working on it. You don't need to do anything right now, "
                    "and we'll update you here as soon as we know more.")
# Categories with a holding reply. fraud_security is left out on purpose ("you don't need to do anything" is wrong advice there) and
# so is `other` (too vague to name): those incidents still alert staff, and a person answers.
TOPICS = {"card_issues": "card payments", "transfers_payments": "transfers and payments", "account_access": "signing in to accounts",
          "fees_charges": "fees and charges", "loans_credit": "loans and credit", "disputes_refunds": "disputes and refunds"}


def holding_reply(category: str) -> str | None:
    topic = TOPICS.get(category)
    return HOLDING_TEMPLATE.format(topic=topic) if topic else None


def key_of(incident_id: int) -> str:
    return f"{KEY_PREFIX}{incident_id}"


def incident_id_of(event_id: str) -> int | None:
    """The incident number in an approval's `event_id`, or None when it is not an incident key."""
    if not event_id.startswith(KEY_PREFIX):
        return None
    tail = event_id[len(KEY_PREFIX):]
    return int(tail) if tail.isdigit() else None


class Incidents:
    def __init__(self, store, audit, clock=time.time):
        self.store, self.audit, self.clock = store, audit, clock

    def on_alert(self, alert: anomaly.Alert) -> tuple[int, bool] | None:
        """Open the incident for a new alert. Returns (incident id, whether a batch reply is waiting) or None when there is nothing to open."""
        if not alert.category:
            return None
        now = self.clock()
        iid = self.store.add_incident(alert.category, now, alert.bucket_ts, alert.text)
        if iid is None:                                           # the alert's bucket already has an incident
            return None
        self.audit.append(key_of(iid), "incident", "opened", tier="auto", actor="incidents", reason=alert.category, incident_id=iid,
                          count=alert.count)
        reply = holding_reply(alert.category)
        if reply:
            aid = self.store.add_approval(key_of(iid), BATCH_KIND, {"incident_id": iid, "category": alert.category, "reply": reply,
                                                                    "members": [], "count": 0}, OWNERS.get(alert.category, "support-lead"), now, True)
            self.store.update_incident(iid, approval_id=aid)
            self.audit.append(key_of(iid), "approval_request", "pending", tier="approval", actor="incidents", reason=BATCH_KIND, approval_id=aid,
                              recipient=OWNERS.get(alert.category, "support-lead"), urgent=True)
        self.sync()
        return iid, bool(reply)

    def sync(self) -> None:
        """Add newly classified tickets to every open incident, keep a waiting batch item's member list current, and close old incidents."""
        now = self.clock()
        for inc in self.store.incidents("open"):
            end = inc["alert_bucket_ts"] + WINDOW_BUCKETS * anomaly.BUCKET_S
            added = [e for e in self.store.incident_candidates(inc["category"], inc["alert_bucket_ts"], end) if self.store.add_member(inc["id"], e)]
            item = self.store.approval(inc["approval_id"]) if inc["approval_id"] else None
            if added and item and item["status"] == "pending":
                members = self.store.members(inc["id"])
                self.store.update_approval(item["id"], payload={**item["payload"], "members": members, "count": len(members)})
            if now >= end:
                self.store.update_incident(inc["id"], status="closed")
                self.audit.append(key_of(inc["id"]), "incident", "closed", tier="auto", actor="incidents", incident_id=inc["id"],
                                  members=len(self.store.members(inc["id"])))


def describe(store) -> list[dict]:
    """The incident list the staff view shows: newest first, with the member count and the batch approval."""
    out = []
    for inc in reversed(store.incidents()):
        item = store.approval(inc["approval_id"]) if inc["approval_id"] else None
        out.append({"id": inc["id"], "category": inc["category"], "status": inc["status"], "opened_ts": inc["opened_ts"],
                    "alert_bucket_ts": inc["alert_bucket_ts"], "text": inc["text"], "members": len(store.members(inc["id"])),
                    "approval_id": inc["approval_id"], "approval_status": item["status"] if item else None,
                    "holding_reply": holding_reply(inc["category"])})
    return out
