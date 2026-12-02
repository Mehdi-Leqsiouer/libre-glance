# LibreGlance

Minimal Flutter app (iOS + Android) that reads real-time glucose from the **LibreLinkUp** API and shows it in the iOS **Dynamic Island / Live Activity**, in the app, and in a home-screen widget.

> Unofficial. Not affiliated with Abbott. Not a medical device: never use it for treatment decisions.

## Status

| Step | Scope | State |
|------|-------|-------|
| 1 | Flutter project, LibreLinkUp client, models, parsing tests | done |
| 2 | Main screen (login, live value, 4h chart, thresholds, Live Activity toggle) | done |
| 3 | iOS ActivityKit / Dynamic Island, Android notification, background refresh | done (iOS device test pending) |

## Layout

```
lib/models/     data models + LibreView timestamp / trend parsing
lib/services/   LibreLinkUp client, storage, Live Activity, alerts, background refresh
lib/ui/         login, home and alerts screens
lib/widgets/    glucose card, 4h chart
```

## Develop

```
flutter pub get
flutter analyze
flutter test
```

Credentials are entered in the app and kept in the platform secure storage. Never commit them.
The API `version` header is the constant `libreLinkUpVersion` in `lib/services/librelinkup_service.dart`.

## iOS setup (already applied in the repo)

- **Extension target** `LibreGlanceLiveActivity` (`ios/LibreGlanceLiveActivity/`), embedded in `Runner`, iOS 16.2+.
- **App Group** `group.com.datally.libreglance` on both targets (`Runner.entitlements`, `LibreGlanceLiveActivity.entitlements`). Enable it for your team in Signing & Capabilities and keep the id in sync with `appGroupId` in `lib/services/live_activity_manager.dart`.
- **`NSSupportsLiveActivities = YES`** in `Runner/Info.plist` and the extension `Info.plist`.
- **Background**: `UIBackgroundModes` (`fetch`, `processing`) and `BGTaskSchedulerPermittedIdentifiers` (`com.datally.libreglance.refresh`) in `Info.plist`. iOS decides when the task runs and it is rare, so background refreshes are best effort (the app also refreshes every minute in the foreground and on resume). Reliable updates with the app closed come from the push server below.
- **Push**: `aps-environment` in `Runner.entitlements` and `NSSupportsLiveActivitiesFrequentUpdates` in `Info.plist` (Push Notifications is enabled on the App ID by automatic signing).
- The `live_activities` plugin requires the attributes type to be named `LiveActivitiesAppAttributes`. The app passes values through the App Group `UserDefaults` (keys: `glucose`, `trend`, `timestamp`, `min`, `max`, `patient`); the server's pushes fill `ContentState` instead (same fields, see `server/libreglance/poll.py`). The extension shows whichever holds the newest reading.
- Test on a real iPhone (14 Pro or later for the Dynamic Island): toggle the switch, then check the lock screen and the island.

## Alerts

Local notifications, evaluated after every refresh (app open, and the iOS background task when iOS allows it). Each alert is a switch in the in-app Alerts screen (bell icon): urgent low (own threshold, ignores snooze), low (uses the min threshold), rapid fall, high (off by default), data loss (no recent reading, configurable delay). Cooldowns avoid repeats, snooze is available from the notification actions and the app, and the last 50 alerts are kept in a history. The decision logic is the pure function in `lib/services/alert_engine.dart` (tested).

Sensor expiry: a reminder 24 h before the end of the sensor (activation date from the graph payload, `activeSensors[0].sensor.a`; lifetime configurable, 15 days by default as for the FreeStyle Libre 2 Plus; `sensor.pt` is the same for 14 and 15 day models, so it cannot tell them apart). The remaining time is also shown on the main screen. During the sensor warm-up (`sensor.w`, 60 min) there is no measurement: the app shows a countdown and the server skips the poll instead of failing.

**Own thresholds or LibreLink's**: the connection payload carries the alarm thresholds set in the patient's LibreLink app (`alarmRules`: low `l`, high `h`, fixed urgent low `f`). The switch "Utiliser les seuils de LibreLink" makes them replace the thresholds of the main screen and the urgent low threshold, in the app, in the Live Activity and on the server (which reads them at every poll). Any value LibreLink does not give falls back to your own; your own thresholds are kept and come back when the switch is off.

**Live Activity ended by iOS** (8 h limit): iOS only lets an app start a Live Activity in the foreground, so the background task can only send one notification asking to reopen the app, which recreates it. Silent restarts would need a server and push-to-start.

