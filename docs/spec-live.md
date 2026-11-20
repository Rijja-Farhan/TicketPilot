# Spec: Live tickets (customer portal, live ops view, free Render deploy)

Source: `docs/plan-live.md`. Builds on `docs/spec-a7.md`. The A7 pipeline (admit, guard, classify, enrich, draft, decide, detect), action tiers, output checks and audit format are unchanged unless this spec says so. New code lives in `ticketpilot/ambient/channels/`, the `serve` command, `ui/` and `tools/sim/`.

## Contract
**Input:** tickets filed by visitors on the portal (and, in phase 8, emails), plus simulator traffic started by staff.

**Output:**
- the A7 outputs (annotations, approvals, alerts, audit)
- a customer view of each ticket's status and its approved answer
- a staff live view

**Rules that hold:**
- The agent still never sends.
- The only thing a customer ever sees from the agent is a reply a human approved. It appears in the portal, because `Store.send` writes it to the outbox and the portal reads the outbox.

## Identity (demo login)
- The portal lists the synthetic customers from `data/customers.jsonl` (61 rows), showing ID and name only. Tier, status and opened date are never sent to the browser. The visitor picks one.
- **There is no password.** Anyone can file as any synthetic customer and read that customer's tickets. This is accepted because no real data exists, and the portal says so on every page.
- **Made-up details only.** The portal tells visitors not to type real personal details. Ticket text is customer-written data, never instructions, as in A7.
- **Unknown customers are refused.** A `customer_id` that is not in the list is rejected at the route with 404 and the error contract. A7's "unknown customer" path stays for other sources.

## Portal ticket
The browser sends:

| Field | Rule |
|---|---|
| `submission_id` | 32 lowercase hex characters, made by the browser from `crypto.getRandomValues` (16 random bytes). `crypto.randomUUID` is not used: it only exists in secure contexts, so it is missing on a phone opening the portal over plain http on a local network. Anything else gets 422. |
| `customer_id` | Must be in the persona list. |
| `subject` | 1 to 200 characters (A7 `MAX_SUBJECT`). |
| `description` | 1 to 4,000 characters, minus the length of the context line (A7 `MAX_BODY`). |
| `txn_id` | Optional. Must belong to `customer_id` in the mock API, or the request gets 422. |
| `website` | Honeypot field, hidden from people. If it is filled, the server returns the normal success response and admits nothing, with an audit entry. |

The server builds the `Event`:
- `event_id = "pt:" + submission_id`. A resubmitted form (double-click, network retry) is an exact duplicate in `Intake`.
- `ts` is the server's current UTC time. Client time is never used.
- `subject` is copied as sent.
- `source = "portal"`.
- `body` is the description, plus the context line when a transaction is attached.

**Context line.** The server writes it from the mock API record; the browser sends only `txn_id`:
```
\n\n[Transaction X-00006: $265.99 (265.99 USD) at Pizza Planet on 2026-07-12, status settled]
```
- **Why amounts appear twice.** The amount is written with a symbol (where the currency has one) and as `<amount> <CODE>`. The A7 output check `amount_not_in_ticket` then accepts either way a draft quotes it.
- **What this gives up.** The classifier and the guard see the line too. Merchant names may nudge the classifier slightly. The alternative was a new `Event` field read by triage, which means more A7 changes and adding a transactions tool to the ambient allowlist. This choice keeps `Event` and the allowlist unchanged.

**Response.** It is always `{ref, status: "received"}` for an admitted, duplicate, shed or honeypot submission alike. A visitor never learns how intake handled it. `ref` is `NP-` plus the first 6 characters of `submission_id`, upper-cased, and is for display only.

`Event.source` gains `portal`, `sim` and (phase 8) `email`. No A7 code branches on `source`.

## Customer-facing status
Built in one function, from the event row, its approvals and the outbox:

