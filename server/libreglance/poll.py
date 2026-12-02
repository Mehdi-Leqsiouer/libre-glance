import logging
import uuid
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any, Protocol

import httpx

from .alerts import LABELS, Kind, Settings, evaluate, message, sensor_time_left
from .apns import ApnsClient, ApnsResult
from .crypto import decrypt
from .llu import (
    VERSION,
    LibreAlarms,
    LibreLinkUpClient,
    Reading,
    SensorWarmingUp,
    Session,
    SessionExpired,
    Snapshot,
)
from .store import Device, Store

log = logging.getLogger(__name__)

# iOS flags the activity as stale when nothing newer arrives within this delay.
STALE_IN_S = 10 * 60
# iOS ends a Live Activity after 8 h: replace it a little before.
RESTART_AFTER_S = 7 * 3600 + 40 * 60
# Wait this long for the app to report the token of a remotely started activity.
START_RETRY_S = 10 * 60
# Same id as the live_activities plugin gives the activity "glucose" (UUIDv5, DNS namespace).
ACTIVITY_ID = str(uuid.uuid5(uuid.NAMESPACE_DNS, "glucose")).upper()
CRITICAL_KINDS = (Kind.URGENT_LOW, Kind.LOW)
RESTARTED = "restarted the Live Activity"
EXPIRED_MESSAGE = "Connexion à LibreLinkUp expirée : ouvre LibreGlance pour te reconnecter."


class _DeviceStore(Protocol):
    def save(self, **changes: Any) -> None: ...


class _Scoped:
    """Saves into one device of one account, so the per-device code just says `store.save(...)`."""

    def __init__(self, store: Store, account_id: str, device_id: str) -> None:
        self._store, self._account_id, self._device_id = store, account_id, device_id

    def save(self, **changes: Any) -> None:
        self._store.save_device(self._account_id, self._device_id, **changes)


def content_state(reading: Reading, device: Device, patient: str) -> dict:
    """Must match `LibreGlanceLiveActivity.ContentState` (Swift, Codable keys)."""
    return {
        "glucose": reading.value,
        "trend": reading.trend,
        "timestampMs": int(reading.timestamp.timestamp() * 1000),
        "minTarget": device.min_target,
        "maxTarget": device.max_target,
        "patient": patient,
    }


def poll_account(
    account_id: str,
    *,
    store: Store,
    apns: ApnsClient,
    http: httpx.Client,
    key: bytes,
    now: int,
    min_gap_s: int = 0,
) -> str:
    """One poll: a single LibreLinkUp call, then every device of the account is served."""
    account = store.account(account_id)
    if account is None or account.status != "ok":
        return "inactive account"
    if now - account.last_polled_at < min_gap_s:
        return "polled a moment ago"
    devices = [d for d in store.devices(account_id) if d.wants_updates]
    if not devices:
        return "nothing registered"

    known_version = store.globals().llu_version or VERSION
    llu = LibreLinkUpClient(
        http,
        Session(
            decrypt(account.llu_token, key, context=account_id),
            account.llu_account_id,
            account.llu_base_url,
        ),
        known_version,
    )
    try:
        snap = llu.latest(datetime.fromtimestamp(now, UTC))
    except SensorWarmingUp:
        return "sensor warming up"
    except SessionExpired:
        store.save_account(account_id, status="expired")
        _tell_session_expired(apns, devices, now)
        return "session expired"
    finally:
        if llu.version != known_version:  # Abbott demanded a newer version: remember it
            log.warning("LibreLinkUp version raised to %s", llu.version)
            store.save_globals(llu_version=llu.version)

    store.save_account(account_id, last_polled_at=now, patient=snap.patient)
    outcomes = []
    for device in devices:
        outcome = _poll_device(apns, store, account_id, device, account.snooze_until, snap, now)
        outcomes.append(f"{device.device_id[:6]}: {outcome}")
    return "; ".join(outcomes)


def _poll_device(
    apns: ApnsClient,
    store: Store,
    account_id: str,
    device: Device,
    snooze_until: float,
    snap: Snapshot,
    now: int,
) -> str:
    scoped = _Scoped(store, account_id, device.device_id)
    settings = Settings.from_dict(device.settings)
    device, settings = with_libre_thresholds(device, settings, snap.alarms)
    outcomes = []
    if device.device_token:
        outcomes.append(_alerts(apns, scoped, device, settings, snooze_until, snap, now))
    if device.live:
        outcomes.append(_live_activity(apns, scoped, device, snap.reading, snap.patient, now))
    return ", ".join(outcomes)


