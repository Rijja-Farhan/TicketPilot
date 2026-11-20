"""Staff auth, rate limits and the daily cap (spec-live phase 5)."""
import asyncio

import pytest
from fastapi.testclient import TestClient

from tests.test_ambient import BASE, Box, ev
from tests.test_portal import NOW, SID, data, env, ticket  # noqa: F401  (fixtures)
from ticketpilot.ambient import auth as A
from ticketpilot.ambient import offline
from ticketpilot.ambient.__main__ import bind_error
from ticketpilot.ambient.cap import DAY_S, DailyCap, cap_from_env
from ticketpilot.ambient.queue import Intake
from ticketpilot.ambient.triage import Triage, drain
from ticketpilot.ambient.webhook import create_app, safe_next

SECRET = "s" * 32


class Clock:
    def __init__(self, t=NOW):
        self.t = t

    def __call__(self):
        return self.t


def secured(env, data, clock=None, **kw):
    a = A.Auth("dana", "correct horse", SECRET, clock=clock or (lambda: NOW))
    app = create_app(*env, directory=data, clock=clock or (lambda: NOW), auth=a, **kw)
    return TestClient(app, follow_redirects=False)


def sign_in(c, password="correct horse", user="dana"):
    return c.post("/login", json={"user": user, "password": password})


# ---- tokens -------------------------------------------------------------------------------------------------------------
def test_a_token_round_trips_and_names_its_user():
    a = A.Auth("dana", "pw", SECRET)
    assert a.verify(a.issue("dana")) == "dana"


def test_a_tampered_token_is_refused():
    a = A.Auth("dana", "pw", SECRET)
    body, sig = a.issue("dana").split(".")
    assert a.verify(f"{body}.{'0' * len(sig)}") is None and a.verify(body + "x." + sig) is None and a.verify("") is None and a.verify("garbage") is None


def test_a_token_signed_with_another_secret_or_for_another_user_is_refused():
    mine, other = A.Auth("dana", "pw", SECRET), A.Auth("dana", "pw", "t" * 32)
    assert mine.verify(other.issue("dana")) is None
    assert mine.verify(A.Auth("mallory", "pw", SECRET).issue("mallory")) is None      # signed correctly, but not the configured reviewer


def test_a_token_expires():
    clock = Clock(1000.0)
    a = A.Auth("dana", "pw", SECRET, ttl_s=60, clock=clock)
    token = a.issue("dana")
    clock.t += 59
    assert a.verify(token) == "dana"
    clock.t += 2
    assert a.verify(token) is None


def test_credentials_are_checked_as_a_pair():
    a = A.Auth("dana", "pw", SECRET)
    assert a.check("dana", "pw") and not a.check("dana", "wrong") and not a.check("mallory", "pw") and not a.check("", "")


# ---- configuration ------------------------------------------------------------------------------------------------------
def test_no_credentials_means_open_and_a_full_set_means_auth():
    assert A.from_env({}) is None
    assert isinstance(A.from_env({A.ENV_USER: "dana", A.ENV_PASSWORD: "pw", A.ENV_SECRET: SECRET}), A.Auth)


@pytest.mark.parametrize("env_", [{A.ENV_USER: "dana"}, {A.ENV_PASSWORD: "pw"}, {A.ENV_SECRET: SECRET}, {A.ENV_USER: "dana", A.ENV_PASSWORD: "pw"}])
def test_a_half_configured_setup_is_an_error_never_open(env_):
    with pytest.raises(A.ConfigError):
        A.from_env(env_)


def test_a_short_secret_is_refused():
    with pytest.raises(A.ConfigError, match="at least"):
        A.from_env({A.ENV_USER: "dana", A.ENV_PASSWORD: "pw", A.ENV_SECRET: "short"})


def test_serve_needs_credentials_for_any_non_local_host():
    assert bind_error("0.0.0.0", auth_enabled=True) is None and bind_error("127.0.0.1") is None
    assert "without staff credentials" in bind_error("0.0.0.0")


# ---- routes -------------------------------------------------------------------------------------------------------------
STAFF_API = [("GET", "/events"), ("GET", "/events/pt:x"), ("GET", "/audit"), ("GET", "/stats"), ("GET", "/approvals"), ("GET", "/sim"),
             ("POST", "/events"), ("POST", "/approvals/1/approve"), ("POST", "/approvals/1/reject"), ("POST", "/sim/outage"), ("POST", "/sim/stop")]


