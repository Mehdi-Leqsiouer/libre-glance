import 'dart:convert';

import 'package:flutter_secure_storage/flutter_secure_storage.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:http/http.dart' as http;
import 'package:http/testing.dart';
import 'package:libre_glance/models/alerts.dart';
import 'package:libre_glance/models/glucose.dart';
import 'package:libre_glance/models/thresholds.dart';
import 'package:libre_glance/services/alert_service.dart';
import 'package:libre_glance/services/librelinkup_service.dart';
import 'package:libre_glance/services/push_registration.dart';
import 'package:libre_glance/services/storage_service.dart';

void main() {
  // The error log reaches for a platform channel (path_provider): it needs a binding to fail softly.
  TestWidgetsFlutterBinding.ensureInitialized();

  Future<StorageService> storage(Map<String, String> initial) async {
    // A copy: the mock keeps the map and would mutate the shared fixtures.
    FlutterSecureStorage.setMockInitialValues({...initial});
    return StorageService();
  }

  final session = LluSession(
    token: 'llu-token-123456789012',
    accountId: 'a' * 64,
    baseUrl: 'https://api-eu.libreview.io',
    expiresMs: 1900000000000,
  );

  /// This install already went through the bootstrap.
  final known = {
    'server_account_id': 'a' * 64,
    'server_device_id': 'device-one-1',
    'server_device_key': 'key-1',
    'activity_token': 'tok123',
    'min': '65',
    'max': '170',
  };

  /// A registrar whose HTTP calls are recorded. [answer] decides each response
  /// (default: 200, and a device key for `/devices`).
  (PushRegistrar, List<http.Request>) registrarOf(
    StorageService s, {
    http.Response Function(http.Request)? answer,
    SessionProvider? sessionProvider,
  }) {
    final sent = <http.Request>[];
    final registrar = PushRegistrar(
      s,
      client: MockClient((req) async {
        sent.add(req);
        return (answer ?? _ok)(req);
      }),
      serverUrl: 'https://api.example.run.app',
      sessionProvider: sessionProvider,
    );
    return (registrar, sent);
  }

  test(
    'registers tokens, thresholds, settings and the restart choice',
    () async {
      final s = await storage({
        ...known,
        'push_to_start_token': 'pts456',
        'device_token': 'dev789',
        'auto_restart': '0',
        'alert_settings': jsonEncode(
          const AlertSettings(
            staleMinutes: 25,
            criticalEnabled: true,
            alertDelayMinutes: 10,
          ).toJson(),
        ),
      });
      final (registrar, sent) = registrarOf(s);

      expect(await registrar.sync(), isNull);

      final req = sent.single;
      expect(req.url.toString(), 'https://api.example.run.app/register');
      expect(req.headers['X-Account-Id'], 'a' * 64);
      expect(req.headers['X-Device-Id'], 'device-one-1');
      expect(req.headers['Authorization'], 'Bearer key-1');
      expect(req.headers['Connection'], 'close');
      final body = jsonDecode(req.body) as Map<String, dynamic>;
      expect(body['activity_token'], 'tok123');
      expect(body['push_to_start_token'], 'pts456');
      expect(body['device_token'], 'dev789');
      expect(body['min_target'], 65);
      expect(body['max_target'], 170);
      expect(body['auto_restart'], false);
      expect((body['settings'] as Map)['staleMinutes'], 25);
      expect((body['settings'] as Map)['criticalEnabled'], true);
      expect((body['settings'] as Map)['alertDelayMinutes'], 10);
    },
  );

  test('only sends the tokens it has', () async {
    final s = await storage(
      {...known, 'device_token': 'dev789'}..remove('activity_token'),
    );
    final (registrar, sent) = registrarOf(s);

    await registrar.sync();

    final body = jsonDecode(sent.single.body) as Map<String, dynamic>;
    expect(body.containsKey('activity_token'), isFalse);
    expect(body.containsKey('push_to_start_token'), isFalse);
    expect(body['device_token'], 'dev789');
  });

  test('does nothing until a token is known', () async {
    final (registrar, sent) = registrarOf(
      await storage({...known}..remove('activity_token')),
    );
    expect(await registrar.sync(), isNull);
    expect(sent, isEmpty);
  });

  test(
    'does nothing when there is no identity and nobody is logged in',
    () async {
      final (registrar, sent) = registrarOf(
        await storage({'device_token': 'dev789'}),
        sessionProvider: () async => null,
      );
      expect(await registrar.sync(), isNull);
      expect(sent, isEmpty);
    },
  );

  test('the first call creates this device on the server', () async {
    final s = await storage({'device_token': 'dev789'});
    final (registrar, sent) = registrarOf(
      s,
      sessionProvider: () async => session,
    );

    expect(await registrar.sync(), isNull);

    expect(sent.map((r) => r.url.path), ['/devices', '/register']);
    final bootstrap = sent.first;
    final deviceId = bootstrap.headers['X-Device-Id']!;
    expect(deviceId, hasLength(24));
    expect(jsonDecode(bootstrap.body), {
      'account_id': 'a' * 64,
      'llu': {
        'token': 'llu-token-123456789012',
        'base_url': 'https://api-eu.libreview.io',
        'expires_ms': 1900000000000,
      },
    });
    expect(sent.last.headers['Authorization'], 'Bearer issued-key');
    expect(sent.last.headers['X-Device-Id'], deviceId);
    final identity = await s.readServerIdentity();
    expect(identity?.deviceKey, 'issued-key');
  });

  test('concurrent first calls create the device only once', () async {
    final (registrar, sent) = registrarOf(
      await storage({'device_token': 'dev789'}),
      sessionProvider: () async => session,
    );

    await Future.wait([registrar.sync(), registrar.connect(session)]);

    expect(sent.where((r) => r.url.path == '/devices'), hasLength(1));
  });

  test('a rejected key bootstraps again and retries once', () async {
    var registerCalls = 0;
    final (registrar, sent) = registrarOf(
      await storage(known),
      sessionProvider: () async => session,
      answer: (req) {
        if (req.url.path == '/register' && registerCalls++ == 0) {
          return http.Response('{}', 401);
        }
        return _ok(req);
      },
    );

    expect(await registrar.sync(), isNull);

    expect(sent.map((r) => r.url.path), ['/register', '/devices', '/register']);
    expect(sent.last.headers['Authorization'], 'Bearer issued-key');
  });

  test('a key that stays rejected is reported, not retried forever', () async {
    final (registrar, sent) = registrarOf(
      await storage(known),
      sessionProvider: () async => session,
      answer: (req) =>
          req.url.path == '/devices' ? _ok(req) : http.Response('{}', 401),
    );
    expect(await registrar.sync(), contains('401'));
    expect(sent, hasLength(3));
  });

  test('connect refreshes the session of a known account', () async {
    final (registrar, sent) = registrarOf(await storage(known));

    expect(await registrar.connect(session), isNull);

    expect(sent.first.method, 'PUT');
    expect(sent.first.url.path, '/session');
    expect(sent.map((r) => r.url.path), ['/session', '/register']);
  });

  test('connect creates the device when the account changed', () async {
    final other = LluSession(
      token: 'other-token-1234567890',
      accountId: 'b' * 64,
      baseUrl: session.baseUrl,
    );
    final s = await storage(known);
    final (registrar, sent) = registrarOf(s);

    await registrar.connect(other);

    expect(sent.first.url.path, '/devices');
    expect((await s.readServerIdentity())?.accountId, 'b' * 64);
  });

  test('connect falls back to a bootstrap when the key is rejected', () async {
    final (registrar, sent) = registrarOf(
      await storage(known),
      answer: (req) =>
          req.url.path == '/session' ? http.Response('{}', 401) : _ok(req),
    );
    await registrar.connect(session);
    expect(sent.map((r) => r.url.path), ['/session', '/devices', '/register']);
  });

  test('each token is registered once, and again when it changes', () async {
    final s = await storage({...known}..remove('activity_token'));
    final (registrar, sent) = registrarOf(s);

    await registrar.onToken('activity-one-1');
    await registrar.onToken('activity-one-1');
    await registrar.onToken('activity-two-2');
    await registrar.onPushToStartToken('pts-one-1');
    await registrar.onDeviceToken('device-one-1');

    expect(sent, hasLength(4));
    expect(await s.readPushToStartToken(), 'pts-one-1');
    expect(await s.readDeviceToken(), 'device-one-1');
  });

  test('server alerts take over once the device token is registered', () async {
    final s = await storage(known);
    final (registrar, _) = registrarOf(s);

    await registrar.onToken('activity-one-1');
    expect(await s.readFlag(serverAlertsFlag), isFalse);

    await registrar.onDeviceToken('device-one-1');
    expect(await s.readFlag(serverAlertsFlag), isTrue);
  });

  test('a rejected registration does not hand the alerts over', () async {
    final s = await storage(known);
    final (registrar, _) = registrarOf(
      s,
      answer: (_) => http.Response('{}', 500),
    );

    await registrar.onDeviceToken('device-one-1');

    expect(await s.readFlag(serverAlertsFlag), isFalse);
  });

  test('unregister forgets the activity token and tells the server', () async {
    final s = await storage(known);
    final (registrar, sent) = registrarOf(s);

    expect(await registrar.unregister(), isNull);

    expect(sent.single.url.path, '/unregister');
    expect(await s.readActivityToken(), isNull);
  });

  test('snooze sends the minutes, and zero to clear it', () async {
    final (registrar, sent) = registrarOf(await storage(known));

    await registrar.snooze(const Duration(minutes: 30));
    await registrar.snooze(null);

    expect(sent.map((r) => r.url.path), ['/snooze', '/snooze']);
    expect(jsonDecode(sent[0].body), {'minutes': 30});
    expect(jsonDecode(sent[1].body), {'minutes': 0});
  });

  test('leave removes this device and forgets the identity', () async {
    final s = await storage({...known, serverAlertsFlag: '1'});
    final (registrar, sent) = registrarOf(s);

    expect(await registrar.leave(), isNull);

    expect(sent.single.method, 'DELETE');
    expect(sent.single.url.path, '/device');
    expect(await s.readServerIdentity(), isNull);
    expect(await s.readFlag(serverAlertsFlag), isFalse);
  });

  test(
    'deleting the data erases the account, even if the server is down',
    () async {
      final s = await storage(known);
      final (registrar, sent) = registrarOf(
        s,
        answer: (_) => http.Response('{}', 500),
      );

      expect(await registrar.deleteAccount(), contains('500'));

      expect(sent.single.url.path, '/account');
      expect(await s.readServerIdentity(), isNull);
    },
  );

  test('leaving without an identity does not call the server', () async {
    final (registrar, sent) = registrarOf(
      await storage({}),
      sessionProvider: () async => session,
    );
    expect(await registrar.leave(), isNull);
    expect(sent, isEmpty);
  });

  test('resyncing on resume only retries a registration that failed', () async {
    var status = 500;
    final (registrar, sent) = registrarOf(
      await storage(known),
      answer: (req) => http.Response('{}', status),
    );

    expect(await registrar.resyncIfFailed(), isNull);
    expect(sent, isEmpty);

    await registrar.sync();
    expect(sent, hasLength(1));

    status = 200;
    expect(await registrar.resyncIfFailed(), isNull);
    expect(sent, hasLength(2));

    await registrar.resyncIfFailed();
    expect(sent, hasLength(2));
  });

  test('a dropped connection is retried once before reporting', () async {
    var calls = 0;
    final registrar = PushRegistrar(
      await storage(known),
      client: MockClient((req) async {
        if (++calls == 1) throw http.ClientException('Bad file descriptor');
        return _ok(req);
      }),
      serverUrl: 'https://api.example.run.app',
    );

    expect(await registrar.sync(), isNull);
    expect(calls, 2);
  });

  test('reports a server error and an unreachable server', () async {
    final (broken, _) = registrarOf(
      await storage(known),
      answer: (_) => http.Response('{}', 500),
    );
    expect(await broken.sync(), contains('500'));

    final offline = PushRegistrar(
      await storage(known),
      client: MockClient((_) async => throw http.ClientException('no route')),
    );
    expect(await offline.sync(), contains('injoignable'));
  });

  group('local alerts', () {
    final low = GlucoseMeasurement(
      value: 50,
      trend: Trend.stable,
      timestamp: DateTime.now(),
    );

    Future<int> shown(Map<String, String> values) async {
      var count = 0;
      final service = AlertService(
        await storage(values),
        (kind, title, body, {critical = false}) async => count++,
      );
      await service.check(low, const Thresholds(), 'Ada');
      return count;
    }

    test('fire in the app until the server takes over', () async {
      expect(await shown({}), greaterThan(0));
    });

    test('stay silent once the server sends the alerts', () async {
      expect(await shown({serverAlertsFlag: '1'}), 0);
    });
  });
}

http.Response _ok(http.Request req) => http.Response(
  req.url.path == '/devices' ? '{"device_key": "issued-key"}' : '{}',
  200,
);
