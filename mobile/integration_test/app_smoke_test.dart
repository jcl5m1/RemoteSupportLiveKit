// Smoke test on a device/emulator: the real app starts (Firebase init, deep
// links, plugins) and the meeting lobby renders.
//
//   flutter test integration_test -d <device>
//
// Launched without a meeting link, the lobby offers a new meeting with a
// generated code. Uses pump() polling, not pumpAndSettle(): the camera preview
// and permission prompt keep frames coming.

import 'package:flutter/material.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:integration_test/integration_test.dart';
import 'package:remote_support/main.dart' as app;

Future<void> pumpUntilFound(WidgetTester t, Finder f, {Duration timeout = const Duration(seconds: 60)}) async {
  final end = DateTime.now().add(timeout);
  while (DateTime.now().isBefore(end)) {
    await t.pump(const Duration(milliseconds: 250));
    if (f.evaluate().isNotEmpty) return;
  }
  fail('timed out after $timeout waiting for $f');
}

void main() {
  IntegrationTestWidgetsFlutterBinding.ensureInitialized();

  testWidgets('app launches into the meeting lobby', (t) async {
    app.main();
    await pumpUntilFound(t, find.byKey(const Key('prejoinTitle')));

    expect(find.text('Start a new meeting'), findsOneWidget);
    expect(find.byKey(const Key('nameInput')), findsOneWidget);
    expect(find.widgetWithText(FilledButton, 'Start meeting'), findsOneWidget);
    expect(find.text('Remote support session'), findsOneWidget);

    final code = t.widget<TextField>(find.byKey(const Key('callCodeInput'))).controller!.text;
    expect(RegExp(r'^[a-z]{3}-[a-z]{4}-[a-z]{3}$').hasMatch(code), isTrue, reason: 'generated code "$code"');
  });
}
