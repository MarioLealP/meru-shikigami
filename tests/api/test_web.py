import hashlib
import hmac
from types import SimpleNamespace
from typing import cast

import httpx2
import pytest
from fastapi.testclient import TestClient
from temporalio.client import Client
from temporalio.service import RPCError, RPCStatusCode

from shikigami.api.app import make_app
from shikigami.config import Settings
from tests.clients.test_sources import ECHO, app_file, gitea


@pytest.fixture
def web(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("SHIKIGAMI_GITEA_TOKEN", "tok")
    http = gitea({"apps/echo.yaml": ECHO}, [])
    return TestClient(make_app(Settings(), cast(Client, None), http))  # /validate never touches Temporal


def test_validate_answers_with_the_problems(web: TestClient):
    r = web.post("/validate", json={"path": "apps/golem.yaml", "content": app_file("other")})
    assert r.status_code == 200
    assert r.json() == {
        "commit": "abc123",
        "problems": ["apps/golem.yaml: metadata.name 'other' must match the file name 'golem'"],
    }


@pytest.mark.parametrize(
    "path", ["../etc/passwd", "apps/../x.yaml", "apps/x.yml", "README.md", "apps/sub/x.yaml", "apps/X.yaml"]
)
def test_validate_takes_only_request_paths(web: TestClient, path: str):
    assert web.post("/validate", json={"path": path, "content": ""}).status_code == 422


def test_validate_refuses_oversized_content(web: TestClient):
    r = web.post("/validate", json={"path": "apps/golem.yaml", "content": "x" * 70000})
    assert r.status_code == 422


def test_validate_says_502_when_gitea_fails(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("SHIKIGAMI_GITEA_TOKEN", "tok")
    down = httpx2.AsyncClient(transport=httpx2.MockTransport(lambda r: httpx2.Response(500)))
    web = TestClient(make_app(Settings(), cast(Client, None), down))
    assert web.post("/validate", json={"path": "apps/golem.yaml", "content": "x"}).status_code == 502


@pytest.mark.parametrize(
    ("signature", "status", "starts"),
    [(hmac.new(b"s3", b"{}", hashlib.sha256).hexdigest(), 202, 1), ("bad", 401, 0), (None, 401, 0)],
)
def test_ping_checks_gitea_signature(monkeypatch: pytest.MonkeyPatch, signature: str | None, status: int, starts: int):
    monkeypatch.setenv("SHIKIGAMI_GITEA_TOKEN", "tok")
    monkeypatch.setenv("SHIKIGAMI_WEBHOOK_SECRET", "s3")
    started: list[dict] = []

    async def start_workflow(run: object, **options: object) -> None:
        started.append(options)

    client = cast(Client, SimpleNamespace(start_workflow=start_workflow))
    web = TestClient(make_app(Settings(), client, cast(httpx2.AsyncClient, None)))
    headers = {"X-Gitea-Signature": signature} if signature else {}
    assert web.post("/ping", content=b"{}", headers=headers).status_code == status
    assert len(started) == starts


def _job(repo: str, run: int) -> dict[str, object]:
    return {"id": run, "run_url": f"https://git.clockmost.com/api/v1/repos/Meru/{repo}/actions/runs/{run}"}


def test_waiting_builds_counts_the_apps_waiting_jobs(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("SHIKIGAMI_GITEA_TOKEN", "tok")
    seen: list[httpx2.Request] = []

    def answer(request: httpx2.Request) -> httpx2.Response:
        seen.append(request)
        jobs = [_job("echo", 1), _job("echo", 2), _job("thoth", 3), _job("echo", 4)]
        return httpx2.Response(200, json={"jobs": jobs, "total_count": 4})

    http = httpx2.AsyncClient(transport=httpx2.MockTransport(answer))
    web = TestClient(make_app(Settings(), cast(Client, None), http))
    assert web.get("/builds/echo/waiting").json() == {"waiting": 3}
    assert web.get("/builds/thoth/waiting").json() == {"waiting": 1}
    assert web.get("/builds/books/waiting").json() == {"waiting": 0}
    assert len(seen) == 1  # one org-wide read answers every app until it goes stale
    assert seen[0].url.path == "/api/v1/orgs/Meru/actions/jobs"
    assert seen[0].url.params["status"] == "queued"
    assert seen[0].headers["Authorization"] == "token tok"


def test_waiting_builds_reads_every_page(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("SHIKIGAMI_GITEA_TOKEN", "tok")
    pages: list[str] = []

    def answer(request: httpx2.Request) -> httpx2.Response:
        page = request.url.params["page"]
        pages.append(page)
        jobs = [_job("echo", n) for n in range(50)] if page == "1" else [_job("echo", 99)]
        return httpx2.Response(200, json={"jobs": jobs, "total_count": 51})

    http = httpx2.AsyncClient(transport=httpx2.MockTransport(answer))
    web = TestClient(make_app(Settings(), cast(Client, None), http))
    assert web.get("/builds/echo/waiting").json() == {"waiting": 51}
    assert pages == ["1", "2"]


@pytest.mark.parametrize("name", ["Echo", "-echo", "echo_x", "e" * 50])
def test_waiting_builds_takes_only_app_names(web: TestClient, name: str):
    assert web.get(f"/builds/{name}/waiting").status_code in (404, 422)


def test_waiting_builds_says_502_when_gitea_fails(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("SHIKIGAMI_GITEA_TOKEN", "tok")
    down = httpx2.AsyncClient(transport=httpx2.MockTransport(lambda r: httpx2.Response(500)))
    web = TestClient(make_app(Settings(), cast(Client, None), down))
    assert web.get("/builds/echo/waiting").status_code == 502


def test_backlog_says_503_when_temporal_cancels(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("SHIKIGAMI_GITEA_TOKEN", "tok")

    async def describe(*args: object, **kwargs: object) -> None:
        raise RPCError("operation was canceled", RPCStatusCode.CANCELLED, b"")

    client = cast(Client, SimpleNamespace(workflow_service=SimpleNamespace(describe_task_queue=describe)))
    web = TestClient(make_app(Settings(), client, cast(httpx2.AsyncClient, None)))
    assert web.get("/backlog").status_code == 503
