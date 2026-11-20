"""Deployment config (spec-live phase 6): render.yaml, the dependency pins, the committed model, and a service that runs without the
embedding model. These catch a deploy that would fail on Render before anyone pushes."""
import asyncio
import re
import subprocess
import sys
from argparse import Namespace
from importlib import metadata
from pathlib import Path

import pytest
import yaml

from ticketpilot import policies
from ticketpilot.ambient.__main__ import _serve
from ticketpilot.classifier import MODEL_PATH, Classifier

ROOT = Path(__file__).resolve().parents[1]
SERVICE = yaml.safe_load((ROOT / "render.yaml").read_text())["services"][0]
ENV = {e["key"]: e for e in SERVICE["envVars"]}
SECRETS = ("GROQ_API_KEY", "TICKETPILOT_REVIEWER_USER", "TICKETPILOT_REVIEWER_PASSWORD")


def test_one_free_web_service_with_a_health_check_and_manual_deploys():
    assert len(yaml.safe_load((ROOT / "render.yaml").read_text())["services"]) == 1
    assert SERVICE["type"] == "web" and SERVICE["plan"] == "free" and SERVICE["healthCheckPath"] == "/health"
    assert SERVICE["autoDeploy"] is False                      # a push must not wipe the demo state


def test_the_start_command_serves_publicly_with_the_mock_api_in_process():
    cmd = SERVICE["startCommand"]
    assert "ticketpilot.ambient serve" in cmd and "--host 0.0.0.0" in cmd and "--inprocess-api" in cmd
    assert "--port" not in cmd                                  # the port comes from $PORT (serve reads it)


def test_secrets_are_entered_in_the_dashboard_never_written_in_the_file():
    for key in SECRETS:
        assert ENV[key].get("sync") is False and "value" not in ENV[key], key
    assert ENV["TICKETPILOT_SESSION_SECRET"].get("generateValue") is True and "value" not in ENV["TICKETPILOT_SESSION_SECRET"]
    text = (ROOT / "render.yaml").read_text()
    assert not re.search(r"(gsk_|sk-[A-Za-z0-9]{10,}|password:\s*\S+)", text)


def test_every_ticketpilot_setting_in_render_yaml_is_read_somewhere():
    """A typo in an env var name would deploy a service that silently ignores it."""
    source = "\n".join(p.read_text() for p in (ROOT / "ticketpilot").rglob("*.py"))
    for key in ENV:
        if key.startswith("TICKETPILOT_"):
            assert key in source, f"{key} is set in render.yaml but never read"


def test_the_service_listens_on_the_port_render_provides():
    assert "PORT" in (ROOT / "ticketpilot" / "ambient" / "__main__.py").read_text()


# ---- dependencies and the committed model -------------------------------------------------------------------------------------
def pins(path: str) -> dict[str, str]:
    return {m.group(1).lower(): m.group(2) for line in (ROOT / path).read_text().splitlines() if (m := re.match(r"^([A-Za-z0-9_.-]+)==(\S+)", line))}


def names(path: str) -> set[str]:
    return {m.group(1).lower().replace("_", "-") for line in (ROOT / path).read_text().splitlines() if (m := re.match(r"^([A-Za-z0-9_.-]+)", line))}


def test_the_scikit_learn_family_is_pinned_to_what_saved_the_model():
    for name, version in pins("requirements-render.txt").items():
        assert metadata.version(name) == version, (f"{name} {metadata.version(name)} is installed but requirements-render.txt pins {version}: "
                                                    "re-save ml/artifacts/model.joblib under the new version and update the pin")
    assert {"scikit-learn", "numpy", "scipy", "joblib"} <= set(pins("requirements-render.txt"))


def test_the_deployed_dependency_set_is_a_subset_without_the_embedding_model():
    deployed, full = names("requirements-render.txt"), names("requirements.txt")
    assert deployed - full <= {"scipy"}                         # scipy is scikit-learn's dependency, pinned too so the model loads
    assert "fastembed" not in deployed and "pytest" not in deployed