**Server alerts (reliable)**: once the app has registered with the push server (see below), the server evaluates the same alerts every minute and sends them as APNs notifications, even with the app closed. The app then stops evaluating them locally (no duplicates). Every setting of the Alerts screen (thresholds, urgent low, rapid fall, high, data loss delay, sensor expiry, critical mode) is sent to the server whenever it changes, and the snooze buttons (in the app and on the notification) reach it too. The logic lives in `server/libreglance/alerts.py`, a port of `alert_engine.dart` with the same test cases: change both together. Server alerts are not in the in-app history.

**Local alerts (fallback)**: until the device is registered, or on a phone without the server, alerts run in the app at each refresh, and in the iOS background task, which runs at its own pace (about every 15 min at best): a low can be detected late, or not at all if the app stays closed for long.

**Critical alerts (opt-in, off by default)**: ring through silent mode and Do Not Disturb for the two low alerts. The code is ready (`criticalEnabled`, interruption level `critical`) but it needs Apple's Critical Alerts entitlement:
1. Request it with Apple's "Critical Alerts entitlement request" form.
2. Once granted, enable the capability on the App ID `com.datally.libreGlance`.
3. Add `com.apple.developer.usernotifications.critical-alerts` = `true` to `ios/Runner/Runner.entitlements`. Do not add it before approval: signing would fail.

Other alerts use time-sensitive notifications, which pass Focus modes but not the silent switch.

## History and statistics

Every refresh (app and background task) stores the readings locally for 30 days, in 15 min bins (`HistoryStore`, a plain JSON file in the app support directory). The Statistics screen (bar chart icon) shows 24 h / 7 / 14 / 30 days: time below / in / above the target range, mean, standard deviation, CV, min / max and coverage. The history starts when this feature is installed, and gaps are periods where nothing could refresh.

The same screen lists the alarms the patient's device raised (`GET /llu/connections/{id}/logbook`, about 10 days): counts of low and high alarms over the selected period and the latest events. `alarmType` 1 is a low alarm and 2 a high one (inferred from the values: 56-69 mg/dL and 241-500 mg/dL); any other value is shown as a plain alarm. The logbook's other entries are not alarms and are ignored.

## Push server (Live Activity updates with the app closed)

`server/` (Python, `uv`) and `infra/` (Terraform, GCP project `libre-glance`, `europe-west9`). Multi-account: any LibreLinkUp user can connect, and the server never sees a password.

