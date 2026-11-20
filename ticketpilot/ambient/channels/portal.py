"""Customer portal intake (spec-live 'Portal ticket'): a visitor picks a synthetic customer and files a ticket on a form.

The server, not the browser, decides the event id, the time and the transaction details. Every submission gets the same
`received` answer, so a visitor never learns how intake handled it (duplicate, shed, honeypot). No password: the customers are
synthetic and the page says so (spec-live 'Identity')."""
import json
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Annotated

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, Field, StringConstraints, ValidationError

from ticketpilot.ambient import customer_view
from ticketpilot.ambient.events import MAX_BODY, MAX_SUBJECT, Event
from ticketpilot.config import CUSTOMERS_PATH, ROOT, TRANSACTIONS_PATH

PORTAL_PAGE = ROOT / "ui" / "portal.html"
SYMBOLS = {"USD": "$", "GBP": "£", "EUR": "€"}
TXN_LIMIT = 10
Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]


class PortalTicket(BaseModel):
    submission_id: str = Field(pattern=r"^[0-9a-f]{32}$")
    customer_id: str = Field(pattern=r"^C-\d{1,6}$")
    subject: Text = Field(max_length=MAX_SUBJECT)
    description: Text = Field(max_length=MAX_BODY)
    txn_id: str | None = Field(default=None, pattern=r"^X-\d{1,8}$")
    website: str = ""                      # honeypot: hidden from people, bots fill it


class PortalError(Exception):
    def __init__(self, status: int, code: str, message: str):
        super().__init__(message)
        self.status, self.code, self.message = status, code, message


def _read(path: Path) -> list[dict]:
    with Path(path).open() as f:
        return [json.loads(line) for line in f if line.strip()]


class Directory:
    """The synthetic customers and their transactions, read from the same files the mock API serves."""

    def __init__(self, customers_path: Path = CUSTOMERS_PATH, transactions_path: Path = TRANSACTIONS_PATH):
        self.customers = {c["customer_id"]: c for c in _read(customers_path)}
        self.transactions: dict[str, list[dict]] = {}
        for t in _read(transactions_path):
            self.transactions.setdefault(t["customer_id"], []).append(t)
        for rows in self.transactions.values():
            rows.sort(key=lambda t: t["date"], reverse=True)

    def personas(self) -> list[dict]:
        return [{"customer_id": c["customer_id"], "name": c["name"]} for c in self.customers.values()]   # id and name only

    def recent(self, customer_id: str) -> list[dict]:
        keys = ("txn_id", "amount", "currency", "merchant", "date", "status")
        return [{k: t[k] for k in keys} for t in self.transactions.get(customer_id, [])[:TXN_LIMIT]]

    def transaction(self, customer_id: str, txn_id: str) -> dict | None:
        return next((t for t in self.transactions.get(customer_id, []) if t["txn_id"] == txn_id), None)


def context_line(t: dict) -> str:
    """Written by the server from the record. The amount appears with its symbol and as `<amount> <CODE>`, so the A7
    `amount_not_in_ticket` check accepts either way a draft quotes it."""
    amount, code = f"{t['amount']:.2f}", t["currency"]
    sym = SYMBOLS.get(code)
    shown = f"{sym}{amount} ({amount} {code})" if sym else f"{amount} {code}"
    return f"\n\n[Transaction {t['txn_id']}: {shown} at {t['merchant']} on {t['date']}, status {t['status']}]"


def ref_for(submission_id: str) -> str:
    return "NP-" + submission_id[:6].upper()


def build_event(raw: object, directory: Directory, now: float) -> tuple[PortalTicket, Event]:
    try:
        ticket = PortalTicket.model_validate(raw)
    except ValidationError as e:
        first = e.errors()[0]                                   # field and reason only; never echo what was typed
        raise PortalError(422, "invalid_ticket", f"{'.'.join(str(p) for p in first['loc']) or 'body'}: {first['msg']}") from None
    if ticket.customer_id not in directory.customers:
        raise PortalError(404, "not_found", "unknown customer")
    body = ticket.description
    if ticket.txn_id:
        txn = directory.transaction(ticket.customer_id, ticket.txn_id)
        if txn is None:
            raise PortalError(422, "invalid_ticket", "txn_id: not one of this customer's transactions")
        body += context_line(txn)
    if len(body) > MAX_BODY:
        raise PortalError(422, "invalid_ticket", f"description: too long once the transaction details are added (max {MAX_BODY})")
    ts = datetime.fromtimestamp(now, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    return ticket, Event(event_id="pt:" + ticket.submission_id, ts=ts, customer_id=ticket.customer_id, subject=ticket.subject,
                         body=body, source="portal")


def mount(app: FastAPI, store, intake, audit, directory: Directory, error, clock=time.time, ip_gate=None) -> None:
    """Add the portal routes to `app`. `error(status, code, message)` builds the app's error-contract response.
    `ip_gate(request)` says whether this caller may file another ticket (a per-IP limit); None means no limit."""

    @app.get("/portal", response_class=HTMLResponse)
    async def page():
        if not PORTAL_PAGE.exists():
            return HTMLResponse("ui/portal.html not found", status_code=404)
        return PORTAL_PAGE.read_text()

    @app.get("/portal/customers")
    async def customers():
        return {"customers": directory.personas()}

    @app.get("/portal/customers/{customer_id}/transactions")
    async def transactions(customer_id: str):
        if customer_id not in directory.customers:
            return error(404, "not_found", "unknown customer")
        return {"customer_id": customer_id, "transactions": directory.recent(customer_id)}

    @app.get("/portal/customers/{customer_id}/tickets")
    async def my_tickets(customer_id: str):
        if customer_id not in directory.customers:
            return error(404, "not_found", "unknown customer")
        return {"customer_id": customer_id, "tickets": customer_view.tickets_for(store, customer_id)}

    @app.post("/portal/tickets", status_code=202)
    async def file_ticket(request: Request):
        if ip_gate is not None and not ip_gate(request):
            return error(429, "rate_limited", "too many tickets from this connection; please wait a few minutes")
        try:
            raw = await request.json()
        except ValueError:
            return error(422, "invalid_ticket", "body: not valid JSON")
        try:
            ticket, event = build_event(raw, directory, clock())
        except PortalError as e:
            audit.append(None, "validate", "rejected", tier="auto", actor="portal", reason=e.code, detail_text=e.message[:200])
            return error(e.status, e.code, e.message)
        if ticket.website.strip():                              # a bot filled the hidden field: look successful, admit nothing
            audit.append(event.event_id, "validate", "rejected", tier="auto", actor="portal", reason="honeypot")
        else:
            intake.admit(event)
        return {"ref": ref_for(ticket.submission_id), "status": "received"}
