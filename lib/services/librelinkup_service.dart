import 'dart:convert';

import 'package:crypto/crypto.dart';
import 'package:http/http.dart' as http;

import '../models/glucose.dart';

/// Version header expected by LibreLinkUp; bump here if the API rejects it.
const String libreLinkUpVersion = '4.16.0';
const String libreLinkUpProduct = 'llu.ios';
const String defaultBaseUrl = 'https://api-eu.libreview.io';

class LibreLinkUpException implements Exception {
  LibreLinkUpException(this.message, {this.statusCode});
  final String message;
  final int? statusCode;
  @override
  String toString() => 'LibreLinkUpException($statusCode): $message';
}

/// What the push server needs to poll LibreLinkUp on the user's behalf (never the password).
class LluSession {
  const LluSession({
    required this.token,
    required this.accountId,
    required this.baseUrl,
    this.expiresMs,
  });
  final String token;
  final String accountId;
  final String baseUrl;
  final int? expiresMs;

  Map<String, Object?> toJson() => {
    'token': token,
    'base_url': baseUrl,
    'expires_ms': ?expiresMs,
  };
}

class LibreLinkUpService {
  LibreLinkUpService({http.Client? client, this._baseUrl = defaultBaseUrl})
    : _client = client ?? http.Client();

  final http.Client _client;
  String _baseUrl;
  String? _token;
  String? _accountId;
  int? _expiresMs;
  String? _email;
  String? _password;

  bool get isLoggedIn => _token != null;

  /// The current login, or null when not logged in.
  LluSession? get session => _token == null
      ? null
      : LluSession(
          token: _token!,
          accountId: _accountId!,
          baseUrl: _baseUrl,
          expiresMs: _expiresMs,
        );

  /// SHA-256 hex (lowercase) of the user id, sent as `Account-Id`.
  static String accountIdHash(String userId) =>
      sha256.convert(utf8.encode(userId)).toString();

  Map<String, String> get _headers => {
    'product': libreLinkUpProduct,
    'version': libreLinkUpVersion,
    'Content-Type': 'application/json',
    'Authorization': ?(_token == null ? null : 'Bearer $_token'),
    'Account-Id': ?_accountId,
  };

  /// Logs in and remembers credentials in memory for silent re-login.
  Future<void> login(String email, String password) async {
    _email = email;
    _password = password;
    _token = null;
    _accountId = null;
    _expiresMs = null;
    var data = await _postLogin();
    if (data['redirect'] == true) {
      _baseUrl = 'https://api-${data['region']}.libreview.io';
      data = await _postLogin();
    }
    final ticket = data['authTicket'] as Map<String, dynamic>?;
    final userId = (data['user'] as Map<String, dynamic>?)?['id'] as String?;
    if (ticket == null || userId == null) {
      throw LibreLinkUpException(
        'Login rejected (bad credentials or terms not accepted)',
      );
    }
    _token = ticket['token'] as String;
    _accountId = accountIdHash(userId);
    final expires = ticket['expires'];
    _expiresMs = expires is num ? expires.toInt() * 1000 : null;
  }

  Future<Map<String, dynamic>> _postLogin() async {
    final res = await _retryOnce(
      () => _client.post(
        Uri.parse('$_baseUrl/llu/auth/login'),
        headers: _headers,
        body: jsonEncode({'email': _email, 'password': _password}),
      ),
    );
    final data = _decode(res);
    return data is Map<String, dynamic> ? data : {};
  }

  Future<List<Connection>> getConnections() async {
    final data = await _get('/llu/connections');
    if (data is! List) throw _unexpected('/llu/connections', data);
    return data
        .whereType<Map<String, dynamic>>()
        .map(Connection.fromJson)
        .toList();
  }

  /// The followed patient, or a readable error when the account follows nobody.
  Future<Connection> firstConnection() async {
    final connections = await getConnections();
    if (connections.isEmpty) {
      throw LibreLinkUpException(
        'Aucun profil suivi sur ce compte LibreLinkUp',
      );
    }
    return connections.first;
  }

  LibreLinkUpException _unexpected(String path, Object? data) =>
      LibreLinkUpException('Réponse inattendue de $path : $data');

  Future<GlucoseGraph> getGraph(String patientId) async {
    final data = await _get('/llu/connections/$patientId/graph');
    if (data is! Map<String, dynamic>) throw _unexpected('graph', data);
    return GlucoseGraph.fromJson(data);
  }

  /// Alarms the patient's device raised recently (about 10 days), newest first.
  Future<List<AlarmEvent>> getAlarmEvents(String patientId) async {
    final data = await _get('/llu/connections/$patientId/logbook');
    final entries = data is Map<String, dynamic> ? data['entries'] : data;
    if (entries is! List) throw _unexpected('logbook', data);
    return entries
        .whereType<Map<String, dynamic>>()
        .map(AlarmEvent.tryFromJson)
        .nonNulls
        .toList()
      ..sort((a, b) => b.timestamp.compareTo(a.timestamp));
  }

  /// GET with one silent re-login on 401/403.
  Future<dynamic> _get(String path) async {
    // Not logged in yet (e.g. the first login failed offline): do it now.
    if (_token == null && _email != null) await login(_email!, _password!);
    var res = await _fetch(path);
    if ((res.statusCode == 401 || res.statusCode == 403) && _email != null) {
      await login(_email!, _password!);
      res = await _fetch(path);
    }
    return _decode(res);
  }

  Future<http.Response> _fetch(String path) => _retryOnce(
    () => _client.get(Uri.parse('$_baseUrl$path'), headers: _headers),
  );

  /// One retry on a connection error: after the app slept, iOS has often closed the pooled
  /// socket ("Bad file descriptor") and a fresh connection works.
  Future<http.Response> _retryOnce(
    Future<http.Response> Function() send,
  ) async {
    try {
      return await send();
    } on http.ClientException {
      return send();
    }
  }

  /// Returns `data` from the response envelope.
  dynamic _decode(http.Response res) {
    if (res.statusCode < 200 || res.statusCode >= 300) {
      final body = res.body.length > 200
          ? res.body.substring(0, 200)
          : res.body;
      throw LibreLinkUpException(
        '${res.request?.method} ${res.request?.url.path} -> HTTP ${res.statusCode} $body',
        statusCode: res.statusCode,
      );
    }
    final body = jsonDecode(res.body);
    return body is Map<String, dynamic> ? body['data'] : null;
  }
}
