"""What a customer may see about their own tickets (spec-live 'Customer-facing status').

One function builds the whole view from the queue row, the outbox and nothing else, so the list of what can leave the system is
short and testable. Never included: category, priority, classifier or guard output, quarantine, shed or retry reasons, drafts
before approval, approval payloads, audit entries, or anything about another customer."""
import json

PORTAL_PREFIX = "pt:"
RECEIVED, WITH_TEAM, ANSWERED = "received", "with our team", "answered"


def ref_of(event_id: str) -> str | None:
    """The display reference of a portal ticket (`pt:<32 hex>` -> `NP-XXXXXX`); None for events from other sources."""
    return "NP-" + event_id[len(PORTAL_PREFIX):][:6].upper() if event_id.startswith(PORTAL_PREFIX) else None


def tickets_for(store, customer_id: str) -> list[dict]:
    """The customer's own portal tickets, newest first, with only the four customer-facing statuses."""
    out = []
    for row in store.customer_events(customer_id):
        ref = ref_of(row["event_id"])
        if ref is None or row["customer_id"] != customer_id:        # the filter is repeated here so a caller bug cannot leak another customer
            continue
        event = json.loads(row["payload"])
        item = {"ref": ref, "subject": event["subject"], "submitted_at": event["ts"]}
        sent = store.outbox_for(row["event_id"])
        original = ref_of(row["duplicate_of"]) if row["status"] == "duplicate" and row["duplicate_of"] else None
        if sent:
            item |= {"status": ANSWERED, "answer": sent["text"]}
        elif original:
            item |= {"status": f"linked to {original}"}
        elif row["status"] in ("pending", "processing"):
            item |= {"status": RECEIVED}
        else:
            item |= {"status": WITH_TEAM}
        out.append(item)
    return out
