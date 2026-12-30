import 'dart:convert';

import 'package:flutter/material.dart';
import 'package:flutter/semantics.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:remote_support/meet/audio_route.dart';
import 'package:remote_support/meet/meet_controller.dart';
import 'package:remote_support/meet/ui/meet_screen.dart';
import 'package:shared_preferences/shared_preferences.dart';

import 'fakes.dart';

const text = 'This call will be recorded. We also train AI models. Do you agree?';

/// A backend with the consent gate. A "yes" gives 503, so no real room is needed.
(Widget, List<Map<String, dynamic>>) screen({List<String> versions = const ['v2.0']}) {
  final joins = <Map<String, dynamic>>[];
  final api = fakeApi((o, body) {
    if (!o.path.endsWith('/join')) {
      return (200, {'call_id': 'team', 'recording_enabled': true});
    }
    final j = body is List<int> ? jsonDecode(utf8.decode(body)) : body;
    joins.add((j as Map).cast<String, dynamic>());
    final consent = j['consent'] as Map?;
    final version = versions[joins.length <= versions.length ? joins.length - 1 : versions.length - 1];
    Object error(String code, String message, [Object details = const {}]) =>
        {'error': {'code': code, 'message': message, 'details': details}};
    if (consent != null && consent['accepted'] == false) {
      return (403, error('consent_declined', 'You did not agree to the recording, so the call did not start.'));
    }
    if (consent == null || consent['consent_text_version'] != version) {
      return (403, error('consent_required', 'Please update the app', {
        'consent_text': text, 'consent_text_version': version,
      }));
    }
    return (503, error('busy', 'joined with consent'));
  });
  final audio = AudioRouter(platform: FakeAudioPlatform(phoneRoutes), setSpeakerPreferred: (p, {bool force = false}) async {});
  final controller = MeetController(api: api, callId: 'team', displayName: 'Ann', audio: audio, isPhone: false);
  return (MaterialApp(home: MeetScreen(controller: controller)), joins);
}

/// The spinner behind the dialog never settles, so pump for a fixed time.
Future<void> settle(WidgetTester t) async {
  for (var i = 0; i < 10; i++) {
    await t.pump(const Duration(milliseconds: 100));
  }
}

void main() {
  setUp(() => SharedPreferences.setMockInitialValues({}));

  testWidgets('asks before the join, and only the buttons answer', (t) async {
    final (app, joins) = screen();
    await t.pumpWidget(app);
    await settle(t);
    expect(find.text(text), findsOneWidget);
    expect(joins.single.containsKey('consent'), isFalse);

    await t.tapAt(const Offset(5, 5)); // outside
    await t.binding.handlePopRoute(); // Android back
    await settle(t);
    expect(find.text(text), findsOneWidget);

    await t.tap(find.text('Agree and join'));
    await settle(t);
    expect(joins.last['consent'], {'accepted': true, 'consent_text_version': 'v2.0'});
    expect(find.text('joined with consent'), findsOneWidget);
  });

  testWidgets('"Do not agree" is sent and ends the attempt', (t) async {
    final (app, joins) = screen();
    await t.pumpWidget(app);
    await settle(t);
    await t.tap(find.text('Do not agree'));
    await settle(t);
    expect(joins, hasLength(2));
    expect(joins.last['consent'], {'accepted': false, 'consent_text_version': 'v2.0'});
    expect(find.textContaining('You did not agree'), findsOneWidget);
    expect(find.text('Back'), findsOneWidget);
  });

  testWidgets('asks again if the text changed in between', (t) async {
    final (app, joins) = screen(versions: ['v2.0', 'v3.0']);
    await t.pumpWidget(app);
    await settle(t);
    await t.tap(find.text('Agree and join'));
    await settle(t);
    expect(find.text(text), findsOneWidget);
    await t.tap(find.text('Agree and join'));
    await settle(t);
    expect(joins.last['consent'], {'accepted': true, 'consent_text_version': 'v3.0'});
  });

  testWidgets('screen reader: the dialog label holds the full text; button labels and size', (t) async {
    final handle = t.ensureSemantics();
    final (app, _) = screen();
    await t.pumpWidget(app);
    await settle(t);
    final labels = <String>[];
    void walk(SemanticsNode n) {
      if (n.flagsCollection.namesRoute) labels.add(n.label);
      n.visitChildren((c) {
        walk(c);
        return true;
      });
    }
    walk(t.binding.renderViews.first.owner!.semanticsOwner!.rootSemanticsNode!);
    expect(labels, contains('Consent to recording. $text'));
    expect(t.getSemantics(find.text('Agree and join')), isSemantics(label: 'Agree and join', isButton: true));
    expect(t.getSemantics(find.text('Do not agree')), isSemantics(label: 'Do not agree', isButton: true));
    await expectLater(t, meetsGuideline(androidTapTargetGuideline));
    await expectLater(t, meetsGuideline(labeledTapTargetGuideline));
    await expectLater(t, meetsGuideline(textContrastGuideline));
    handle.dispose();
  });
}
