import httpx
import pytest
from fakes import DEVICE_ID, KEY, FakeStore, ok
from fastapi.testclient import TestClient

from libreglance import api
from libreglance.crypto import decrypt
from libreglance.llu import account_id

LLU_URL = "https://api-eu.libreview.io"
TOKEN = "llu-token-123456789012"
ACCOUNT = account_id("real-user")
SESSION = {"token": TOKEN, "base_url": LLU_URL, "expires_ms": 1_900_000_000_000}
BOOTSTRAP = {"account_id": ACCOUNT, "llu": SESSION}
DEVICE = {"X-Device-Id": DEVICE_ID}
BODY = {"activity_token": "t" * 20, "min_target": 70, "max_target": 180}


class FakeLlu:
    """LibreLinkUp's /llu/user: `user_id` is who it says the token belongs to."""

    def __init__(self) -> None:
        self.user_id, self.status, self.requests = "real-user", 200, []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.status != 200:
            return httpx.Response(self.status)
        return ok({"data": {"user": {"id": self.user_id}}})


@pytest.fixture
def client():
    store, llu = FakeStore(), FakeLlu()
    http = httpx.Client(transport=httpx.MockTransport(llu))
    api.app.dependency_overrides[api.get_store] = lambda: store
    api.app.dependency_overrides[api.get_key] = lambda: KEY
    api.app.dependency_overrides[api.get_http] = lambda: http
    test_client = TestClient(api.app)
    test_client.store, test_client.llu = store, llu
    yield test_client
    api.app.dependency_overrides.clear()


@pytest.fixture
def auth(client):
    """Headers of a device that went through the bootstrap."""
    device_key = client.post("/devices", json=BOOTSTRAP, headers=DEVICE).json()["device_key"]
    return {**DEVICE, "X-Account-Id": ACCOUNT, "Authorization": f"Bearer {device_key}"}


def test_bootstrap_stores_an_encrypted_session_and_returns_a_device_key(client):
    response = client.post("/devices", json=BOOTSTRAP, headers=DEVICE)

    assert response.status_code == 200
    account = client.store.account(ACCOUNT)
    assert TOKEN not in account.llu_token
    assert decrypt(account.llu_token, KEY, context=ACCOUNT) == TOKEN
    assert (account.status, account.llu_base_url) == ("ok", LLU_URL)
    device = client.store.device(ACCOUNT, DEVICE_ID)
    device_key = response.json()["device_key"]
    assert device.key_hash == api.hash_key(device_key) != device_key
    assert client.llu.requests[0].headers["Authorization"] == f"Bearer {TOKEN}"


def test_bootstrap_refuses_an_account_the_token_does_not_belong_to(client):
    client.llu.user_id = "someone-else"
    assert client.post("/devices", json=BOOTSTRAP, headers=DEVICE).status_code == 403
    assert client.store.account(ACCOUNT) is None


def test_bootstrap_refuses_a_token_libreview_rejects(client):
    client.llu.status = 401
    assert client.post("/devices", json=BOOTSTRAP, headers=DEVICE).status_code == 401
    client.llu.status = 500
    assert client.post("/devices", json=BOOTSTRAP, headers=DEVICE).status_code == 502


def test_bootstrap_never_calls_a_host_that_is_not_libreview(client):
    evil = {**BOOTSTRAP, "llu": {**SESSION, "base_url": "https://169.254.169.254"}}
    assert client.post("/devices", json=evil, headers=DEVICE).status_code == 422
    assert client.llu.requests == []


def test_bootstrap_validates_identifiers(client):
    bad_account = {**BOOTSTRAP, "account_id": "nope"}
    assert client.post("/devices", json=bad_account, headers=DEVICE).status_code == 422
    assert client.post("/devices", json=BOOTSTRAP, headers={"X-Device-Id": "x"}).status_code == 422


def test_bootstrapping_again_rotates_the_device_key_and_reopens_the_account(client, auth):
    client.store.save_account(ACCOUNT, status="expired")
    again = client.post("/devices", json=BOOTSTRAP, headers=DEVICE).json()["device_key"]

    assert f"Bearer {again}" != auth["Authorization"]
    assert client.store.account(ACCOUNT).status == "ok"
    assert client.post("/unregister", headers=auth).status_code == 401  # the old key is dead
    assert (
        client.post("/unregister", headers={**auth, "Authorization": f"Bearer {again}"}).status_code
        == 200
    )


def test_every_endpoint_rejects_missing_or_wrong_credentials(client, auth):
    calls = (
        ("POST", "/register", BODY),
        ("POST", "/unregister", None),
        ("POST", "/snooze", {"minutes": 5}),
        ("PUT", "/session", SESSION),
        ("DELETE", "/device", None),
        ("DELETE", "/account", None),
    )
    other_device = {**auth, "X-Device-Id": "another-device-1"}
    wrong_key = {**auth, "Authorization": "Bearer nope"}
    for method, path, body in calls:
        for headers in ({}, DEVICE, wrong_key, other_device):
            response = client.request(method, path, json=body, headers=headers)
            assert response.status_code == 401
    assert client.store.account(ACCOUNT) is not None
    assert client.store.device(ACCOUNT, DEVICE_ID).activity_token is None


