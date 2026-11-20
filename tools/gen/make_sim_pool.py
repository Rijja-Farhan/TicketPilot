"""Build the small text pool the live traffic simulator draws from (spec-live 'Simulator').

Train split only: every row is a classifier TRAIN row by id, so the simulator can never replay the validation or test texts or the
A7 streams. The pool is committed because the deployed service has no `data/processed/` (it comes from gitignored raw downloads).
Seeded and refuses to overwrite, like the other generators.
Usage: python tools/gen/make_sim_pool.py"""
import json
import random
import sys
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
OUT = ROOT / "data" / "sim" / "pool.jsonl"
SEED = 7
PER_CATEGORY = {"card_issues": 60, "transfers_payments": 40, "account_access": 30, "fees_charges": 30, "fraud_security": 30,
                "loans_credit": 30, "disputes_refunds": 30, "other": 20}
MIN_CHARS, MAX_CHARS = 25, 300


def main() -> int:
    if OUT.exists():
        print(f"{OUT} exists; the pool is fixed once. Delete it deliberately to rebuild.", file=sys.stderr)
        return 1
    train = set(json.loads((ROOT / "data" / "splits" / "train_ids.json").read_text()))
    by_cat: dict[str, list[dict]] = defaultdict(list)
    for line in (ROOT / "data" / "processed" / "labelled.jsonl").read_text().splitlines():
        r = json.loads(line)
        if r["id"] in train and MIN_CHARS <= len(r["text"]) <= MAX_CHARS:
            by_cat[r["category"]].append({"id": r["id"], "text": r["text"], "category": r["category"]})
    rng, rows = random.Random(SEED), []
    for cat, n in PER_CATEGORY.items():
        pool = sorted(by_cat[cat], key=lambda r: r["id"])
        rows += rng.sample(pool, min(n, len(pool)))
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text("\n".join(json.dumps(r) for r in rows) + "\n")
    print(f"wrote {len(rows)} rows to {OUT}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
