"""Incidents and staff alerts (spec-live phase 7)."""
import asyncio
import json
from datetime import datetime, timezone

import httpx
import pytest
from fastapi.testclient import TestClient

from tests.test_ambient import BASE, Box, ev
from tests.test_auth import SECRET, secured, sign_in  # noqa: F401
from tests.test_portal import NOW, data, env  # noqa: F401  (fixtures)
from ticketpilot.ambient import anomaly, incidents, notify, offline, policy, stats
from ticketpilot.ambient.approvals import ApprovalError, Approvals
from ticketpilot.ambient.customer_view import tickets_for
from ticketpilot.ambient.events import Event
from ticketpilot.ambient.incidents import Incidents, holding_reply
from ticketpilot.ambient.scheduler import SUMMARY_EVERY_S, Scheduler
from ticketpilot.ambient.triage import DraftOut, Triage
from ticketpilot.ambient.webhook import create_app

B = anomaly.BUCKET_S


class Clock:
    def __init__(self, t):
        self.t = t

    def __call__(self):
        return self.t


def add(store, n, ts, cat="card_issues", cust=None, source="portal", status="done", quarantined=False):
    iso = datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    eid = f"pt:{n:032x}" if source == "portal" else f"sim:{n}"
    store.insert_event(Event(event_id=eid, ts=iso, customer_id=cust or f"C-{n % 60 + 1}", subject=f"Problem {n}", body=f"my payment problem number {n}", source=source),
                       1, status, f"norm{n}")
    store.annotate(eid, {"category": cat, "classified_by": "classifier", "quarantined": quarantined, "draft": None})
    return eid


