"""python -m ticketpilot.ambient <command>   (spec-a7)

  replay STREAM [--offline] [--obedient]   run a stream through the pipeline on event time
  serve [--host H] [--port N] [--inprocess-api]
                                            webhook intake, customer portal (/portal), staff live view (/ops), flow UI (/ui), a background worker and the
                                            scheduled detector and escalation ticks. Needs an LLM key; needs the mock API on :8000
                                            unless --inprocess-api runs it inside this process (one process, no ports).
  approvals list|approve|edit|reject        the human side of the approval queue
  verify-audit                              check the audit log's hash chain
  detect STREAM                             run the anomaly detector alone
State lives in runs/ambient/ (override with TICKETPILOT_AMBIENT_DIR)."""
import argparse
import asyncio
import json
import logging
import os
import sys
from pathlib import Path

from ticketpilot import policies
from ticketpilot.ambient import anomaly, offline
from ticketpilot.ambient import auth as auth_mod
from ticketpilot.ambient import cap as cap_mod
from ticketpilot.ambient import notify
from ticketpilot.ambient.incidents import Incidents
from ticketpilot.ambient.approvals import Approvals, ApprovalError
from ticketpilot.ambient.audit import AuditLog
from ticketpilot.ambient.events import load_stream
from ticketpilot.ambient.replay import inprocess_toolbox, replay
from ticketpilot.ambient.scheduler import Scheduler
from ticketpilot.ambient.store import Store, default_path


def _state(args):
    base = Path(args.dir) if args.dir else default_path()
    return Store(base / "ambient.db"), AuditLog(base / "audit.jsonl")


async def _replay(args) -> int:
    store, audit = _state(args)
    events = load_stream(Path(args.stream))[: args.limit]
    from ticketpilot.mcp_client import open_toolbox
    box = inprocess_toolbox if args.offline else open_toolbox
    async with box() as tb:
        ctx = offline.patched(args.obedient) if args.offline else None
        if ctx:
            ctx.__enter__()
        try:
            r = await replay(events, store, audit, tb)
        finally:
            if ctx:
                ctx.__exit__(None, None, None)
    print(json.dumps({"events": len(events), "done": store.count("done"), "duplicates": store.count("duplicate"), "shed": store.count("shed"),
                      "alerts": len(store.alerts()), "pending_approvals": len(store.approvals("pending"))}, indent=1))
    for a in store.alerts():
        print("ALERT:", a["text"])
    return 0


LOCAL_HOSTS = ("127.0.0.1", "localhost", "::1")


def bind_error(host: str, auth_enabled: bool = False) -> str | None:
    """The staff routes hold ticket text and can approve replies, so a non-local address needs staff credentials (fail closed)."""
    if host in LOCAL_HOSTS or auth_enabled:
        return None
    return (f"refusing to listen on {host!r} without staff credentials: set {auth_mod.ENV_USER}, {auth_mod.ENV_PASSWORD} and "
            f"{auth_mod.ENV_SECRET}, or use one of {', '.join(LOCAL_HOSTS)}")


