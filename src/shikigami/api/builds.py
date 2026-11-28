"""Each app's waiting build jobs - what its one-job build runners (sindri-build, ephemeral) scale on through KEDA."""

import asyncio
import time
from typing import Annotated

import httpx2
from fastapi import APIRouter, HTTPException, Path

from shikigami.clients.repos import queued_jobs_by_repo
from shikigami.config import Settings

AppName = Annotated[str, Path(pattern=r"^[a-z]([-a-z0-9]{0,40}[a-z0-9])?$")]

# How long one org-wide read of Gitea answers every app's poll. KEDA asks each app every 30 s, so a build starts at
# most this much later; Gitea gets one call per window instead of one per app (t_59df7409).
FRESH_FOR_S = 10.0


def builds_router(settings: Settings, http: httpx2.AsyncClient) -> APIRouter:
    """GET /builds/<app>/waiting -> {"waiting": n}: the app's Actions jobs waiting for a runner."""
    router = APIRouter()
    lock = asyncio.Lock()
    last: dict[str, int] = {}
    read_at = [-FRESH_FOR_S]

    async def queued() -> dict[str, int]:
        async with lock:  # concurrent polls wait for one read instead of each calling Gitea
            if time.monotonic() - read_at[0] >= FRESH_FOR_S:
                token = settings.gitea_token.get_secret_value()
                fresh = await queued_jobs_by_repo(http, settings.gitea_url, token, settings.apps_org)
                last.clear()
                last.update(fresh)
                read_at[0] = time.monotonic()
            return last

    @router.get("/builds/{app_name}/waiting", status_code=200, responses={502: {"description": "Can't read Gitea"}})
    async def get_waiting_builds(app_name: AppName) -> dict[str, int]:
        try:
            counts = await queued()
        except httpx2.HTTPError as e:
            raise HTTPException(502, f"can't read Gitea: {type(e).__name__}") from e
        return {"waiting": counts.get(app_name, 0)}

    return router