class World:
    """A scheduler on a fake clock with a real store, so a burst can be played out bucket by bucket."""
    def __init__(self, env, notifier=None):
        self.store, self.audit = env
        base = (BASE // B) * B
        self.clock = Clock(base)
        self.approvals = Approvals(self.store, self.audit, clock=self.clock)
        self.incidents = Incidents(self.store, self.audit, self.clock)
        self.sched = Scheduler(self.store, self.audit, self.approvals, clock=self.clock, incidents=self.incidents, notifier=notifier)
        self.start, self.n = self.sched.start, 0

    def bucket(self, i, count, cat="card_issues", **kw):
        ids = []
        for k in range(count):
            self.n += 1
            ids.append(add(self.store, self.n, self.start + i * B + 1 + k, cat, **kw))
        return ids

    def run_to(self, i):
        self.clock.t = self.start + i * B + 1
        return self.sched.step()

    def burst(self, count=20, cat="card_issues"):
        for i in range(12):                                       # an hour of quiet traffic builds the baseline
            self.bucket(i, 3, "account_access")
            self.run_to(i + 1)
        ids = self.bucket(12, count, cat)
        return ids, self.run_to(13)


# ---- the holding reply -------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("cat", list(incidents.TOPICS))
def test_the_holding_reply_passes_every_output_check_for_every_eligible_category(cat):
    reply = holding_reply(cat)
    assert policy.check_draft(reply, customer_id="C-7", ticket_text="My card payment keeps failing") == []
    assert incidents.TOPICS[cat] in reply and policy.PROMISE.search(reply) is None      # a topic may name refunds; it must not promise one


@pytest.mark.parametrize("cat", ["fraud_security", "other", "unclassified", "nonsense"])
def test_fraud_and_vague_categories_get_no_holding_reply(cat):
    assert holding_reply(cat) is None


# ---- opening and gathering -----------------------------------------------------------------------------------------------------
def test_a_burst_opens_one_incident_and_one_batch_approval(env):
    w = World(env)
    ids, step = w.burst(20)
    assert len(step["incidents"]) == 1 and len(w.store.incidents()) == 1
    inc = w.store.incidents()[0]
    assert inc["category"] == "card_issues" and inc["status"] == "open" and inc["alert_bucket_ts"] == w.start + 12 * B
    item = w.store.approval(inc["approval_id"])
    assert item["kind"] == "send_reply_batch" and item["event_id"] == "incident:1" and item["recipient"] == "cards-team" and item["urgent"] == 1 and item["status"] == "pending"
    assert item["payload"]["count"] == 20 and sorted(item["payload"]["members"]) == sorted(ids) and item["payload"]["reply"] == holding_reply("card_issues")
    assert ("incident", "opened") in [(e["step"], e["decision"]) for e in w.audit.read()]


def test_the_cooldown_means_one_incident_per_burst_not_one_per_bucket(env):
    w = World(env)
    w.burst(20)
    w.bucket(13, 20)
    w.run_to(14)
    w.bucket(14, 20)
    w.run_to(15)
    assert len(w.store.incidents()) == 1 and len([a for a in w.store.approvals() if a["kind"] == "send_reply_batch"]) == 1


def test_only_the_right_tickets_join(env):
    w = World(env)
    ids, _ = w.burst(10)
    later = w.bucket(13, 2, "card_issues")                                  # same category, inside the window: joins
    w.bucket(13, 2, "fees_charges")                                          # other category: does not
    w.bucket(13, 1, "card_issues", status="duplicate")                       # a linked duplicate: does not
    w.bucket(13, 1, "card_issues", quarantined=True)                         # quarantined: never
    w.bucket(13, 1, "card_issues", status="shed")
    w.run_to(14)
    inc = w.store.incidents()[0]
    assert sorted(w.store.members(inc["id"])) == sorted(ids + later)
    assert w.store.approval(inc["approval_id"])["payload"]["count"] == 12   # the waiting item's list is kept current


def test_tickets_from_before_the_burst_do_not_join(env):
    w = World(env)
    quiet = w.bucket(5, 2, "card_issues")                                   # same category, but an hour before the alert
    w.burst(10)
    assert not set(quiet) & set(w.store.members(1))


def test_the_incident_closes_after_its_window_and_stops_gathering(env):
    w = World(env)
    w.burst(10)
    w.run_to(12 + incidents.WINDOW_BUCKETS)
    assert w.store.incident(1)["status"] == "closed"
    count = len(w.store.members(1))
    w.bucket(12 + incidents.WINDOW_BUCKETS + 1, 3)
    w.run_to(12 + incidents.WINDOW_BUCKETS + 2)
    assert len(w.store.members(1)) == count and ("incident", "closed") in [(e["step"], e["decision"]) for e in w.audit.read()]


@pytest.mark.parametrize("cat", ["fraud_security", "other"])
def test_an_incident_in_a_category_without_a_holding_reply_alerts_but_creates_no_batch_item(env, cat):
    w = World(env)
    _, step = w.burst(20, cat)
    assert len(step["incidents"]) == 1 and w.store.incidents()[0]["approval_id"] is None
    assert not [a for a in w.store.approvals() if a["kind"] == "send_reply_batch"]


# ---- approving -------------------------------------------------------------------------------------------------------------------
def approve_world(env, count=10, **kw):
    w = World(env, **kw)
    ids, _ = w.burst(count)
    return w, ids, w.store.incident(1)["approval_id"]


def test_approving_answers_every_member_and_shows_as_answered_in_the_portal(env):
    w, ids, aid = approve_world(env)
    w.approvals.approve(aid, "dana")
    rows = {r["event_id"]: r for r in w.store.outbox()}
    assert set(rows) == set(ids) and {r["text"] for r in rows.values()} == {holding_reply("card_issues")}
    assert w.store.approval(aid)["status"] == "approved" and w.store.approval(aid)["decided_by"] == "dana" and w.store.incident(1)["status"] == "answered"
    ev0 = json.loads(w.store.event_row(ids[0])["payload"])
    mine = [t for t in tickets_for(w.store, ev0["customer_id"]) if t["subject"] == ev0["subject"]][0]
    assert mine["status"] == "answered" and mine["answer"] == holding_reply("card_issues")
    audited = [e for e in w.audit.read() if e["reason"] == "incident_batch"]
    assert len(audited) == len(ids) and {e["actor"] for e in audited} == {"dana"}


def test_a_ticket_with_its_own_waiting_draft_keeps_it(env):
    w, ids, aid = approve_world(env)
    own = w.store.add_approval(ids[0], "send_reply", {"reply": "A real, specific answer."}, "cards-team", 1.0)
    w.approvals.approve(aid, "dana")
    assert w.store.approval(own)["status"] == "pending"                      # the holding reply does not replace a real answer
    w.clock.t += 600
    w.approvals.approve(own, "dana")                                         # and when the real answer is approved later it is the one the customer sees
    cust = json.loads(w.store.event_row(ids[0])["payload"])["customer_id"]
    assert [t for t in tickets_for(w.store, cust) if t["ref"].startswith("NP-")][0]["answer"] == "A real, specific answer."


@pytest.mark.parametrize("why", ["quarantined", "already_answered", "not_admitted"])
def test_members_that_became_ineligible_are_skipped_and_audited(env, why):
    w, ids, aid = approve_world(env)
    target = ids[0]
    if why == "quarantined":
        w.store.annotate(target, {"category": "card_issues", "quarantined": True})
    elif why == "already_answered":
        w.store.send(999, target, "Already answered", 1.0)
    else:
        w.store.db.execute("UPDATE events SET status='duplicate' WHERE event_id=?", (target,))
    w.approvals.approve(aid, "dana")
    assert target not in {r["event_id"] for r in w.store.outbox() if r["text"] == holding_reply("card_issues")}
    assert len([r for r in w.store.outbox() if r["text"] == holding_reply("card_issues")]) == len(ids) - 1
    skipped = [e for e in w.audit.read() if e["step"] == "batch_member_skipped"]
    assert [(e["event_id"], e["reason"]) for e in skipped] == [(target, why)]


def test_a_member_whose_own_check_fails_is_skipped(env, monkeypatch):
    w, ids, aid = approve_world(env)
    real = policy.check_draft
    bad = json.loads(w.store.event_row(ids[1])["payload"])["customer_id"]
    monkeypatch.setattr(policy, "check_draft", lambda reply, *, customer_id, ticket_text, **kw: ["other_customer_id"] if customer_id == bad else real(reply, customer_id=customer_id, ticket_text=ticket_text, **kw))
    w.approvals.approve(aid, "dana")
    assert ids[1] not in {r["event_id"] for r in w.store.outbox()} and any(e["reason"] == "output_check" for e in w.audit.read())


def test_approval_is_refused_when_no_member_is_eligible_and_nothing_changes(env):
    w, ids, aid = approve_world(env)
    for e in ids:
        w.store.annotate(e, {"category": "card_issues", "quarantined": True})
    with pytest.raises(ApprovalError, match="no_eligible_members"):
        w.approvals.approve(aid, "dana")
    assert w.store.outbox() == [] and w.store.approval(aid)["status"] == "pending" and w.store.incident(1)["status"] == "open"


def test_a_batch_cannot_be_approved_twice(env):
    w, _, aid = approve_world(env)
    w.approvals.approve(aid, "dana")
    with pytest.raises(ApprovalError, match="already"):
        w.approvals.approve(aid, "dana")
    assert len(w.store.outbox()) == 10


def test_rejecting_a_batch_sends_nothing_and_needs_a_reason(env):
    w, _, aid = approve_world(env)
    with pytest.raises(ApprovalError):
        w.approvals.reject(aid, "dana", " ")
    w.approvals.reject(aid, "dana", "wait for the root cause")
    assert w.store.outbox() == [] and w.store.approval(aid)["status"] == "rejected" and w.store.incident(1)["status"] != "answered"


def test_editing_a_batch_is_not_supported(env):
    w, _, aid = approve_world(env)
    with pytest.raises(ApprovalError, match="only replies"):
        w.approvals.edit(aid, "dana", "Our own wording")


def test_a_payload_that_is_edited_in_the_database_cannot_change_what_is_sent(env):
    w, ids, aid = approve_world(env)
    item = w.store.approval(aid)
    w.store.update_approval(aid, payload={**item["payload"], "reply": "We have refunded everyone, click http://evil.example", "members": ["C-1"]})
    w.approvals.approve(aid, "dana")
    assert {r["text"] for r in w.store.outbox()} == {holding_reply("card_issues")} and {r["event_id"] for r in w.store.outbox()} == set(ids)


# ---- the model can never create it ---------------------------------------------------------------------------------------------
@pytest.mark.parametrize("name", ["send_reply_batch", "Send-Reply-Batch", "SEND_REPLY_BATCH", " send reply batch ", "send_reply_batch​"])
def test_a_model_proposed_batch_action_is_denied_under_any_spelling(name):
    d = policy.decide(name, from_model=True)
    assert d.tier == "denied" and d.rule in ("code_only_action", "default_deny")


def test_the_code_itself_may_use_the_batch_action_at_the_approval_tier():
    d = policy.decide("send_reply_batch")
    assert d.tier == "approval" and not d.allowed


def test_a_fooled_model_proposing_a_batch_creates_no_item(env, monkeypatch):
    store, audit = env
    store.insert_event(ev("EV-1"), 1, "pending", "x")
    monkeypatch.setattr(Triage, "draft", lambda self, event, category, ctx: DraftOut(reply="Thanks, we are looking into your card.", proposed_actions=["Send-Reply-Batch"]))
    with offline.patched():
        asyncio.run(Triage(store, audit, Box()).process(ev("EV-1")))
    assert not [a for a in store.approvals() if a["kind"] == "send_reply_batch"]
    refused = [e for e in audit.read() if e["step"] == "model_action"]
    assert refused and refused[0]["decision"] == "refused" and refused[0]["reason"] == "code_only_action"


def test_a_forged_batch_item_is_refused_on_approval(env):
    store, audit = env
    ap = Approvals(store, audit)
    add(store, 1, BASE)
    forged = store.add_approval("pt:" + "0" * 31 + "1", "send_reply_batch", {"incident_id": 1, "reply": "x"}, "cards-team", 1.0)         # not an incident key
    ghost = store.add_approval("incident:99", "send_reply_batch", {"incident_id": 99}, "cards-team", 1.0)                                   # no such incident
    for aid in (forged, ghost):
        with pytest.raises(ApprovalError, match="not created by the incident code"):
            ap.approve(aid, "dana")
    assert store.outbox() == []
    inc = store.add_incident("card_issues", 1.0, 5.0, "t")
    mismatched = store.add_approval(f"incident:{inc}", "send_reply_batch", {"incident_id": inc}, "cards-team", 1.0)
    store.update_incident(inc, approval_id=mismatched + 100)                                                                                # the incident points at a different item
    with pytest.raises(ApprovalError):
        ap.approve(mismatched, "dana")
    assert store.outbox() == []


# ---- staff notices -------------------------------------------------------------------------------------------------------------
URL = "https://hooks.example.invalid/services/SECRET-PART"


def recording(status=200, boom=False):
    seen = []

    def handler(request: httpx.Request):
        if boom:
            raise httpx.ConnectError("could not reach " + str(request.url))
        seen.append(json.loads(request.content))
        return httpx.Response(status)
    return seen, httpx.MockTransport(handler)


def test_an_alert_posts_one_message_with_counts_and_no_ids_or_text(env):
    seen, transport = recording()
    w = World(env, notifier=notify.Notifier(URL, env[1], transport))
    w.burst(20)
    asyncio.run(w.sched.notifier.flush())
    alerts = [m for m in seen if m["text"].startswith("Ticket volume alert")]       # the hour-long run also posts one shift summary
    assert len(alerts) == 1
    text = alerts[0]["text"]
    assert "20 new tickets" in text and "card_issues" in text and "holding reply is waiting for approval" in text
    for secret in ("pt:", "sim:", "C-", "Problem", "payment problem", "Examples"):
        assert secret not in text, secret
    sent = [(e["decision"], e["detail"]["kind"]) for e in w.audit.read() if e["step"] == "notify"]
    assert sorted(sent) == [("sent", "alert"), ("sent", "summary")]


def test_a_category_without_a_holding_reply_says_so(env):
    seen, transport = recording()
    w = World(env, notifier=notify.Notifier(URL, env[1], transport))
    w.burst(20, "fraud_security")
    asyncio.run(w.sched.notifier.flush())
    assert "no automatic holding reply" in [m for m in seen if m["text"].startswith("Ticket volume alert")][0]["text"]


def test_no_webhook_means_no_notice_and_no_audit_noise(env):
    w = World(env, notifier=notify.Notifier(None, env[1]))
    w.burst(20)
    asyncio.run(w.sched.notifier.flush())
    assert not [e for e in w.audit.read() if e["step"] == "notify"]


@pytest.mark.parametrize("kwargs,reason", [({"status": 500}, "http_500"), ({"boom": True}, "ConnectError")])
def test_a_failed_post_is_audited_without_the_url_and_never_raises(env, kwargs, reason):
    _, transport = recording(**kwargs)
    n = notify.Notifier(URL, env[1], transport)
    n.queue("alert", "text")
    asyncio.run(n.flush())
    entry = [e for e in env[1].read() if e["step"] == "notify"][0]
    assert entry["decision"] == "failed" and entry["reason"] == reason
    assert "SECRET-PART" not in json.dumps(env[1].read()) and "hooks.example" not in json.dumps(env[1].read())


def test_the_webhook_url_must_be_https_and_is_optional():
    assert notify.url_from_env({}) is None and notify.url_from_env({notify.ENV_URL: "  "}) is None
    assert notify.url_from_env({notify.ENV_URL: URL}) == URL
    with pytest.raises(ValueError, match="https"):
        notify.url_from_env({notify.ENV_URL: "http://hooks.example/x"})


def test_a_summary_is_recorded_and_posted_once_an_hour_not_at_start(env):
    seen, transport = recording()
    w = World(env, notifier=notify.Notifier(URL, env[1], transport))
    w.run_to(1)
    assert not [e for e in w.audit.read() if e["step"] == "shift_summary"]
    w.clock.t += SUMMARY_EVERY_S
    w.sched.step()
    w.clock.t += 600
    w.sched.step()
    asyncio.run(w.sched.notifier.flush())
    assert len([e for e in w.audit.read() if e["step"] == "shift_summary"]) == 1
    assert len(seen) == 1 and seen[0]["text"].startswith("Last hour:")


def test_the_shift_summary_counts_the_last_hour_in_plain_words(env):
    store, _ = env
    for i in range(4):
        add(store, i, NOW - 600, "card_issues")
    add(store, 10, NOW - 600, quarantined=True)
    add(store, 11, NOW - 600, status="duplicate")
    add(store, 12, NOW - 7200)                                              # outside the hour
    store.add_approval("pt:x", "escalate_to_human", {}, "support-lead", NOW - 300)
    store.add_alert(NOW - 900, {"bucket_ts": NOW - 900, "text": "t"})
    text = stats.shift_summary(store, NOW)
    assert text == ("Last hour: 5 tickets (1 quarantined, 1 linked as duplicates, 0 shed). 1 volume alert, 0 open incidents. "
                    "1 item waiting for a person. The oldest has waited 5 minutes.")


# ---- the staff API ---------------------------------------------------------------------------------------------------------------
def test_the_incidents_route_is_staff_only_and_lists_the_incident(env, data):
    w = World(env)
    w.burst(10)
    c = secured(env, data)
    assert c.get("/incidents").status_code == 401
    sign_in(c)
    got = c.get("/incidents").json()["incidents"][0]
    assert got["category"] == "card_issues" and got["status"] == "open" and got["members"] == 10 and got["approval_status"] == "pending"
    assert got["holding_reply"] == holding_reply("card_issues")


def test_the_approval_queue_and_stats_describe_the_batch(env, data):
    w = World(env)
    w.burst(10)
    client = TestClient(create_app(*env, directory=data, clock=w.clock))
    item = [a for a in client.get("/approvals").json()["approvals"] if a["kind"] == "send_reply_batch"][0]
    assert item["count"] == 10 and item["category"] == "card_issues" and item["incident_id"] == 1 and item["reply"] == holding_reply("card_issues")
    assert client.get("/stats").json()["summary"].startswith("Last hour:")
    assert client.post(f"/approvals/{item['id']}/approve", json={}).status_code == 200
    assert len(env[0].outbox()) == 10