- **Sign-in:** the app logs in to LibreLinkUp itself and sends the resulting session token (`POST /devices`, with the base URL and the account id). The server checks the token against LibreLinkUp (`/llu/user`; the claimed account id is never trusted, and only `*.libreview.io` hosts are called), stores it encrypted (AES-256-GCM, key in Secret Manager, bound to the account id) and answers with a per-device key (only its sha256 is stored). Every other call carries `X-Account-Id`, `X-Device-Id` and `Authorization: Bearer <device key>`. The app refreshes the token at each login (`PUT /session`) and bootstraps again on a 401.
- **Polling:** Cloud Scheduler calls the private service `libreglance-poll` (`POST /tick`, OIDC) every minute. `/tick` queues one Pub/Sub message per active account, and a push subscription (OIDC) delivers each to `POST /poll-account`, so the workers scale with the number of accounts. One LibreLinkUp call per account serves all its devices: due alerts go out as APNs `alert` notifications to each device token, and a new reading as an APNs `liveactivity` update. When LibreLinkUp rejects the token, the account is marked `expired` and the user is notified to reopen the app. When Abbott demands a newer app version (403 + 920), the server raises its `version` header by itself.
- **API:** `POST /register` (tokens, thresholds, alert settings), `/unregister` (Dynamic Island off), `/snooze` (shared by the account's devices), `DELETE /device` (logout), `DELETE /account` ("Supprimer mes données"). The public URL is hardcoded in `lib/services/push_registration.dart`.
- **Backup phone:** the alert setting "Délai avant sonnerie" makes a device ring only once a condition has lasted that long, so a second phone stays silent when someone snoozed in the meantime.

State lives in Firestore (`accounts/{id}/devices/{id}`), secrets in Secret Manager (never in Terraform state or the repo). Production and sandbox APNs are both tried, so TestFlight and Xcode builds work.

Deploy (first time):

```
cd infra && terraform init
terraform apply -target=google_project_service.apis -target=google_secret_manager_secret.secrets

# Secret values, added out of band:
openssl rand -base64 32 | gcloud secrets versions add token-encryption-key --data-file=- --project libre-glance
gcloud secrets versions add apns-key-p8 --data-file=/path/to/AuthKey_9583USS5C2.p8 --project libre-glance

IMAGE=europe-west9-docker.pkg.dev/libre-glance/libreglance/server:v1
gcloud builds submit server --tag $IMAGE --project libre-glance
terraform apply -var image=$IMAGE                       # Cloud Run API + poll service + Pub/Sub + scheduler
terraform output api_url
```

If `api_url` ever changes, update `pushServerUrl` in the app. Losing `token-encryption-key` only forces every user to reopen the app (sessions are re-sent at login). To ship a new server version, rebuild the image with a new tag and re-apply with it.

**Automatic restart** (iOS 17.2+, switch "Relancer automatiquement" under the Dynamic Island switch, on by default): the app also registers its push-to-start token. About 7 h 40 after an activity was registered, the server starts a new one remotely and ends the old one, and it starts one when the current token is rejected (the user dismissed it, or iOS ended it). The new activity gets the same id as the plugin's `glucose` activity (`ACTIVITY_ID` in `poll.py`), so reopening the app updates it instead of creating a duplicate. The app must be woken by iOS to report the new activity's token: it listens to the token streams from `main()` for that. A restart is retried every 10 min at most. Turning the Dynamic Island switch off calls `/unregister` and stops the restarts.

Limits: restarting works only if iOS launches the app for the remotely started activity, which depends on iOS. The notification actions (snooze) need the category the app registers at launch.

Develop: `cd server && uv run ruff check . && uv run pytest`.

### CI/CD (GitHub Actions)

`.github/workflows/server.yml`: on a pull request touching `server/` or `infra/`, it runs ruff and pytest, then `terraform plan`. On `main`, it also builds the image (tag = git SHA), pushes it and runs `terraform apply`. GitHub gets short-lived tokens through Workload Identity Federation (`infra/cicd.tf`), so no key is stored anywhere. One-time setup:

```
gcloud storage buckets create gs://libre-glance-tfstate --project libre-glance --location europe-west9 --uniform-bucket-level-access
gcloud storage buckets update gs://libre-glance-tfstate --versioning
cd infra && terraform init -migrate-state                 # moves the local state to the bucket
terraform apply -var image=$IMAGE                         # creates the deployer service account and the WIF pool
terraform output                                          # github_wif_provider, github_deployer_sa
```

Then add two repository variables (not secrets): `WIF_PROVIDER` = `github_wif_provider` and `DEPLOYER_SA` = `github_deployer_sa`. Secret values (`token-encryption-key`, `apns-key-p8`) still go in with `gcloud secrets versions add`. The app is built by Xcode Cloud, not here.

### Monitoring (`infra/monitoring.tf`)

Email alerts (Cloud Monitoring): HTTP 5xx on a service, more than 5 error log lines in 10 minutes, no `/tick` for 5 minutes (scheduler, Pub/Sub or service down), and "LibreLinkUp version raised" (Abbott demanded a newer version: the server adapted by itself, then update `VERSION` in `server/libreglance/llu.py` and `libreLinkUpVersion` in the app). The address is not in the repo: add the repository variable `ALERT_EMAIL` for CI, and pass `-var alert_email=...` (or `TF_VAR_alert_email`) for a local `terraform apply`. A new Google API or deployer role is applied locally first, as the CI cannot grant itself rights.

## Android

The same toggle shows a silent, persistent, low-priority notification (`CustomLiveActivityManager.kt`) with value + trend arrow. Notification permission is requested on first use. Periodic refresh via WorkManager (15 min minimum on Android).

## Xcode Cloud (push on `main` -> TestFlight)

`ios/ci_scripts/ci_post_clone.sh` installs Flutter (pinned `FLUTTER_VERSION`, keep it equal to `flutter --version` locally), sets the build number from `CI_BUILD_NUMBER` and generates the gitignored iOS files. The workflow itself (start condition, archive, TestFlight post-action) is configured in Xcode (Report navigator > Cloud).

## TestFlight

1. Set a unique bundle id and team in Xcode.
2. `flutter build ipa --release`
3. Upload `build/ios/ipa/*.ipa` with Transporter (or `xcrun altool`), then add testers in App Store Connect > TestFlight.
