"""An app's build credentials (D32, D66): the activities that write them to OpenBao.

The private build key is write-once and Shikigami never reads it back (D89): whoever can read it can sign as the app.
Its public half lives at its own path, which is all Shikigami reads.
"""

import secrets
from collections.abc import Awaitable, Callable

import httpx2
from pydantic import BaseModel, ConfigDict
from temporalio import activity
from temporalio.exceptions import ApplicationError

from shikigami.clients.openbao import KV, ConflictError
from shikigami.core import build_creds as creds

HTPASSWD = "meru/zot/eso/zot-htpasswd"
ZOT_TRIES = 5  # the one htpasswd file is shared by every app: a conflict means another app wrote it, so re-read


def build_path(app: str) -> str:
    """The private entry Sindri's build jobs read. Shikigami creates it, never reads it."""
    return f"meru/{app}-build/build"


def public_path(app: str) -> str:
    """The public key as `{"public_key": ...}`. Created after the private entry, read by Shikigami."""
    return f"meru/{app}-build/build-public"


def refused(path: str, public: str) -> ApplicationError:
    """The refusal for a private entry that exists without its public key: left for a human, not overwritten."""
    return ApplicationError(
        f"{path} already exists and {public} does not - a human derives the public key (admin step); "
        "nothing was overwritten",
        non_retryable=True,
    )


class BuildActivities(BaseModel):
    """An app's build credentials (D32, D66, D89), each step safe to repeat.

    What exists is kept, what's missing is made. Every OpenBao write is create-only (check-and-set against version 0),
    so an existing private entry is refused, never overwritten. Shikigami needs create on the build entries and their
    public keys, read and update on the Zot htpasswd file - and no read of a build entry.
    """

    model_config = ConfigDict(frozen=True, arbitrary_types_allowed=True)

    kv: KV
    registry: str
    cosign: str
    runner_token: Callable[[str], Awaitable[str]]

    @activity.defn
    async def ensure_build_keys(self, app: str) -> str:
        """Make the app's build keys and Zot login once; returns the cosign public key.

        Order, for a retry: 1) the private entry, create-only; 2) the app's Zot line, with the Zot password that exists
        only in memory here; 3) the public key, create-only. A private entry that exists without its public key is
        refused and left for a human - it is not read to fill the gap, and nothing is overwritten.
        """
        path, public = build_path(app), public_path(app)
        known = await self.kv.read(public)
        if known.data and known.data.get("public_key"):
            activity.logger.info("%s already there - kept", public)
            return known.data["public_key"]

        key, password, public_key = await creds.new_cosign_key(self.cosign)
        login_password = secrets.token_urlsafe(32)
        data = {
            "zot_config_b64": creds.b64(creds.zot_config(self.registry, creds.builder(app), login_password)),
            "cosign_key_b64": creds.b64(key),
            "cosign_password_b64": creds.b64(password),
        }
        try:
            await self.kv.write(path, data, cas=0)
        except ConflictError as error:
            raise refused(path, public) from error
        except httpx2.HTTPStatusError as error:
            # an existing path needs `update`, which Shikigami doesn't have: OpenBao answers 403 instead of a conflict
            if error.response.status_code != 403:
                raise
            raise refused(path, public) from error
        await self._zot_line(creds.builder(app), login_password)
        await self.kv.write(public, {"public_key": public_key}, cas=0)
        activity.logger.info("made %s", path)
        return public_key

    async def _zot_line(self, user: str, password: str) -> None:
        """Set the app's line in Zot's one htpasswd file, re-reading when another app's write got there first."""
        for _ in range(ZOT_TRIES):
            entry = await self.kv.read(HTPASSWD)
            if entry.data is None or "htpasswd" not in entry.data:
                raise ApplicationError(f"{HTPASSWD} has no htpasswd field", non_retryable=True)
            updated = creds.htpasswd_with(entry.data["htpasswd"], user, password)
            if updated is None:
                return
            try:
                await self.kv.write(HTPASSWD, {**entry.data, "htpasswd": updated}, cas=entry.version)
            except ConflictError:
                continue
            activity.logger.info("%s set in %s", user, HTPASSWD)
            return
        raise ConflictError(HTPASSWD)

    @activity.defn
    async def ensure_runner_registration(self, app: str) -> bool:
        """Make the token the app's Sindri runner registers with, scoped to the app's repo.

        Its path is apps/meru/<app>-build/eso/sindri-registration. Returns whether it was made.
        """
        path = f"meru/{app}-build/eso/sindri-registration"
        entry = await self.kv.read(path)
        if entry.data and entry.data.get("token"):
            activity.logger.info("%s already there - kept", path)
            return False
        await self.kv.write(path, {"token": await self.runner_token(app)}, cas=entry.version)
        activity.logger.info("made %s", path)
        return True

    @activity.defn
    async def revoke_zot_login(self, app: str) -> bool:
        """The app's line out of Zot's htpasswd (retiring, D85) - an update, which Shikigami may do.

        Its build entry stays until Charon purges it. Returns whether it changed.
        """
        entry = await self.kv.read(HTPASSWD)
        if entry.data is None or "htpasswd" not in entry.data:
            raise ApplicationError(f"{HTPASSWD} has no htpasswd field", non_retryable=True)
        updated = creds.htpasswd_without(entry.data["htpasswd"], creds.builder(app))
        if updated is None:
            return False
        await self.kv.write(HTPASSWD, {**entry.data, "htpasswd": updated}, cas=entry.version)
        activity.logger.info("%s removed from %s", creds.builder(app), HTPASSWD)
        return True
