import 'dart:convert';

import 'package:flutter_test/flutter_test.dart';
import 'package:http/http.dart' as http;
import 'package:http/testing.dart';
import 'package:libre_glance/models/glucose.dart';
import 'package:libre_glance/services/librelinkup_service.dart';

http.Response _json(Object data, [int code = 200]) =>
    http.Response(jsonEncode({'status': 0, 'data': data}), code);

Map<String, dynamic> _login(String id) => {
  'user': {'id': id},
  'authTicket': {'token': 'tok-$id', 'expires': 1},
};

const _m = {
  'Value': 126,
  'TrendArrow': 4,
  'Timestamp': '11/23/2026 4:05:09 PM',
};

void main() {
  test('parses LibreView timestamps (AM/PM, no zero padding)', () {
    expect(
      parseLibreTimestamp('11/23/2026 4:05:09 PM'),
      DateTime(2026, 11, 23, 16, 5, 9),
    );
    expect(
      parseLibreTimestamp('1/2/2026 12:00:00 AM'),
      DateTime(2026, 1, 2, 0, 0, 0),
    );
    expect(
      parseLibreTimestamp('1/2/2026 12:30:00 PM'),
      DateTime(2026, 1, 2, 12, 30, 0),
    );
  });

  test('FactoryTimestamp (UTC) wins over the local Timestamp', () {
    final m = GlucoseMeasurement.fromJson({
      'Value': 100,
      'TrendArrow': 3,
      'FactoryTimestamp': '11/23/2026 3:05:09 PM',
      'Timestamp': '11/23/2026 4:05:09 PM', // local (UTC+1): same instant
    });
    expect(
      m.timestamp.isAtSameMomentAs(DateTime.utc(2026, 11, 23, 15, 5, 9)),
      isTrue,
    );
  });

  test('trend mapping incl. unknown fallback', () {
    expect(Trend.fromApi(1), Trend.fallingFast);
    expect(Trend.fromApi(5).arrow, '↑↑');
    expect(Trend.fromApi(0), Trend.stable);
    expect(Trend.fromApi(null), Trend.stable);
  });

  test('Account-Id is lowercase sha256 hex', () {
    expect(
      LibreLinkUpService.accountIdHash('abc'),
      'ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad',
    );
  });

  test(
    'login sends headers, follows region redirect, then sends Account-Id',
    () async {
      final seen = <http.Request>[];
      final svc = LibreLinkUpService(
        client: MockClient((req) async {
          seen.add(req);
          if (req.url.host == 'api-eu.libreview.io' &&
              req.url.path == '/llu/auth/login') {
            return _json({'redirect': true, 'region': 'fr'});
          }
          if (req.url.path == '/llu/auth/login') return _json(_login('abc'));
          return _json([
            {
              'patientId': 'p1',
              'firstName': 'Ada',
              'lastName': 'L',
              'glucoseMeasurement': _m,
            },
          ]);
        }),
      );
      await svc.login('a@b.c', 'pw');
      final conns = await svc.getConnections();

      expect(seen[1].url.host, 'api-fr.libreview.io');
      expect(seen[0].headers['product'], 'llu.ios');
      expect(seen[0].headers['Connection'], 'close');
      expect(seen[0].headers['version'], libreLinkUpVersion);
      expect(jsonDecode(seen[0].body), {'email': 'a@b.c', 'password': 'pw'});
      expect(seen.last.headers['Authorization'], 'Bearer tok-abc');
      expect(
        seen.last.headers['Account-Id'],
        LibreLinkUpService.accountIdHash('abc'),
      );
      expect(svc.session!.toJson(), {
        'token': 'tok-abc',
        'base_url': 'https://api-fr.libreview.io',
        'expires_ms': 1000,
      });
      expect(svc.session!.accountId, LibreLinkUpService.accountIdHash('abc'));
      expect(conns.single.name, 'Ada L');
      expect(conns.single.current!.value, 126);
      expect(conns.single.current!.trend, Trend.rising);
    },
  );

  test('login without authTicket throws', () {
    final svc = LibreLinkUpService(client: MockClient((_) async => _json({})));
    expect(svc.login('a', 'b'), throwsA(isA<LibreLinkUpException>()));
  });

  test('graph parsing sorts history and filters last 4h', () async {
    final svc = LibreLinkUpService(
      client: MockClient((req) async {
        if (req.url.path.endsWith('/login')) return _json(_login('u'));
        return _json({
          'connection': {'glucoseMeasurement': _m},
          'graphData': [
            {
              'Value': 100,
              'TrendArrow': 3,
              'Timestamp': '11/23/2026 3:00:00 PM',
            },
            {
              'Value': 90,
              'TrendArrow': 3,
              'Timestamp': '11/23/2026 10:00:00 AM',
            },
          ],
        });
      }),
    );
    await svc.login('a', 'b');
    final g = await svc.getGraph('p1');
    expect(g.current!.value, 126);
    expect(g.history.first.value, 90);
    final recent = g.last(
      const Duration(hours: 4),
      now: DateTime(2026, 11, 23, 16, 10),
    );
    expect(recent.map((e) => e.value), [100]);
  });

  test('silent re-login on 401 then retry', () async {
    var logins = 0;
    var gets = 0;
    final svc = LibreLinkUpService(
      client: MockClient((req) async {
        if (req.url.path.endsWith('/login')) {
          logins++;
          return _json(_login('u'));
        }
        return ++gets == 1 ? http.Response('', 401) : _json([]);
      }),
    );
    await svc.login('a', 'b');
    expect(await svc.getConnections(), isEmpty);
    expect(logins, 2);
  });

  test(
    'a dropped connection is retried once, a second failure is raised',
    () async {
      var gets = 0;
      LibreLinkUpService svc(int failures) => LibreLinkUpService(
        client: MockClient((req) async {
          if (req.url.path.endsWith('/login')) return _json(_login('u'));
          if (++gets <= failures) {
            throw http.ClientException('Bad file descriptor');
          }
          return _json([]);
        }),
      );

      final once = svc(1);
      await once.login('a', 'b');
      expect(await once.getConnections(), isEmpty);

      gets = 0;
      final twice = svc(2);
      await twice.login('a', 'b');
      await expectLater(
        twice.getConnections(),
        throwsA(isA<http.ClientException>()),
      );
    },
  );

  test('a login that hits a dropped connection is retried once', () async {
    var posts = 0;
    final svc = LibreLinkUpService(
      client: MockClient((req) async {
        if (++posts == 1) throw http.ClientException('Bad file descriptor');
        return _json(_login('u'));
      }),
    );
    await svc.login('a', 'b');
    expect(svc.isLoggedIn, isTrue);
    expect(posts, 2);
  });

  group('bad data never throws an Error', () {
    LibreLinkUpService svc(Object connectionsData) => LibreLinkUpService(
      client: MockClient((req) async {
        if (req.url.path.endsWith('/login')) return _json(_login('u'));
        return _json(connectionsData);
      }),
    );

    test('account following nobody gives a readable exception', () async {
      final s = svc([]);
      await s.login('a', 'b');
      expect(s.firstConnection(), throwsA(isA<LibreLinkUpException>()));
    });

    test(
      'unexpected payload shapes give LibreLinkUpException, not TypeError',
      () async {
        final s = svc({'oops': 1}); // a map where a list is expected
        await s.login('a', 'b');
        expect(s.getConnections(), throwsA(isA<LibreLinkUpException>()));
        final g = svc([1, 2]); // a list where a map is expected
        await g.login('a', 'b');
        expect(g.getGraph('p'), throwsA(isA<LibreLinkUpException>()));
      },
    );

    test('a null data envelope at login is a rejected login', () async {
      final s = LibreLinkUpService(
        client: MockClient((_) async => http.Response('{"status":4}', 200)),
      );
      expect(s.login('a', 'b'), throwsA(isA<LibreLinkUpException>()));
    });

    test('readings without a value are skipped', () async {
      final s = svc({
        'connection': {
          'glucoseMeasurement': {
            'TrendArrow': 3,
            'Timestamp': '11/23/2026 4:05:09 PM',
          },
        },
        'graphData': [
          {'Timestamp': '11/23/2026 3:00:00 PM'},
          {'Value': 100, 'TrendArrow': 3, 'Timestamp': '11/23/2026 3:15:00 PM'},
        ],
      });
      await s.login('a', 'b');
      final g = await s.getGraph('p');
      expect(g.current, isNull);
      expect(g.history.map((m) => m.value), [100]);
    });
  });

  test(
    'a failed (offline) login is retried transparently by the next request',
    () async {
      var online = false;
      final s = LibreLinkUpService(
        client: MockClient((req) async {
          if (!online) throw http.ClientException('Failed host lookup');
          if (req.url.path.endsWith('/login')) return _json(_login('u'));
          return _json([]);
        }),
      );
      await expectLater(
        s.login('a', 'b'),
        throwsA(isA<http.ClientException>()),
      );
      online = true;
      expect(await s.getConnections(), isEmpty); // logs in by itself
      expect(s.isLoggedIn, isTrue);
    },
  );
}
