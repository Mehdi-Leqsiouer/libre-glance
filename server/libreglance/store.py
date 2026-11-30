"""Firestore model: accounts/{account_id}, with a `devices` subcollection, and one globals doc.

An account is one LibreLinkUp user (id = sha256 of the LibreLinkUp user id, no personal data).
Its devices are the app installs of that user: each has its own tokens, settings and cooldowns,
while the LibreLinkUp session and the snooze are shared.
"""

from dataclasses import dataclass, field, fields
from typing import Any, Protocol


@dataclass
class Device:
    """One app install."""

    device_id: str = ""
    key_hash: str = ""  # sha256 of the device key; the key itself is only in the app's keychain
    # Live Activity
    activity_token: str | None = None
    push_to_start_token: str | None = None
    live_enabled: bool = False  # the user turned the Dynamic Island switch on
    auto_restart: bool = True
    activity_started_at: float = 0.0  # when the current activity token was first registered
    last_start_at: float = 0.0  # last push-to-start, to avoid restart loops
    last_sent_ts: float = 0.0  # epoch seconds of the last reading pushed
    # Alerts
    device_token: str | None = None
    settings: dict[str, Any] = field(default_factory=dict)  # AlertSettings.toJson()
    last_fired: dict[str, float] = field(default_factory=dict)
    since: dict[str, float] = field(default_factory=dict)  # when each condition started
    min_target: int = 70
    max_target: int = 180

    @property
    def wants_updates(self) -> bool:
        return bool(self.live_enabled or self.activity_token or self.device_token)

    @property
    def live(self) -> bool:
        return bool(self.live_enabled or self.activity_token)


@dataclass
class Account:
    """A LibreLinkUp user, shared by all of his devices."""

    llu_token: str = ""  # encrypted (see crypto.py)
    llu_base_url: str = ""  # regional API host, e.g. https://api-eu.libreview.io
    llu_account_id: str = ""  # the `Account-Id` header value (sha256 of the LibreLinkUp user id)
    llu_expires: float = 0.0  # epoch seconds
    status: str = "ok"  # "ok", or "expired" once LibreLinkUp rejected the token
    patient: str = ""
    snooze_until: float = 0.0
    last_polled_at: float = 0.0
    created_at: float = 0.0


@dataclass
class Globals:
    llu_version: str = ""  # raised automatically when Abbott demands a newer app version


class Store(Protocol):
    def account(self, account_id: str) -> Account | None: ...

    def save_account(self, account_id: str, **changes: Any) -> None:
        """Merge the given fields into the account (created when missing)."""

    def delete_account(self, account_id: str) -> None:
        """Erase the account and all its devices."""

    def active_account_ids(self) -> list[str]: ...

    def devices(self, account_id: str) -> list[Device]: ...

    def device(self, account_id: str, device_id: str) -> Device | None: ...

    def save_device(self, account_id: str, device_id: str, **changes: Any) -> None: ...

    def delete_device(self, account_id: str, device_id: str) -> None: ...

    def globals(self) -> Globals: ...

    def save_globals(self, **changes: Any) -> None: ...


_ACCOUNT_FIELDS = {f.name for f in fields(Account)}
_DEVICE_FIELDS = {f.name for f in fields(Device)} - {"device_id"}


class FirestoreStore:
    def __init__(self, client: Any) -> None:
        self._client = client
        self._accounts = client.collection("accounts")
        self._globals = client.document("libreglance/globals")

    # Field-level merge everywhere: the API and the poller write different fields of the same
    # document concurrently, and a map field must be replaced, not merged.
    @staticmethod
    def _set(ref: Any, changes: dict[str, Any]) -> None:
        ref.set(changes, merge=list(changes))

    def account(self, account_id: str) -> Account | None:
        snap = self._accounts.document(account_id).get()
        if not snap.exists:
            return None
        return Account(**{k: v for k, v in (snap.to_dict() or {}).items() if k in _ACCOUNT_FIELDS})

    def save_account(self, account_id: str, **changes: Any) -> None:
        self._set(self._accounts.document(account_id), changes)

    def delete_account(self, account_id: str) -> None:
        ref = self._accounts.document(account_id)
        for device in ref.collection("devices").stream():
            device.reference.delete()
        ref.delete()

    def active_account_ids(self) -> list[str]:
        query = self._accounts.where("status", "==", "ok")
        return [doc.id for doc in query.stream()]

    def devices(self, account_id: str) -> list[Device]:
        docs = self._accounts.document(account_id).collection("devices").stream()
        return [_device(doc.id, doc.to_dict() or {}) for doc in docs]

    def device(self, account_id: str, device_id: str) -> Device | None:
        snap = self._accounts.document(account_id).collection("devices").document(device_id).get()
        return _device(snap.id, snap.to_dict() or {}) if snap.exists else None

    def save_device(self, account_id: str, device_id: str, **changes: Any) -> None:
        ref = self._accounts.document(account_id).collection("devices").document(device_id)
        self._set(ref, changes)

    def delete_device(self, account_id: str, device_id: str) -> None:
        self._accounts.document(account_id).collection("devices").document(device_id).delete()

    def globals(self) -> Globals:
        data = self._globals.get().to_dict() or {}
        return Globals(**{k: v for k, v in data.items() if k in {f.name for f in fields(Globals)}})

    def save_globals(self, **changes: Any) -> None:
        self._set(self._globals, changes)


def _device(device_id: str, data: dict[str, Any]) -> Device:
    return Device(device_id, **{k: v for k, v in data.items() if k in _DEVICE_FIELDS})
