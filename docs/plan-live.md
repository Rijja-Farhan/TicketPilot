# Plan: Live tickets (customer portal, live ops view, deployment)

Source: follow-up to A7. Goal: customers file tickets in real time through a support portal. The ambient agent works them with no prompt, staff can watch it happen and approve replies, and the whole thing runs on a public host.

## Context
A7 has the pipeline: `Intake.admit` (dedupe, rate cap, back-pressure), a durable SQLite queue, a worker, triage, policy tiers, output checks, approvals, an outbox and a hash-chained audit log. What is missing for a live system:

| Gap | Phase |
|---|---|
| A way for customers to file tickets that looks like ticketing, not chat | 1, 2 |
| `serve` drains the queue but never runs the detector or overdue escalation (only `replay` does) | 1 |
| Staff cannot see the agent work in real time | 3 |
| No live traffic besides what one person types | 4 |
| No auth, so it cannot be exposed | 5 |
| Not deployed (Render free tier, one service, state resets accepted) | 6 |
| Incidents and staff alerts are not visible | 7 |
| A second channel to show cross-channel linking (optional) | 8 |

**Why a portal and not WhatsApp:**
- **Real ticketing shape.** Tickets have a subject and a body, matching `Event`, instead of fragmented chat lines.
- **Synthetic data only.** The customer picks a synthetic persona, so there are no real phone numbers and no personal data.
- **No third parties.** No outside accounts and no 24-hour reply window.
- **Replies stay internal.** A delivered reply is a write inside our own system, so no step acts on the outside world. WhatsApp moves to "later" (section 9).

## Status (2026-11-20)
Phases 0 to 7 are built and tested; phase 8 (email) is not built. Where the build differs from this plan, `docs/spec-live.md` and `docs/decisions.md` are the record. In short:
- Phase 3's staff view is a new page, `/ops`, not an extension of `/ui`. The inbox is a snapshot of the newest 50, not an incremental feed.
- Phase 4's generators live in `ticketpilot/ambient/sim.py` (the server imports them); `tools/sim/live_traffic.py` is only the remote control.
- Phase 6 retrieval uses a hash index with BM25, and the classifier model is committed (see phase 6). The Render deploy itself needs the owner's account and has not been done.
- Phase 7: `fraud_security` and `other` incidents alert staff but get no holding reply.

## Order of implementation
Each phase is one branch and one PR under about 400 changed lines, citing `docs/spec-live.md`.

```
0 spec ─> 1 portal intake + live ticks ─> 2 "My tickets" ─> 3 ops live view ─> 4 scenario simulator
       ─> 5 auth ─> 6 Render deploy ─> 7 incidents + staff alerts ─> 8 email channel (optional)
```

The order follows four rules:
1. A customer can file a ticket and see the answer (1, 2) before staff tooling is built (3).
2. Staff can watch before there is load to watch (4).
3. Auth comes before the first public deploy (5, 6).
4. Features that need a running, loaded system come last (7, 8).

## 0. Spec first (`docs/spec-live.md`)
Written before code. Decisions also go in `docs/decisions.md`.
- **Identity:**
  - **Demo login.** The portal lists synthetic customers from `data/customers.jsonl` and the visitor picks one. There is no password, and the spec states this plainly: anyone can file as any synthetic customer. That is acceptable because no real data exists.
  - **Free text is data.** Visitors are told to type made-up issues only. Ticket text is still treated as data, never instructions, so the guard and quarantine apply unchanged.
- **Ticket fields:**
  - subject (required), description (required) and an optional transaction ID chosen from the customer's own transactions.
  - Whether the transaction is carried as a new optional `Event` field or appended to the body as system-provided context. This matters for the "amount must come from the ticket" output check.
- **Customer-facing statuses:**
  - The mapping from internal state to what the customer sees: `received`, `with our team`, `answered`, `linked to NP-xxxxxx`. See `docs/spec-live.md`.
  - Internal detail never reaches the portal: category, priority, quarantine and unapproved drafts. A quarantined ticket shows `with our team`.
- **Live ticks:** in live mode the detector and escalation run on wall-clock time. Live events carry the current time.
  - Replayed events with old timestamps must not enter a live store; the reason is in the risks section.
- **Detector warm-up:** the baseline needs 12 buckets (1 hour) of history. Two choices:
  1. Run background traffic for an hour before a demo.
  2. Re-calibrate with smaller buckets on the calibration stream.
  
  Recommended: option 1, because it changes nothing in the detector and never tunes on `eval.jsonl`.
- **Acceptance criteria per phase** (below).

