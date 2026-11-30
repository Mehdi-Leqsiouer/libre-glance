"""LibreLinkUp client. The server never sees a password: the app logs in and hands over its
session token (valid 180 days), which is all this client uses."""

import hashlib
import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

import httpx

# Abbott rejects old versions (HTTP 403, status 920 with `minimumVersion`): the client then
# raises its own version, and the poller remembers the new value (see `Globals.llu_version`).
VERSION = "4.16.0"
# Regional hosts (api.libreview.io, api-eu.libreview.io, api-fr...): the app tells us which one
# to call, so only these are accepted (the server must not call arbitrary URLs).
_HOST = re.compile(r"^https://api(-[a-z0-9]{2,6})?\.libreview\.io$")


def is_llu_host(base_url: str) -> bool:
    return bool(_HOST.fullmatch(base_url))


class LibreLinkUpError(Exception):
    pass


class SensorWarmingUp(LibreLinkUpError):
    """A new sensor has no measurement yet: expected, not a failure."""


class SessionExpired(LibreLinkUpError):
    """LibreLinkUp rejected the token: the user has to open the app to log in again."""


@dataclass(frozen=True)
class Reading:
    value: int
    trend: int  # 1 = falling fast ... 5 = rising fast
    timestamp: datetime  # UTC


@dataclass(frozen=True)
class LibreAlarms:
    """Alarm thresholds (mg/dL) configured in the patient's LibreLink app."""

    low: int | None
    high: int | None
    urgent_low: int | None


@dataclass(frozen=True)
class Snapshot:
    reading: Reading
    patient: str
    sensor_start: datetime | None
    alarms: LibreAlarms | None


@dataclass(frozen=True)
class Session:
    token: str
    account_id: str
    base_url: str


def parse_timestamp(raw: str) -> datetime:
    """LibreView format "M/d/yyyy h:mm:ss a"; `FactoryTimestamp` is in UTC."""
    return datetime.strptime(raw.strip(), "%m/%d/%Y %I:%M:%S %p").replace(tzinfo=UTC)


def account_id(user_id: str) -> str:
    return hashlib.sha256(user_id.encode()).hexdigest()


def _version_key(version: str) -> tuple[int, ...]:
    return tuple(int(part) for part in re.findall(r"\d+", version))


def parse_sensor_start(sensor: object) -> datetime | None:
    """`connection.sensor.a` is the activation time in unix seconds."""
    activated = sensor.get("a") if isinstance(sensor, dict) else None
    return datetime.fromtimestamp(activated, UTC) if isinstance(activated, int | float) else None


def in_warmup(sensor: object, sensor_start: datetime | None, now: datetime) -> bool:
    """The sensor reports nothing during its warm-up (`sensor.w` minutes, 60 by default)."""
    if sensor_start is None:
        return False
    minutes = sensor.get("w") if isinstance(sensor, dict) else None
    warmup = minutes if isinstance(minutes, int | float) else 60
    return now < sensor_start + timedelta(minutes=warmup)


def parse_alarms(rules: object) -> LibreAlarms | None:
    """The patient's own LibreLink alarm thresholds: low `l`, high `h`, fixed urgent low `f`."""
    if not isinstance(rules, dict):
        return None

    def threshold(key: str) -> int | None:
        rule = rules.get(key)
        value = rule.get("th") if isinstance(rule, dict) else None
        return round(value) if isinstance(value, int | float) else None

    alarms = LibreAlarms(low=threshold("l"), high=threshold("h"), urgent_low=threshold("f"))
    return alarms if alarms != LibreAlarms(None, None, None) else None


def parse_reading(measurement: dict) -> Reading | None:
    value = measurement.get("Value")
    raw_time = measurement.get("FactoryTimestamp")
    if not isinstance(value, int | float) or not isinstance(raw_time, str):
        return None
    trend = measurement.get("TrendArrow")
    return Reading(
        value=round(value),
        trend=trend if isinstance(trend, int) and 1 <= trend <= 5 else 3,
        timestamp=parse_timestamp(raw_time),
    )


class LibreLinkUpClient:
    def __init__(self, http: httpx.Client, session: Session, version: str = VERSION) -> None:
        if not is_llu_host(session.base_url):
            raise LibreLinkUpError("not a LibreLinkUp host")
        self._http = http
        self._session = session
        self.version = max(version, VERSION, key=_version_key)

    def _get(self, path: str) -> httpx.Response:
        """GET, raising the version once when Abbott asks for a newer app version."""
        for attempt in range(2):
            response = self._http.get(
                f"{self._session.base_url}{path}",
                headers={
                    "product": "llu.ios",
                    "version": self.version,
                    "Content-Type": "application/json",
                    "Authorization": f"Bearer {self._session.token}",
                    "Account-Id": self._session.account_id,
                },
            )
            minimum = _minimum_version(response)
            if minimum and attempt == 0 and _version_key(minimum) > _version_key(self.version):
                self.version = minimum
                continue
            break
        if response.status_code == 401 or (response.status_code == 403 and not minimum):
            raise SessionExpired(f"{path} -> HTTP {response.status_code}")
        if minimum:
            raise LibreLinkUpError(f"LibreLinkUp requires app version {minimum}")
        if response.is_error:
            raise LibreLinkUpError(f"{path} -> HTTP {response.status_code} {response.text[:200]}")
        return response

    def verified_account_id(self) -> str:
        """The account id LibreLinkUp itself attributes to this token (never trust the client's)."""
        user = self._get("/user").json().get("data", {}).get("user")
        user_id = user.get("id") if isinstance(user, dict) else None
        if not isinstance(user_id, str):
            raise LibreLinkUpError("unexpected /user response")
        return account_id(user_id)

    def latest(self, now: datetime | None = None) -> Snapshot:
        """What the first followed connection currently reports."""
        connections = self._get("/llu/connections").json().get("data")
        if not isinstance(connections, list) or not connections:
            raise LibreLinkUpError("no followed patient on this account")
        first = connections[0]
        sensor_start = parse_sensor_start(first.get("sensor"))
        reading = parse_reading(first.get("glucoseMeasurement") or {})
        if reading is None:
            if in_warmup(first.get("sensor"), sensor_start, now or datetime.now(UTC)):
                raise SensorWarmingUp("sensor warming up")
            raise LibreLinkUpError("no usable glucose measurement")
        name = f"{first.get('firstName', '')} {first.get('lastName', '')}".strip()
        return Snapshot(reading, name, sensor_start, parse_alarms(first.get("alarmRules")))


def _minimum_version(response: httpx.Response) -> str | None:
    """`{"status": 920, "data": {"minimumVersion": "4.17.0"}}`, returned with HTTP 403."""
    try:
        body = response.json()
    except ValueError:
        return None
    data = body.get("data") if isinstance(body, dict) else None
    minimum = data.get("minimumVersion") if isinstance(data, dict) else None
    return minimum if isinstance(minimum, str) and re.fullmatch(r"\d+(\.\d+)*", minimum) else None
