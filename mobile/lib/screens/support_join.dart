// Support join screen. Three entry paths, one resolution:
// 1) type a 6-char code, 2) scan a QR code, 3) deep link.
// A code and a name are enough; the Google sign-in is optional (#2624).
// See docs/07-flutter-app.md § SupportJoin.

import 'dart:math';

import 'package:flutter/material.dart';
import 'package:flutter_riverpod/flutter_riverpod.dart';
import 'package:mobile_scanner/mobile_scanner.dart';

import '../models/call_state.dart';
import '../models/consent.dart';
import '../providers.dart';
import '../services/api_client.dart';
import '../services/support_reconnect.dart';
import '../utils/display_name.dart';
import '../utils/join_code.dart';
import '../widgets/consent_dialog.dart';
import 'call_screen.dart';
import 'support_sign_in.dart';

class SupportJoinScreen extends ConsumerStatefulWidget {
  final String? initialCode;

  const SupportJoinScreen({super.key, this.initialCode});

  @override
  ConsumerState<SupportJoinScreen> createState() => _SupportJoinScreenState();
}

class _SupportJoinScreenState extends ConsumerState<SupportJoinScreen> {
  final _nameController = TextEditingController();
  final _nameFocus = FocusNode();
  final _codeFocus = FocusNode();
  late final TextEditingController _codeController;
  bool _loading = false;
  String? _error;
  String? _nameError;
  SupportReconnect? _reconnect;
  ({String code, String value})? _secret; // one for each join code
  bool _showScanner = false;

  @override
  void initState() {
    super.initState();
    _codeController = TextEditingController(text: widget.initialCode ?? '');
    _loadSaved();
  }

  Future<void> _loadSaved() async {
    final name = await savedDisplayName();
    final reconnect = await SupportReconnect.load();
    if (!mounted) return;
    setState(() {
      if (_nameController.text.isEmpty) _nameController.text = name;
      _reconnect = reconnect;
    });
  }

  @override
  void dispose() {
    _nameController.dispose();
    _nameFocus.dispose();
    _codeFocus.dispose();
    _codeController.dispose();
    super.dispose();
  }

  String _normalizeCode(String raw) => normalizeJoinCode(raw);

  /// The error text of a field is a live region: a screen reader says it.
  void _showError(String message, {bool name = false}) {
    setState(() {
      _nameError = name ? message : null;
      _error = name ? null : message;
    });
    (name ? _nameFocus : _codeFocus).requestFocus();
  }

  Future<void> _signInAndJoin() async {
    final auth = ref.read(supportAuthProvider);
    if (!auth.isSignedIn) {
      final done = await Navigator.of(context)
          .push<bool>(MaterialPageRoute(builder: (_) => const SupportSignInScreen()));
      if (done != true || !mounted) return;
    }
    setState(() {}); // the hint and the button follow the sign-in
    if (_codeController.text.isNotEmpty) await _join();
  }

  /// For an account that is not permitted, or a sign-in that does not work.
  Future<void> _signOut() async {
    try {
      await ref.read(supportAuthProvider).signOut();
    } catch (_) {
      if (mounted) _showError('Could not sign out. Please try again.');
      return;
    }
    if (mounted) setState(() => _error = null);
  }

