import 'dart:convert';

import 'package:flutter/material.dart';
import 'package:flutter/semantics.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:http/http.dart' as http;
import 'package:http/testing.dart';
import 'package:translation_mobile/main.dart';

import 'call_screen_test.dart' show FakeTranslationClient;

const text = 'AI translates this call. We do not record this call. Do you agree?';
const declined = 'You did not agree, so the call did not start.';

class _Client extends FakeTranslationClient {
  final List<String> log;
  _Client(this.log);

  @override
  Future<void> connect({
    required String serverUrl,
    required String token,
    required String identity,
    required String preferredLanguage,
  }) async =>
      log.add('$serverUrl $token $identity $preferredLanguage');
}

/// A backend with the consent gate, and the list of rooms that the app joined.
(Widget, List<Map<String, dynamic>>, List<String>) screen({
  List<String> versions = const ['t1'],
  bool gate = true,
}) {
  final joins = <Map<String, dynamic>>[];
  final connects = <String>[];
  http.Response reply(int status, Object body) =>
      http.Response.bytes(utf8.encode(jsonEncode(body)), status);
  final server = MockClient((request) async {
    expect(request.url.toString(), '$defaultServer/v1/translation-calls/team/join');
    joins.add(jsonDecode(request.body) as Map<String, dynamic>);
    final consent = joins.last['consent'] as Map?;
    final version = versions[(joins.length - 1).clamp(0, versions.length - 1)];
    if (gate && consent?['accepted'] == false) {
      return reply(403, {'error': {'code': 'consent_declined', 'message': declined, 'details': {}}});
    }
    if (gate && consent?['consent_text_version'] != version) {
      return reply(403, {
        'error': {
          'code': 'consent_required',
          'message': 'Please update the app',
          'details': {'consent_text': text, 'consent_text_version': version},
        },
      });
    }
    return reply(200, {
      'call_id': 'team',
      'livekit': {'ws_url': 'wss://lk', 'token': 'tok', 'identity': 'guest-li-1'},
    });
  });
  final app = MaterialApp(
    home: JoinScreen(httpClient: server, newClient: () => _Client(connects)),
  );
  return (app, joins, connects);
}

Future<void> settle(WidgetTester t) async {
  for (var i = 0; i < 10; i++) {
    await t.pump(const Duration(milliseconds: 100));
  }
}

Future<void> join(WidgetTester t, Widget app) async {
  await t.pumpWidget(app);
  await t.enterText(find.widgetWithText(TextField, 'Call code'), 'team');
  await t.enterText(find.widgetWithText(TextField, 'Your name'), 'Li');
  await t.tap(find.text('Join call'));
  await settle(t);
}

void main() {
  testWidgets('asks before the join, and only the buttons answer', (t) async {
    final (app, joins, connects) = screen();
    await join(t, app);
    expect(find.text(text), findsOneWidget);
    expect(joins.single, {'display_name': 'Li'});

    await t.tapAt(const Offset(5, 5)); // outside
    await t.binding.handlePopRoute(); // Android back
    await settle(t);
    expect(find.text(text), findsOneWidget);
    expect(connects, isEmpty);

    await t.tap(find.text('Agree and join'));
    await settle(t);
    expect(joins.last['consent'], {'accepted': true, 'consent_text_version': 't1'});
    expect(connects, ['wss://lk tok guest-li-1 en']);
    expect(find.text('Leave'), findsOneWidget);
  });

  testWidgets('"Do not agree" is sent and ends the attempt', (t) async {
    final (app, joins, connects) = screen();
    await join(t, app);
    await t.tap(find.text('Do not agree'));
    await settle(t);
    expect(joins, hasLength(2));
    expect(joins.last['consent'], {'accepted': false, 'consent_text_version': 't1'});
    expect(connects, isEmpty);
    expect(find.text(declined), findsOneWidget);
    expect(find.text(text), findsNothing);
    // A new attempt asks again.
    await t.tap(find.text('Join call'));
    await settle(t);
    expect(find.text(text), findsOneWidget);
  });

  testWidgets('asks again if the text changed in between', (t) async {
    final (app, joins, connects) = screen(versions: ['t1', 't2']);
    await join(t, app);
    await t.tap(find.text('Agree and join'));
    await settle(t);
    expect(find.text(text), findsOneWidget);
    expect(connects, isEmpty);
    await t.tap(find.text('Agree and join'));
    await settle(t);
    expect(joins.last['consent'], {'accepted': true, 'consent_text_version': 't2'});
    expect(connects, hasLength(1));
  });

  testWidgets('does not connect if the server gives a token without a question', (t) async {
    final (app, _, connects) = screen(gate: false);
    await join(t, app);
    expect(connects, isEmpty);
    expect(find.textContaining('did not ask for your consent'), findsOneWidget);
  });

  testWidgets('screen reader: full text in the dialog label; button labels and size', (t) async {
    final handle = t.ensureSemantics();
    final (app, _, _) = screen();
    await join(t, app);
    final labels = <String>[];
    void walk(SemanticsNode n) {
      if (n.flagsCollection.namesRoute) labels.add(n.label);
      n.visitChildren((c) {
        walk(c);
        return true;
      });
    }
    walk(t.binding.renderViews.first.owner!.semanticsOwner!.rootSemanticsNode!);
    expect(labels, contains('Consent to translation. $text'));
    expect(t.getSemantics(find.text('Agree and join')), isSemantics(label: 'Agree and join', isButton: true));
    expect(t.getSemantics(find.text('Do not agree')), isSemantics(label: 'Do not agree', isButton: true));
    await expectLater(t, meetsGuideline(androidTapTargetGuideline));
    await expectLater(t, meetsGuideline(labeledTapTargetGuideline));
    await expectLater(t, meetsGuideline(textContrastGuideline));
    handle.dispose();
  });
}
