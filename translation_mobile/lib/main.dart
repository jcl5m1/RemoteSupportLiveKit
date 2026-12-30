import 'dart:async';

import 'package:app_links/app_links.dart';
import 'package:flutter/material.dart';
import 'package:http/http.dart' as http;

import 'call_screen.dart';
import 'src/consent_dialog.dart';
import 'src/join_api.dart';
import 'src/protocol.dart';
import 'src/room_controller.dart';

void main() {
  runApp(const TranslationApp());
}

const defaultServer = 'https://remotesupport.lgitech.net/livekit';

/// Parses `translationmobile://join?server=&call=&name=&lang=`.
/// Returns null if the link doesn't match (kept pure for unit tests). A link
/// holds no token: only the server gives one, after the consent question.
JoinInfo? parseJoinLink(String link) {
  final uri = Uri.tryParse(link);
  if (uri == null || uri.scheme != 'translationmobile') return null;
  final call = uri.queryParameters['call'];
  if (call == null || call.isEmpty) return null;
  final language = uri.queryParameters['lang'];
  return JoinInfo(
    server: uri.queryParameters['server'] ?? defaultServer,
    callId: call,
    name: uri.queryParameters['name'] ?? '',
    language: supportedLanguages.contains(language) ? language! : 'en',
  );
}

class JoinInfo {
  final String server;
  final String callId;
  final String name;
  final String language;

  const JoinInfo({
    required this.server,
    required this.callId,
    required this.name,
    required this.language,
  });
}

class TranslationApp extends StatelessWidget {
  const TranslationApp({super.key});

  @override
  Widget build(BuildContext context) {
    return MaterialApp(
      title: 'Translation Call',
      theme: ThemeData(colorSchemeSeed: Colors.teal, useMaterial3: true),
      home: const JoinScreen(),
    );
  }
}

class JoinScreen extends StatefulWidget {
  /// For tests: the HTTP client and the LiveKit client.
  final http.Client? httpClient;
  final TranslationClient Function() newClient;
  const JoinScreen({
    super.key,
    this.httpClient,
    this.newClient = LiveKitTranslationClient.new,
  });

  @override
  State<JoinScreen> createState() => _JoinScreenState();
}

class _JoinScreenState extends State<JoinScreen> {
  final _server = TextEditingController(text: defaultServer);
  final _call = TextEditingController();
  final _name = TextEditingController();
  late final http.Client _http = widget.httpClient ?? http.Client();
  String _language = 'en';
  bool _busy = false;
  String? _error;
  StreamSubscription<Uri>? _linkSub;
  final _appLinks = AppLinks();

  @override
  void initState() {
    super.initState();
    // Deep-link join: lets scripts/emulators launch the app pre-filled via
    //   adb shell am start -a android.intent.action.VIEW \
    //     -d "translationmobile://join?server=...&call=...&name=...&lang=zh"
    _initDeepLink();
  }

  Future<void> _initDeepLink() async {
    try {
      final initial = await _appLinks.getInitialLink();
      if (initial != null) _applyLink(initial.toString());
    } catch (_) {}
    _linkSub = _appLinks.uriLinkStream.listen((uri) {
      _applyLink(uri.toString());
    });
  }

  void _applyLink(String link) {
    final info = parseJoinLink(link);
    if (info == null || _busy || !mounted) return;
    setState(() {
      _server.text = info.server;
      _call.text = info.callId;
      _name.text = info.name;
      _language = info.language;
    });
    _join();
  }

  @override
  void dispose() {
    _linkSub?.cancel();
    _server.dispose();
    _call.dispose();
    _name.dispose();
    if (widget.httpClient == null) _http.close();
    super.dispose();
  }

  /// Consent first, then the token, then the microphone permission and the
  /// room. Every join asks again.
  Future<void> _join() async {
    if (_busy) return;
    setState(() {
      _busy = true;
      _error = null;
    });
    try {
      final creds = await JoinApi(_server.text, _http).join(
        _call.text.trim(),
        _name.text.trim(),
        (text) async => mounted ? await askTranslationConsent(context, text) : null,
      );
      if (creds == null || !mounted) return;
      final client = widget.newClient();
      try {
        await client.connect(
          serverUrl: creds.wsUrl,
          token: creds.token,
          identity: creds.identity,
          preferredLanguage: _language,
        );
      } catch (_) {
        throw JoinException(client.error ?? 'Could not connect to the call.');
      }
      if (!mounted) return;
      await Navigator.of(context).push(
        MaterialPageRoute(builder: (_) => CallScreen(client: client)),
      );
    } on JoinException catch (e) {
      if (mounted) setState(() => _error = e.message);
    } finally {
      if (mounted) setState(() => _busy = false);
    }
  }

  @override
  Widget build(BuildContext context) {
    return Scaffold(
      appBar: AppBar(title: const Text('Join translation call')),
      body: ListView(
        padding: const EdgeInsets.all(16),
        children: [
          if (_error != null) ...[
            // A live region: TalkBack reads the message when it appears.
            Semantics(
              liveRegion: true,
              child: Text(
                _error!,
                style: TextStyle(color: Theme.of(context).colorScheme.error),
              ),
            ),
            const SizedBox(height: 12),
          ],
          TextField(
            controller: _call,
            decoration: const InputDecoration(labelText: 'Call code'),
          ),
          const SizedBox(height: 12),
          TextField(
            controller: _name,
            maxLength: 64,
            decoration: const InputDecoration(labelText: 'Your name'),
          ),
          const SizedBox(height: 12),
          TextField(
            controller: _server,
            keyboardType: TextInputType.url,
            decoration: const InputDecoration(labelText: 'Server address'),
          ),
          const SizedBox(height: 12),
          DropdownButtonFormField<String>(
            key: ValueKey(_language), // a link can change it
            initialValue: _language,
            decoration: const InputDecoration(labelText: 'My language'),
            items: const [
              DropdownMenuItem(value: 'en', child: Text('English')),
              DropdownMenuItem(value: 'zh', child: Text('Mandarin 中文')),
              DropdownMenuItem(value: 'es', child: Text('Español')),
              DropdownMenuItem(value: 'tl', child: Text('Tagalog')),
            ],
            onChanged: (v) => setState(() => _language = v ?? 'en'),
          ),
          const SizedBox(height: 24),
          FilledButton.icon(
            onPressed: _busy ? null : _join,
            icon: _busy
                ? const SizedBox(
                    width: 18,
                    height: 18,
                    child: CircularProgressIndicator(strokeWidth: 2),
                  )
                : const Icon(Icons.call),
            label: Text(_busy ? 'Joining…' : 'Join call'),
          ),
        ],
      ),
    );
  }
}
