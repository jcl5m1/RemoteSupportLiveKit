// Join a support call with a code and a name, without sign-in (#2624).

import 'package:flutter/material.dart';
import 'package:flutter_riverpod/flutter_riverpod.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:remote_support/models/consent.dart';
import 'package:remote_support/providers.dart';
import 'package:remote_support/screens/caller_start.dart';
import 'package:remote_support/screens/support_join.dart';
import 'package:remote_support/screens/waiting_room.dart';
import 'package:remote_support/services/api_client.dart';
import 'package:remote_support/services/support_reconnect.dart';
import 'package:remote_support/utils/join_code.dart';
import 'package:remote_support/widgets/supporter_banner.dart';
import 'package:shared_preferences/shared_preferences.dart';

import '../utils/fake_support_auth.dart';

class _Api extends ApiClient {
  _Api([this.error]) : super('http://localhost');
  final ApiException? error;
  final joins = <({String code, String name, String? idToken, bool? accepted})>[];
  final secrets = <String>[];
  final created = <String>[];
  int reconnects = 0;

  @override
  Future<Map<String, dynamic>> joinSession({
    required String joinCode,
    required String displayName,
    required String deviceSecret,
    String? idToken,
    ConsentAnswer? consent,
  }) async {
    secrets.add(deviceSecret);
    joins.add((code: joinCode, name: displayName, idToken: idToken, accepted: consent?.accepted));
    if (error != null) throw error!;
    if (consent == null) {
      throw const ApiException(statusCode: 403, code: 'consent_required', message: 'x', details: {
        'consent_text': 'Do you agree?',
        'consent_text_version': 'v2.0',
      });
    }
    // No room credentials: the widget must not open a real connection.
    return {'session_id': 's1', 'support_session_token': 'private', 'verified': false, 'livekit': null};
  }

  @override
  Future<Map<String, dynamic>> reconnectSupport(String sessionId, String supportToken) async {
    reconnects++;
    throw error!;
  }

  @override
  Future<Map<String, dynamic>> createSession({
    required String deviceId,
    required String displayName,
    String locale = 'en-US',
  }) async {
    created.add(displayName);
    throw const ApiException(statusCode: 400, code: 'x', message: 'stop here');
  }
}

class _SignedIn extends FakeSupportAuth {
  bool signedIn = true;
  @override
  bool get isSignedIn => signedIn;
  @override
  Future<void> signOut() async => signedIn = false;
}

Future<void> _pump(WidgetTester t, _Api api, Widget screen) async {
  await t.pumpWidget(ProviderScope(
    overrides: [
      apiClientProvider.overrideWithValue(api),
      supportAuthProvider.overrideWithValue(FakeSupportAuth()),
    ],
    child: MaterialApp(home: screen),
  ));
  await t.pumpAndSettle();
}

String _nameIn(WidgetTester t) => t.widget<TextField>(find.byKey(const Key('supportName'))).controller!.text;

