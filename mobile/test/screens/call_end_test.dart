// The caller must know that the call is over (#2624).

import 'package:flutter/material.dart';
import 'package:flutter_riverpod/flutter_riverpod.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:remote_support/models/call_state.dart';
import 'package:remote_support/providers.dart';
import 'package:remote_support/screens/call_screen.dart';

import '../utils/fake_api_client.dart';

void main() {
  testWidgets('"End call" shows that the call has ended', (t) async {
    final container = ProviderContainer(
      overrides: [apiClientProvider.overrideWithValue(FakeApiClient())],
    );
    addTearDown(container.dispose);
    await t.pumpWidget(UncontrolledProviderScope(
      container: container,
      child: const MaterialApp(home: CallScreen()),
    ));
    expect(find.text('Call ended'), findsNothing);
    await t.tap(find.byTooltip('End call'));
    await t.pumpAndSettle();
    expect(container.read(callControllerProvider).status, ConnectionStatus.disconnected);
    expect(find.text('Call ended'), findsOneWidget);
  });

  testWidgets('"Mute" is what the person chose, also before the microphone starts', (t) async {
    final container = ProviderContainer(
      overrides: [apiClientProvider.overrideWithValue(FakeApiClient())],
    );
    addTearDown(container.dispose);
    final controller = container.read(callControllerProvider.notifier);
    expect(controller.microphoneOn, isTrue);
    await t.pumpWidget(UncontrolledProviderScope(
      container: container,
      child: const MaterialApp(home: CallScreen()),
    ));
    await t.tap(find.byTooltip('Mute'));
    await t.pumpAndSettle();
    expect(controller.microphoneOn, isFalse);
    expect(find.byTooltip('Unmute'), findsOneWidget);
  });
}
