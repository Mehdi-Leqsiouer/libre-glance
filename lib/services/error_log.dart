import 'dart:io';

import 'package:path_provider/path_provider.dart';

const _maxBytes = 512 * 1024;

/// Appends to `errors.log` in the app documents directory (visible in the Files app).
/// Never throws: logging must not turn one failure into two.
Future<void> logError(Object error, StackTrace? stack, String where) async {
  try {
    final dir = (await getApplicationDocumentsDirectory()).path;
    final file = File('$dir/errors.log');
    if (await file.exists() && await file.length() > _maxBytes) {
      await file.rename('$dir/errors.old.log');
    }
    await file.writeAsString(
      '${DateTime.now().toIso8601String()} [$where] $error\n${stack ?? ''}\n\n',
      mode: FileMode.append,
    );
  } on Exception catch (_) {}
}
