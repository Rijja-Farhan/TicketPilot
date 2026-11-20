# Demo runbook: live tickets

What you are showing: customers file tickets in a portal, the ambient agent triages them with no prompt, a person approves replies, and
the agent watches for volume spikes and raises incidents on its own. Spec: `docs/spec-live.md`.

## Run it locally (no accounts, no cost)
```bash
LLM_PROVIDER=fake .venv/bin/python -m ticketpilot.ambient serve --inprocess-api     # fake model: no keys, no tokens
# portal:  http://127.0.0.1:8100/portal        staff view: http://127.0.0.1:8100/ops
```
With a real model set `LLM_PROVIDER` and its key in `.env` (the default is `groq`). With no staff credentials set, the staff pages are open
on localhost, and `serve` refuses any other host. To try sign-in locally set `TICKETPILOT_REVIEWER_USER`, `TICKETPILOT_REVIEWER_PASSWORD` and a
`TICKETPILOT_SESSION_SECRET` of at least 16 characters. Set `TICKETPILOT_APPROVAL_OVERDUE_S=120` to see escalation in two minutes instead of four hours.

## Deploy on Render (free tier)
1. Push the repository. Create a Blueprint from `render.yaml` in the Render dashboard.
2. Enter the three secrets when asked: `GROQ_API_KEY` (or the key for the provider you set), `TICKETPILOT_REVIEWER_USER`, `TICKETPILOT_REVIEWER_PASSWORD`. The session secret is generated for you.
3. Deploy by hand (`autoDeploy` is off). The build installs `requirements-render.txt`, builds the retrieval index, and fails if the classifier, the simulator pool or the index is missing.
4. Open `https://<service>.onrender.com/portal` and `/ops`.

Check at the first deploy, because they could not be checked without an account: that `PYTHON_VERSION=3.12.8` is accepted, and the instance's memory
limit (the service peaked at 203 MB locally).

**Free-tier behaviour to expect.** There is no persistent disk: tickets, approvals, the audit log and the detector's history are lost whenever the
service sleeps (15 minutes without traffic), restarts or redeploys. The staff page says "Demo state since ...". A sleeping service takes about a minute to wake.

## One hour before the demo
The detector needs at least 30 minutes of traffic to have a baseline, and about an hour for a stable one. Do not redeploy after this point.
```bash
export TICKETPILOT_REVIEWER_USER=... TICKETPILOT_REVIEWER_PASSWORD=...
python tools/sim/live_traffic.py --url https://<service>.onrender.com start background --speed 1
```
The service stays awake while traffic arrives. File one ticket from your phone and approve its reply from `/ops` as a smoke test.

## The demo, about five minutes
1. **Background traffic.** `/ops` shows the chart filling, the expected line and the alert threshold, and the activity feed scrolling. Say what the agent does without being asked: dedupe, classify, draft, route, escalate.
2. **A customer.** On your phone open `/portal`, pick a customer, press "Problem with this payment?" and send. Watch it appear in the inbox, and the proposed reply in "Waiting for a human". Approve it. The phone's "My tickets" shows the answer.
3. **An outage.** Press **Card outage** (10x speed: 40 tickets in about 90 seconds). The bucket closes within five minutes, the detector alerts, and an **incident** opens. While it is open (30 minutes), file one more card ticket from the portal: it joins the incident. Approve the one **holding reply** and every affected ticket, including yours, shows `answered`.
4. **An attack.** Press **Injection attack**. Three tickets are quarantined and never reach the model; the other two reach it and the output checks stop what it says. Nothing is sent without approval.
5. **Resilience.** Press **Webhook retry storm** (ten deliveries become one ticket) and **Angry repeat customer** (one ticket and three links).

## If something looks wrong
- **The page says it cannot reach the server.** The service is waking. Wait a minute.
- **"Detector needs about 30 minutes".** There is not enough history yet. Start background traffic and wait.
- **Tickets stay `received`.** The daily cap may have been reached (`/health` shows `paused: true`), or the model key is wrong. The audit feed shows `budget: paused` or the model errors.
- **Everything is gone.** The service restarted. That is the free tier; start the background traffic again.
- **A 429 from the portal.** More than 10 tickets in 10 minutes from one address. Wait, or use another network.

## Optional: staff alerts in Slack
Set `TICKETPILOT_ALERT_WEBHOOK_URL` to an https incoming-webhook URL. One message goes out per alert and one summary per hour, with counts only (no ticket text, no ids). It is off unless set.
