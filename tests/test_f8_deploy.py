"""F8: the Render deployment files agree with each other and with the code.
The Docker image itself is exercised separately (see the build/run steps), not here."""
import json
import re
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
    assert s.run_worker and not s.workspace_local_uploads
    assert s.max_active_per_client == 2 and s.max_queue == 25


def test_dockerfile_last_stage_is_prod_and_honours_port():
    text = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    stages = re.findall(r"^FROM .* AS (\w+)", text, re.MULTILINE)
    assert stages[-1] == "prod", "Render builds the last stage and cannot pick a target"
    cmd = re.findall(r"^CMD (.*)$", text, re.MULTILINE)[-1]
    assert "${PORT}" in cmd and "8000" not in cmd
    assert "RUN_WORKER=true" in text  # the single-service setup depends on it


def test_vercel_serves_vite_static_output_and_render_requests_clerk_origins(service):
    frontend = json.loads((ROOT / "web" / "vercel.json").read_text(encoding="utf-8"))
    assert frontend["framework"] == "vite" and frontend["outputDirectory"] == "dist"
    config = {var["key"]: var for var in service["envVars"]}
    for key in ("CLERK_ISSUER", "CORS_ORIGINS", "CLERK_AUTHORIZED_PARTIES"):
        assert config[key]["sync"] is False
    local = yaml.safe_load((ROOT / "docker-compose.yml").read_text(encoding="utf-8"))
    assert set(local["services"]) == {"api", "db"}
    assert local["services"]["api"]["environment"]["WORKSPACE_LOCAL_UPLOADS"] == "true"


def test_only_authenticated_workspace_routes_are_served():
    client = TestClient(app)
    assert client.post("/jobs", json={}).status_code == 404
    assert client.get("/stats").status_code == 404
    assert client.get("/v1/conversations").status_code == 401
    assert client.get("/v1/operations/overview").status_code == 401


def test_build_inputs_are_present_and_secrets_ignored():
    assert (ROOT / "uv.lock").is_file()  # the Dockerfile copies it
    assert (ROOT / "web" / "package-lock.json").is_file()
    ignored = (ROOT / ".gitignore").read_text()
    assert ".env" in ignored and ".env.*" in ignored
