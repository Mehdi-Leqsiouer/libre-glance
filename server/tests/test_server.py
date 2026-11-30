from datetime import UTC, datetime, timedelta

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from fakes import LLU_URL, NOW, connections_payload, llu_http, ok

from libreglance.apns import ApnsClient, ApnsResult
from libreglance.llu import (
    VERSION,
    LibreAlarms,
    LibreLinkUpClient,
    LibreLinkUpError,
    SensorWarmingUp,
    Session,
    SessionExpired,
    account_id,
    is_llu_host,
    parse_alarms,
    parse_reading,
    parse_sensor_start,
    parse_timestamp,
)

SESSION = Session("llu-token-123456789012", "b" * 64, LLU_URL)
ALARMS = {"l": {"th": 60}, "h": {"th": 240}, "f": {"th": 55}}


def _p8() -> str:
    key = ec.generate_private_key(ec.SECP256R1())
    return key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode()


def test_timestamp_is_utc_and_not_zero_padded():
    assert parse_timestamp("1/2/2026 12:30:00 PM") == datetime(2026, 1, 2, 12, 30, tzinfo=UTC)
    assert parse_timestamp("1/2/2026 12:00:00 AM").hour == 0


def test_account_id_is_sha256_hex():
    assert account_id("abc") == ("ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad")


def test_unusable_measurements_are_skipped():
    assert parse_reading({"TrendArrow": 3}) is None
    assert parse_reading({"Value": 100, "FactoryTimestamp": "1/2/2026 1:00:00 PM"}).trend == 3


def test_sensor_start_is_read_from_unix_seconds():
    assert parse_sensor_start({"a": 1_700_000_000}) == datetime.fromtimestamp(1_700_000_000, UTC)
    assert parse_sensor_start(None) is None
    assert parse_sensor_start({"sn": "x"}) is None


def test_alarm_rules_are_read_defensively():
    assert parse_alarms({"l": {"th": 60.4}, "h": {"th": 240}}) == LibreAlarms(60, 240, None)
    assert parse_alarms({"c": True}) is None
    assert parse_alarms(None) is None


def test_only_libreview_hosts_are_ever_called():
    for host in (
        "https://api.libreview.io",
        "https://api-eu.libreview.io",
        "https://api-fr.libreview.io",
    ):
        assert is_llu_host(host)
    for host in (
        "http://api-eu.libreview.io",
        "https://evil.example.com",
        "https://api-eu.libreview.io.evil.com",
        "https://api-eu.libreview.io/path",
        "https://169.254.169.254",
    ):
        assert not is_llu_host(host)
    with pytest.raises(LibreLinkUpError, match="host"):
        LibreLinkUpClient(
            llu_http(lambda r: ok({})), Session("t" * 20, "b" * 64, "https://evil.example.com")
        )


def test_latest_sends_the_users_token_and_parses_the_connection():
    seen: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        payload = connections_payload(126, alarms=ALARMS, sensor={"a": 1_700_000_000})
        return ok(payload)

    snapshot = LibreLinkUpClient(llu_http(respond), SESSION).latest()

    assert (snapshot.reading.value, snapshot.patient) == (126, "Ada L")
    assert snapshot.sensor_start == datetime.fromtimestamp(1_700_000_000, UTC)
    assert snapshot.alarms == LibreAlarms(60, 240, 55)
    request = seen[0]
    assert str(request.url) == f"{LLU_URL}/llu/connections"
    assert request.headers["Authorization"] == f"Bearer {SESSION.token}"
    assert request.headers["Account-Id"] == SESSION.account_id
    assert request.headers["version"] == VERSION


def test_a_rejected_token_means_the_session_expired():
    for status in (401, 403):
        client = LibreLinkUpClient(llu_http(lambda r, s=status: httpx.Response(s)), SESSION)
        with pytest.raises(SessionExpired):
            client.latest()


def test_other_http_errors_are_not_an_expired_session():
    client = LibreLinkUpClient(llu_http(lambda r: httpx.Response(500)), SESSION)
    with pytest.raises(LibreLinkUpError) as excinfo:
        client.latest()
    assert not isinstance(excinfo.value, SessionExpired)


def _too_old(minimum: str, until: str):
    """LibreLinkUp refuses every version below `until` with HTTP 403 + status 920."""

    def respond(request: httpx.Request) -> httpx.Response:
        asked = tuple(int(p) for p in request.headers["version"].split("."))
        if asked < tuple(int(p) for p in until.split(".")):
            return httpx.Response(403, json={"status": 920, "data": {"minimumVersion": minimum}})
        return ok(connections_payload(110))

    return respond


def test_the_client_raises_its_version_when_abbott_demands_it():
    client = LibreLinkUpClient(llu_http(_too_old("4.99.0", "4.99.0")), SESSION)
    assert client.latest().reading.value == 110
    assert client.version == "4.99.0"


def test_a_version_that_stays_refused_is_a_readable_error_not_an_expired_session():
    always_refused = _too_old("9.0.0", "99.0.0")  # asks for 9.0.0 but wants 99.0.0
    client = LibreLinkUpClient(llu_http(always_refused), SESSION)
    with pytest.raises(LibreLinkUpError, match="requires app version") as excinfo:
        client.latest()
    assert not isinstance(excinfo.value, SessionExpired)