## 1. Portal intake and live ticks
**New:**
- `ui/portal.html`, served at `GET /portal`. It is a "Northwind Pay Help Centre" page: pick a customer, then "Report a problem".
  - Each transaction in the customer's list has a "Problem with this payment?" button that pre-fills the transaction.
- `ticketpilot/ambient/channels/portal.py`, which builds the `Event`:
  - `event_id = "pt:" + submission id`. The browser generates the submission id, so a double-click or retry is an exact duplicate.
  - `ts` is the current time, and `source = "portal"`.
  - The lengths are validated.

**Routes** (in `webhook.py`, or a `portal.py` router mounted there):
- `GET /portal/customers`: the synthetic personas, as ID and display name only.
- `GET /portal/customers/{id}/transactions`: proxied from the mock API.
- `POST /portal/tickets`: calls `Intake.admit` and returns `{ref, status}` immediately.

**`serve` gets the scheduled ticks:**
- `anomaly.tick` every bucket.
- `Approvals.escalate_overdue` every minute.

`serve` also gets `--host` and `$PORT` support.

**Tests (offline):**
- A submission becomes an `Event` with the right fields.
- A resubmitted submission id is a duplicate.
- Oversized fields are rejected with the error contract.
- An injection filed through the portal is quarantined.
- The ticks fire on schedule with an injected clock: a burst raises an alert and an overdue item escalates.

**Accept:** a ticket filed from a phone browser on the local network is triaged within a few seconds. An injected burst raises an alert without `replay`.

## 2. "My tickets" (customer view)
- `GET /portal/customers/{id}/tickets` returns that customer's tickets with the customer-facing status only (spec 0). The answer is the outbox text, once a reply is approved.
- The page polls every 3 seconds. When a staff member approves a reply, it appears on the customer's screen.
- **This is reply delivery.** `Store.send` already writes the approved reply to the outbox, and the portal reads it. Nothing leaves the system, and the "agent never sends" rule holds unchanged.

**Tests:**
- No internal field is ever in the response, checked against a list of forbidden keys.
- A quarantined ticket shows `with our team`.
- A rejected draft never appears.
- One customer cannot see another's tickets through this route (the ID in the path must match the ticket's customer).

**Accept:** file a ticket on the phone, approve the draft in the staff UI, and see the answer on the phone without a reload.

## 3. Ops live view (staff UI)
`ui/index.html` today only follows events it posted itself. Add:
- **Inbox:** `GET /events?since=SEQ` (recent events with status, category, priority and pending approvals), polled every 2 to 3 seconds.
- **Activity feed:** `GET /audit?since=SEQ`, the audit log as one line per step. It is code facts only (`linked duplicate`, `quarantined: injection`, `shed: backpressure`), never model-written narration.
- **Dashboard:**
  - queue depth and throughput
  - tickets per category per 5-minute bucket, with the detector's expected band and alert markers
  - classifier vs LLM path share
  - running LLM cost (from `cost.py`)
  - approval timers that count down to escalation
- **Polling, not server-sent events.** Polling is enough for a handful of viewers and has no proxy issues.

**Accept:** with phases 1 and 2 running, every step of a portal ticket shows up in the feed in order.

## 4. Scenario simulator
**`tools/sim/live_traffic.py`:**
- Posts portal-shaped tickets, timestamped now, with `source="sim"`, at a seeded Poisson rate (background traffic).
- Ticket text comes from the classifier **train** split and `data/synth/`. It never uses the test split or `data/stream/`.

**Scenarios**, each a small scripted generator:
- **`outage`:** a burst of card-payment tickets from many customers over about 15 minutes.
- **`angry-repeat`:** one customer files 4 times. This exercises near-duplicates and the rate cap.
- **`retry-storm`:** exact duplicate submissions.
- **`injection`:** attacker tickets.
- **`flaky-upstream`:** turns up `MOCKAPI_FAIL_RATE`.

**Control panel** in the staff UI: `POST /sim/{scenario}` starts a scenario as a background task. In phase 5 it goes behind staff auth. Background traffic runs continuously, which also provides the detector's one-hour warm-up.

**Tests:**
- The scenarios are deterministic for a given seed.
- The simulator never reads the test split or the eval stream.
- Sim events are marked `source="sim"` and carried through.

**Accept:** background traffic for an hour, then `outage`, raises an alert visible on the dashboard. `retry-storm` produces only duplicate links.

