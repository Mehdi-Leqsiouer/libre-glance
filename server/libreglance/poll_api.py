"""Private Cloud Run service. Cloud Scheduler calls POST /tick every minute; /tick queues one
message per active account on Pub/Sub, and Pub/Sub pushes each message to POST /poll-account.
Both routes are IAM-protected (OIDC), so there is no public polling route, and the workers
scale out with the number of accounts."""

import base64
import binascii
import logging
import os
import time
from functools import lru_cache
from typing import Annotated, Protocol

import httpx
from fastapi import Depends, FastAPI, HTTPException
from google.cloud import firestore, pubsub_v1
from pydantic import BaseModel

from .apns import ApnsClient
from .crypto import DecryptionError, load_key
from .llu import LibreLinkUpError
from .poll import poll_account
from .store import FirestoreStore, Store

logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
# httpx logs full URLs at INFO, which would put device push tokens in the logs.
logging.getLogger("httpx").setLevel(logging.WARNING)
log = logging.getLogger("libreglance.poll")
app = FastAPI(title="LibreGlance poll")

# A message delivered twice (Pub/Sub is at-least-once) must not poll the account twice.
MIN_POLL_GAP_S = 30


class Publisher(Protocol):
    def publish_all(self, account_ids: list[str]) -> None: ...


class PubSubPublisher:
    def __init__(self, topic_path: str) -> None:
        self._client = pubsub_v1.PublisherClient()
        self._topic = topic_path

    def publish_all(self, account_ids: list[str]) -> None:
        futures = [
            self._client.publish(self._topic, account_id.encode()) for account_id in account_ids
        ]
        for future in futures:
            future.result(timeout=30)


class PushEnvelope(BaseModel):
    """What a Pub/Sub push subscription posts."""

    class Message(BaseModel):
        data: str  # base64 of the account id

    message: Message


@lru_cache(maxsize=1)
def get_store() -> Store:
    return FirestoreStore(firestore.Client())


@lru_cache(maxsize=1)
def get_publisher() -> Publisher:
    return PubSubPublisher(os.environ["POLL_TOPIC"])


@lru_cache(maxsize=1)
def get_http() -> httpx.Client:
    return httpx.Client(http2=True, timeout=15)


@lru_cache(maxsize=1)
def get_key() -> bytes:
    return load_key(os.environ["TOKEN_KEY"])


@lru_cache(maxsize=1)
def get_apns() -> ApnsClient:
    return ApnsClient(
        get_http(),
        key_pem=os.environ["APNS_KEY_P8"],
        key_id=os.environ["APNS_KEY_ID"],
        team_id=os.environ["APNS_TEAM_ID"],
        bundle_id=os.environ["APNS_BUNDLE_ID"],
    )


@app.post("/tick")
def tick(
    store: Annotated[Store, Depends(get_store)],
    publisher: Annotated[Publisher, Depends(get_publisher)],
) -> dict[str, int]:
    account_ids = store.active_account_ids()
    publisher.publish_all(account_ids)
    log.info("queued %d accounts", len(account_ids))
    return {"queued": len(account_ids)}


@app.post("/poll-account", responses={400: {"description": "Malformed Pub/Sub message"}})
def poll_one(
    envelope: PushEnvelope,
    store: Annotated[Store, Depends(get_store)],
    http: Annotated[httpx.Client, Depends(get_http)],
    apns: Annotated[ApnsClient, Depends(get_apns)],
    key: Annotated[bytes, Depends(get_key)],
) -> dict[str, str]:
    try:
        account_id = base64.b64decode(envelope.message.data, validate=True).decode()
    except (binascii.Error, UnicodeDecodeError) as exc:
        raise HTTPException(status_code=400, detail="malformed message") from exc
    now = int(time.time())
    try:
        outcome = poll_account(
            account_id,
            store=store,
            apns=apns,
            http=http,
            key=key,
            now=now,
            min_gap_s=MIN_POLL_GAP_S,
        )
    except (LibreLinkUpError, httpx.HTTPError, DecryptionError):
        # Answering 2xx on purpose: Pub/Sub would redeliver at once, and the next tick polls
        # this account again in a minute anyway.
        log.exception("poll failed for an account")
        return {"outcome": "failed"}
    log.info(outcome)
    return {"outcome": outcome}
