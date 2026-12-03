import re
import shutil
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.config import settings
from app.main import create_app

REPO_CONFIG_DIR = Path(__file__).resolve().parent.parent.parent / "config"


@pytest.fixture(autouse=True)
def _isolated_settings(tmp_path, monkeypatch):
    """Every test runs in mock mode with its own outbox, so nothing is written into the real repo."""
    monkeypatch.setattr(settings, "gemini_mode", "mock")
    monkeypatch.setattr(settings, "email_mode", "mock")
    monkeypatch.setattr(settings, "seed_showcase_on_empty", False)
    monkeypatch.setattr(settings, "operator_api_key", "")
    monkeypatch.setattr(settings, "email_outbox_dir", str(tmp_path / "outbox"))
    # Never touch a real ServiceNow instance from tests (backend/.env may say SERVICENOW_MODE=pdi).
    monkeypatch.setattr(settings, "servicenow_mode", "mock")
    monkeypatch.setattr(settings, "servicenow_instance_url", "")
    monkeypatch.setattr(settings, "servicenow_user", "")
    monkeypatch.setattr(settings, "servicenow_password", "")
    # Never touch the local Postgres demo system from tests.
    monkeypatch.setattr(settings, "scheduler_mode", "mock")
    monkeypatch.setattr(settings, "bankops_ro_dsn", "")
    monkeypatch.setattr(settings, "bankops_fix_dsn", "")
    monkeypatch.delenv("BANKOPS_RO_DSN", raising=False)
    monkeypatch.delenv("BANKOPS_FIX_DSN", raising=False)


@pytest.fixture
def config_dir(tmp_path) -> Path:
    """A throwaway copy of config/ so admin saves never touch the real project YAMLs."""
    dst = tmp_path / "config"
    shutil.copytree(REPO_CONFIG_DIR, dst)
    return dst


@pytest.fixture
def client(tmp_path, config_dir) -> TestClient:
    app = create_app(custom_db_path=str(tmp_path / "incidentops.db"), config_dir=config_dir)
    return TestClient(app)


def token_from_outbox(client: TestClient, incident_id: str) -> str:
    """Read the signed approve token from the locally 'sent' mock email."""
    html = client.get(f"/api/outbox/{incident_id}").text
    match = re.search(r"approve-email\?token=([^\"&]+)", html)
    assert match, "approve link not found in outbox email"
    return match.group(1)


# Room-level messages a shared War Room sends whenever people join, leave or the workflow moves on.
ROOM_NOISE = {"presence", "announcement"}


def recv(ws, skip=ROOM_NOISE) -> dict:
    """Next War Room WebSocket message, skipping presence/announcement messages."""
    while True:
        msg = ws.receive_json()
        if msg.get("type") not in skip:
            return msg
