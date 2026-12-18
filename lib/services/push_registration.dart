import 'dart:async';
import 'dart:convert';
import 'dart:io';

import 'package:flutter/services.dart';
import 'package:http/http.dart' as http;

import 'error_log.dart';
import 'http_retry.dart';
import 'librelinkup_service.dart';
import 'storage_service.dart';

/// Public URL of the API (infra/: `terraform output api_url`). Not a secret: every call
/// but `/devices` carries a per-device key issued by the server.
const String pushServerUrl = 'https://libreglance-api-xsq54deg2a-od.a.run.app';

/// Gives a fresh LibreLinkUp session when the server no longer knows this device.
typedef SessionProvider = Future<LluSession?> Function();

/// Everything the push server needs to know about this device: the Live Activity
/// tokens, the device token for alerts, the thresholds and the alert settings.
class PushRegistrar {
  PushRegistrar(
    this._storage, {
    http.Client? client,
    this.serverUrl = pushServerUrl,
    this._sessionProvider,
  }) : _client = client ?? http.Client();
  final StorageService _storage;
  final http.Client _client;
  final String serverUrl;
  final SessionProvider? _sessionProvider;

  static const _channel = MethodChannel('libreglance/push');

  /// Asks iOS for the device token (delivered through the channel, or returned at once).
  Future<void> start() async {
    if (!Platform.isIOS) return;
    _channel.setMethodCallHandler((call) async {
      if (call.method == 'token') await onDeviceToken(call.arguments as String);
    });
    final token = await _channel.invokeMethod<String>('register');
    if (token != null) await onDeviceToken(token);
  }

  /// Live Activity push token: new activity, or token rotated by iOS.
  Future<void> onToken(String token) =>
      _store(token, _storage.readActivityToken, _storage.saveActivityToken);

  Future<void> onPushToStartToken(String token) => _store(
    token,
    _storage.readPushToStartToken,
    _storage.savePushToStartToken,
  );

  Future<void> onDeviceToken(String token) =>
      _store(token, _storage.readDeviceToken, _storage.saveDeviceToken);

  Future<void> _store(
    String token,
    Future<String?> Function() read,
    Future<void> Function(String) save,
  ) async {
    if (token == await read()) return;
    await save(token);
    await sync();
  }

  /// Null when registered or when there is nothing to register yet.
  Future<String?> sync() async {
    final activity = await _storage.readActivityToken();
    final pushToStart = await _storage.readPushToStartToken();
    final device = await _storage.readDeviceToken();
    if (activity == null && pushToStart == null && device == null) return null;
    final thresholds = await _storage.readThresholds();
    final error = await _call('POST', '/register', {
      'min_target': thresholds.min,
      'max_target': thresholds.max,
      'auto_restart': await _storage.readAutoRestart(),
      'settings': (await _storage.readAlertSettings()).toJson(),
      'activity_token': ?activity,
      'push_to_start_token': ?pushToStart,
      'device_token': ?device,
    });
    _lastSyncFailed = error != null;
    if (error == null && device != null) {
      await _storage.saveFlag(serverAlertsFlag, true);
    }
    return error;
  }

  bool _lastSyncFailed = false;

  /// For app resume: each register resets the Live Activity push, so only retry a failed one.
  Future<String?> resyncIfFailed() async => _lastSyncFailed ? sync() : null;

  /// The Dynamic Island switch is off: stop updating and restarting the Live Activity.
  Future<String?> unregister() async {
    await _storage.deleteActivityToken();
    return _call('POST', '/unregister', null);
  }

  /// Snooze the alerts on the server; null or zero clears it.
  Future<String?> snooze(Duration? duration) =>
      _call('POST', '/snooze', {'minutes': duration?.inMinutes ?? 0});

  /// Called after every successful LibreLinkUp login: hands the server a fresh session
  /// (or creates this device on it), then sends the tokens and settings.
  Future<String?> connect(LluSession session) async {
    final error = await _guard(() async {
      final identity = await _storage.readServerIdentity();
      if (identity != null && identity.accountId == session.accountId) {
        final res = await _send('PUT', '/session', session.toJson(), identity);
        if (res.statusCode == 200) return null;
        if (res.statusCode != 401) return _httpError(res);
      }
      return _bootstrap(session);
    });
    return error ?? await sync();
  }