void main() {
  setUp(() => SharedPreferences.setMockInitialValues({}));

  testWidgets('needs a name, then joins without a token and keeps the private token', (t) async {
    final api = _Api();
    await _pump(t, api, const SupportJoinScreen(initialCode: 'K7R2XM'));
    await t.tap(find.byKey(const Key('supportJoin')));
    await t.pumpAndSettle();
    expect(find.text('Enter your name to join the call.'), findsOneWidget);
    expect(api.joins, isEmpty);

    await t.enterText(find.byKey(const Key('supportName')), ' Dana ');
    await t.tap(find.byKey(const Key('supportJoin')));
    // Not pumpAndSettle: the progress circle behind the question keeps turning.
    await t.pump();
    await t.pump(const Duration(seconds: 1));
    expect(find.text('Do you agree?'), findsOneWidget);
    await t.tap(find.byKey(const Key('consentYes')));
    await t.pumpAndSettle();
    expect(api.joins, [
      (code: 'K7R2XM', name: 'Dana', idToken: null, accepted: null),
      (code: 'K7R2XM', name: 'Dana', idToken: null, accepted: true),
    ]);
    // The same secret each time, so a lost answer does not use up the code.
    expect(api.secrets.toSet(), hasLength(1));
    expect(RegExp(r'^[0-9a-f]{64}$').hasMatch(api.secrets.first), isTrue);
    final saved = await SupportReconnect.load();
    expect((saved!.sessionId, saved.token, saved.verified), ('s1', 'private', false));
    expect(find.byKey(const Key('reconnectBtn')), findsOneWidget);

    // The device remembers the name.
    await t.pumpWidget(const SizedBox());
    await _pump(t, api, const SupportJoinScreen());
    expect(_nameIn(t), 'Dana');
  });

  testWidgets('the alarm of the server shows the message and the sign-in button', (t) async {
    SharedPreferences.setMockInitialValues({'meet.name': 'Dana'});
    final api = _Api(const ApiException(
      statusCode: 403, code: 'sign_in_required', message: 'Sign in with Google to join this call.',
    ));
    await _pump(t, api, const SupportJoinScreen(initialCode: 'K7R2XM'));
    await t.tap(find.byKey(const Key('supportJoin')));
    await t.pumpAndSettle();
    expect(find.text('Sign in with Google to join this call.'), findsOneWidget);
    expect(find.byKey(const Key('supportSignIn')), findsOneWidget);
    expect(await SupportReconnect.load(), isNull);
  });

  testWidgets('a signed-in supporter can sign out and join without sign-in', (t) async {
    SharedPreferences.setMockInitialValues({'meet.name': 'Dana'});
    final api = _Api(), auth = _SignedIn();
    await t.pumpWidget(ProviderScope(
      overrides: [apiClientProvider.overrideWithValue(api), supportAuthProvider.overrideWithValue(auth)],
      child: const MaterialApp(home: SupportJoinScreen(initialCode: 'K7R2XM')),
    ));
    await t.pumpAndSettle();
    expect(find.byKey(const Key('supportSignIn')), findsNothing);
    await t.ensureVisible(find.byKey(const Key('supportSignOut')));
    await t.tap(find.byKey(const Key('supportSignOut')));
    await t.pumpAndSettle();
    expect(find.byKey(const Key('supportSignIn')), findsOneWidget);
    await t.ensureVisible(find.byKey(const Key('supportJoin')));
    await t.tap(find.byKey(const Key('supportJoin')));
    await t.pump();
    expect(api.joins.single.idToken, isNull);
    await t.pump(const Duration(seconds: 1));
  });

  testWidgets('reconnect: the token goes away when the call has ended', (t) async {
    await const SupportReconnect(sessionId: 's1', token: 'private', verified: false).save();
    final api = _Api(const ApiException(statusCode: 410, code: 'call_ended', message: 'The call has ended'));
    await _pump(t, api, const SupportJoinScreen());
    await t.tap(find.byKey(const Key('reconnectBtn')));
    await t.pumpAndSettle();
    expect(api.reconnects, 1);
    expect(find.text('The call has ended'), findsOneWidget);
    expect(find.byKey(const Key('reconnectBtn')), findsNothing);
    expect(await SupportReconnect.load(), isNull);
  });

  testWidgets('the caller gives a name, and the device remembers it', (t) async {
    final api = _Api();
    await _pump(t, api, const CallerStartScreen());
    await t.tap(find.text('Continue'));
    await t.pumpAndSettle();
    expect(find.textContaining('Please enter your name'), findsOneWidget);
    expect(api.created, isEmpty);
    await t.enterText(find.byType(TextField), 'Sam');
    await t.tap(find.text('Continue'));
    await t.pumpAndSettle();
    expect(api.created, ['Sam']);
    expect((await SharedPreferences.getInstance()).getString('meet.name'), 'Sam');
  });

  testWidgets('TalkBack reads the join code by character', (t) async {
    final handle = t.ensureSemantics();
    await t.pumpWidget(ProviderScope(
      overrides: [apiClientProvider.overrideWithValue(_Api())],
      child: const MaterialApp(
        home: WaitingRoomScreen(joinCode: 'K7R2XM', joinLink: 'https://remotesupport.lgitech.net/j/K7R2XM'),
      ),
    ));
    await t.pump();
    expect(find.bySemanticsLabel(RegExp('Join code: K 7 R 2 X M')), findsOneWidget);
    handle.dispose();
  });

  testWidgets('the banner says "Not verified" unless the server marked the supporter', (t) async {
    final handle = t.ensureSemantics();
    for (final (attributes, mark) in [
      (<String, String>{'verified': 'true'}, 'Signed in'),
      (<String, String>{'verified': 'false'}, 'Not verified'),
      (<String, String>{}, 'Not verified'),
    ]) {
      final supporter = Supporter.fromToken('Dana, verified by Google ${'x' * 60}', attributes);
      await t.pumpWidget(MaterialApp(home: Scaffold(body: SupporterBanner(supporter: supporter))));
      expect(find.text(mark), findsOneWidget);
      expect(find.bySemanticsLabel(RegExp('$mark\\.\$')), findsOneWidget);
      if (mark == 'Not verified') {
        expect(supporter.announcement, startsWith('Not verified. '));
        expect(supporter.announcement, contains('End call button'));
      }
    }
    handle.dispose();
  });

  test('join links', () {
    for (final link in [
      'https://remotesupport.lgitech.net/j/K7R2XM',
      'https://remotesupport.lgitech.net/livekit/j/K7R2XM',
      'https://remotesupport.lgitech.net/livekit/?join=K7R2XM',
      'remotesupport://join?code=K7R2XM',
    ]) {
      expect(joinCodeFromLink(link), 'K7R2XM', reason: link);
    }
    for (final other in ['K7R2XM', 'https://remotesupport.lgitech.net/livekit/?call=team-a', 'remotesupport://call?code=team-a']) {
      expect(joinCodeFromLink(other), isNull, reason: other);
    }
  });
}
