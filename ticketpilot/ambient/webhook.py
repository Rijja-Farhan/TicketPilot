"""The ambient HTTP app: webhook intake, the customer portal, the staff live view and the approval API.

Public: the portal (`/portal*`, rate limited per IP), `/health` (counts only), and the login page. Everything else is staff only and
needs a signed session cookie (ticketpilot/ambient/auth.py): `POST /events` (the original A7 webhook), `GET /events*`, `/audit`,
`/stats`, `/approvals*`, `/incidents`, `/sim*`, and the pages `/ops` and `/ui`. Without credentials configured the app is open, which `serve`
only allows on localhost. The reviewer recorded on a decision is the signed-in user, never a name the browser sends."""
import time
from urllib.parse import quote

from fastapi import Depends, FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from pydantic import BaseModel, ValidationError

from ticketpilot.ambient import anomaly, auth as auth_mod, incidents as incidents_mod, sim, stats
from ticketpilot.ambient.approvals import ApprovalError, Approvals
from ticketpilot.ambient.cap import DailyCap
from ticketpilot.ambient.channels import portal
from ticketpilot.ambient.events import Event
from ticketpilot.ambient.queue import Intake
from ticketpilot.config import ROOT

UI_FILE = ROOT / "ui" / "index.html"
OPS_FILE = ROOT / "ui" / "ops.html"
LOGIN_FILE = ROOT / "ui" / "login.html"
UI_SHELL = ('<!doctype html><html lang="en"><head><meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover"></head><body>{}</body></html>')
PORTAL_TICKETS_PER_IP, PORTAL_WINDOW_S = 10, 600
LOGIN_FAILURES_PER_IP, LOGIN_WINDOW_S = 5, 600
DEFAULT_PAGE = "/ops"


class Decision(BaseModel):
    reason: str = ""        # the browser may still send `by`; it is ignored (the reviewer is the signed-in user)


class Login(BaseModel):
    user: str = ""
    password: str = ""
    next: str = DEFAULT_PAGE


class NotSignedIn(Exception):
    pass


def _error(status: int, code: str, message: str) -> JSONResponse:
    return JSONResponse(status_code=status, content={"error": {"code": code, "message": message}})


def safe_next(target: str) -> str:
    """Where to go after signing in: a path on this site, never another site (`//evil.example`, `/\\evil`, `https://...`)."""
    ok = target.startswith("/") and not target.startswith("//") and "\\" not in target and "\n" not in target and "\r" not in target
    return target if ok else DEFAULT_PAGE


def event_status(store, audit, event_id: str) -> dict | None:
    """Everything the UI needs about one event: queue status, its audit steps, the annotation and its approval items."""
    row = store.event_row(event_id)
    if row is None:
        return None
    steps = [{k: e.get(k) for k in ("seq", "ts", "step", "decision", "reason", "detail")} for e in audit.read() if e.get("event_id") == event_id]
    return {"event_id": event_id, "status": row["status"], "duplicate_of": row["duplicate_of"], "attempts": row["attempts"],
            "error": row["error"], "customer_id": row["customer_id"], "annotation": store.annotation(event_id),
            "approvals": [a for a in store.approvals() if a["event_id"] == event_id], "steps": steps}