@pytest.mark.parametrize("method,path", STAFF_API)
def test_every_staff_route_is_401_with_the_error_contract_without_a_session(env, data, method, path):
    r = secured(env, data).request(method, path, json={})
    assert r.status_code == 401 and r.json() == {"error": {"code": "unauthorized", "message": "sign in required"}}


@pytest.mark.parametrize("path", ["/ops", "/ui"])
def test_staff_pages_send_a_signed_out_visitor_to_the_login_page(env, data, path):
    r = secured(env, data).get(path)
    assert r.status_code == 303 and r.headers["location"] == f"/login?next={path}"


@pytest.mark.parametrize("method,path", [("GET", "/portal"), ("GET", "/portal/customers"), ("GET", "/portal/customers/C-5/transactions"),
                                         ("GET", "/portal/customers/C-5/tickets"), ("GET", "/health"), ("GET", "/login")])
def test_public_routes_need_no_session(env, data, method, path):
    assert secured(env, data).request(method, path).status_code == 200


def test_health_is_counts_only(env, data):
    assert set(secured(env, data).get("/health").json()) == {"queue_depth", "pending_approvals", "alerts", "paused"}


def test_a_wrong_password_is_refused_and_audited_without_the_password(env, data):
    r = sign_in(secured(env, data), password="guess-1")
    assert r.status_code == 401 and "set-cookie" not in r.headers
    assert any(e["step"] == "login" and e["decision"] == "refused" for e in env[1].read()) and "guess-1" not in str(env[1].read())


def test_signing_in_sets_a_locked_down_cookie_that_opens_the_staff_routes(env, data):
    c = secured(env, data)
    r = sign_in(c)
    cookie = r.headers["set-cookie"].lower()
    assert r.status_code == 200 and r.json() == {"ok": True, "user": "dana", "next": "/ops"}
    assert "httponly" in cookie and "samesite=lax" in cookie and "path=/" in cookie and "secure" not in cookie    # plain http in the test
    assert c.get("/stats").status_code == 200 and c.get("/ops").status_code == 200


def test_the_cookie_is_secure_behind_an_https_proxy(env, data):
    c = secured(env, data, trust_proxy=True)
    r = c.post("/login", json={"user": "dana", "password": "correct horse"}, headers={"x-forwarded-proto": "https"})
    assert "secure" in r.headers["set-cookie"].lower()


def test_logout_ends_the_session(env, data):
    c = secured(env, data)
    sign_in(c)
    assert c.post("/logout").status_code == 200
    assert c.get("/stats").status_code == 401


def test_failed_sign_ins_are_limited_per_address_but_a_correct_one_still_works_before_the_limit(env, data):
    c = secured(env, data)
    for _ in range(5):
        assert sign_in(c, password="nope").status_code == 401
    assert sign_in(c, password="nope").status_code == 429 and sign_in(c).status_code == 429       # locked out, even with the right password


def test_successful_sign_ins_do_not_count_toward_the_limit(env, data):
    c = secured(env, data)
    for _ in range(8):
        assert sign_in(c).status_code == 200


@pytest.mark.parametrize("target,expected", [("/ui", "/ui"), ("/ops", "/ops"), ("//evil.example", "/ops"), ("https://evil.example", "/ops"),
                                             ("/\\evil.example", "/ops"), ("evil", "/ops"), ("", "/ops"), ("/a\nb", "/ops")])
def test_next_only_ever_points_at_this_site(target, expected):
    assert safe_next(target) == expected


# ---- who approved ---------------------------------------------------------------------------------------------------------
def test_the_approver_is_the_signed_in_user_not_what_the_browser_sends(env, data):
    c = secured(env, data)
    c.post("/portal/tickets", json=ticket())
    with offline.patched():
        asyncio.run(drain(env[0], Triage(env[0], env[1], Box())))
    aid = env[0].approvals("pending")[0]["id"]
    sign_in(c)
    r = c.post(f"/approvals/{aid}/approve", json={"by": "mallory"})
    assert r.status_code == 200 and r.json()["decided_by"] == "dana"
    assert [e["actor"] for e in env[1].read() if e["step"] == "approve"] == ["dana"]