  /// Logout: this device leaves the server (the account stays for its other devices).
  Future<String?> leave() => _forget('DELETE', '/device');

  /// Erases everything the server stores about this user.
  Future<String?> deleteAccount() => _forget('DELETE', '/account');

  Future<String?> _forget(String method, String path) async {
    final error = await _call(method, path, null, bootstrapIfMissing: false);
    await _storage.clearServerIdentity();
    await _storage.saveFlag(serverAlertsFlag, false);
    return error;
  }

  Future<String?>? _bootstrapping;

  /// One bootstrap at a time: each one rotates the device key on the server, so two
  /// concurrent ones could leave us holding the key the server just invalidated.
  Future<String?> _bootstrap(LluSession? known) => _bootstrapping ??=
      _createDevice(known).whenComplete(() => _bootstrapping = null);

  Future<String?> _createDevice(LluSession? known) async {
    final session = known ?? await (_sessionProvider ?? _relogin)();
    if (session == null) return null;
    final deviceId = await _storage.deviceId();
    final res = await retryOnce(
      () => _client.post(
        Uri.parse('$serverUrl/devices'),
        headers: {
          ...freshConnection,
          'Content-Type': 'application/json',
          'X-Device-Id': deviceId,
        },
        body: jsonEncode({
          'account_id': session.accountId,
          'llu': session.toJson(),
        }),
      ),
    );
    if (res.statusCode != 200) return _httpError(res);
    final key = (jsonDecode(res.body) as Map<String, dynamic>)['device_key'];
    await _storage.saveServerIdentity(
      session.accountId,
      deviceId,
      key as String,
    );
    return null;
  }

  Future<LluSession?> _relogin() async {
    final credentials = await _storage.readCredentials();
    if (credentials == null) return null;
    final service = LibreLinkUpService();
    await service.login(credentials.email, credentials.password);
    return service.session;
  }

  /// An authenticated call. A rejected key (or none yet) triggers one bootstrap and a retry.
  Future<String?> _call(
    String method,
    String path,
    Map<String, Object?>? body, {
    bool bootstrapIfMissing = true,
  }) => _guard(() async {
    var identity = await _storage.readServerIdentity();
    for (var attempt = 0; attempt < 2; attempt++) {
      if (identity != null) {
        final res = await _send(method, path, body, identity);
        if (res.statusCode == 200) return null;
        if (res.statusCode != 401) return _httpError(res);
      }
      if (!bootstrapIfMissing || attempt == 1) break;
      final error = await _bootstrap(null);
      if (error != null) return error;
      identity = await _storage.readServerIdentity();
      if (identity == null) return null; // not logged in: nothing to register
    }
    return identity == null ? null : 'Serveur : HTTP 401';
  });

  Future<http.Response> _send(
    String method,
    String path,
    Map<String, Object?>? body,
    ({String accountId, String deviceId, String deviceKey}) identity,
  ) => retryOnce(() async {
    // A request can be sent only once: it is rebuilt for the retry.
    final request = http.Request(method, Uri.parse('$serverUrl$path'))
      ..headers.addAll({
        ...freshConnection,
        'Content-Type': 'application/json',
        'X-Account-Id': identity.accountId,
        'X-Device-Id': identity.deviceId,
        'Authorization': 'Bearer ${identity.deviceKey}',
      });
    if (body != null) request.body = jsonEncode(body);
    return http.Response.fromStream(await _client.send(request));
  });

  String _httpError(http.Response res) {
    final msg = 'Serveur : HTTP ${res.statusCode}';
    unawaited(logError(msg, null, 'push.http'));
    return msg;
  }

  Future<String?> _guard(Future<String?> Function() action) async {
    try {
      return await action();
    } on Exception catch (e, s) {
      await logError(e, s, 'push.guard');
      return 'Serveur injoignable : $e';
    }
  }
}
