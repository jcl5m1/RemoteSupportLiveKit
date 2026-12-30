import 'package:flutter/material.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:remote_support/meet/meet_api.dart';
import 'package:remote_support/meet/ui/recordings_screen.dart';
import 'package:remote_support/services/support_auth.dart';

class _Auth extends SupportAuth {
  bool signedIn = false;
  @override
  Future<String> idToken({bool forceRefresh = false}) async =>
      signedIn ? 'support-token' : throw const SupportAuthException('not_signed_in', 'No signed-in operator.');
}

class _Api extends MeetApi {
  final tokens = <String>[];
  final int? refuse;
  _Api({this.refuse}) : super('https://example.invalid');
  @override
  Future<CallRecordings> recordings(String callId, String supportToken) async {
    tokens.add(supportToken);
    if (refuse != null) throw MeetApiException(refuse, 'error', 'refused');
    return const CallRecordings([], [], []);
  }
}

void main() {
  Future<void> pump(WidgetTester t, _Api api, _Auth auth) async {
    await t.pumpWidget(MaterialApp(home: RecordingsScreen(api: api, callId: 'c', auth: auth)));
    await t.pumpAndSettle();
  }

  testWidgets('without a sign-in: asks for one and sends no request', (t) async {
    final api = _Api();
    await pump(t, api, _Auth());
    expect(find.byKey(const Key('recSignInBtn')), findsOneWidget);
    expect(api.tokens, isEmpty);
  });

  testWidgets('signed in: loads with the support token', (t) async {
    final api = _Api();
    await pump(t, api, _Auth()..signedIn = true);
    expect(api.tokens, ['support-token']);
    expect(find.text('No recordings yet'), findsOneWidget);
  });

  testWidgets('an account that is refused can sign in again', (t) async {
    await pump(t, _Api(refuse: 403), _Auth()..signedIn = true);
    expect(find.byKey(const Key('recSignInBtn')), findsOneWidget);
  });
}
