// The private token that lets this device back into a support call (#2624).
// The join code works only once. The server refuses the token after the call.

import 'dart:convert';

import 'package:shared_preferences/shared_preferences.dart';

class SupportReconnect {
  final String sessionId;
  final String token;
  final bool verified;
  const SupportReconnect({required this.sessionId, required this.token, required this.verified});

  static const _key = 'support.reconnect';

  Future<void> save() async => (await SharedPreferences.getInstance())
      .setString(_key, jsonEncode({'session_id': sessionId, 'token': token, 'verified': verified}));

  static Future<SupportReconnect?> load() async {
    final raw = (await SharedPreferences.getInstance()).getString(_key);
    if (raw == null) return null;
    try {
      final j = jsonDecode(raw) as Map<String, dynamic>;
      return SupportReconnect(
        sessionId: j['session_id'] as String,
        token: j['token'] as String,
        verified: j['verified'] == true,
      );
    } catch (_) {
      return null;
    }
  }

  static Future<void> clear() async => (await SharedPreferences.getInstance()).remove(_key);
}
