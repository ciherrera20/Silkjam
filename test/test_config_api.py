import logging
from pathlib import Path
from unittest.mock import patch

import pytest
from backend.apps.api.main import LogFilter, create_app
from fastapi.testclient import TestClient

EMPTY_CONFIG = {"proxy_listing": {}, "server_listing": {}}


def make_app(root: Path):
    """Create a test app with empty configuration and localhost guards."""
    (root / "config.json").write_text('{"proxy_listing":{},"server_listing":{}}\n')
    return create_app(root)


def read_accepted(client: TestClient) -> dict:
    """Read live configuration status without a historical acceptance response."""
    status = client.get("/api/v1/config/status").json()
    assert "acceptance" not in status, status
    assert "pending_changes" in status, status
    return status


def test_config_api_sources_validation_and_conflicts(tmp_path: Path) -> None:
    """Verify that config api sources validation and conflicts."""
    app = make_app(tmp_path)
    with TestClient(app, base_url="http://localhost:8000") as client:
        read_accepted(client)
        original = (tmp_path / "config.json").read_bytes()
        current = client.get("/api/v1/config").json()
        assert current["config"] == EMPTY_CONFIG
        raw = client.get("/api/v1/config/file")
        assert raw.content == original
        assert raw.headers["etag"]
        assert client.post("/api/v1/config/preview").status_code == 200
        assert (tmp_path / "config.json").read_bytes() == original
        (tmp_path / "config.json").write_text("invalid JSON")
        assert client.get("/api/v1/config/file").text == "invalid JSON"
        assert client.get("/api/v1/config").json() == current
        assert client.post("/api/v1/config/reload").status_code == 422
        assert (
            client.put(
                "/api/v1/config", json=EMPTY_CONFIG, headers={"If-Match": current["revision"]}
            ).status_code
            == 409
        )
        (tmp_path / "config.json").write_bytes(original)
        assert (
            client.put(
                "/api/v1/config", json=EMPTY_CONFIG, headers={"If-Match": "stale"}
            ).status_code
            == 409
        )
        assert client.put("/api/v1/config", json=EMPTY_CONFIG).status_code == 422
        assert (
            client.put(
                "/api/v1/config", content="{}", headers={"If-Match": current["revision"]}
            ).status_code
            == 415
        )
        with patch("backend.core.configuration.atomic_write", side_effect=OSError("full")):
            response = client.put(
                "/api/v1/config", json=EMPTY_CONFIG, headers={"If-Match": current["revision"]}
            )
        assert response.status_code == 500
        assert client.get("/api/v1/config").json() == current
        response = client.put(
            "/api/v1/config", json=EMPTY_CONFIG, headers={"If-Match": current["revision"]}
        )
        assert response.status_code == 202
        read_accepted(client)
        assert response.json()["revision"] == current["revision"]
        # Normalization happens only on explicit submission, never reload.
        persisted = (tmp_path / "config.json").read_bytes()
        assert persisted != original
        assert client.post("/api/v1/config/reload").status_code == 202
        read_accepted(client)
        assert (tmp_path / "config.json").read_bytes() == persisted
    assert app.state.coordinator._closing


def test_host_and_origin_validation(tmp_path: Path) -> None:
    """Verify that host and origin validation."""
    app = make_app(tmp_path)
    with TestClient(app, base_url="http://localhost:8000") as client:
        read_accepted(client)
        assert client.get("/api/v1/config", headers={"Host": "attacker.example"}).status_code == 400
        for origin in ("https://attacker.example", "null", "http://localhost:9999"):
            assert (
                client.post("/api/v1/config/reload", headers={"Origin": origin}).status_code == 403
            )
        assert (
            client.post(
                "/api/v1/config/preview", headers={"Origin": "http://localhost:8000"}
            ).status_code
            == 200
        )
        assert (
            client.get(
                "/api/v1/config", headers={"Origin": "https://attacker.example"}
            ).headers.get("access-control-allow-origin")
            is None
        )
    custom = create_app(
        tmp_path, allowed_hosts=["silkjam.lan"], allowed_origins=["http://silkjam.lan:9876"]
    )
    with TestClient(custom, base_url="http://silkjam.lan:9876") as client:
        read_accepted(client)
        assert (
            client.post(
                "/api/v1/config/preview", headers={"Origin": "http://silkjam.lan:9876"}
            ).status_code
            == 200
        )
        assert client.get("/api/v1/config", headers={"Host": "localhost"}).status_code == 400


