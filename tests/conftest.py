from __future__ import annotations

from pathlib import Path

import pytest

from veridone.config import Settings
from veridone.execution.receipts import AuditLog
from veridone.tools.productivity import build_registry
from veridone.tools.workspace import Workspace

ROOT = Path(__file__).resolve().parents[1]
SEED = ROOT / "fixtures" / "workspace_seed.json"


@pytest.fixture(autouse=True)
def isolated_environment(monkeypatch, tmp_path):
    """Keep real keys and any local .env out of every test."""
    for name in ("SARVAM_API_KEY", "VERIDONE_LIVE_API", "VERIDONE_LIVE_BUDGET_INR"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setitem(Settings.model_config, "env_file", None)


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
def settings(tmp_path):
    return Settings(
        backoff_base_s=0,
        workspace_db=tmp_path / "api.db",
        audit_db=tmp_path / "api-audit.db",
        runs_db=tmp_path / "api-runs.db",
        seed_file=SEED,
    )


@pytest.fixture
def registry():
    return build_registry()


@pytest.fixture
def workspace(tmp_path):
    space = Workspace(tmp_path / "workspace.db", durable=False)
    space.seed_file(SEED)
    return space


@pytest.fixture
def audit(tmp_path):
    log = AuditLog(tmp_path / "audit.db")
    yield log
    log.close()
