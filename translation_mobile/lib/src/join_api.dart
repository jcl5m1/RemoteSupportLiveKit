// REST client for POST /v1/translation-calls/{id}/join (docs/04-api-contract.md).

import 'dart:convert';

import 'package:http/http.dart' as http;

/// What the server gives after a "yes".
class Credentials {
  final String wsUrl, token, identity;
  const Credentials(this.wsUrl, this.token, this.identity);
}

/// A refusal or a failure; [message] is for the person.
class JoinException implements Exception {
  final String message;
  const JoinException(this.message);
  @override
  String toString() => message;
}

/// Shows the consent text; null if the screen is gone.
typedef AskConsent = Future<bool?> Function(String text);

class JoinApi {
  final String server; // with the path prefix, e.g. https://host/livekit
  final http.Client _http;

  JoinApi(String server, this._http)
      : server = server.trim().replaceAll(RegExp(r'/+$'), '');

  /// Asks for the current text, shows it, and sends the answer. A "no" is sent
  /// too, and the refusal of the server ends the attempt. The question appears
  /// again if the text changed. Null if the screen is gone.
  Future<Credentials?> join(String callId, String name, AskConsent ask) async {
    Map<String, Object>? answer;
    while (true) {
      final (status, body) = await _post(callId, name, answer);
      if (status == 200) {
        // Never connect a person who did not answer, whatever the server says.
        if (answer?['accepted'] != true) {
          throw const JoinException(
              'The server did not ask for your consent, so the call did not start.');
        }
        final lk = body['livekit'] as Map<String, dynamic>;
        return Credentials(
            lk['ws_url'] as String, lk['token'] as String, lk['identity'] as String);
      }
      final error = body['error'];
      if (error is! Map) throw JoinException('The server gave an error (HTTP $status).');
      final details = error['details'];
      final text = details is Map ? details['consent_text'] : null;
      final version = details is Map ? details['consent_text_version'] : null;
      if (error['code'] != 'consent_required' || text is! String || version is! String) {
        throw JoinException('${error['message']}');
      }
      final accepted = await ask(text);
      if (accepted == null) return null;
      answer = {'accepted': accepted, 'consent_text_version': version};
    }
  }

  Future<(int, Map<String, dynamic>)> _post(
      String callId, String name, Map<String, Object>? answer) async {
    try {
      final resp = await _http
          .post(
            Uri.parse('$server/v1/translation-calls/${Uri.encodeComponent(callId)}/join'),
            headers: {'Content-Type': 'application/json'},
            body: jsonEncode({
              'display_name': name,
              if (answer != null) 'consent': answer,
            }),
          )
          .timeout(const Duration(seconds: 20));
      Object? body;
      try {
        body = jsonDecode(utf8.decode(resp.bodyBytes));
      } on FormatException {
        body = null; // e.g. an HTML error page of a proxy
      }
      if (resp.statusCode == 200 && body is! Map<String, dynamic>) {
        throw const JoinException('The server gave an answer that this app cannot read.');
      }
      return (resp.statusCode, body is Map<String, dynamic> ? body : <String, dynamic>{});
    } on JoinException {
      rethrow;
    } catch (_) {
      throw const JoinException('Could not reach the server. Check the address and the network.');
    }
  }
}