def test_the_trained_model_ships_and_loads():
    assert MODEL_PATH.exists() and MODEL_PATH.stat().st_size > 0
    ignored = subprocess.run(["git", "check-ignore", "-q", str(MODEL_PATH)], cwd=ROOT).returncode == 0        # 0 = ignored
    assert not ignored, "ml/artifacts/model.joblib must be committed: the deployed service cannot retrain it"
    out = Classifier.load().predict("My card was declined at the shop yesterday evening")
    assert out is not None


def test_the_simulator_pool_ships():
    assert (ROOT / "data" / "sim" / "pool.jsonl").exists()
    assert subprocess.run(["git", "check-ignore", "-q", "data/sim/pool.jsonl"], cwd=ROOT).returncode != 0


# ---- no embedding model needed -------------------------------------------------------------------------------------------------
def test_retrieval_runs_on_a_hash_index_in_bm25_mode_without_loading_the_embedding_model(tmp_path, monkeypatch):
    from ticketpilot.ingest.pipeline import DEFAULT_KB, build_indexes, ingest
    from ticketpilot.embeddings import _cache
    monkeypatch.setenv("EMBEDDINGS_PROVIDER", "hash")
    build_indexes(ingest(DEFAULT_KB).docs, tmp_path)
    monkeypatch.setenv("TICKETPILOT_INDEX_DIR", str(tmp_path))
    monkeypatch.setenv("TICKETPILOT_RETRIEVAL_MODE", "bm25")
    monkeypatch.delenv("EMBEDDINGS_PROVIDER")                   # at run time the index itself names its embedder
    sys.modules.pop("fastembed", None)
    _cache.clear()
    docs = policies.search("how long do I have to file a dispute", k=3)
    assert docs and any("dispute" in d.title.lower() for d in docs)
    assert "fastembed" not in sys.modules and "fastembed" not in _cache


def test_the_retrieval_mode_defaults_to_hybrid_and_rejects_a_typo(monkeypatch):
    monkeypatch.delenv("TICKETPILOT_RETRIEVAL_MODE", raising=False)
    assert policies.retrieval_mode() == "hybrid"
    monkeypatch.setenv("TICKETPILOT_RETRIEVAL_MODE", "bm25")
    assert policies.retrieval_mode() == "bm25"
    monkeypatch.setenv("TICKETPILOT_RETRIEVAL_MODE", "bm52")
    with pytest.raises(ValueError, match="must be one of"):
        policies.retrieval_mode()


def serve_args(tmp_path, host="0.0.0.0"):
    return Namespace(host=host, port=0, inprocess_api=True, dir=str(tmp_path))


def test_serve_refuses_to_start_on_a_typo_or_without_credentials(tmp_path, monkeypatch, capsys):
    for k in ("TICKETPILOT_REVIEWER_USER", "TICKETPILOT_REVIEWER_PASSWORD", "TICKETPILOT_SESSION_SECRET"):
        monkeypatch.delenv(k, raising=False)
    assert asyncio.run(_serve(serve_args(tmp_path))) == 2 and "without staff credentials" in capsys.readouterr().err
    monkeypatch.setenv("TICKETPILOT_RETRIEVAL_MODE", "bm52")
    assert asyncio.run(_serve(serve_args(tmp_path, "127.0.0.1"))) == 2 and "must be one of" in capsys.readouterr().err
    monkeypatch.delenv("TICKETPILOT_RETRIEVAL_MODE")
    monkeypatch.setenv("TICKETPILOT_REVIEWER_USER", "dana")                   # half configured
    assert asyncio.run(_serve(serve_args(tmp_path))) == 2 and "half configured" in capsys.readouterr().err
    monkeypatch.setenv("TICKETPILOT_DAILY_TRIAGE_CAP", "lots")
    monkeypatch.setenv("TICKETPILOT_REVIEWER_PASSWORD", "pw")
    monkeypatch.setenv("TICKETPILOT_SESSION_SECRET", "s" * 32)
    assert asyncio.run(_serve(serve_args(tmp_path))) == 2 and "whole number" in capsys.readouterr().err