async def _serve(args) -> int:
    import uvicorn
    from ticketpilot.ambient.triage import Triage, drain
    from ticketpilot.ambient.webhook import create_app
    from ticketpilot.mcp_client import open_toolbox
    try:
        auth = auth_mod.from_env()
        daily_cap = cap_mod.cap_from_env()
        policies.retrieval_mode()                         # fail at start on a typo, not on the first ticket that needs a policy
        alert_url = notify.url_from_env()
    except (auth_mod.ConfigError, ValueError) as e:
        print(f"configuration error: {e}", file=sys.stderr)
        return 2
    if (problem := bind_error(args.host, auth is not None)):
        print(problem, file=sys.stderr)
        return 2
    if auth is None:
        print(f"note: no staff credentials set, so the staff pages and API are open to anyone who can reach {args.host}", file=sys.stderr)
    store, audit = _state(args)
    box = inprocess_toolbox if args.inprocess_api else open_toolbox
    async with box() as tb:
        triage = Triage(store, audit, tb)
        cap = cap_mod.DailyCap(store, audit, daily_cap)
        app = create_app(store, audit, usage=triage.usage, auth=auth, cap=cap, trust_proxy=os.environ.get("TICKETPILOT_TRUST_PROXY") == "1")
        scheduler = Scheduler(store, audit, Approvals(store, audit), incidents=Incidents(store, audit), notifier=notify.Notifier(alert_url, audit))
        if alert_url:
            print("staff alerts: posting to the configured alert webhook", file=sys.stderr)

        async def worker():
            while True:
                await drain(store, triage, gate=cap.allow)
                await asyncio.sleep(1.0)

        tasks = [asyncio.create_task(worker()), asyncio.create_task(scheduler.run())]
        server = uvicorn.Server(uvicorn.Config(app, host=args.host, port=args.port, log_level="warning"))
        print(f"portal: http://{args.host}:{args.port}/portal   staff view: http://{args.host}:{args.port}/ops", file=sys.stderr)
        try:
            await server.serve()
        finally:
            for t in tasks:
                t.cancel()
    return 0


def _approvals(args) -> int:
    store, audit = _state(args)
    ap = Approvals(store, audit)
    try:
        if args.action == "list":
            for i in store.approvals(args.status):
                p = i["payload"]
                print(f"#{i['id']:<4} {i['status']:<9} {'URGENT ' if i['urgent'] else ''}{i['kind']:<18} {i['event_id']} -> {i['recipient']}: "
                      f"{(p.get('reply') or p.get('reason') or '')[:90]!r}")
        elif args.action == "approve":
            ap.approve(args.id, args.by)
        elif args.action == "edit":
            ap.edit(args.id, args.by, args.text)
        elif args.action == "reject":
            ap.reject(args.id, args.by, args.reason or "")
        if args.action != "list":
            print(f"approval {args.id}: {store.approval(args.id)['status']}")
    except ApprovalError as e:
        print(f"refused: {e}")
        return 1
    return 0


def main(argv=None) -> int:
    logging.getLogger("httpx").setLevel(logging.WARNING)
    ap = argparse.ArgumentParser(prog="ticketpilot.ambient", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--dir", help="state directory (default runs/ambient)")
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("replay"); r.add_argument("stream"); r.add_argument("--offline", action="store_true")
    r.add_argument("--obedient", action="store_true"); r.add_argument("--limit", type=int, default=None)
    s = sub.add_parser("serve"); s.add_argument("--host", default="127.0.0.1")
    s.add_argument("--port", type=int, default=int(os.environ.get("PORT") or 8100))
    s.add_argument("--inprocess-api", action="store_true", help="run the mock API inside this process instead of on :8000")
    a = sub.add_parser("approvals"); a.add_argument("action", choices=["list", "approve", "edit", "reject"])
    a.add_argument("id", nargs="?", type=int); a.add_argument("--by", default="reviewer"); a.add_argument("--text"); a.add_argument("--reason")
    a.add_argument("--status", choices=["pending", "approved", "rejected"])
    sub.add_parser("verify-audit")
    d = sub.add_parser("detect"); d.add_argument("stream"); d.add_argument("--k", type=float, default=anomaly.Params().k)
    args = ap.parse_args(argv)
    if args.cmd == "replay":
        return asyncio.run(_replay(args))
    if args.cmd == "serve":
        return asyncio.run(_serve(args))
    if args.cmd == "approvals":
        return _approvals(args)
    if args.cmd == "verify-audit":
        ok, msg = _state(args)[1].verify()
        print("audit chain:", msg)
        return 0 if ok else 1
    if args.cmd == "detect":
        ev = load_stream(Path(args.stream))
        start = (min(e.epoch for e in ev) // anomaly.BUCKET_S) * anomaly.BUCKET_S
        pts = [(e.epoch, e.event_id, "unclassified") for e in ev]
        for al in anomaly.detect(pts, start, max(e.epoch for e in ev) + 1, anomaly.Params(k=args.k)):
            print(al.text)
        return 0
    return 1


if __name__ == "__main__":
    sys.exit(main())
