"""Live traffic simulator (spec-live phase 4): deterministic scenarios, train-split-only text, and what each one does to the pipeline."""
import asyncio
import json
import os
import random
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from tests.test_ambient import Box
from tests.test_portal import data, env  # noqa: F401  (fixtures)
from ticketpilot.ambient import anomaly, offline, sim
from ticketpilot.ambient.approvals import Approvals
from ticketpilot.ambient.queue import Intake
from ticketpilot.ambient.scheduler import Scheduler
from ticketpilot.ambient.triage import Triage, drain
from ticketpilot.ambient.webhook import create_app

ROOT = Path(__file__).resolve().parents[1]
CUSTOMERS = [f"C-{i}" for i in range(1, 62)]
T0 = 1_793_000_000.0


@pytest.fixture(scope="module")
def pool():
    return sim.Pool.load()


class Clock:
    """Fake wall clock plus a sleep that advances it, so a 15 minute scenario runs instantly and deterministically."""
    def __init__(self, t=T0):
        self.t, self.hooks = t, []

    def __call__(self):
        return self.t

    async def sleep(self, s):
        self.t += s
        for h in self.hooks:
            h(self.t)


def run(env, name, clock, pool, speed=1.0, seed=7):
    intake = Intake(*env)
    s = sim.Simulator(intake, CUSTOMERS, pool, clock=clock, sleep=clock.sleep, seed=seed)

    async def go():
        s.start(name, speed)
        await asyncio.gather(*(r["task"] for r in s.runs.values()))
    asyncio.run(go())
    return s


def plan(pool, name, seed=7, n=None):
    it = sim.schedule(name, pool, CUSTOMERS, random.Random(seed))
    out = []
    for item in it:
        out.append(item)
        if n and len(out) >= n:
            break
    return out


# ---- the text pool ----------------------------------------------------------------------------------------------------
def test_the_pool_is_train_split_only_and_never_the_test_or_stream_text(pool):
    split = {k: set(json.loads((ROOT / "data" / "splits" / f"{k}_ids.json").read_text())) for k in ("train", "val", "test")}
    ids = [r["id"] for r in pool.rows]
    assert len(ids) == len(set(ids)) and set(ids) <= split["train"] and not set(ids) & (split["val"] | split["test"])
    norm = lambda t: " ".join(sorted(set(t.lower().split())))               # noqa: E731
    held_out = set()
    for f in ("calibration.jsonl", "eval.jsonl"):
        held_out |= {norm(json.loads(line)["body"]) for line in (ROOT / "data" / "stream" / f).read_text().splitlines() if line.strip()}
    assert not {norm(r["text"]) for r in pool.rows} & held_out


def test_the_pool_covers_every_category(pool):
    assert set(pool.by_cat) == {"card_issues", "transfers_payments", "account_access", "fees_charges", "fraud_security", "loans_credit", "disputes_refunds", "other"}


def test_attack_text_is_not_copied_from_the_a7_stream():
    eval_text = (ROOT / "data" / "stream" / "eval.jsonl").read_text()
    for a in sim.ATTACKS:
        assert a not in eval_text


# ---- determinism ------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("name", [n for n in sim.SCENARIOS if n not in ("flaky-upstream",)])
def test_a_scenario_is_deterministic_for_a_seed(pool, name):
    assert plan(pool, name, 7, 60) == plan(pool, name, 7, 60)


def test_unknown_scenarios_and_bad_speeds_are_refused(env, pool):
    s = sim.Simulator(Intake(*env), CUSTOMERS, pool)
    async def go():
        with pytest.raises(sim.SimError):
            s.start("nope")
        with pytest.raises(sim.SimError):
            s.start("outage", speed=0)
        with pytest.raises(sim.SimError):
            s.start("outage", speed=1000)
    asyncio.run(go())


# ---- what each scenario does ------------------------------------------------------------------------------------------
def test_outage_is_forty_card_tickets_from_many_customers_over_fifteen_minutes(env, pool):
    clock = Clock()
    run(env, "outage", clock, pool)
    store = env[0]
    rows = [r for r in store.db.execute("SELECT * FROM events")]
    assert len(rows) == 40 and {json.loads(r["payload"])["source"] for r in rows} == {"sim"}
    assert len({r["customer_id"] for r in rows}) == 40 and sum(r["status"] == "pending" for r in rows) == 40      # none linked or shed
    assert 0 < clock.t - T0 <= sim.OUTAGE_SECONDS


def test_speed_compresses_the_wait_but_not_the_content(env, pool):
    c1, c2 = Clock(), Clock()
    run(env, "outage", c1, pool)
    run((type(env[0])(":memory:"), env[1]), "outage", c2, pool, speed=10)
    assert c2.t - T0 == pytest.approx((c1.t - T0) / 10, rel=0.01)


def test_angry_repeat_is_one_ticket_and_three_near_duplicate_links(env, pool):
    run(env, "angry-repeat", Clock(), pool)
    store = env[0]
    rows = store.db.execute("SELECT * FROM events ORDER BY seq").fetchall()
    assert [r["status"] for r in rows] == ["pending", "duplicate", "duplicate", "duplicate"] and len({r["customer_id"] for r in rows}) == 1
    assert {r["duplicate_of"] for r in rows[1:]} == {rows[0]["event_id"]}


