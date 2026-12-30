// The caller asks for a person with the button, and sees what is true (#2666).
// ignore_for_file: invalid_use_of_protected_member, invalid_use_of_visible_for_testing_member

import 'dart:convert';
import 'dart:ui' show LocaleStringAttribute;

import 'package:flutter/material.dart';
import 'package:flutter/rendering.dart' show RenderParagraph;
import 'package:flutter_riverpod/flutter_riverpod.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:livekit_client/livekit_client.dart' show RemoteParticipant;
import 'package:remote_support/models/call_state.dart';
import 'package:remote_support/models/person_request.dart';
import 'package:remote_support/providers.dart';
import 'package:remote_support/screens/waiting_room.dart';
import 'package:remote_support/services/api_client.dart';
import 'package:remote_support/services/call_controller.dart';

import '../utils/fake_api_client.dart';

Map<String, dynamic> result(String state, [int people = 0]) =>
    {'state': state, 'people': people, 'answer_seconds': 120};

const noAnswer = 'Nobody has joined yet. You can ask again.';

class _Supporter extends Fake implements RemoteParticipant {
  @override
  String get identity => 'support-abc';
}

void main() {
  late FakeApiClient api;
  late ProviderContainer container;
  late CallController controller;

  Future<void> open(WidgetTester t, {double textScale = 1, Size size = const Size(360, 640)}) async {
    t.view.physicalSize = size;
    t.view.devicePixelRatio = 1;
    addTearDown(t.view.reset);
    api = FakeApiClient();
    container = ProviderContainer(overrides: [apiClientProvider.overrideWithValue(api)]);
    addTearDown(container.dispose);
    controller = container.read(callControllerProvider.notifier);
    controller.state = const CallState(
      status: ConnectionStatus.connected, myRole: Role.caller, sessionId: 's1',
    );
    await t.pumpWidget(UncontrolledProviderScope(
      container: container,
      child: MaterialApp(
        builder: (context, child) => MediaQuery(
          data: MediaQuery.of(context).copyWith(textScaler: TextScaler.linear(textScale)),
          child: child!,
        ),
        home: const WaitingRoomScreen(joinCode: 'ABC234', joinLink: 'https://example.com/j/ABC234'),
      ),
    ));
  }

  final button = find.byKey(const Key('askPerson'));
  final shown = find.byKey(const Key('askPersonResult'));

  testWidgets('nobody knows about the caller before the tap', (t) async {
    await open(t);
    expect(shown, findsNothing);
    expect(api.supportRequests, 0);
  });

  testWidgets('an alert, and then no answer', (t) async {
    await open(t);
    api.supportResults.add(result('alerted', 2));
    await t.tap(button);
    await t.pump();
    await t.pump();
    expect(t.widget<Text>(shown).data, 'An alert went to 2 support persons.');
    await t.pump(const Duration(seconds: 121));
    expect(t.widget<Text>(shown).data, noAnswer);
  });

  testWidgets('nobody is on duty', (t) async {
    await open(t);
    api.supportResults.add(result('nobody_on_duty'));
    await t.tap(button);
    await t.pump();
    await t.pump();
    expect(t.widget<Text>(shown).data, contains('nobody got an alert'));
    await t.pump(const Duration(seconds: 121)); // no "nobody has answered"
    expect(t.widget<Text>(shown).data, contains('nobody got an alert'));
  });

  testWidgets('a second request does not start the time again', (t) async {
    await open(t);
    api.supportResults.addAll([result('alerted', 1), result('waiting', 1)]);
    await t.tap(button);
    await t.pump(const Duration(seconds: 100));
    await t.tap(button);
    await t.pump();
    await t.pump();
    expect(t.widget<Text>(shown).data, contains('already went to one support person'));
    await t.pump(const Duration(seconds: 21));
    expect(t.widget<Text>(shown).data, noAnswer);
  });

  testWidgets('without an answer nothing is sure, and the screen reader says it', (t) async {
    final semantics = t.ensureSemantics();
    await open(t);
    api.supportResults.add(const ApiException(code: 'network', message: 'x'));
    await t.tap(button);
    await t.pump();
    await t.pump();
    expect(t.widget<Text>(shown).data, PersonRequest.unknownText);
    expect(t.getSemantics(shown).flagsCollection.isLiveRegion, isTrue);
    expect(t.widget<FilledButton>(button).onPressed, isNotNull); // try again
    semantics.dispose();
  });

  testWidgets('a supporter who joined and left again ends the wait', (t) async {
    await open(t);
    controller.applyMetadata(jsonEncode({'v': 3, 'support_request': result('alerted', 1)}));
    final supporter = _Supporter();
    // In one step: this test is about the time, not about the change of the screen.
    controller.participantConnected(supporter);
    controller.participantDisconnected(supporter);
    await t.pump(const Duration(seconds: 121));
    expect(t.widget<Text>(shown).data, isNot(noAnswer));
  });

  testWidgets('a request by voice shows too', (t) async {
    await open(t);
    controller.applyMetadata(jsonEncode({'v': 3, 'support_request': result('alerted', 1)}));
    await t.pump();
    expect(t.widget<Text>(shown).data, contains('one support person'));
    // Other metadata keeps the text.
    controller.applyMetadata(jsonEncode({'v': 4, 'ai_enabled': true}));
    await t.pump();
    expect(t.widget<Text>(shown).data, contains('one support person'));
    controller.applyMetadata(jsonEncode({'v': 5, 'support_request': 'bad'}));
    await t.pump(const Duration(seconds: 121));
    expect(t.widget<Text>(shown).data, noAnswer);
  });

  testWidgets('a small screen with large text has no overflow', (t) async {
    await open(t, textScale: 2, size: const Size(320, 480));
    api.supportResults.add(result('nobody_on_duty'));
    await t.tap(button);
    await t.pump();
    await t.pump();
    expect(t.takeException(), isNull);
  });

  group('the note about the language (#2772)', () {
    const es = 'El asistente de IA solo entiende inglés. Para pedir una persona, pulse '
        '«Ask for a person». Es posible que esa persona solo hable inglés.';
    const en = 'The AI assistant understands only English. To ask for a person, press '
        '“Ask for a person”. That person may speak only English.';

    testWidgets('names the button that is on the screen', (t) async {
      await open(t);
      expect(find.text(es), findsOneWidget);
      expect(find.text(en), findsOneWidget);
      expect(find.descendant(of: button, matching: find.text('Ask for a person')), findsOneWidget);
    });

    testWidgets('the screen reader gets each part with its language', (t) async {
      final semantics = t.ensureSemantics();
      await open(t);
      // The language and the words of each part.
      List<(String, String)> parts(String key) {
        final label = t.getSemantics(find.byKey(Key(key))).attributedLabel;
        return [
          for (final a in label.attributes.whereType<LocaleStringAttribute>())
            (a.locale.languageCode, a.range.textInside(label.string)),
        ];
      }

      final spanish = parts('languageNoteEs');
      expect(spanish.map((p) => p.$1), ['es', 'en', 'es']);
      expect(spanish[1].$2, 'Ask for a person');
      expect(spanish.map((p) => p.$2).join(), es);
      expect(parts('languageNoteEn'), [('en', en)]);
      semantics.dispose();
    });

    testWidgets('is complete on a small screen with large text', (t) async {
      await open(t, textScale: 2, size: const Size(320, 480));
      for (final key in ['languageNoteEs', 'languageNoteEn']) {
        final note = find.byKey(Key(key));
        await t.ensureVisible(note);
        final text = t.renderObject<RenderParagraph>(
          find.descendant(of: note, matching: find.byType(RichText)),
        );
        expect(text.didExceedMaxLines, isFalse);
        expect(t.getSize(note).width, lessThanOrEqualTo(320 - 32));
      }
      expect(t.takeException(), isNull);
    });
  });

  test('a state from a newer server makes no promise', () {
    expect(PersonRequest.fromJson(result('new'))!.text, 'The server got your request.');
    expect(PersonRequest.fromJson({'state': 1}), isNull);
    expect(PersonRequest.fromJson(null), isNull);
  });
}
