"""Human-in-the-loop (spec-a7 'Action tiers'): approve, edit or reject a pending item; overdue items escalate.

The agent never sends. Approving a reply runs here, through a separate path that re-checks the policy and the output checks."""
import os
import time

from ticketpilot.ambient import incidents, policy
from ticketpilot.ambient.events import Event

ESCALATION = ["", "support-lead", "head-of-support"]   # who an item moves to after each overdue period (index = level)
OVERDUE_S = 4 * 3600


class ApprovalError(Exception):
    pass


def overdue_period(override: float | None = None) -> float:
    """Seconds before an unanswered item moves up: env TICKETPILOT_APPROVAL_OVERDUE_S (a demo sets a few minutes), else OVERDUE_S."""
    return override if override is not None else float(os.environ.get("TICKETPILOT_APPROVAL_OVERDUE_S") or OVERDUE_S)


class Approvals:
    def __init__(self, store, audit, clock=time.time):
        self.store, self.audit, self.clock = store, audit, clock

    def _pending(self, approval_id: int) -> dict:
        item = self.store.approval(approval_id)
        if item is None:
            raise ApprovalError(f"no approval {approval_id}")
        if item["status"] != "pending":
            raise ApprovalError(f"approval {approval_id} is already {item['status']}")
        return item

    def _ticket_text(self, event_id: str) -> tuple[str, str]:
        row = self.store.event_row(event_id)
        ev = Event.model_validate_json(row["payload"])
        return ev.customer_id, ev.text

    def approve(self, approval_id: int, who: str) -> dict:
        item = self._pending(approval_id)
        d = policy.decide(item["kind"])
        if d.tier == "denied":                       # defence in depth: a denied action can never be approved into existence
            self.audit.append(item["event_id"], "approve", "refused", tier="denied", actor=who, reason=d.rule, approval_id=approval_id)
            raise ApprovalError(f"{item['kind']} is not an allowed action")
        if item["kind"] == incidents.BATCH_KIND:
            return self._approve_batch(item, who)
        if item["kind"] == "send_reply":
            customer, text = self._ticket_text(item["event_id"])
            problems = policy.check_draft(item["payload"]["reply"].split("\n\nPolicy reference:")[0], customer_id=customer, ticket_text=text)
            if problems:
                raise ApprovalError(f"the reply fails output checks: {problems}")
            self.store.send(approval_id, item["event_id"], item["payload"]["reply"], self.clock())
        self.store.update_approval(approval_id, status="approved", decided_by=who, decided_ts=self.clock())
        self.audit.append(item["event_id"], "approve", "approved", tier="approval", actor=who, approval_id=approval_id, kind=item["kind"])
        return self.store.approval(approval_id)

    def _approve_batch(self, item: dict, who: str) -> dict:
        """One holding reply for every member of an incident (spec-live phase 7). Everything is re-derived here from the database and the
        code's own template: the item's payload is only a hint, because a forged or stale item must not be able to send anything."""
        iid = incidents.incident_id_of(item["event_id"])
        inc = self.store.incident(iid) if iid is not None else None
        if inc is None or inc["approval_id"] != item["id"] or item["payload"].get("incident_id") != iid:
            self.audit.append(item["event_id"], "approve", "refused", tier="approval", actor=who, reason="not_an_incident_item", approval_id=item["id"])
            raise ApprovalError("this item was not created by the incident code")
        if inc["status"] == "answered":
            raise ApprovalError(f"incident {iid} already has its holding reply")
        reply = incidents.holding_reply(inc["category"])
        if reply is None:
            raise ApprovalError(f"incident {iid} has no holding reply for {inc['category']}")
        now, sent, skipped = self.clock(), [], []
        for eid in self.store.members(iid):
            row = self.store.event_row(eid)
            ann = self.store.annotation(eid) or {}
            why = None
            if row is None or row["status"] not in ("pending", "processing", "done"):
                why = "not_admitted"
            elif ann.get("quarantined"):
                why = "quarantined"
            elif self.store.outbox_for(eid):
                why = "already_answered"
            else:
                customer, text = self._ticket_text(eid)
                if policy.check_draft(reply, customer_id=customer, ticket_text=text):
                    why = "output_check"
            if why:
                skipped.append(eid)
                self.audit.append(eid, "batch_member_skipped", "skipped", tier="auto", actor=who, reason=why, incident_id=iid)
                continue
            # a separate kind, so a ticket's own waiting `send_reply` draft (UNIQUE per event and kind) is left alone
            mid = self.store.add_approval(eid, "incident_reply", {"reply": reply, "via_incident": iid}, item["recipient"], now)
            if mid is None:
                skipped.append(eid)
                self.audit.append(eid, "batch_member_skipped", "skipped", tier="auto", actor=who, reason="already_in_batch", incident_id=iid)
                continue
            self.store.send(mid, eid, reply, now)
            self.store.update_approval(mid, status="approved", decided_by=who, decided_ts=now)
            self.audit.append(eid, "approve", "approved", tier="approval", actor=who, reason="incident_batch", approval_id=mid, incident_id=iid)
            sent.append(eid)
        if not sent:
            raise ApprovalError(f"no_eligible_members: all {len(skipped)} tickets were skipped")
        self.store.update_approval(item["id"], status="approved", decided_by=who, decided_ts=now)
        self.store.update_incident(iid, status="answered")
        self.audit.append(item["event_id"], "approve", "approved", tier="approval", actor=who, approval_id=item["id"], kind=item["kind"],
                          sent=len(sent), skipped=len(skipped))
        return self.store.approval(item["id"])

    def edit(self, approval_id: int, who: str, new_reply: str) -> dict:
        item = self._pending(approval_id)
        if item["kind"] != "send_reply":
            raise ApprovalError("only replies can be edited")
        customer, text = self._ticket_text(item["event_id"])
        problems = policy.check_draft(new_reply, customer_id=customer, ticket_text=text)
        if problems:
            self.audit.append(item["event_id"], "edit", "refused", tier="approval", actor=who, reason=",".join(problems), approval_id=approval_id)
            raise ApprovalError(f"the edited reply fails output checks: {problems}")
        self.store.update_approval(approval_id, payload={**item["payload"], "reply": new_reply, "edited_by": who})
        self.audit.append(item["event_id"], "edit", "edited", tier="approval", actor=who, approval_id=approval_id)
        return self.approve(approval_id, who)

    def reject(self, approval_id: int, who: str, reason: str) -> dict:
        item = self._pending(approval_id)
        if not reason.strip():
            raise ApprovalError("a rejection needs a reason")
        self.store.update_approval(approval_id, status="rejected", decided_by=who, decided_ts=self.clock(), reason=reason)
        self.audit.append(item["event_id"], "reject", "rejected", tier="approval", actor=who, reason=reason, approval_id=approval_id)
        return self.store.approval(approval_id)

    def escalate_overdue(self, overdue_s: float | None = None) -> list[int]:
        """Move items nobody answered in `overdue_s` to the next person. Returns the IDs moved.
        Default: env TICKETPILOT_APPROVAL_OVERDUE_S (a demo sets a few minutes), else OVERDUE_S."""
        overdue_s = overdue_period(overdue_s)
        now, moved = self.clock(), []
        for item in self.store.approvals("pending"):
            if now - item["created_ts"] - item["level"] * overdue_s >= overdue_s and item["level"] < len(ESCALATION) - 1:
                level = item["level"] + 1
                self.store.update_approval(item["id"], level=level, recipient=ESCALATION[level], urgent=1)
                self.audit.append(item["event_id"], "escalate_overdue", "escalated", tier="auto", actor="scheduler",
                                  approval_id=item["id"], recipient=ESCALATION[level])
                moved.append(item["id"])
        return moved
