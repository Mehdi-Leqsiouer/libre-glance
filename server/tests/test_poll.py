import hashlib
import uuid
from datetime import UTC, datetime

import httpx
from fakes import (
    ACCOUNT_ID,
    DEVICE_ID,
    KEY,
    NOW,
    FakeApns,
    connections_payload,
    llu_http,
    ok,
    store_with,
)

from libreglance.apns import ApnsResult
from libreglance.llu import Reading
from libreglance.poll import (
    ACTIVITY_ID,
    EXPIRED_MESSAGE,
    RESTART_AFTER_S,
    START_RETRY_S,
    content_state,
    poll_account,
)
from libreglance.store import Device

TOKEN = "t" * 20
LIBRE = {"l": {"th": 60}, "h": {"th": 240}, "f": {"th": 55}}


def device(device_id: str = DEVICE_ID, **fields) -> Device:
    return Device(device_id, **fields)


def poll(
    *devices: Device,
    value: int | None = 126,
    age_min: int = 0,
    alarms: dict | None = None,
    sensor: dict | None = None,
    apns: FakeApns | None = None,
    store=None,
    account: dict | None = None,
    responder=None,
    min_gap_s: int = 0,
):
    store = store or store_with(*devices, account=account)
    apns = apns or FakeApns()
    payload = connections_payload(value, age_min=age_min, alarms=alarms, sensor=sensor)
    http = llu_http(responder or (lambda request: ok(payload)))
    outcome = poll_account(
        ACCOUNT_ID, store=store, apns=apns, http=http, key=KEY, now=NOW, min_gap_s=min_gap_s
    )
    return outcome, apns, store


def saved(store, device_id: str = DEVICE_ID) -> Device:
    return store.device(ACCOUNT_ID, device_id)


def test_content_state_matches_the_swift_keys():
    r = Reading(126, 4, datetime(2026, 11, 23, 15, 5, 9, tzinfo=UTC))
    assert content_state(r, device(min_target=70, max_target=180), "Ada") == {
        "glucose": 126,
        "trend": 4,
        "timestampMs": 1_795_446_309_000,
        "minTarget": 70,
        "maxTarget": 180,
        "patient": "Ada",
    }


def test_activity_id_is_the_uuid5_the_plugin_uses_for_glucose():
    # Step by step port of LiveActivitiesPlugin.uuid5(namespace:name:) (Swift)
    namespace = uuid.UUID("6ba7b810-9dad-11d1-80b4-00c04fd430c8")
    digest = bytearray(hashlib.sha1(namespace.bytes + b"glucose").digest()[:16])
    digest[6] = (digest[6] & 0x0F) | 0x50
    digest[8] = (digest[8] & 0x3F) | 0x80
    assert str(uuid.UUID(bytes=bytes(digest))).upper() == ACTIVITY_ID


