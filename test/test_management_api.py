"""Management route validation, backup reads, and browser-origin protection."""

from pathlib import Path

from backend.apps.api.main import create_app
from fastapi.testclient import TestClient


def test_backup_reads_and_management_guards(tmp_path: Path) -> None:
    """A configured offline world remains downloadable without enabling its Java process."""
    (tmp_path / "config.json").write_text(
        '{"proxy_listing":{},"server_listing":{"test":{"enabled":false}}}',
    )
    root = tmp_path / "servers" / "test" / "backups"
    root.mkdir(parents=True)
    name = "world_1000000000_1200.tar.gz"
    (root / name).write_bytes(b"stored archive")
    with TestClient(create_app(tmp_path), base_url="http://localhost:8000") as client:
        listing = client.get("/api/v1/backends/test/backups")
        assert listing.status_code == 200
        assert listing.json()[0]["filename"] == name
        assert listing.json()[0]["created_at"] == "1970-01-01T00:00:01Z"
        response = client.get(f"/api/v1/backends/test/backups/{name}")
        assert response.content == b"stored archive"
        assert "attachment" in response.headers["content-disposition"]
        assert client.get("/api/v1/backends/unknown/backups").status_code == 404
        assert client.get("/api/v1/backends/test/backups/nope").status_code == 404
        assert client.post("/api/v1/backends/test/start").status_code == 409
        assert client.post("/api/v1/backends/unknown/start").status_code == 404
        for path in ("/api/v1/events", "/api/v1/backends/test/logs"):
            assert client.get(path, headers={"Origin": "null"}).status_code == 403
            assert client.get(path, headers={"Origin": "http://evil.test"}).status_code == 403
        assert client.get("/api/v1/backends/test/logs?tail=-1").status_code == 422
        assert client.post("/api/v1/proxies/missing/restart").status_code == 404
        paths = client.get("/api/openapi.json").json()["paths"]
        assert "/api/v1/events" in paths
        assert not any("/operations/" in path for path in paths)