  Future<void> _join() async {
    final name = _nameController.text.trim();
    if (name.isEmpty) return _showError(nameRequiredMessage, name: true);
    final code = _normalizeCode(_codeController.text.replaceAll(RegExp(r'\s'), ''));
    if (code.length != 6) return _showError('Enter the 6-character code from the caller.');

    setState(() {
      _loading = true;
      _error = null;
      _nameError = null;
    });

    try {
      await saveDisplayName(name);
      final auth = ref.read(supportAuthProvider);
      final api = ref.read(apiClientProvider);
      final idToken = auth.isSignedIn ? await auth.idToken() : null;
      final response = await _joinWithConsent(api, code, name, idToken);
      if (response == null) return;
      final reconnect = SupportReconnect(
        sessionId: response['session_id'] as String,
        token: response['support_session_token'] as String,
        verified: response['verified'] == true,
      );
      // Before the connection: the code is used up now.
      await reconnect.save();
      if (!mounted) return;
      setState(() => _reconnect = reconnect);

      final livekit = response['livekit'] as Map<String, dynamic>?;
      if (livekit == null) {
        _showError('No room was returned. Please try again.');
        return;
      }
      await _enter(livekit, reconnect, joinCode: code);
    } on ApiException catch (e) {
      String message;
      switch (e.code) {
        case 'code_not_found':
          message = 'That code is not correct. Check it with the caller.';
          break;
        case 'code_expired':
          message = 'This code has expired. Ask the caller for a new call and a new code.';
          break;
        case 'role_occupied':
          message = 'This code was already used. Ask the caller for a new call and a new code.';
          break;
        case 'session_not_joinable':
          message = 'This session is not ready to join yet.';
          break;
        case 'domain_not_allowed':
          message = 'This account is not authorized for support access.';
          break;
        default:
          message = e.message;
      }
      if (mounted) _showError(message, name: e.code == 'name_required' || e.code == 'name_not_allowed');
    } catch (e) {
      if (mounted) {
        _showError(_reconnect == null
            ? 'Could not join. Please try again.'
            : 'Could not connect. Try the button Reconnect to your last call.');
      }
    } finally {
      if (mounted) setState(() => _loading = false);
    }
  }

  Future<void> _reconnectToCall() async {
    final saved = _reconnect!;
    setState(() {
      _loading = true;
      _error = null;
    });
    try {
      final credentials = await ref.read(apiClientProvider).reconnectSupport(saved.sessionId, saved.token);
      await _enter(credentials, saved);
    } on ApiException catch (e) {
      if (e.statusCode == 401 || e.statusCode == 410) {
        await SupportReconnect.clear();
        if (mounted) setState(() => _reconnect = null);
      }
      if (mounted) _showError(e.message);
    } catch (_) {
      if (mounted) _showError('Could not connect. Please try again.');
    } finally {
      if (mounted) setState(() => _loading = false);
    }
  }

  Future<void> _enter(Map<String, dynamic> livekit, SupportReconnect reconnect, {String? joinCode}) async {
    await ref.read(callControllerProvider.notifier).connect(
          wsUrl: livekit['ws_url'] as String,
          token: livekit['token'] as String,
          role: Role.support,
          sessionId: reconnect.sessionId,
          tokenExpiresAt: _parseIso(livekit['expires_at'] as String?),
          joinCode: joinCode,
          supportToken: reconnect.token,
          signedIn: reconnect.verified,
        );
    if (!mounted) return;
    Navigator.of(context).pushAndRemoveUntil(
      MaterialPageRoute(builder: (_) => const CallScreen()),
      (_) => false,
    );
  }

  /// Same steps as the open call (MeetController): the server refuses the first
  /// request with the current text, the operator answers, and we send it again.
  String _secretFor(String code) {
    if (_secret?.code != code) {
      final random = Random.secure();
      final value = List.generate(64, (_) => random.nextInt(16).toRadixString(16)).join();
      _secret = (code: code, value: value);
    }
    return _secret!.value;
  }

  Future<Map<String, dynamic>?> _joinWithConsent(
      ApiClient api, String code, String name, String? idToken) async {
    ConsentAnswer? answer;
    while (true) {
      try {
        return await api.joinSession(joinCode: code, displayName: name, deviceSecret: _secretFor(code), idToken: idToken, consent: answer);
      } on ApiException catch (e) {
        final question = consentQuestion(e.code, e.details);
        if (question == null) rethrow;
        if (!mounted) return null;
        final accepted = await askRecordingConsent(context, question.text);
        if (accepted == null) return null;
        answer = ConsentAnswer(accepted: accepted, textVersion: question.version);
      }
    }
  }

  DateTime? _parseIso(String? value) {
    if (value == null) return null;
    try {
      return DateTime.parse(value);
    } catch (_) {
      return null;
    }
  }

  void _onScan(BarcodeCapture capture) {
    final barcodes = capture.barcodes;
    final code = barcodes.isNotEmpty ? barcodes.first.rawValue : null;
    if (code == null) return;
    final normalized = _normalizeCode(joinCodeFromLink(code) ?? code);
    setState(() {
      _codeController.text = normalized;
      _showScanner = false;
    });
    _join();
  }