def test_a_device_cannot_act_on_another_account(client, auth):
    other = {**auth, "X-Account-Id": account_id("someone-else")}
    assert client.post("/snooze", json={"minutes": 5}, headers=other).status_code == 401


def test_register_a_live_activity(client, auth):
    assert client.post("/register", json=BODY, headers=auth).status_code == 200
    device = client.store.device(ACCOUNT, DEVICE_ID)
    assert device.activity_token == "t" * 20
    assert device.live_enabled is True
    assert device.last_sent_ts == 0
    assert device.activity_started_at > 0
    assert device.key_hash  # registering does not touch the credentials


def test_tokens_arrive_separately_and_settings_are_stored(client, auth):
    thresholds = {"min_target": 65, "max_target": 170}
    settings = {"staleMinutes": 25, "alertDelayMinutes": 10}
    client.post("/register", json={**thresholds, "device_token": "d" * 20}, headers=auth)
    client.post(
        "/register",
        json={**thresholds, "push_to_start_token": "p" * 20, "settings": settings},
        headers=auth,
    )

    device = client.store.device(ACCOUNT, DEVICE_ID)
    assert (device.device_token, device.push_to_start_token) == ("d" * 20, "p" * 20)
    assert device.activity_token is None
    assert device.live_enabled is False
    assert device.settings == settings
    assert (device.min_target, device.max_target) == (65, 170)


def test_the_activity_clock_only_restarts_on_a_new_token(client, auth):
    client.post("/register", json=BODY, headers=auth)
    started = client.store.device(ACCOUNT, DEVICE_ID).activity_started_at
    client.store.save_device(ACCOUNT, DEVICE_ID, activity_started_at=started - 1000)

    client.post("/register", json=BODY, headers=auth)  # same token, e.g. thresholds changed
    assert client.store.device(ACCOUNT, DEVICE_ID).activity_started_at == started - 1000

    client.post("/register", json={**BODY, "activity_token": "n" * 20}, headers=auth)
    assert client.store.device(ACCOUNT, DEVICE_ID).activity_started_at > started - 1000


def test_register_validates_the_payload(client, auth):
    assert client.post("/register", json={**BODY, "min_target": 5}, headers=auth).status_code == 422
    short = {**BODY, "activity_token": "short"}
    assert client.post("/register", json=short, headers=auth).status_code == 422


def test_unregister_stops_the_live_activity_but_keeps_alerts(client, auth):
    client.post("/register", json={**BODY, "device_token": "d" * 20}, headers=auth)
    assert client.post("/unregister", headers=auth).status_code == 200

    device = client.store.device(ACCOUNT, DEVICE_ID)
    assert (device.activity_token, device.live_enabled) == (None, False)
    assert device.device_token == "d" * 20


def test_snooze_belongs_to_the_account_and_zero_clears_it(client, auth):
    client.post("/snooze", json={"minutes": 30}, headers=auth)
    assert client.store.account(ACCOUNT).snooze_until > 0
    client.post("/snooze", json={"minutes": 0}, headers=auth)
    assert client.store.account(ACCOUNT).snooze_until == 0
    assert client.post("/snooze", json={"minutes": 99999}, headers=auth).status_code == 422


def test_refreshing_the_session_replaces_the_token_and_reopens_the_account(client, auth):
    client.store.save_account(ACCOUNT, status="expired")
    fresh = {**SESSION, "token": "fresh-token-1234567890123"}

    assert client.put("/session", json=fresh, headers=auth).status_code == 200
    account = client.store.account(ACCOUNT)
    assert decrypt(account.llu_token, KEY, context=ACCOUNT) == fresh["token"]
    assert account.status == "ok"


def test_a_refreshed_session_must_still_be_the_same_account(client, auth):
    client.llu.user_id = "someone-else"
    assert client.put("/session", json=SESSION, headers=auth).status_code == 403
    assert decrypt(client.store.account(ACCOUNT).llu_token, KEY, context=ACCOUNT) == TOKEN


def test_deleting_the_device_keeps_the_others(client, auth):
    client.store.save_device(ACCOUNT, "other-device-1", key_hash="h")
    assert client.delete("/device", headers=auth).status_code == 200
    assert client.store.device(ACCOUNT, DEVICE_ID) is None
    assert client.store.device(ACCOUNT, "other-device-1") is not None


def test_deleting_the_account_erases_everything(client, auth):
    client.store.save_device(ACCOUNT, "other-device-1", key_hash="h")
    assert client.delete("/account", headers=auth).status_code == 200
    assert client.store.account(ACCOUNT) is None
    assert client.store.devices(ACCOUNT) == []
