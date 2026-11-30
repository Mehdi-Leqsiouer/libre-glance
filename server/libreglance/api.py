import hashlib
import hmac
import os
import re
import secrets
import time
from functools import lru_cache
from typing import Annotated, Any

import httpx
from fastapi import Depends, FastAPI, Header, HTTPException
from google.cloud import firestore
from pydantic import BaseModel, Field

from .crypto import encrypt, load_key
from .llu import LibreLinkUpClient, LibreLinkUpError, Session, SessionExpired, is_llu_host
from .store import Device, FirestoreStore, Store

app = FastAPI(title="LibreGlance")

_ACCOUNT_ID = re.compile(r"[0-9a-f]{64}")
_DEVICE_ID = re.compile(r"[A-Za-z0-9_-]{8,64}")
Token = Annotated[str | None, Field(min_length=10, max_length=512)]


class LluSession(BaseModel):
    """The session the app obtained by logging in to LibreLinkUp itself."""

    token: str = Field(min_length=20, max_length=4096)
    base_url: str
    expires_ms: int | None = None


class Bootstrap(BaseModel):
    account_id: str  # claimed by the app, checked against what LibreLinkUp says
    llu: LluSession


class Registration(BaseModel):
    """Every field but the thresholds is optional: tokens arrive at different times."""

    min_target: int = Field(ge=40, le=400)
    max_target: int = Field(ge=40, le=400)
    activity_token: Token = None
    push_to_start_token: Token = None
    device_token: Token = None
    auto_restart: bool = True
    settings: dict[str, Any] = Field(default_factory=dict)  # AlertSettings.toJson()


class Snooze(BaseModel):
    minutes: int = Field(ge=0, le=24 * 60)  # 0 clears the snooze


def get_store() -> Store:
    return _store()


@lru_cache(maxsize=1)
def _store() -> Store:
    return FirestoreStore(firestore.Client())


@lru_cache(maxsize=1)
def get_http() -> httpx.Client:
    return httpx.Client(timeout=10)


@lru_cache(maxsize=1)
def get_key() -> bytes:
    return load_key(os.environ["TOKEN_KEY"])


def new_device_key() -> str:
    return secrets.token_urlsafe(32)


def hash_key(device_key: str) -> str:
    return hashlib.sha256(device_key.encode()).hexdigest()


class Caller(BaseModel):
    account_id: str
    device_id: str


def _device_headers(
    x_account_id: Annotated[str, Header()] = "", x_device_id: Annotated[str, Header()] = ""
) -> Caller:
    if not (_ACCOUNT_ID.fullmatch(x_account_id) and _DEVICE_ID.fullmatch(x_device_id)):
        raise HTTPException(status_code=401, detail="invalid credentials")
    return Caller(account_id=x_account_id, device_id=x_device_id)


def authenticated(
    caller: Annotated[Caller, Depends(_device_headers)],
    store: Annotated[Store, Depends(get_store)],
    authorization: Annotated[str, Header()] = "",
) -> Caller:
    """The device key, compared with the stored hash (constant time)."""
    device = store.device(caller.account_id, caller.device_id)
    presented = hash_key(authorization.removeprefix("Bearer ").strip())
    if (
        device is None
        or not device.key_hash
        or not hmac.compare_digest(presented.encode(), device.key_hash.encode())
    ):
        raise HTTPException(status_code=401, detail="invalid credentials")
    return caller


# Not /healthz: Cloud Run reserves that path and answers 404 before it reaches the app.
@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok"}


def _verified_account(body: LluSession, claimed: str | None, http: httpx.Client) -> str:
    """Ask LibreLinkUp who owns this token: the id the client claims is never trusted."""
    if not is_llu_host(body.base_url):
        raise HTTPException(status_code=422, detail="not a LibreLinkUp host")
    session = Session(body.token, claimed or "0" * 64, body.base_url)
    try:
        real = LibreLinkUpClient(http, session).verified_account_id()
    except SessionExpired as exc:
        raise HTTPException(status_code=401, detail="LibreLinkUp rejected the token") from exc
    except (LibreLinkUpError, httpx.HTTPError) as exc:
        raise HTTPException(status_code=502, detail="LibreLinkUp is unreachable") from exc
    if claimed is not None and real != claimed:
        raise HTTPException(status_code=403, detail="the token belongs to another account")
    return real


def _save_session(
    store: Store, key: bytes, account_id: str, body: LluSession, *, creating: bool
) -> None:
    changes: dict[str, Any] = {
        "llu_token": encrypt(body.token, key, context=account_id),
        "llu_base_url": body.base_url,
        "llu_account_id": account_id,
        "llu_expires": (body.expires_ms or 0) / 1000,
        "status": "ok",
    }
    if creating:
        changes["created_at"] = time.time()
    store.save_account(account_id, **changes)


