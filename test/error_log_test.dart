import 'dart:io';

import 'package:flutter/services.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:libre_glance/services/error_log.dart';

void main() {
  TestWidgetsFlutterBinding.ensureInitialized();

  test('logError appends to errors.log', () async {
    final dir = Directory.systemTemp.createTempSync();
    TestDefaultBinaryMessengerBinding.instance.defaultBinaryMessenger
        .setMockMethodCallHandler(
          const MethodChannel('plugins.flutter.io/path_provider'),
          (_) async => dir.path,
        );
    await logError(StateError('boom'), StackTrace.current, 'test');
    await logError('second', null, 'test');
    final log = File('${dir.path}/errors.log').readAsStringSync();
    expect(log, contains('[test] Bad state: boom'));
    expect(log, contains('[test] second'));
  });
}