def test_startup_rejects_invalid_file_without_rewriting(tmp_path: Path) -> None:
    """Verify that startup rejects invalid file without rewriting."""
    path = tmp_path / "config.json"
    path.write_text("invalid")
    with pytest.raises(ValueError):
        with TestClient(create_app(tmp_path), base_url="http://localhost:8000"):
            pass
    assert path.read_text() == "invalid"


def test_status_dataclasses_have_concrete_api_schemas(tmp_path: Path) -> None:
    """Serialize typed resource snapshots and expose their fields in OpenAPI."""
    with TestClient(make_app(tmp_path), base_url="http://localhost:8000") as client:
        current = client.get("/api/v1/config").json()
        response = client.put(
            "/api/v1/config",
            headers={"If-Match": current["revision"]},
            json={"proxy_listing": {}, "server_listing": {"test": {"enabled": False}}},
        )
        assert response.status_code == 202
        status = client.get("/api/v1/config/status").json()
        assert status["runtime"]["backends"]["test"]["state"] == "disabled"
        assert status["runtime"]["backends"]["test"]["desired_revision"] == status["revision"]
        schemas = client.get("/api/openapi.json").json()["components"]["schemas"]
        assert "ConfigurationStatus" in schemas
        assert "RuntimeStatus" in schemas
        assert "BackendResourceStatus" in schemas
        assert "ProxyResourceStatus" in schemas


@pytest.mark.parametrize(
    "endpoint, status, visible",
    [
        ("/api/v1/auth/static", 204, False),
        ("/api/v1/auth/static", 403, False),
        ("/api/v1/auth/static", 500, True),
        ("/api/v1/auth/static?file=map", 204, False),
        ("/api/v1/config", 200, True),
    ],
)
def test_static_auth_access_log_filter(endpoint: str, status: int, visible: bool) -> None:
    """Preserve quiet static-auth checks without hiding failures or management access."""
    record = logging.LogRecord(
        "uvicorn.access",
        logging.INFO,
        __file__,
        1,
        "%s %s %s %s %s",
        ("peer", "GET", endpoint, "1.1", status),
        None,
    )
    assert LogFilter().filter(record) is visible


def test_api_prefix_is_part_of_route_definitions(tmp_path: Path) -> None:
    """Serve direct API and documentation requests under /api without root-path rewriting."""
    app = make_app(tmp_path)
    assert app.root_path == ""
    with TestClient(app, base_url="http://localhost:8000") as client:
        assert client.get("/api/v1/config").status_code == 200
        assert client.get("/v1/config").status_code == 404
        assert client.get("/api/docs").status_code == 200
        assert client.get("/docs").status_code == 404
        assert client.get("/api/redoc").status_code == 200
        assert client.get("/api/docs/oauth2-redirect").status_code == 200
        assert client.get("/docs/oauth2-redirect").status_code == 404
        schema = client.get("/api/openapi.json").json()
        assert "/api/v1/config" in schema["paths"]
        assert "/v1/config" not in schema["paths"]
        assert client.get("/openapi.json").status_code == 404
        assert client.get("/api", follow_redirects=False).headers["location"] == "/api/docs"
        assert client.get("/api/", follow_redirects=False).headers["location"] == "/api/docs"
        assert (
            client.get("/api/v1/auth/static", headers={"X-Filepath": "/missing"}).status_code == 403
        )
