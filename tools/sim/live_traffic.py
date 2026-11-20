"""Drive the live traffic simulator on a running server (local or deployed) from your own machine.

  python tools/sim/live_traffic.py --url https://your-app.onrender.com start background
  python tools/sim/live_traffic.py --url ... start outage --speed 10
  python tools/sim/live_traffic.py --url ... status | stop

Staff credentials come from TICKETPILOT_REVIEWER_USER / TICKETPILOT_REVIEWER_PASSWORD in the environment (never as arguments, which
would land in shell history). The scenarios run inside the server; this script only starts, lists and stops them."""
import argparse
import json
import os
import sys

import httpx


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--url", default="http://127.0.0.1:8100", help="server base URL")
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("start"); s.add_argument("scenario"); s.add_argument("--speed", type=float, default=1.0)
    sub.add_parser("stop"); sub.add_parser("status")
    args = ap.parse_args(argv)
    with httpx.Client(base_url=args.url.rstrip("/"), timeout=60) as c:               # a cold free-tier service can take a minute to wake
        user, password = os.environ.get("TICKETPILOT_REVIEWER_USER"), os.environ.get("TICKETPILOT_REVIEWER_PASSWORD")
        if user and password:
            r = c.post("/login", json={"user": user, "password": password})
            if r.status_code != 200:
                print(f"sign in failed: {r.status_code} {r.text}", file=sys.stderr)
                return 1
        r = {"start": lambda: c.post(f"/sim/{args.scenario}", params={"speed": args.speed}) if args.cmd == "start" else None,
             "stop": lambda: c.post("/sim/stop"), "status": lambda: c.get("/sim")}[args.cmd]()
        print(json.dumps(r.json(), indent=1))
        return 0 if r.status_code < 400 else 1


if __name__ == "__main__":
    sys.exit(main())