def create_app(store, audit, intake: Intake | None = None, directory: portal.Directory | None = None, clock=time.time,
               usage=None, params: anomaly.Params = anomaly.Params(), simulator: sim.Simulator | None = None,
               auth: auth_mod.Auth | None = None, trust_proxy: bool = False, cap: DailyCap | None = None) -> FastAPI:
    """`usage`: the worker's token counters (a `triage.Usage`) for the spend estimate; None when there is no worker (tests).
    `auth`: None leaves the staff routes open (localhost only). `trust_proxy`: read the caller's address from X-Forwarded-For.
    `cap`: the worker's daily triage cap, shown in /health and /stats."""
    app = FastAPI(title="TicketPilot ambient intake")
    started_at = clock()
    intake = intake or Intake(store, audit)
    approvals = Approvals(store, audit)
    directory = directory or portal.Directory()
    portal_limit = auth_mod.RateLimiter(PORTAL_TICKETS_PER_IP, PORTAL_WINDOW_S, clock)
    login_limit = auth_mod.RateLimiter(LOGIN_FAILURES_PER_IP, LOGIN_WINDOW_S, clock)
    portal.mount(app, store, intake, audit, directory, _error, clock, ip_gate=lambda request: portal_limit.allow(auth_mod.client_ip(request, trust_proxy)))
    simulators: list[sim.Simulator] = [simulator] if simulator else []

    def get_sim() -> sim.Simulator:
        if not simulators:                                  # built on first use: the text pool is only needed once someone starts a scenario
            simulators.append(sim.Simulator(intake, list(directory.customers), clock=clock))
        return simulators[0]

    def user_of(request: Request) -> str | None:
        if auth is None:
            return "local"
        return auth.verify(request.cookies.get(auth_mod.COOKIE, ""))

    def staff(request: Request) -> str:
        user = user_of(request)
        if user is None:
            raise NotSignedIn()
        return user

    def page_guard(request: Request) -> RedirectResponse | None:
        if user_of(request) is not None:
            return None
        return RedirectResponse(f"/login?next={quote(request.url.path)}", status_code=303)

    @app.exception_handler(NotSignedIn)
    async def _not_signed_in(_: Request, __: NotSignedIn):
        return _error(401, "unauthorized", "sign in required")

    # ---- login ----------------------------------------------------------------------------------------------------
    @app.get("/login", response_class=HTMLResponse)
    async def login_page():
        return LOGIN_FILE.read_text() if LOGIN_FILE.exists() else HTMLResponse("ui/login.html not found", status_code=404)

    @app.post("/login")
    async def login(body: Login, request: Request):
        if auth is None:
            return {"ok": True, "user": "local", "next": safe_next(body.next)}
        ip = auth_mod.client_ip(request, trust_proxy)
        if not login_limit.check(ip):
            return _error(429, "rate_limited", "too many failed sign-ins; try again later")
        if not auth.check(body.user, body.password):
            login_limit.hit(ip)                           # only failures count, so a reviewer who signs in correctly is never locked out
            audit.append(None, "login", "refused", tier="auto", actor="staff-auth", reason="bad_credentials")
            return _error(401, "unauthorized", "wrong user or password")
        resp = JSONResponse({"ok": True, "user": body.user, "next": safe_next(body.next)})
        https = request.url.scheme == "https" or (trust_proxy and request.headers.get("x-forwarded-proto") == "https")
        resp.set_cookie(auth_mod.COOKIE, auth.issue(body.user), max_age=int(auth.ttl_s), httponly=True, samesite="lax", secure=https, path="/")
        audit.append(None, "login", "signed_in", tier="auto", actor=body.user)
        return resp

    @app.post("/logout")
    async def logout():
        resp = JSONResponse({"ok": True})
        resp.delete_cookie(auth_mod.COOKIE, path="/")
        return resp

    # ---- intake and the staff read API (all staff only) -------------------------------------------------------------
    @app.post("/events", status_code=202)
    async def post_event(request: Request, _: str = Depends(staff)):
        try:
            raw = await request.json()
            event = Event.model_validate(raw)
        except (ValidationError, ValueError) as e:
            audit.append(None, "validate", "rejected", tier="auto", actor="webhook", reason="invalid_event", detail_text=str(e)[:200])
            return _error(422, "invalid_event", "event failed validation")
        event = event.model_copy(update={"source": "webhook"})
        return intake.admit(event)

    @app.get("/events")
    async def list_events(limit: int = 50, _: str = Depends(staff)):
        return {"started_at": started_at, "events": stats.inbox(store, max(1, min(limit, 200)))}

    @app.get("/audit")
    async def list_audit(since: int | None = None, tail: int = 80, limit: int = 200, _: str = Depends(staff)):
        """The audit log for the activity feed: `since=SEQ` for what is new, else the last `tail` entries."""
        rows = audit.since(since, max(1, min(limit, 500))) if since is not None else audit.tail(max(1, min(tail, 500)))
        return {"started_at": started_at, "entries": rows}

    @app.get("/stats")
    async def get_stats(user: str = Depends(staff)):
        return stats.build(store, now=clock(), started_at=started_at, params=params, usage=usage,
                           extra={"user": user, "cap": cap.status() if cap else None})

    @app.get("/approvals")
    async def list_approvals(_: str = Depends(staff)):
        return {"started_at": started_at, "approvals": stats.pending_approvals(store, clock())}

    @app.get("/incidents")
    async def list_incidents(_: str = Depends(staff)):
        return {"started_at": started_at, "incidents": incidents_mod.describe(store)}

    @app.get("/events/{event_id}")
    async def get_event(event_id: str, _: str = Depends(staff)):
        status = event_status(store, audit, event_id)
        return status if status is not None else _error(404, "not_found", f"no event {event_id}")

    @app.post("/approvals/{approval_id}/{action}")
    async def decide(approval_id: int, action: str, decision: Decision, user: str = Depends(staff)):
        try:
            if action == "approve":
                return approvals.approve(approval_id, user)
            if action == "reject":
                return approvals.reject(approval_id, user, decision.reason)
        except ApprovalError as e:
            return _error(409, "refused", str(e))
        return _error(404, "not_found", f"unknown action {action}")

    @app.get("/health")
    async def health():
        """Public, counts only."""
        return {"queue_depth": store.depth(), "pending_approvals": len(store.approvals("pending")), "alerts": len(store.alerts()),
                "paused": bool(cap and cap.paused)}

    # ---- simulator (staff only) ---------------------------------------------------------------------------------------
    @app.get("/sim")
    async def sim_status(_: str = Depends(staff)):
        return {"scenarios": list(sim.SCENARIOS), "runs": get_sim().status() if simulators else []}

    @app.post("/sim/stop")
    async def sim_stop(_: str = Depends(staff)):
        return {"stopped": simulators[0].stop() if simulators else 0}

    @app.post("/sim/{scenario}", status_code=202)
    async def sim_start(scenario: str, speed: float = 1.0, _: str = Depends(staff)):
        """Start a traffic scenario. `speed` compresses the gaps (10 = ten times faster) so a demo need not wait 15 minutes."""
        try:
            run = get_sim().start(scenario, speed)
        except sim.SimError as e:
            status, code = (503, "sim_unavailable") if "missing" in str(e) else (409, "already_running") if "already running" in str(e) else (422, "invalid_scenario")
            return _error(status, code, str(e))
        return {"run": run, "scenario": scenario, "speed": speed}

    # ---- pages (staff only: signed-out visitors are sent to /login) ---------------------------------------------------
    @app.get("/ops", response_class=HTMLResponse)
    async def ops(request: Request):
        if (redirect := page_guard(request)):
            return redirect
        return OPS_FILE.read_text() if OPS_FILE.exists() else HTMLResponse("ui/ops.html not found", status_code=404)

    @app.get("/ui", response_class=HTMLResponse)
    async def ui(request: Request):
        if (redirect := page_guard(request)):
            return redirect
        if not UI_FILE.exists():
            return HTMLResponse("ui/index.html not found", status_code=404)
        head, tail = UI_SHELL.split("{}")          # not str.format: the page is full of braces
        return head + UI_FILE.read_text() + tail

    return app
