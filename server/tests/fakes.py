import json
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any

import httpx

from libreglance.apns import ApnsResult
from libreglance.crypto import encrypt
from libreglance.llu import Reading
from libreglance.store import Account, Device, Globals

NOW = 1_800_000_000
KEY = bytes(range(32))  # test-only encryption key
ACCOUNT_ID = "a" * 64
DEVICE_ID = "device-one-1"
LLU_URL = "https://api-eu.libreview.io"


def reading(value: int = 126, trend: int = 3, age_min: int = 0, now: int = NOW) -> Reading:
    return Reading(value, trend, datetime.fromtimestamp(now - age_min * 60, UTC))


class FakeStore:
    """In-memory Store with the semantics of FirestoreStore (field-level merges)."""

    def __init__(self) -> None:
        self._accounts: dict[str, Account] = {}
        self._devices: dict[str, dict[str, Device]] = {}
        self._globals = Globals()

    def account(self, account_id: str) -> Account | None:
        return self._accounts.get(account_id)

    def save_account(self, account_id: str, **changes: Any) -> None:
        self._accounts[account_id] = replace(self._accounts.get(account_id, Account()), **changes)

    def delete_account(self, account_id: str) -> None:
        self._accounts.pop(account_id, None)
        self._devices.pop(account_id, None)

    def active_account_ids(self) -> list[str]:
        return [i for i, a in self._accounts.items() if a.status == "ok"]

    def devices(self, account_id: str) -> list[Device]:
        return list(self._devices.get(account_id, {}).values())

    def device(self, account_id: str, device_id: str) -> Device | None:
        return self._devices.get(account_id, {}).get(device_id)

    def save_device(self, account_id: str, device_id: str, **changes: Any) -> None:
        devices = self._devices.setdefault(account_id, {})
        devices[device_id] = replace(devices.get(device_id, Device(device_id)), **changes)

    def delete_device(self, account_id: str, device_id: str) -> None:
        self._devices.get(account_id, {}).pop(device_id, None)

    def globals(self) -> Globals:
        return self._globals

    def save_globals(self, **changes: Any) -> None:
        self._globals = replace(self._globals, **changes)


def store_with(*devices: Device, account: dict[str, Any] | None = None) -> FakeStore:
    """A store holding one account (`ACCOUNT_ID`) with an encrypted LibreLinkUp token."""
    store = FakeStore()
    store.save_account(
        ACCOUNT_ID,
        llu_token=encrypt("llu-token-123456789012", KEY, context=ACCOUNT_ID),
        llu_base_url=LLU_URL,
        llu_account_id=ACCOUNT_ID,
        **{"status": "ok", **(account or {})},
    )
    for device in devices:
        store.save_device(
            ACCOUNT_ID,
            device.device_id,
            **{k: v for k, v in vars(device).items() if k != "device_id"},
        )
    return store


def connections_payload(
    value: int | None = 126,
    *,
    age_min: int = 0,
    now: int = NOW,
    alarms: dict | None = None,
    sensor: dict | None = None,
) -> dict:
    """A LibreLinkUp `/llu/connections` body."""
    stamp = datetime.fromtimestamp(now - age_min * 60, UTC).strftime("%m/%d/%Y %I:%M:%S %p")
    measurement = (
        {"Value": value, "TrendArrow": 3, "FactoryTimestamp": stamp} if value is not None else None
    )
    connection: dict[str, Any] = {"patientId": "p", "firstName": "Ada", "lastName": "L"}
    if measurement:
        connection["glucoseMeasurement"] = measurement
    if alarms:
        connection["alarmRules"] = alarms
    if sensor:
        connection["sensor"] = sensor
    return {"data": [connection]}


def llu_http(responder) -> httpx.Client:
    """An httpx client whose LibreLinkUp answers come from `responder(request) -> Response`."""
    return httpx.Client(transport=httpx.MockTransport(responder))


def ok(body: dict) -> httpx.Response:
    return httpx.Response(200, content=json.dumps(body))


class FakeApns:
    """Records every call; `results` maps a method name to the result it returns."""

    def __init__(self, **results: ApnsResult) -> None:
        self.results = results
        self.calls: list[tuple[str, dict]] = []

    def _record(self, name: str, **info) -> ApnsResult:
        self.calls.append((name, info))
        return self.results.get(name, ApnsResult.OK)

    def send_live_activity(self, token, content, *, stale_in_s, now):
        return self._record("send_live_activity", token=token, content=content)

    def start_live_activity(self, token, content, *, activity_id, stale_in_s, now):
        return self._record("start_live_activity", token=token, activity_id=activity_id)

    def end_live_activity(self, token, content, *, now):
        return self._record("end_live_activity", token=token)

    def send_alert(self, token, *, title, body, kind, critical, now):
        return self._record(
            "send_alert", token=token, kind=kind, title=title, body=body, critical=critical
        )

    def names(self) -> list[str]:
        return [name for name, _ in self.calls]
