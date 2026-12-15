import 'package:http/http.dart' as http;

/// Never reuse a pooled socket: after the app slept, iOS has closed all of them at once
/// ("Bad file descriptor"), and a retry would just pick another dead one.
const Map<String, String> freshConnection = {'Connection': 'close'};

/// One retry on a connection error that still happens (e.g. the network was not ready yet).
Future<http.Response> retryOnce(Future<http.Response> Function() send) async {
  try {
    return await send();
  } on http.ClientException {
    return send();
  }
}
