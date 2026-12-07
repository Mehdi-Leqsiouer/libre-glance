import 'package:http/http.dart' as http;

/// One retry on a connection error: after the app slept, iOS has often closed the pooled
/// socket ("Bad file descriptor") and a fresh connection works.
Future<http.Response> retryOnce(Future<http.Response> Function() send) async {
  try {
    return await send();
  } on http.ClientException {
    return send();
  }
}