def test_nothing_registered_does_nothing():
    calls = []

    def responder(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return ok({})

    outcome, apns, _ = poll(device(), responder=responder)
    assert outcome == "nothing registered"
    assert apns.calls == [] and calls == []  # LibreLinkUp is not even called


def test_unknown_or_expired_accounts_are_skipped():
    outcome, _, _ = poll(device(device_token=TOKEN), account={"status": "expired"})
    assert outcome == "inactive account"
    empty = store_with()
    empty.delete_account(ACCOUNT_ID)
    assert poll(store=empty)[0] == "inactive account"


def test_a_token_registered_before_live_enabled_existed_is_still_updated():
    outcome, apns, _ = poll(device(activity_token=TOKEN))
    assert outcome.endswith("pushed 126")
    assert apns.names() == ["send_live_activity"]


def test_live_activity_update_then_no_duplicate_push():
    _, _, store = poll(device(live_enabled=True, activity_token=TOKEN))
    assert saved(store).last_sent_ts == NOW
    outcome, apns, _ = poll(store=store)
    assert outcome.endswith("no new reading")
    assert apns.calls == []


def test_failed_update_is_retried_and_not_marked_sent():
    outcome, _, store = poll(
        device(live_enabled=True, activity_token=TOKEN),
        apns=FakeApns(send_live_activity=ApnsResult.FAILED),
    )
    assert "retry" in outcome
    assert saved(store).last_sent_ts == 0


def test_invalid_activity_token_triggers_an_automatic_restart():
    outcome, apns, store = poll(
        device(live_enabled=True, activity_token=TOKEN, push_to_start_token="p" * 20),
        apns=FakeApns(send_live_activity=ApnsResult.INVALID_TOKEN),
    )
    assert apns.names() == ["send_live_activity", "start_live_activity"]
    assert apns.calls[1][1]["activity_id"] == ACTIVITY_ID
    assert saved(store).activity_token is None
    assert saved(store).last_start_at == NOW
    assert outcome.endswith("restarted the Live Activity")


def test_no_restart_when_disabled_or_without_a_push_to_start_token():
    base = dict(live_enabled=True, activity_token=TOKEN)
    for extra in ({"push_to_start_token": "p" * 20, "auto_restart": False}, {}):
        _, apns, _ = poll(
            device(**base, **extra), apns=FakeApns(send_live_activity=ApnsResult.INVALID_TOKEN)
        )
        assert "start_live_activity" not in apns.names()


def test_restart_is_not_repeated_within_the_retry_delay():
    outcome, apns, _ = poll(
        device(live_enabled=True, push_to_start_token="p" * 20, last_start_at=NOW - 60)
    )
    assert "waiting" in outcome
    assert apns.calls == []
    waited = device(
        live_enabled=True, push_to_start_token="p" * 20, last_start_at=NOW - START_RETRY_S
    )
    assert poll(waited)[0].endswith("restarted the Live Activity")


def test_activity_is_replaced_before_the_8_hour_limit():
    outcome, apns, store = poll(
        device(
            live_enabled=True,
            activity_token=TOKEN,
            push_to_start_token="p" * 20,
            activity_started_at=NOW - RESTART_AFTER_S,
        )
    )
    assert apns.names() == ["start_live_activity", "end_live_activity"]
    assert saved(store).activity_token is None
    assert outcome.endswith("restarted the Live Activity")


def test_a_young_activity_is_just_updated():
    young = device(
        live_enabled=True,
        activity_token=TOKEN,
        push_to_start_token="p" * 20,
        activity_started_at=NOW - 3600,
    )
    assert poll(young)[1].names() == ["send_live_activity"]


def test_low_reading_sends_an_alert_once_until_the_cooldown():
    _, apns, store = poll(device(device_token=TOKEN), value=60)
    assert apns.names() == ["send_alert"]
    assert apns.calls[0][1]["kind"] == "low"
    assert "low" in saved(store).last_fired

    assert poll(store=store, value=60)[1].calls == []


def test_undelivered_alert_is_retried_at_the_next_poll():
    _, _, store = poll(
        device(device_token=TOKEN), value=60, apns=FakeApns(send_alert=ApnsResult.FAILED)
    )
    assert saved(store).last_fired == {}
    assert poll(store=store, value=60)[1].names() == ["send_alert"]


def test_invalid_device_token_is_cleared():
    _, _, store = poll(
        device(device_token=TOKEN),
        value=60,
        apns=FakeApns(send_alert=ApnsResult.INVALID_TOKEN),
    )
    assert saved(store).device_token is None


def test_alert_settings_and_critical_mode_come_from_the_registration():
    assert poll(device(device_token=TOKEN, settings={"lowEnabled": False}), value=60)[1].calls == []

    critical = device(device_token=TOKEN, settings={"criticalEnabled": True})
    _, apns, _ = poll(critical, value=50)
    assert apns.calls[0][1]["kind"] == "urgentLow"
    assert apns.calls[0][1]["critical"] is True

    high = device(device_token=TOKEN, settings={"criticalEnabled": True, "highEnabled": True})
    _, apns, _ = poll(high, value=250)
    assert apns.calls[0][1]["critical"] is False  # only the hypoglycemia alerts are critical


def test_stale_alert_fires_even_without_a_new_reading():
    stale = device(device_token=TOKEN, live_enabled=True, activity_token=TOKEN, last_sent_ts=NOW)
    _, apns, _ = poll(stale, age_min=20)
    assert apns.names() == ["send_alert"]  # and no duplicate Live Activity push
    assert apns.calls[0][1]["kind"] == "stale"


def test_a_warming_up_sensor_is_not_an_error():
    sensor = {"a": NOW - 20 * 60, "w": 60}
    outcome, apns, _ = poll(device(device_token=TOKEN), value=None, sensor=sensor)
    assert outcome == "sensor warming up"
    assert apns.calls == []


def test_librelink_thresholds_replace_the_own_ones_only_when_chosen():
    # 65 is below our own minimum (70) but above LibreLink's low alarm (60)
    own = device(device_token=TOKEN)
    assert poll(own, value=65, alarms=LIBRE)[1].names() == ["send_alert"]

    chosen = {"useLibreThresholds": True}
    assert poll(device(device_token=TOKEN, settings=chosen), value=65, alarms=LIBRE)[1].calls == []
    low = poll(device(device_token=TOKEN, settings=chosen), value=58, alarms=LIBRE)
    assert low[1].calls[0][1]["kind"] == "low"
    urgent = poll(device(device_token=TOKEN, settings=chosen), value=54, alarms=LIBRE)
    assert urgent[1].calls[0][1]["kind"] == "urgentLow"


def test_librelink_high_threshold_and_live_activity_range():
    chosen = device(
        device_token=TOKEN,
        live_enabled=True,
        activity_token=TOKEN,
        settings={"useLibreThresholds": True, "highEnabled": True},
    )
    _, apns, _ = poll(chosen, value=200, alarms=LIBRE)
    assert "send_alert" not in apns.names()  # 200 < 240
    pushed = next(info for name, info in apns.calls if name == "send_live_activity")
    assert (pushed["content"]["minTarget"], pushed["content"]["maxTarget"]) == (60, 240)

    _, apns, _ = poll(chosen, value=250, alarms=LIBRE)
    assert apns.calls[0][1]["kind"] == "high"


def test_missing_librelink_values_fall_back_to_the_own_thresholds():
    def chosen() -> Device:
        return device(device_token=TOKEN, settings={"useLibreThresholds": True})

    assert poll(chosen(), value=65)[1].names() == ["send_alert"]
    assert poll(chosen(), value=65, alarms={"c": True})[1].names() == ["send_alert"]


def test_the_snooze_is_shared_by_every_device_of_the_account():
    a, b = device("dev-a", device_token="a" * 20), device("dev-b", device_token="b" * 20)
    assert poll(a, b, value=60, account={"snooze_until": NOW + 600})[1].calls == []


def test_one_librelinkup_call_serves_every_device():
    requests = []

    def responder(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return ok(connections_payload(60))

    a, b = device("dev-a", device_token="a" * 20), device("dev-b", device_token="b" * 20)
    _, apns, _ = poll(a, b, responder=responder)
    assert len(requests) == 1
    assert [info["token"] for _, info in apns.calls] == ["a" * 20, "b" * 20]


def test_a_backup_device_only_rings_when_nobody_reacted():
    me = device("dev-me", device_token="a" * 20)
    backup = device("dev-bk", device_token="b" * 20, settings={"alertDelayMinutes": 10})
    _, apns, store = poll(me, backup, value=60)
    assert [info["token"] for _, info in apns.calls] == ["a" * 20]
    assert saved(store, "dev-bk").since == {"low": NOW}


def test_an_expired_session_marks_the_account_and_tells_the_user():
    outcome, apns, store = poll(
        device(device_token=TOKEN), responder=lambda request: httpx.Response(401)
    )
    assert outcome == "session expired"
    assert store.account(ACCOUNT_ID).status == "expired"
    assert apns.calls[0][1]["body"] == EXPIRED_MESSAGE
    assert ACCOUNT_ID not in store.active_account_ids()


def test_a_version_demanded_by_abbott_is_remembered_for_the_next_polls(caplog):
    def responder(request: httpx.Request) -> httpx.Response:
        if request.headers["version"] != "4.99.0":
            return httpx.Response(403, json={"status": 920, "data": {"minimumVersion": "4.99.0"}})
        return ok(connections_payload())

    _, _, store = poll(device(device_token=TOKEN), responder=responder)
    assert store.globals().llu_version == "4.99.0"
    assert "LibreLinkUp version raised to 4.99.0" in caplog.text  # the monitoring alert matches it


def test_the_account_is_not_polled_twice_within_the_minimum_gap():
    outcome, _, store = poll(device(device_token=TOKEN), value=60)
    assert store.account(ACCOUNT_ID).last_polled_at == NOW
    again, apns, _ = poll(store=store, min_gap_s=30)
    assert again == "polled a moment ago"
    assert apns.calls == []