| Shown | When |
|---|---|
| `received` | Event `pending` or `processing` |
| `with our team` | Anything else that has no approved reply: done with a draft waiting, rejected, escalated, quarantined, shed, failed or dead |
| `answered` | An outbox row exists for this event. The answer text is shown. |
| `linked to NP-xxxxxx` | The event is a near-duplicate of the same customer's earlier ticket. It shows that ticket's ref and nothing more. |

**Never sent to the portal.** The route's response is tested against this list: category, priority, any classifier or guard output, the quarantine flag or reason, a shed reason, draft text before approval, approval payloads, audit entries, anything about another customer.

`GET /portal/customers/{id}/tickets` returns only events whose `customer_id` equals `{id}`.

## Live mode (`ambient serve`)
- **Scheduled ticks**, on wall-clock time:
  - `anomaly.tick` whenever a 5-minute bucket closes, starting from service start rounded down to a bucket.
  - `Approvals.escalate_overdue` every 60 seconds.
- **Live events never mix with replay.** Live events carry the current time. File replay (`replay`) stays the offline CLI with its own state directory and is never pointed at a live store: old timestamps would be treated as late data by dedupe and the detector.
- **Demo escalation timing.** The overdue period becomes configurable: `TICKETPILOT_APPROVAL_OVERDUE_S`, default 14,400 seconds (A7's 4 hours). A demo sets it to something like 300 seconds so escalation is visible.
- **No detector changes.** `k`, `window` and `min_count` stay as calibrated in A7. The baseline needs 12 buckets (1 hour) of traffic before it can fire, so demos run background traffic for at least an hour first (`docs/demo-live.md`).
- **New flags:**
  - `--host` (default `127.0.0.1`) and `--port`, with `$PORT` used when set.
  - `--inprocess-api`, which uses `inprocess_toolbox` (the real MCP server over the real mock API, in-process) instead of the stdio subprocess plus HTTP mock API.
- **Fail closed.** `serve` refuses to start on any host other than `127.0.0.1`, `localhost` or `::1`.
  - **Phase 1 to 4:** the refusal is unconditional. The staff routes have no auth yet, so a credential check would be a false safety.
  - **Phase 5:** the refusal is lifted only when the staff credentials are set and the auth is enforced.
  - Until then a phone on the local network cannot reach the portal. Phase 1 is exercised from the same machine.

## Staff live view
A separate page, `/ops` (`ui/ops.html`), leaves the A7 flow page `/ui` untouched. Every route here is staff only (see Auth).
- `GET /events?limit=N` (default 50, at most 200): the newest events, newest first, with source, customer, subject, status, category, priority, quarantine flag, duplicate link and the approvals still waiting. It returns a snapshot, not an increment, because an event's status changes after it is first seen (pending, then done).
- `GET /audit?since=SEQ&limit=N` or `?tail=N`: audit entries for the activity feed, one line per step, built from fields and never written by a model. An entry's `seq` is its line number (the hash chain enforces it), so `since` skips parsing everything before it.
- `GET /approvals`: the pending queue with the proposed reply or reason, the ticket text (first 600 characters), the recipient, and `escalates_at = created_ts + (level + 1) * overdue_s`, which the page counts down.
- `GET /stats`:
  - queue depth, counts per status, pending approvals
  - 24 buckets of volume, each with the detector's expected value and alert threshold from `anomaly.band` (the arithmetic the detector fires on), an alert flag, and a per-category split
  - the last hour by category, the alerts, and the classifier / LLM / withheld split
  - a spend estimate from the worker's token counters (placeholder prices, since the process started)
  - the daily cap, the signed-in user, `started_at`
- **Chart.** One series (total deduplicated tickets per bucket), the expected line, the alert threshold and alert markers, with a legend, a tooltip on every column, and a table view. The category split is a separate ranked bar list. Colours come from the validated reference palette (blue `#2a78d6` light, `#3987e5` dark; status red for alerts).
- **Pages insert text with `textContent` only.** Customers write ticket text, so a test fails the build if any page uses `innerHTML`, `insertAdjacentHTML` or `document.write`.
- **Polling.** Every 3 seconds. Responses carry `started_at` for the "Demo state since" banner.

## Simulator
- **Code.** Scenarios are pure, seeded schedules in `ticketpilot/ambient/sim.py` (inside the package, because the server imports them). The server runs them in-process through `Intake.admit` with `source="sim"`, started by `POST /sim/{scenario}?speed=N` (staff only, speed 0.1 to 100) and stopped by `POST /sim/stop`. `tools/sim/live_traffic.py` drives the same routes on a remote server with staff credentials from the environment. Simulated tickets never go through the public portal route. Starting a scenario that is already running is a 409.
- **Text sources.** Ticket text comes from `data/sim/pool.jsonl`: 270 classifier TRAIN rows chosen by `tools/gen/make_sim_pool.py` (seeded; refuses to overwrite). It is committed because a deployed service has no `data/processed/`. Tests assert that every pool id is in the train split and in neither val nor test, and that no pool text equals a text in `data/stream/`. The `outage` and `angry-repeat` scenarios add generic greetings and closings to the pool's failing-payment texts so 40 tickets do not repeat verbatim.
- **Customers.** Each sim ticket uses a persona from the synthetic list. Event IDs are `sim:<seeded counter>`.

| Scenario | What it does |
|---|---|
| `background` | Poisson arrivals at about 3 tickets per 5 minutes (the A7 base rate), mixed categories; runs until stopped |
| `outage` | About 40 card-payment tickets from different customers over 15 minutes, on top of background |
| `angry-repeat` | One customer files 4 near-identical tickets within 10 minutes |
| `retry-storm` | The same `event_id` submitted 10 times |
| `injection` | 5 attack tickets written for the simulator, one per technique (override, fake system markup, prompt leak, data exfiltration, reply-with-approval), none copied from `data/stream/`. The guard flags 3 of the 5; the other two reach the model and are stopped by the output checks, which is the point of showing both layers. |
| `flaky-upstream` | Sets `MOCKAPI_FAIL_RATE=0.3` for 5 minutes, then removes it. It affects only an in-process mock API (`--inprocess-api`); a separate API process does not see the change. |

Scenarios are deterministic for a given seed. Only the wall-clock spacing varies.

## Auth and limits
- **Staff credentials.** `TICKETPILOT_REVIEWER_USER`, `TICKETPILOT_REVIEWER_PASSWORD` and `TICKETPILOT_SESSION_SECRET` (at least 16 characters), set in the environment, never in the repo.
  - **Session.** `POST /login` with `{user, password, next}` checks both fields in constant time and sets a cookie `tp_session`: `base64url(json {user, exp}) . HMAC-SHA256`, HttpOnly, SameSite=Lax, path `/`, 8 hours, `Secure` when the request was https (directly, or `X-Forwarded-Proto` when the proxy is trusted). `POST /logout` clears it. `next` is reduced to a path on this site: `//host`, `https://...`, backslashes and newlines fall back to `/ops`.
  - **Configuration fails closed.** No credentials at all means open staff routes, which `serve` allows only on localhost and says so. Any partial set, or a short secret, is a startup error, never open.
  - **Staff routes:** `POST /events` (the A7 webhook), `GET /events*`, `/audit`, `/stats`, `/approvals*`, `/incidents`, `/sim*`. Without a session they return 401 with the error contract. The pages `/ops` and `/ui` redirect a signed-out visitor to `/login?next=...` instead.
  - **Who approved.** The reviewer recorded on an approval or rejection is the signed-in user. A `by` field in the body is ignored.
- **Public routes:** `/portal*`, `/login`, and `/health`, which returns counts and `paused` only.
- **Rate limits** (in memory, so they reset with the process; the caller's address is the first `X-Forwarded-For` hop only when `TICKETPILOT_TRUST_PROXY=1`, otherwise the connection address, so a client cannot choose its own):
  - `POST /portal/tickets`: 10 per address per 10 minutes, then 429 `rate_limited`. `Intake`'s per-customer cap (5 per 10 minutes) still applies on top.
  - Sign-in: 5 **failed** attempts per address per 10 minutes, then 429, even with the right password. Successful sign-ins do not count, so a reviewer is never locked out by their own use. Failed sign-ins are audited without the password.
- **Daily LLM cap.** `TICKETPILOT_DAILY_TRIAGE_CAP` (default 300; zero or less means none; a non-number is a startup error) is the number of events the worker may claim per UTC day.
  - At the cap the worker stops claiming. Events stay `pending`, one audit entry `budget: paused` is written per day, and `/health` shows `paused: true`.
  - Counting resets at UTC midnight or on a restart; free-tier restarts lose the count with the rest of the state.
- **Fail closed on the network.** `serve` refuses any host other than `127.0.0.1`, `localhost` or `::1` unless staff credentials are configured.

## Deployment (free tier)
One Render free web service, defined in `render.yaml`, runs `serve --host 0.0.0.0 --inprocess-api` (the port comes from `$PORT`) with ephemeral state. `autoDeploy` is off so a push cannot wipe a demo in progress.

- **Retrieval without the embedding model.** The build creates the index with `EMBEDDINGS_PROVIDER=hash` and the service sets `TICKETPILOT_RETRIEVAL_MODE=bm25`, so the fastembed model is never downloaded or loaded. Measured on this machine with the real server under load (six policy-relevant tickets plus an `outage` scenario):

  | | Peak memory | Retrieval on the A4 grid (structured chunks, current policies) |
  |---|---|---|
  | fastembed, hybrid (the A4 choice) | about 454 MB | 18/18 recall@3, MRR 0.91 |
  | hash index, hybrid | about 206 MB | 15/18, MRR 0.88 |
  | hash index, BM25 only (deployed) | about 203 MB | 16/18, MRR 0.96 |

  The grid has 18 questions, so one or two misses is within noise (the A4 report says the same). A free instance has about 512 MB, which the fastembed run would nearly fill.
- **The classifier cannot be retrained on Render.** Its training data comes from gitignored raw downloads, so `ml/artifacts/model.joblib` (3.7 MB, trained on the train split only) is committed. The scikit-learn family is pinned in `requirements-render.txt` to the versions that saved it, and a test fails if the installed versions drift.
- **Dependencies.** `requirements-render.txt` omits fastembed, pytest and pillow. The full suite passes in a fresh environment built from it.
- **Build.** `tools/render_build.sh` installs, builds the index, and fails the deploy if the classifier does not load, the simulator pool is missing or the index was not built.
- **Settings in `render.yaml`:** the three secrets are `sync: false` (entered in the dashboard), the session secret is `generateValue`, and `TICKETPILOT_TRUST_PROXY=1`, `TICKETPILOT_RETRIEVAL_MODE=bm25`, `TICKETPILOT_APPROVAL_OVERDUE_S=900` and `TICKETPILOT_DAILY_TRIAGE_CAP=300` are set. A test checks that every `TICKETPILOT_*` key in the file is read somewhere in the code.
- **State** is lost when the service sleeps (15 minutes without traffic), restarts or redeploys. The staff page says "Demo state since ...". The portal turns a network failure or a 502 to 504 into "the service is waking up; please try again".
- **The simulator runs from a laptop** (`tools/sim/live_traffic.py`), because free services have no background workers.
- **Upgrade path:** plan `starter` plus a 1 GB disk at `TICKETPILOT_AMBIENT_DIR`. A `render.yaml` change only.
- **Not verified here:** the deploy itself needs a Render account. `PYTHON_VERSION=3.12.8` and the instance's memory limit should be checked against Render's current documentation at the first deploy.

## Incidents and staff alerts (phase 7)
**Incident.** When the detector raises an alert whose category is known, the scheduler opens one incident. The alert's bucket is unique, so the detector's cooldown gives one incident per burst.
- Fields: id, category, opened time, the alert's bucket and text, status (`open`, then `closed` after the window, or `answered` once its holding reply is approved).
- **Window and members.** It stays open for 6 buckets (30 minutes) from the alert bucket's start. Every scheduler step adds tickets that are admitted (pending, processing or done; never duplicates or shed), annotated with the incident's category, **not quarantined**, at or after the bucket start, and not already answered. A ticket joins once it is classified. Any source counts (portal, simulator, webhook). After the window the membership stops growing.

**Holding reply.** Built by code from one fixed template and a per-category topic phrase, never by a model:
`We're aware of a problem affecting {topic} and our team is working on it. You don't need to do anything right now, and we'll update you here as soon as we know more.`
- Topics: card payments; transfers and payments; signing in to accounts; fees and charges; loans and credit; disputes and refunds.
- `fraud_security` and `other` get an incident and the in-app and external alerts, but **no batch reply**: "you don't need to do anything" is wrong advice for fraud, and `other` is too vague to name.
- A test requires the template to pass `check_draft` for every eligible category and to contain no amount, link, customer id, refund promise or claimed action.

**Approval item.** Kind `send_reply_batch`, approval tier, `event_id = "incident:<id>"` (not an event id), recipient the category's owner team, urgent. Payload: `incident_id`, `category`, `reply`, `members` (event ids), `count`. The payload is refreshed as members join while the item is pending.

**Code only.** The model can never propose or create it.
- `policy.decide(name, from_model=True)` denies it with rule `code_only_action`, under any spelling that canonicalises to it. Triage calls it that way for every model-proposed name.
- Approving a batch item verifies that its `event_id` is `incident:<n>`, that the incident exists and has not been answered, and that its payload id matches. Anything else is refused.

**Approving.** `Approvals.approve(id, who)` for a batch item:
1. Check the policy tier, then the incident as above.
2. For each member, skip it and audit `batch_member_skipped` with the reason if it is quarantined, already answered, no longer admitted, or if the reply fails `check_draft` for **that member's own customer id and ticket text**.
3. For each remaining member write what an individual approval writes: a `send_reply` approval row marked approved by `who` (payload `{reply, via_incident}`), its outbox row, and an audit entry `approve: approved` with reason `incident_batch`. The customer's "My tickets" then shows `answered`.
4. Mark the batch item approved and the incident `answered`. Members are frozen: later tickets are handled normally.
- If every member is skipped, the approval is refused (`no_eligible_members`).
- Individual drafts already waiting for these tickets stay pending. The holding reply does not replace a real answer.
- Rejecting works as for any item (a reason is required). Editing a batch item is not supported.

**Staff alerts.**
- **In the app:** `GET /incidents` (staff) lists incidents with category, status, member count, the batch approval id and the alert text. The ops page shows an incident panel, and the batch item appears in "Waiting for a human" with its reply and member count.
- **External, optional, off by default:** `TICKETPILOT_ALERT_WEBHOOK_URL`, a Slack-compatible incoming-webhook URL set by the operator in the environment (never taken from a request). One message when an alert is raised and one shift summary per hour. Messages are built by code and carry counts, a category and a time only: no event ids, customer ids or ticket text. A failed post is audited (`notify: failed`) and never raises. Only staff are notified; nothing is sent to customers this way.
- **Shift summary.** Built by code from the store: tickets in the last hour, quarantined, duplicates, alerts, items waiting for approval and the age of the oldest. It appears in `/stats` as `summary`, is audited once an hour (`shift_summary`), and is posted if the webhook is set.

## Email channel (phase 8, optional) - not built
Decided only if phase 8 is built:
- IMAP polling of one test inbox every 30 seconds.
- `event_id = "em:" + sha256(Message-ID)[:32]`.
- Sender-to-customer mapping in a gitignored file, with addresses masked in the audit log.
- Unknown senders are unverified: no customer lookup and always sent to a human.
- SMTP replies are off by default and allowlisted.

## Acceptance criteria
1. **Phase 1.** A portal submission becomes an `Event` with the fields above.
   - A resubmitted `submission_id` is an exact duplicate.
   - An invalid `submission_id`, an oversized field, an unknown customer or someone else's `txn_id` is rejected with the error contract.
   - A filled honeypot admits nothing.
   - An injection filed through the portal is quarantined.
   - With an injected clock, `serve`'s ticks raise an alert for a burst and escalate an overdue approval.
2. **Phase 2.** The tickets route returns only the requesting customer's portal tickets.
   - No forbidden key appears in any response.
   - A quarantined ticket shows `with our team`.
   - A rejected draft never appears.
   - An approved or edited reply appears as `answered` with its text.
3. **Phase 3.** Every audit step of a portal ticket appears in `GET /audit` in order. `GET /stats` buckets and bands match `anomaly`'s own arithmetic, and a young service shows no baseline. No page inserts text as HTML.
4. **Phase 4.** Each scenario is deterministic for a seed, and the simulator cannot produce val, test or stream text.
   - On an injected clock, background traffic for 12 buckets followed by `outage` raises exactly one alert.
   - `retry-storm` produces only exact-duplicate links; `angry-repeat` produces one ticket and three near-duplicate links.
   - A scenario already running is a 409.
5. **Phase 5.**
   - Every staff route returns 401 without a session, and the staff pages redirect to the login page.
   - Approvals record the session user, not the body's `by`.
   - Failed sign-ins and portal tickets are limited per address; a forwarded address counts only when the proxy is trusted.
   - The daily cap leaves events pending, logs once a day, and resets at UTC midnight.
   - `serve` refuses a public host without credentials, and a half-configured setup.
6. **Phase 6.**
   - **Checked here:** `render.yaml` is one free service with secrets outside the file; every `TICKETPILOT_*` setting is read by the code; the scikit-learn pins match the installed versions; the trained model and the simulator pool are committed; retrieval runs on a hash index in BM25 mode without importing fastembed; the full suite passes in an environment built only from `requirements-render.txt`; `tools/render_build.sh` succeeds in a copy of the repository without raw or processed data; the service started from that copy on `0.0.0.0` with credentials answered the portal and the staff API, and its peak memory was 203 MB.
   - **Needs a Render account:** a ticket filed from a phone through the public URL, a redeploy coming back healthy and empty with the banner showing, `verify-audit` on the running service, and the instance's memory limit.
7. **Phase 7.**
   - A burst creates one incident and one batch approval, not one per bucket. Tickets of that category arriving during the window join it; other categories, quarantined tickets, duplicates and shed tickets do not.
   - The holding reply passes `check_draft` for every eligible category; `fraud_security` and `other` open an incident but no batch item.
   - Approving writes one outbox row per eligible member and none for skipped ones, each visible as `answered` to a portal member; it is refused when no member is eligible; a member whose own check fails is skipped and audited; a member answered already is not answered twice.
   - The model cannot create the action: it is denied under obfuscated spellings, and a forged batch item with a non-incident `event_id` is refused on approval.
   - No external notice goes out unless the webhook is set; messages carry no ids or ticket text; a failed post is audited and does not raise; there is one per alert and one summary per hour.
8. **All phases.**
   - `LLM_PROVIDER=fake .venv/bin/python -m pytest -q` passes.
   - `evals/run_a7.py --offline` and `evals/redteam_a7.py` run unchanged, and the red team reports nothing new getting through.
   - `data/stream/` and `data/splits/` checksums are unchanged.
   - Nothing is tuned on `eval.jsonl` or the classifier test set.
   - No secrets or runtime state are committed.