  @override
  Widget build(BuildContext context) {
    return Scaffold(
      appBar: AppBar(title: const Text('Join a call')),
      body: SafeArea(
        child: Padding(
          padding: const EdgeInsets.all(24.0),
          child: _showScanner ? _buildScanner() : _buildForm(),
        ),
      ),
    );
  }

  Widget _buildForm() {
    final signedIn = ref.watch(supportAuthProvider).isSignedIn;
    return ListView(
      children: [
        if (_reconnect != null) ...[
          FilledButton.icon(
            key: const Key('reconnectBtn'),
            style: FilledButton.styleFrom(minimumSize: const Size.fromHeight(52)),
            onPressed: _loading ? null : _reconnectToCall,
            icon: const Icon(Icons.refresh),
            label: const Text('Reconnect to your last call'),
          ),
          const SizedBox(height: 24),
        ],
        TextField(
          key: const Key('supportName'),
          controller: _nameController,
          focusNode: _nameFocus,
          maxLength: maxNameLength,
          textCapitalization: TextCapitalization.words,
          autofillHints: const [AutofillHints.name],
          textInputAction: TextInputAction.next,
          decoration: InputDecoration(
            labelText: 'Your name',
            helperText: signedIn
                ? 'The caller hears your name, and that you are signed in.'
                : 'The caller hears your name, and that you are not verified.',
            helperMaxLines: 2,
            errorText: _nameError,
            errorMaxLines: 3,
            border: const OutlineInputBorder(),
            counterText: '',
          ),
        ),
        const SizedBox(height: 24),
        TextField(
          key: const Key('supportCode'),
          controller: _codeController,
          focusNode: _codeFocus,
          textCapitalization: TextCapitalization.characters,
          autocorrect: false,
          enableSuggestions: false,
          maxLength: 6,
          style: const TextStyle(letterSpacing: 8, fontSize: 24, fontFamilyFallback: ['monospace']),
          decoration: InputDecoration(
            labelText: 'Join code from the caller, 6 characters',
            errorText: _error,
            errorMaxLines: 4,
            border: const OutlineInputBorder(),
            counterText: '',
          ),
          onChanged: (value) {
            final normalized = _normalizeCode(value);
            if (normalized != value) {
              _codeController.text = normalized;
              _codeController.selection = TextSelection.fromPosition(
                TextPosition(offset: normalized.length),
              );
            }
          },
          onSubmitted: (_) => _join(),
        ),
        const SizedBox(height: 16),
        FilledButton(
          key: const Key('supportJoin'),
          style: FilledButton.styleFrom(minimumSize: const Size.fromHeight(52)),
          onPressed: _loading ? null : _join,
          child: _loading
              ? const SizedBox(
                  height: 20,
                  width: 20,
                  child: CircularProgressIndicator(
                    strokeWidth: 2, color: Colors.white, semanticsLabel: 'Joining the call',
                  ),
                )
              : const Text('Join call'),
        ),
        const SizedBox(height: 12),
        OutlinedButton.icon(
          onPressed: _loading
              ? null
              : () => setState(() => _showScanner = true),
          icon: const Icon(Icons.qr_code_scanner),
          label: const Text('Scan QR code'),
        ),
        if (!signedIn) ...[
          const SizedBox(height: 12),
          TextButton.icon(
            key: const Key('supportSignIn'),
            onPressed: _loading ? null : _signInAndJoin,
            icon: const Icon(Icons.login),
            label: const Text('Sign in with Google (support operators)'),
          ),
        ] else ...[
          const SizedBox(height: 12),
          TextButton.icon(
            key: const Key('supportSignOut'),
            onPressed: _loading ? null : _signOut,
            icon: const Icon(Icons.logout),
            label: const Text('Sign out and join without sign-in'),
          ),
        ],
      ],
    );
  }

  Widget _buildScanner() {
    return Column(
      crossAxisAlignment: CrossAxisAlignment.stretch,
      children: [
        Expanded(
          child: ClipRRect(
            borderRadius: BorderRadius.circular(12),
            child: MobileScanner(
              onDetect: _onScan,
            ),
          ),
        ),
        const SizedBox(height: 12),
        OutlinedButton(
          onPressed: () => setState(() => _showScanner = false),
          child: const Text('Cancel'),
        ),
      ],
    );
  }
}
