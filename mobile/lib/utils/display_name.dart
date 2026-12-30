// The person's name (#2624). Every call needs one. The server checks and cleans
// it (services/names.py); the app remembers the last one on the device.

import 'package:shared_preferences/shared_preferences.dart';

const _key = 'meet.name';
const maxNameLength = 64;
const nameRequiredMessage = 'Enter your name to join the call.';

Future<String> savedDisplayName() async => (await SharedPreferences.getInstance()).getString(_key) ?? '';

Future<void> saveDisplayName(String name) async =>
    (await SharedPreferences.getInstance()).setString(_key, name.trim());