def test_the_client_never_goes_back_to_an_older_version_than_the_known_one():
    client = LibreLinkUpClient(llu_http(lambda r: ok(connections_payload())), SESSION, "4.50.0")
    assert client.version == "4.50.0"


def test_the_account_is_the_one_libreview_attributes_to_the_token():
    responder = lambda r: ok({"data": {"user": {"id": "real-user-id"}}})  # noqa: E731
    client = LibreLinkUpClient(llu_http(responder), SESSION)
    assert client.verified_account_id() == account_id("real-user-id")


def test_a_sensor_in_its_warmup_has_no_measurement_and_that_is_expected():
    now = datetime.fromtimestamp(NOW, UTC)

    def client_for(started: datetime) -> LibreLinkUpClient:
        payload = connections_payload(None, sensor={"a": started.timestamp(), "w": 60})
        return LibreLinkUpClient(llu_http(lambda r: ok(payload)), SESSION)

    with pytest.raises(SensorWarmingUp):
        client_for(now - timedelta(minutes=20)).latest(now)

    with pytest.raises(LibreLinkUpError, match="no usable") as excinfo:
        client_for(now - timedelta(minutes=90)).latest(now)
    assert not isinstance(excinfo.value, SensorWarmingUp)


def test_empty_connections_is_a_readable_error():
    client = LibreLinkUpClient(llu_http(lambda r: ok({"data": []})), SESSION)
    with pytest.raises(LibreLinkUpError, match="no followed patient"):
        client.latest()


def _apns(statuses: dict[str, tuple[int, dict]]):
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        status, body = statuses[request.url.host]
        return httpx.Response(status, json=body)

    client = ApnsClient(
        httpx.Client(transport=httpx.MockTransport(handler)),
        _p8(),
        "KEYID12345",
        "TEAMID1234",
        "com.example.app",
    )
    return client, calls


def _aps(request: httpx.Request) -> dict:
    return httpx.Response(200, content=request.content).json()["aps"]


def test_apns_live_activity_update_shape_and_signed_token():
    client, calls = _apns({"api.push.apple.com": (200, {})})
    result = client.send_live_activity("tok", {"glucose": 100}, stale_in_s=600, now=NOW)

    assert result is ApnsResult.OK
    request = calls[0]
    assert request.url.path == "/3/device/tok"
    assert request.headers["apns-push-type"] == "liveactivity"
    assert request.headers["apns-topic"] == "com.example.app.push-type.liveactivity"
    header = jwt.get_unverified_header(request.headers["authorization"].removeprefix("bearer "))
    assert (header["alg"], header["kid"]) == ("ES256", "KEYID12345")
    aps = _aps(request)
    assert aps["event"] == "update"
    assert aps["content-state"] == {"glucose": 100}
    assert aps["stale-date"] == NOW + 600


def test_apns_start_and_end_live_activity():
    client, calls = _apns({"api.push.apple.com": (200, {})})
    client.start_live_activity("pts", {"glucose": 1}, activity_id="ID-1", stale_in_s=60, now=NOW)
    client.end_live_activity("tok", {"glucose": 1}, now=NOW)

    start, end = (_aps(c) for c in calls)
    assert start["event"] == "start"
    assert start["attributes-type"] == "LiveActivitiesAppAttributes"
    assert start["attributes"] == {"id": "ID-1"}
    assert start["alert"]["body"]
    assert (end["event"], end["dismissal-date"]) == ("end", NOW)


def test_apns_alert_shape_normal_and_critical():
    client, calls = _apns({"api.push.apple.com": (200, {})})
    client.send_alert("dev", title="T", body="B", kind="low", critical=False, now=NOW)
    client.send_alert("dev", title="T", body="B", kind="urgentLow", critical=True, now=NOW)

    normal, critical = calls
    assert normal.headers["apns-push-type"] == "alert"
    assert normal.headers["apns-topic"] == "com.example.app"
    assert normal.headers["apns-collapse-id"] == "low"
    assert _aps(normal)["interruption-level"] == "time-sensitive"
    assert _aps(normal)["category"] == "glucose_alert"
    aps = _aps(critical)
    assert aps["interruption-level"] == "critical"
    assert aps["sound"] == {"critical": 1, "name": "default", "volume": 1.0}


def test_apns_falls_back_to_sandbox_then_reports_invalid_token():
    client, calls = _apns(
        {
            "api.push.apple.com": (400, {"reason": "BadDeviceToken"}),
            "api.sandbox.push.apple.com": (200, {}),
        }
    )
    assert client.send_live_activity("t", {}, stale_in_s=1, now=NOW) is ApnsResult.OK
    assert [c.url.host for c in calls] == ["api.push.apple.com", "api.sandbox.push.apple.com"]

    gone, _ = _apns(
        {
            "api.push.apple.com": (400, {"reason": "BadDeviceToken"}),
            "api.sandbox.push.apple.com": (410, {"reason": "Unregistered"}),
        }
    )
    assert gone.send_live_activity("t", {}, stale_in_s=1, now=NOW) is ApnsResult.INVALID_TOKEN
