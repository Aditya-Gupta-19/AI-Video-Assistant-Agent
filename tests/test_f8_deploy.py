"""F8: the Render deployment files agree with each other and with the code.
The Docker image itself is exercised separately (see the build/run steps), not here."""
import re
import tomllib
from pathlib import Path

import pytest
import yaml
from fastapi.testclient import TestClient

from app.config import Settings
from app.main import app

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(scope="module")
def service():
    doc = yaml.safe_load((ROOT / "render.yaml").read_text(encoding="utf-8"))
    assert len(doc["services"]) == 1, "one Docker service runs the API and the worker"
    return doc["services"][0]


def test_service_is_docker_with_existing_dockerfile(service):
    assert service["type"] == "web" and service["runtime"] == "docker"
    assert (ROOT / service["dockerfilePath"]).is_file()
    assert (ROOT / service["dockerContext"]).is_dir()


def test_service_is_on_the_free_plan(service):
    assert service["plan"] == "free", "any other plan is billed"


def test_health_check_path_answers_200(service):
    assert TestClient(app).get(service["healthCheckPath"]).status_code == 200


def test_every_env_var_is_a_setting(service):
    """A typo here would be silently ignored by the app and the default used instead."""
    fields = {name.upper() for name in Settings.model_fields}
    for var in service["envVars"]:
        assert var["key"] in fields, f"{var['key']} is not a Settings field"


def test_secrets_are_not_in_the_file(service):
    for var in service["envVars"]:
        if var["key"].endswith(("_KEY", "_URL")) and var["key"] != "OLLAMA_URL":
            assert var.get("sync") is False and "value" not in var, f"{var['key']} must be entered in the dashboard"


def test_env_values_load_into_settings(service, monkeypatch):
    for var in service["envVars"]:
        if "value" in var:
            assert isinstance(var["value"], str), f"{var['key']}: Render env values are strings, quote it"
            monkeypatch.setenv(var["key"], var["value"])
    s = Settings()
    assert s.trust_proxy is True
    assert s.max_active_per_client == 5 and s.jobs_per_ip_hour == 60 and s.asks_per_ip_hour == 600


def test_dockerfile_last_stage_is_prod_and_honours_port():
    text = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    stages = re.findall(r"^FROM .* AS (\w+)", text, re.M)
    assert stages[-1] == "prod", "Render builds the last stage and cannot pick a target"
    cmd = re.findall(r"^CMD (.*)$", text, re.M)[-1]
    assert "${PORT}" in cmd and "8000" not in cmd
    assert "RUN_WORKER=true" in text  # the single-service setup depends on it


def test_streamlit_cloud_config_matches_the_docker_copy():
    """Community Cloud reads only the repo-root file; the Docker image reads ui/.streamlit."""
    root = tomllib.loads((ROOT / ".streamlit" / "config.toml").read_text(encoding="utf-8"))
    ui = tomllib.loads((ROOT / "ui" / ".streamlit" / "config.toml").read_text(encoding="utf-8"))
    assert root == ui and root["server"]["maxUploadSize"] == 500


def test_build_inputs_are_present_and_secrets_ignored():
    assert (ROOT / "uv.lock").is_file()  # the Dockerfile copies it
    assert "streamlit==" in (ROOT / "ui" / "requirements.txt").read_text()  # Community Cloud installs from here
    ignored = (ROOT / ".gitignore").read_text()
    assert ".env" in ignored and ".streamlit/secrets.toml" in ignored