_LLU_ERRORS: dict[int | str, dict[str, str]] = {
    401: {"description": "LibreLinkUp rejected the token"},
    403: {"description": "The token belongs to another account"},
    422: {"description": "Invalid identifiers or not a LibreLinkUp host"},
    502: {"description": "LibreLinkUp is unreachable"},
}


@app.post("/devices", responses=_LLU_ERRORS)
def bootstrap(
    body: Bootstrap,
    x_device_id: Annotated[str, Header()],
    store: Annotated[Store, Depends(get_store)],
    http: Annotated[httpx.Client, Depends(get_http)],
    key: Annotated[bytes, Depends(get_key)],
) -> dict[str, str]:
    """First contact of a device, and re-login after a 401: proved by a valid LibreLinkUp token."""
    if not (_ACCOUNT_ID.fullmatch(body.account_id) and _DEVICE_ID.fullmatch(x_device_id)):
        raise HTTPException(status_code=422, detail="invalid identifiers")
    account_id = _verified_account(body.llu, body.account_id, http)
    _save_session(store, key, account_id, body.llu, creating=store.account(account_id) is None)
    device_key = new_device_key()  # re-bootstrapping a device rotates its key
    store.save_device(account_id, x_device_id, key_hash=hash_key(device_key))
    return {"device_key": device_key}


@app.put("/session", responses=_LLU_ERRORS)
def refresh_session(
    body: LluSession,
    caller: Annotated[Caller, Depends(authenticated)],
    store: Annotated[Store, Depends(get_store)],
    http: Annotated[httpx.Client, Depends(get_http)],
    key: Annotated[bytes, Depends(get_key)],
) -> dict[str, str]:
    """The app logged in again: hand the server the fresh token before the old one expires."""
    _verified_account(body, caller.account_id, http)
    _save_session(store, key, caller.account_id, body, creating=False)
    return {"status": "updated"}


@app.post("/register")
def register(
    body: Registration,
    caller: Annotated[Caller, Depends(authenticated)],
    store: Annotated[Store, Depends(get_store)],
) -> dict[str, str]:
    changes: dict[str, Any] = {
        "min_target": body.min_target,
        "max_target": body.max_target,
        "auto_restart": body.auto_restart,
        "settings": body.settings,
    }
    if body.device_token:
        changes["device_token"] = body.device_token
    if body.push_to_start_token:
        changes["push_to_start_token"] = body.push_to_start_token
    if body.activity_token:
        # last_sent_ts reset: the next poll pushes the current reading to the activity at once
        changes.update(live_enabled=True, activity_token=body.activity_token, last_sent_ts=0.0)
        # ponytail: a rotated token of the same activity also resets this clock (rare)
        known: Device | None = store.device(caller.account_id, caller.device_id)
        if known is None or body.activity_token != known.activity_token:
            changes["activity_started_at"] = time.time()
    store.save_device(caller.account_id, caller.device_id, **changes)
    return {"status": "registered"}


@app.post("/unregister")
def unregister(
    caller: Annotated[Caller, Depends(authenticated)],
    store: Annotated[Store, Depends(get_store)],
) -> dict[str, str]:
    """The Dynamic Island switch is off: stop updating and restarting the Live Activity."""
    store.save_device(
        caller.account_id,
        caller.device_id,
        activity_token=None,
        push_to_start_token=None,
        live_enabled=False,
    )
    return {"status": "unregistered"}


@app.post("/snooze")
def snooze(
    body: Snooze,
    caller: Annotated[Caller, Depends(authenticated)],
    store: Annotated[Store, Depends(get_store)],
) -> dict[str, float]:
    """Acknowledging an alert concerns every device of the account."""
    until = time.time() + body.minutes * 60 if body.minutes else 0.0
    store.save_account(caller.account_id, snooze_until=until)
    return {"snooze_until": until}


@app.delete("/device")
def delete_device(
    caller: Annotated[Caller, Depends(authenticated)],
    store: Annotated[Store, Depends(get_store)],
) -> dict[str, str]:
    store.delete_device(caller.account_id, caller.device_id)
    return {"status": "deleted"}


@app.delete("/account")
def delete_account(
    caller: Annotated[Caller, Depends(authenticated)],
    store: Annotated[Store, Depends(get_store)],
) -> dict[str, str]:
    """Erases everything stored about this user: the LibreLinkUp token and all his devices."""
    store.delete_account(caller.account_id)
    return {"status": "deleted"}
