import base64

import pytest
from fakes import ACCOUNT_ID, KEY, store_with
from fastapi.testclient import TestClient

from libreglance import poll_api


class FakePublisher:
    def __init__(self) -> None:
        self.published: list[str] = []

    def publish_all(self, account_ids: list[str]) -> None:
        self.published.extend(account_ids)


def envelope(data: str) -> dict:
    return {"message": {"data": base64.b64encode(data.encode()).decode()}}


@pytest.fixture
def client(monkeypatch):
    store, publisher, polled = store_with(), FakePublisher(), []
    store.save_account("b" * 64, status="expired")

    def fake_poll(account_id, **kwargs):
        polled.append((account_id, kwargs["min_gap_s"]))
        return "ok"

    monkeypatch.setattr(poll_api, "poll_account", fake_poll)
    overrides = {
        poll_api.get_store: lambda: store,
        poll_api.get_publisher: lambda: publisher,
        poll_api.get_http: lambda: None,
        poll_api.get_apns: lambda: None,
        poll_api.get_key: lambda: KEY,
    }
    poll_api.app.dependency_overrides.update(overrides)
    test_client = TestClient(poll_api.app)
    test_client.store, test_client.publisher, test_client.polled = store, publisher, polled
    yield test_client
    poll_api.app.dependency_overrides.clear()


def test_tick_queues_one_message_per_active_account(client):
    response = client.post("/tick")
    assert response.json() == {"queued": 1}
    assert client.publisher.published == [ACCOUNT_ID]  # the expired account is not polled


def test_poll_account_decodes_the_pubsub_message(client):
    response = client.post("/poll-account", json=envelope(ACCOUNT_ID))
    assert response.json() == {"outcome": "ok"}
    assert client.polled == [(ACCOUNT_ID, poll_api.MIN_POLL_GAP_S)]


def test_a_malformed_message_is_rejected(client):
    bad = {"message": {"data": "not base64!"}}
    assert client.post("/poll-account", json=bad).status_code == 400
    assert client.post("/poll-account", json={"message": {}}).status_code == 422


def test_a_failing_poll_answers_2xx_so_pubsub_does_not_redeliver(client, monkeypatch):
    def boom(account_id, **kwargs):
        raise poll_api.LibreLinkUpError("down")

    monkeypatch.setattr(poll_api, "poll_account", boom)
    response = client.post("/poll-account", json=envelope(ACCOUNT_ID))
    assert (response.status_code, response.json()) == (200, {"outcome": "failed"})