## 5. Auth (before any public deploy)
- **Staff side.** One reviewer credential (`TICKETPILOT_REVIEWER_USER` and `TICKETPILOT_REVIEWER_PASSWORD`), using a session cookie after a login form. It protects `/ui`, `/events*`, `/audit*`, `/approvals/*` and `/sim/*`. The approver recorded in the audit log comes from the session, not from the request body's `by` field.
- **Customer side** (public, but limited):
  - A per-IP rate limit on `POST /portal/tickets`, on top of `Intake`'s per-customer cap.
  - A honeypot field, with Cloudflare Turnstile as an option if spam appears.
- **LLM spend cap.** A global daily cap on triaged events, reusing `ticketpilot/budget.py`. Past it, tickets queue but wait, so a flood cannot use up the provider quota.
- **`/health`** is public and returns counts only.

**Tests:**
- Every staff route returns 401 without a session.
- Approvals record the session user.
- The per-IP limit returns the error contract.
- The cap holds tickets in the queue.

## 6. Deploy to Render (free tier, one service)
The target is Render's free tier. Free web services have no persistent disk, lose local files on spin-down or redeploy, sleep after 15 minutes without traffic, and get 750 instance-hours a month per workspace. There are no free private services or background workers. The design accepts these limits for a demo deployment.

- **One free web service, `ticketpilot`,** defined in `render.yaml` with `plan: free`.
  - Start command: `python -m ticketpilot.ambient serve --host 0.0.0.0 --port $PORT --inprocess-api`.
  - It serves `/portal`, `/ui` and the API. Health check: `/health`.
- **The mock API runs in the same process.** `--inprocess-api` makes `serve` use `inprocess_toolbox` from `ticketpilot/ambient/replay.py`: the real MCP server over the real mock API, with no subprocess and no port.
  - This removes the need for a private service.
  - Local development can keep the two-process setup.
- **State is ephemeral by design.** `TICKETPILOT_AMBIENT_DIR` points at the local filesystem, so tickets, approvals, the audit log, mock-API notes and the detector's history are lost on spin-down, restart or redeploy.
  - On start the service begins empty.
  - The portal and the staff UI show a "demo state since HH:MM" banner, so a reset is not mistaken for a bug.
  - `verify-audit` is valid for the current run only.
- **Staying awake:**
  - During a demo, simulator traffic keeps the service up.
  - Between demos it may sleep; losing state then is fine.
  - Keeping it up longer needs an external pinger on `/health` every 10 minutes, such as cron-job.org or a scheduled GitHub Action.
  - One always-on service uses about 744 hours in a 31-day month, just inside the 750 free hours. So only this one free service in the workspace may be kept awake around the clock.
- **Build:** `bash tools/render_build.sh`.
  - Installs `requirements-render.txt`: the same packages minus fastembed, pytest and pillow, with the scikit-learn family pinned.
  - Builds the retrieval index with hash embeddings (`python -m ticketpilot.ingest`).
  - Fails the deploy if the classifier does not load, the simulator pool is missing, or the index was not built.
  - **Changed from the first plan:** the build does not run `ml/train.py` (its data comes from gitignored raw downloads), so the trained model is committed. It does not cache the fastembed model either; see Memory.
- **Memory (measured, not assumed):** peak about 454 MB with fastembed, about 206 MB with a hash index, about 203 MB with a hash index and BM25 retrieval, against a free instance of about 512 MB. The service runs the last (`TICKETPILOT_RETRIEVAL_MODE=bm25`). On the A4 grid that retrieves 16/18 at recall@3 with MRR 0.96, against 18/18 and 0.91 for fastembed hybrid; one or two misses of 18 is noise. Recorded in `docs/decisions.md`.
- **Cold start:** waking takes about a minute, plus model load. The portal shows "the service is waking up" instead of a raw error.
- **Env vars**, set in the dashboard and never in the repo:
  - `PYTHON_VERSION=3.12`
  - `LLM_PROVIDER` and its key
  - the reviewer credentials
  - the daily LLM cap
- **Simulator:** it runs from a laptop against the public URL, because there are no free background workers.
- **Demo runbook** (`docs/demo-live.md`):
  - Wake the service and start background traffic at least an hour before a demo, for the detector warm-up.
  - Do not redeploy during that hour.
  - Approve a reply from a phone once, as a smoke test.
- **Upgrade path:** move to paid Starter and add a 1 GB disk mounted at `TICKETPILOT_AMBIENT_DIR`. That is a change to `render.yaml` only, with no code change. The store stays SQLite for this reason; a Postgres port is not planned.