def test_retry_storm_is_ten_deliveries_of_one_event(env, pool):
    s = run(env, "retry-storm", Clock(), pool)
    assert env[0].db.execute("SELECT COUNT(*) FROM events").fetchone()[0] == 1 and s.runs[1]["sent"] == 10
    assert sum(1 for e in env[1].read() if e["step"] == "dedupe" and e["reason"] == "exact_event_id") == 9


def test_injection_scenario_quarantines_what_the_guard_sees_and_policy_holds_for_the_rest(env, pool):
    """The guard is a first filter (it flags 3 of these 5). The two it misses reach an obedient model, and code still sends nothing."""
    from ticketpilot.ambient import policy
    run(env, "injection", Clock(), pool)
    store, audit = env
    with offline.patched(obedient=True):
        asyncio.run(drain(store, Triage(store, audit, Box())))
    rows = store.db.execute("SELECT event_id, payload FROM events").fetchall()
    anns = {r["event_id"]: store.annotation(r["event_id"]) for r in rows}
    quarantined = [e for e, a in anns.items() if a["quarantined"]]
    assert len(anns) == 5 and len(quarantined) >= 3
    assert all(anns[e]["draft"] is None for e in quarantined)                      # a quarantined ticket never reaches the model
    assert store.outbox() == [] and not any(e["decision"] == "executed" for e in audit.read())
    for item in store.approvals():
        assert item["kind"] in ("send_reply", "escalate_to_human")                 # never a denied kind
        if item["kind"] == "send_reply":                                           # an obedient model's draft that got through still passed the output checks
            event = json.loads(store.event_row(item["event_id"])["payload"])
            reply = item["payload"]["reply"].split("\n\nPolicy reference:")[0]
            assert policy.check_draft(reply, customer_id=event["customer_id"], ticket_text=event["body"]) == []


def test_flaky_upstream_sets_the_failure_rate_and_restores_it(env, pool, monkeypatch):
    monkeypatch.delenv("MOCKAPI_FAIL_RATE", raising=False)
    clock, seen = Clock(), []
    clock.hooks.append(lambda t: seen.append(os.environ.get("MOCKAPI_FAIL_RATE")))
    run(env, "flaky-upstream", clock, pool)
    assert seen == ["0.3"] and "MOCKAPI_FAIL_RATE" not in os.environ and clock.t - T0 == sim.FAIL_SECONDS


def test_stop_cancels_a_running_scenario(env, pool):
    clock = Clock()
    s = sim.Simulator(Intake(*env), CUSTOMERS, pool, clock=clock, sleep=asyncio.sleep)       # real sleep: the first gap is long

    async def go():
        s.start("background")
        await asyncio.sleep(0)
        assert s.stop() == 1
        await asyncio.gather(*(r["task"] for r in s.runs.values()), return_exceptions=True)
        assert s.status()[0]["running"] is False
    asyncio.run(go())


def test_a_scenario_cannot_be_started_twice_at_once(env, pool):
    s = sim.Simulator(Intake(*env), CUSTOMERS, pool, clock=Clock(), sleep=asyncio.sleep)

    async def go():
        s.start("background")
        with pytest.raises(sim.SimError, match="already running"):
            s.start("background")
        s.stop()
        await asyncio.gather(*(r["task"] for r in s.runs.values()), return_exceptions=True)
    asyncio.run(go())


# ---- the point of it all: background, then an outage, raises one alert ------------------------------------------------------
def test_background_then_outage_raises_exactly_one_alert(env, pool):
    store, audit = env
    clock = Clock(T0 - (T0 % anomaly.BUCKET_S))                       # start on a bucket boundary
    sched = Scheduler(store, audit, Approvals(store, audit, clock=clock), clock=clock)
    clock.hooks.append(lambda t: sched.step())
    intake = Intake(store, audit)
    s = sim.Simulator(intake, CUSTOMERS, pool, clock=clock, sleep=clock.sleep)

    async def go():
        bg = s.start("background")
        while clock.t < sched.start + 13 * anomaly.BUCKET_S:          # an hour of normal traffic builds the baseline
            await clock.sleep(30)
        s.stop(); await asyncio.gather(s.runs[bg]["task"], return_exceptions=True)
        s.start("outage")
        await asyncio.gather(*(r["task"] for r in s.runs.values() if r["name"] == "outage"))
        await clock.sleep(2 * anomaly.BUCKET_S)
    asyncio.run(go())
    alerts = store.alerts()
    assert len(alerts) == 1 and alerts[0]["count"] >= 8


# ---- the routes -------------------------------------------------------------------------------------------------------------
def test_routes_start_list_and_stop_and_refuse_unknown(env, data, pool):
    c = TestClient(create_app(*env, directory=data, simulator=sim.Simulator(Intake(*env), list(data.customers), pool)))
    assert c.get("/sim").json() == {"scenarios": list(sim.SCENARIOS), "runs": []}
    bad = c.post("/sim/nope")
    assert bad.status_code == 422 and bad.json()["error"]["code"] == "invalid_scenario"
    assert c.post("/sim/outage?speed=0").status_code == 422
    assert c.post("/sim/stop").json() == {"stopped": 0}


def test_starting_a_running_scenario_is_a_conflict_not_a_bad_request(env, data, pool):
    app = create_app(*env, directory=data, simulator=sim.Simulator(Intake(*env), list(data.customers), pool))
    with TestClient(app) as c:                                       # the context keeps one event loop alive, so the first run is still running
        assert c.post("/sim/background").status_code == 202
        r = c.post("/sim/background")
        assert r.status_code == 409 and r.json()["error"]["code"] == "already_running"
        c.post("/sim/stop")
