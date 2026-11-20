"""Staff live view (spec-live phase 3): inbox, audit feed, stats and approval queue, plus the pages that show them."""
import asyncio
import math
from pathlib import Path

from fastapi.testclient import TestClient

from tests.test_ambient import BASE, Box
from tests.test_portal import NOW, SID, data, env, ticket  # noqa: F401  (fixtures)
from ticketpilot import config
from ticketpilot.ambient import anomaly, offline
from ticketpilot.ambient.events import Event
from ticketpilot.ambient.triage import Triage, Usage, drain
from ticketpilot.ambient.webhook import create_app

UI = Path(__file__).resolve().parents[1] / "ui"


def make_client(env, data, usage=None):
    return TestClient(create_app(*env, directory=data, clock=lambda: NOW, usage=usage))


def work(env):
    with offline.patched():
        asyncio.run(drain(env[0], Triage(env[0], env[1], Box())))


def put(store, i, ts, cat="card_issues", cust="C-6"):
    from datetime import datetime, timezone
    iso = datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    store.insert_event(Event(event_id=f"S-{i}", ts=iso, customer_id=cust, subject="s", body="b", source="sim"), 1, "done", f"n{i}")
    store.annotate(f"S-{i}", {"category": cat, "classified_by": "classifier"})


# ---- inbox, audit, approvals ------------------------------------------------------------------------------------------
def test_inbox_lists_newest_first_with_decisions_and_waiting_approvals(env, data):
    c = make_client(env, data)
    c.post("/portal/tickets", json=ticket())
    c.post("/portal/tickets", json=ticket(submission_id="b" * 32, customer_id="C-6", subject="Savings", description="Something else entirely about my savings account"))
    work(env)
    r = c.get("/events?limit=10").json()
    assert [e["customer_id"] for e in r["events"]] == ["C-6", "C-5"] and r["started_at"] == NOW
    first = r["events"][1]
    from datetime import datetime, timezone
    assert first["ts"] == datetime.fromtimestamp(NOW, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")      # the event's ISO time: the page slices it
    assert first["source"] == "portal" and first["category"] == "card_issues" and first["status"] == "done" and first["quarantined"] is False
    assert first["approvals"][0]["kind"] in ("send_reply", "escalate_to_human")


def test_inbox_limit_is_bounded(env, data):
    c = make_client(env, data)
    assert c.get("/events?limit=0").status_code == 200 and c.get("/events?limit=100000").status_code == 200


def test_audit_feed_tails_then_follows_by_seq(env, data):
    c = make_client(env, data)
    c.post("/portal/tickets", json=ticket())
    work(env)
    everything = c.get("/audit?tail=500").json()["entries"]
    assert [e["seq"] for e in everything] == list(range(len(everything)))
    assert [e["seq"] for e in c.get("/audit?tail=3").json()["entries"]] == [e["seq"] for e in everything[-3:]]
    assert [e["seq"] for e in c.get("/audit?since=2").json()["entries"]] == [e["seq"] for e in everything[3:]]
    assert c.get(f"/audit?since={everything[-1]['seq']}").json()["entries"] == []
    assert len(c.get("/audit?since=-1&limit=2").json()["entries"]) == 2


def test_approval_queue_shows_the_reply_and_when_it_moves_up(env, data, monkeypatch):
    monkeypatch.setenv("TICKETPILOT_APPROVAL_OVERDUE_S", "300")
    c = make_client(env, data)
    c.post("/portal/tickets", json=ticket())
    work(env)
    item = c.get("/approvals").json()["approvals"][0]
    stored = env[0].approval(item["id"])
    assert item["kind"] == "send_reply" and item["customer_id"] == "C-5" and item["reply"] == stored["payload"]["reply"]
    assert item["escalates_at"] == stored["created_ts"] + 300 and item["subject"] == "Card declined"
    env[0].update_approval(item["id"], level=1)
    assert c.get("/approvals").json()["approvals"][0]["escalates_at"] == stored["created_ts"] + 600
    from ticketpilot.ambient.approvals import Approvals
    Approvals(*env).approve(item["id"], "dana")
    assert c.get("/approvals").json()["approvals"] == []


# ---- stats ------------------------------------------------------------------------------------------------------------
def fill(store, quiet=3, burst=25):
    cur = (NOW // anomaly.BUCKET_S) * anomaly.BUCKET_S
    n = 0
    for b in range(-12, 0):
        for _ in range(quiet):
            put(store, n, cur + b * anomaly.BUCKET_S + 5 + n % 100); n += 1
    for k in range(burst):
        put(store, n, cur + 1 + k, cat="card_issues" if k % 5 else "fees_charges"); n += 1
    return cur


def test_stats_volume_matches_the_detectors_own_arithmetic(env, data):
    c = make_client(env, data)
    cur = fill(env[0])
    s = c.get("/stats").json()
    v = s["volume"]
    assert len(v) == 24 and v[-1]["ts"] == cur and v[-1]["current"] is True and v[-1]["count"] == 25 and v[-1]["categories"] == {"card_issues": 20, "fees_charges": 5}
    assert v[-1]["expected"] == 3.0 and math.isclose(v[-1]["threshold"], 3 + 3 * math.sqrt(3), abs_tol=0.01)
    assert v[-2]["count"] == 3 and v[0]["expected"] is None             # no baseline yet at the far left
    counts = [len(b) for b in anomaly.series(env[0].admitted_tickets(), cur - 35 * anomaly.BUCKET_S, cur + anomaly.BUCKET_S)[1]]
    assert [x["count"] for x in v] == counts[12:]
    assert s["detector"]["can_fire"] is True and s["bucket_seconds"] == 300


def test_stats_marks_alert_buckets_and_lists_them(env, data):
    c = make_client(env, data)
    cur = fill(env[0])
    env[0].add_alert(cur, {"bucket_ts": cur, "count": 25, "text": "Ticket volume alert"})
    s = c.get("/stats").json()
    assert s["volume"][-1]["alert"] is True and s["volume"][-2]["alert"] is False and s["alerts"][0]["text"] == "Ticket volume alert"


def test_stats_with_no_history_cannot_fire_and_is_empty(env, data):
    s = make_client(env, data).get("/stats").json()
    assert s["detector"]["can_fire"] is False and all(v["count"] == 0 for v in s["volume"]) and s["queue"]["depth"] == 0 and s["spend"] is None


def test_stats_counts_the_last_hour_by_category_and_the_paths(env, data):
    c = make_client(env, data)
    fill(env[0])
    put(env[0], 900, NOW - 7200, cat="account_access")                    # two hours ago: outside the hour
    env[0].annotate("S-0", {"category": "card_issues", "classified_by": "llm"})
    env[0].annotate("S-1", {"category": "card_issues", "classified_by": "withheld_from_llm", "quarantined": True})
    s = c.get("/stats").json()
    assert "account_access" not in s["categories_last_hour"] and s["categories_last_hour"]["card_issues"] >= 20
    assert s["paths"]["llm"] == 1 and s["paths"]["withheld"] == 1 and s["paths"]["classifier"] >= 30


def test_stats_spend_is_estimated_from_the_workers_counters(env, data):
    usage = Usage(calls={"draft": 2}, prompt={"draft": 1000}, completion={"draft": 200})
    s = make_client(env, data, usage).get("/stats").json()["spend"]
    expect = (1000 * config.TOKEN_PRICE_PER_M[0] + 200 * config.TOKEN_PRICE_PER_M[1]) / 1e6
    assert s["calls"] == {"draft": 2} and math.isclose(s["usd_estimate"], round(expect, 4), abs_tol=1e-4) and "placeholder" in s["note"]


# ---- the pages --------------------------------------------------------------------------------------------------------
def test_the_ops_page_is_served(env, data):
    r = make_client(env, data).get("/ops")
    assert r.status_code == 200 and "TicketPilot Ops" in r.text


def test_no_page_inserts_text_as_html():
    """Ticket text is written by customers: every page must put it in the DOM with textContent, never as markup."""
    for name in ("ops.html", "portal.html", "index.html"):
        text = (UI / name).read_text()
        assert "innerHTML" not in text and "insertAdjacentHTML" not in text and "document.write" not in text, name
