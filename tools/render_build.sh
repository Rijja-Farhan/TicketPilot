#!/usr/bin/env bash
# Render build step (render.yaml). Installs the deployed dependency set, builds the retrieval index, and checks that everything the
# running service needs is present, so a bad deploy fails here and not on the first customer ticket.
set -euo pipefail

pip install --upgrade pip
pip install -r requirements-render.txt

# The index is built with hash embeddings and searched with BM25 (TICKETPILOT_RETRIEVAL_MODE=bm25), so the service never loads the
# ~450 MB embedding model. The report goes to /tmp so the checkout is not touched.
EMBEDDINGS_PROVIDER=hash python -m ticketpilot.ingest --report /tmp/ingest-report.md

# The classifier cannot be retrained here (its training data comes from gitignored raw downloads), so the trained model is committed.
python - <<'PY'
import sys
from pathlib import Path
from ticketpilot.classifier import Classifier
from ticketpilot.ambient.sim import Pool
from ticketpilot import policies

Classifier.load()
rows = len(Pool.load().rows)
index_ok = (policies._index_dir() / "structured" / "meta.json").exists()
if not index_ok:
    sys.exit("retrieval index was not built")
print(f"build check ok: classifier loads, {rows} simulator texts, retrieval index present")
PY