def _tell_session_expired(apns: ApnsClient, devices: list[Device], now: int) -> None:
    for device in devices:
        if device.device_token:
            apns.send_alert(
                device.device_token,
                title="LibreGlance",
                body=EXPIRED_MESSAGE,
                kind="session",
                critical=False,
                now=now,
            )


def with_libre_thresholds(
    device: Device, settings: Settings, alarms: LibreAlarms | None
) -> tuple[Device, Settings]:
    """When the user picked LibreLink's alarm thresholds, they replace his own."""
    if not (settings.use_libre_thresholds and alarms):
        return device, settings
    return (
        replace(
            device,
            min_target=alarms.low or device.min_target,
            max_target=alarms.high or device.max_target,
        ),
        replace(settings, urgent_low=alarms.urgent_low or settings.urgent_low),
    )


def _alerts(
    apns: ApnsClient,
    store: _DeviceStore,
    device: Device,
    settings: Settings,
    snooze_until: float,
    snap: Snapshot,
    now: int,
) -> str:
    when = datetime.fromtimestamp(now, UTC)
    result = evaluate(
        snap.reading,
        min_target=device.min_target,
        max_target=device.max_target,
        settings=settings,
        last_fired=device.last_fired,
        snooze_until=snooze_until or None,
        now=when,
        sensor_start=snap.sensor_start,
        since=device.since,
    )
    last_fired = result.last_fired
    sent: list[str] = []
    for kind in result.fire:
        sensor_left = sensor_time_left(snap.sensor_start, settings, when)
        outcome = apns.send_alert(
            device.device_token or "",
            title=LABELS[kind],
            body=message(kind, snap.reading, snap.patient, when, sensor_left),
            kind=kind.value,
            critical=settings.critical_enabled and kind in CRITICAL_KINDS,
            now=now,
        )
        if outcome is ApnsResult.OK:
            sent.append(kind.value)
            continue
        last_fired.pop(kind.value, None)  # not delivered: try again at the next poll
        if outcome is ApnsResult.INVALID_TOKEN:
            store.save(device_token=None)
            break
    if last_fired != device.last_fired or result.since != device.since:
        store.save(last_fired=last_fired, since=result.since)
    return f"alerts {sent}" if sent else "no alert"


def _live_activity(
    apns: ApnsClient, store: _DeviceStore, device: Device, reading: Reading, patient: str, now: int
) -> str:
    content = content_state(reading, device, patient)
    token = device.activity_token
    can_restart = bool(device.auto_restart and device.push_to_start_token)

    near_limit = device.activity_started_at and now - device.activity_started_at >= RESTART_AFTER_S
    if token and can_restart and near_limit:
        outcome = _restart(apns, store, device, content, now)
        if outcome == RESTARTED:
            apns.end_live_activity(token, content, now=now)  # the old one is about to expire
            store.save(activity_token=None, activity_started_at=0.0)
            return outcome
        # not restarted yet (retry delay, failure): keep updating the current one

    if token:
        outcome = _update(apns, store, device, token, content, reading, now)
        if outcome is not None:
            return outcome
        # token no longer valid (ended by iOS or by the user): try a restart below

    return _restart(apns, store, device, content, now) if can_restart else "no Live Activity"


def _update(
    apns: ApnsClient,
    store: _DeviceStore,
    device: Device,
    token: str,
    content: dict,
    reading: Reading,
    now: int,
) -> str | None:
    """None when the activity token is no longer valid (and was cleared)."""
    if reading.timestamp.timestamp() <= device.last_sent_ts:
        return "no new reading"
    result = apns.send_live_activity(token, content, stale_in_s=STALE_IN_S, now=now)
    if result is ApnsResult.OK:
        store.save(last_sent_ts=reading.timestamp.timestamp())
        return f"pushed {reading.value}"
    if result is ApnsResult.FAILED:
        return "push failed, will retry"
    store.save(activity_token=None)
    return None


def _restart(apns: ApnsClient, store: _DeviceStore, device: Device, content: dict, now: int) -> str:
    if now - device.last_start_at < START_RETRY_S:
        return "waiting for the restarted Live Activity"
    result = apns.start_live_activity(
        device.push_to_start_token or "",
        content,
        activity_id=ACTIVITY_ID,
        stale_in_s=STALE_IN_S,
        now=now,
    )
    if result is ApnsResult.OK:
        store.save(last_start_at=now, last_sent_ts=0.0)
        return RESTARTED
    if result is ApnsResult.INVALID_TOKEN:
        store.save(push_to_start_token=None)
    return "restart failed"