# ---- per-address limit on the public portal -------------------------------------------------------------------------------
def test_the_portal_limits_tickets_per_address_but_not_other_addresses(env, data):
    c = secured(env, data, trust_proxy=True)
    codes = [c.post("/portal/tickets", json=ticket(submission_id=f"{i:032x}"), headers={"x-forwarded-for": "9.9.9.9"}).status_code for i in range(11)]
    assert codes[:10] == [202] * 10 and codes[10] == 429
    r = c.post("/portal/tickets", json=ticket(submission_id="f" * 32), headers={"x-forwarded-for": "8.8.8.8"})
    assert r.status_code == 202
    over = c.post("/portal/tickets", json=ticket(submission_id="e" * 32), headers={"x-forwarded-for": "9.9.9.9"})
    assert over.json()["error"]["code"] == "rate_limited"


def test_forwarded_addresses_are_ignored_unless_the_proxy_is_trusted(env, data):
    c = secured(env, data)                                                    # trust_proxy off: the header cannot pick an address
    codes = [c.post("/portal/tickets", json=ticket(submission_id=f"{i:032x}"), headers={"x-forwarded-for": f"7.7.7.{i}"}).status_code for i in range(11)]
    assert codes[10] == 429


def test_the_limiter_forgets_old_hits():
    clock = Clock(0.0)
    lim = A.RateLimiter(2, 60, clock)
    assert lim.allow("a") and lim.allow("a") and not lim.allow("a") and lim.allow("b")
    clock.t = 61
    assert lim.allow("a")


# ---- the daily cap ---------------------------------------------------------------------------------------------------------
TEXTS = ["My card was declined at the shop yesterday evening", "I cannot log in to the mobile app after the update",
         "A transfer to my landlord is still pending after three days", "There is an unexpected monthly fee on my statement",
         "I want to ask about the interest rate on my personal loan"]


def queue_five(env):
    intake = Intake(*env)
    for i, t in enumerate(TEXTS):
        intake.admit(ev(f"E-{i}", f"C-{i + 1}", t, i))


def test_the_worker_stops_at_the_cap_leaves_events_pending_and_logs_once(env):
    clock = Clock(BASE)
    store, audit = env
    queue_five(env)
    cap = DailyCap(store, audit, cap=2, clock=clock)
    with offline.patched():
        assert asyncio.run(drain(store, Triage(store, audit, Box()), wall=clock, gate=cap.allow)) == 2
        assert asyncio.run(drain(store, Triage(store, audit, Box()), wall=clock, gate=cap.allow)) == 0
    assert store.count("pending") == 3 and store.count("done") == 2 and cap.paused
    assert [e["decision"] for e in audit.read() if e["step"] == "budget"] == ["paused"]        # once, not every second
    assert cap.status() == {"cap": 2, "used": 2, "paused": True}


def test_the_cap_resets_at_utc_midnight(env):
    clock = Clock(BASE)
    store, audit = env
    queue_five(env)
    cap = DailyCap(store, audit, cap=2, clock=clock)
    with offline.patched():
        asyncio.run(drain(store, Triage(store, audit, Box()), wall=clock, gate=cap.allow))
        clock.t += DAY_S
        assert not cap.paused
        assert asyncio.run(drain(store, Triage(store, audit, Box()), wall=clock, gate=cap.allow)) == 2
    assert store.count("pending") == 1 and len([e for e in audit.read() if e["step"] == "budget"]) == 2   # one entry per day it was hit


def test_a_zero_cap_means_unlimited(env):
    store, audit = env
    queue_five(env)
    cap = DailyCap(store, audit, cap=0)
    with offline.patched():
        assert asyncio.run(drain(store, Triage(store, audit, Box()), gate=cap.allow)) == 5
    assert not cap.paused


def test_health_and_stats_report_the_pause(env, data):
    store, audit = env
    queue_five(env)
    cap = DailyCap(store, audit, cap=1)
    with offline.patched():
        asyncio.run(drain(store, Triage(store, audit, Box()), gate=cap.allow))
    c = secured(env, data, cap=cap)
    assert c.get("/health").json()["paused"] is True
    sign_in(c)
    s = c.get("/stats").json()
    assert s["cap"] == {"cap": 1, "used": 1, "paused": True} and s["user"] == "dana"


def test_the_cap_setting_is_read_strictly():
    assert cap_from_env({}) == 300 and cap_from_env({"TICKETPILOT_DAILY_TRIAGE_CAP": "50"}) == 50 and cap_from_env({"TICKETPILOT_DAILY_TRIAGE_CAP": "0"}) == 0
    with pytest.raises(ValueError, match="whole number"):
        cap_from_env({"TICKETPILOT_DAILY_TRIAGE_CAP": "lots"})