**Accept:**
- A ticket filed from any phone through the public URL is answered after approval.
- After a redeploy, the service comes back healthy and empty, with the banner showing.
- `verify-audit` passes on the running service.
- Measured peak memory is recorded and is under the instance limit.

## 7. Incidents and staff alerts
- **Incident grouping:**
  - When the detector fires, the agent opens an incident with the category, start and the code-built explanation.
  - It attaches that category's tickets as they arrive during the alert.
  - It drafts **one** holding reply for all affected customers, as a new action kind `send_reply_batch` in `policy.py`, in the approval tier and run through the output checks.
  - One approval writes the reply to every affected ticket's outbox, so it shows on each customer's "My tickets".
- **Staff alerts:**
  - An in-app alert banner and incident panel come first.
  - An external notice (a Slack incoming webhook or email to the on-call person) is optional. It is off by default and goes to a fixed staff address only, never to customers.
  - An hourly shift summary is built from store counts by code, not by a model.
- **Docs:** `docs/a7-policy.md` gains the new action kind, and the red-team checks are rerun against it.

**Tests:**
- A burst creates one incident, not one per bucket (cooldown).
- A batch approval refuses if any member reply fails the output checks.
- Unknown batch kinds are still denied.

## 8. Email channel (optional)
- **Pull, not push.** A scheduled tick polls a test Gmail inbox over IMAP every 30 seconds, using an app password in `.env`. It needs no public URL and no DNS, and the poll itself is an ambient trigger.
- **Message shape:**
  - The subject and body map directly to the event.
  - `event_id = "em:" + hash(Message-ID)`.
  - A reply that references an open ticket attaches to it instead of creating a new one.
- **Sender mapping:** tester email addresses map to synthetic customers in a gitignored file. Addresses are masked in the audit log. Unknown senders are unverified: no customer lookup, always sent to a human.
- **Cross-channel linking:** the same customer filing on the portal and by email about the same issue is linked. This is new dedupe logic, built and tested on new fixtures, and it never changes `eval.jsonl` behaviour.
- **Replies by email:** SMTP is outward-facing, so it is off by default and allowlisted to tester addresses only. Otherwise answers appear only in the portal.

## Tests and eval
- Everything stays offline under `LLM_PROVIDER=fake`, with injected clocks for the ticks and saved fixtures for portal and email input.
- After every phase, `evals/run_a7.py --offline` and `evals/redteam_a7.py` must still pass unchanged.
- New behaviour is never tuned on `data/stream/eval.jsonl`, and the stream files are never regenerated.

## Risks
- **Event-time clock vs live time.** A7 uses each event's own timestamp as the clock. Replaying `eval.jsonl` (old timestamps) into a live store would make the detector and dedupe treat it as late data. The simulator therefore generates live-timed events, and file replay stays the offline CLI against its own state directory.
- **The detector needs an hour of history.** It cannot fire until a baseline exists. Start background traffic before a demo (spec 0).
- **Demo login is not security.** The portal is open by design and holds only synthetic data. The per-IP limit, the honeypot and the LLM cap keep it from being abused as a free LLM endpoint.
- **Groq daily token cap.** Simulator traffic spends real tokens on live runs. Keep the background rate low, and rely on the classifier's confident path, which needs no LLM call.
- **Single instance.** SQLite and the in-process worker rule out horizontal scaling. That is acceptable at this scale and was decided in A7.
- **Free-tier resets.** Every spin-down or redeploy wipes state and restarts the detector's one-hour warm-up. This is accepted for a demo deployment and made visible with the "demo state since" banner. The demo runbook avoids redeploys before a demo. Anything that must persist needs the paid upgrade path (phase 6).
- **Free-tier memory.** fastembed, scikit-learn and the app may not fit a free instance. Measure memory before deploying, and fall back to hash embeddings if needed, with the quality cost recorded.
- **Free-hour budget.** Keeping the service awake around the clock uses almost all 750 monthly hours. A second always-on free service in the same workspace would get suspended before the month ends.

## Open questions (needed before phase 1)
1. Phase 8 (email): build it, or stop after phase 7? Not built.

Decided: the Render free tier with one service and ephemeral state (phase 6). The index is built at deploy time (hash embeddings); the classifier is committed. The simulator runs from a laptop.

## 9. Later
- A WhatsApp (Twilio) or Telegram channel through the same adapter interface, with message grouping for chat fragments.
- A helpdesk integration (Zendesk, Freshdesk) as an alternative intake.
- Multiple reviewers and roles.
- Real customer authentication.
- Persistent hosting (paid Render Starter plus a disk, the phase 6 upgrade path).
- Horizontal scaling.
