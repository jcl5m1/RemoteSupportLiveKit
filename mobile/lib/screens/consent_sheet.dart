// Blocking consent gate (FR-7.1). See docs/07-flutter-app.md § ConsentSheet.
//
// Non-dismissible. Renders `consent_text` and `consent_text_version` from the
// server response — never hardcode the wording, the server owns the version
// and old consent records must stay meaningful.

import 'package:flutter/material.dart';
import 'package:flutter_riverpod/flutter_riverpod.dart';

import '../models/call_state.dart';
import '../models/consent.dart';
import '../providers.dart';
import '../services/api_client.dart';
import '../widgets/consent_dialog.dart';
import 'waiting_room.dart';

class ConsentSheetScreen extends ConsumerStatefulWidget {
  final Map<String, dynamic> session;

  const ConsentSheetScreen({super.key, required this.session});

  @override
  ConsumerState<ConsentSheetScreen> createState() => _ConsentSheetScreenState();
}

class _ConsentSheetScreenState extends ConsumerState<ConsentSheetScreen> {
  bool _loading = false;
  String? _error;

  String get _sessionId => widget.session['session_id'] as String;
  late String _consentText = widget.session['consent_text'] as String? ?? '';
  late String _consentVersion = widget.session['consent_text_version'] as String? ?? '';
  String get _callerToken => widget.session['caller_session_token'] as String? ?? '';

  @override
  void initState() {
    super.initState();
    ref.read(apiClientProvider).setCallerToken(_callerToken);
  }

  Future<void> _submit(bool accepted) async {
    setState(() {
      _loading = true;
      _error = null;
    });

    try {
      final api = ref.read(apiClientProvider);
      final response = await api.recordConsent(
        sessionId: _sessionId,
        accepted: accepted,
        consentTextVersion: _consentVersion,
      );
      if (!mounted) return;

      if (accepted) {
        final livekit = response['livekit'] as Map<String, dynamic>?;
        if (livekit == null) {
          setState(() => _error = 'No room was created. Please try again.');
          return;
        }
        final controller = ref.read(callControllerProvider.notifier);
        await controller.connect(
          wsUrl: livekit['ws_url'] as String,
          token: livekit['token'] as String,
          role: Role.caller,
          sessionId: _sessionId,
          tokenExpiresAt: _parseIso(livekit['expires_at'] as String?),
          joinCode: widget.session['join_code'] as String?,
        );
        if (!mounted) return;
        Navigator.of(context).pushAndRemoveUntil(
          MaterialPageRoute(
            builder: (_) => WaitingRoomScreen(
              joinCode: widget.session['join_code'] as String? ?? '',
              joinLink: widget.session['universal_link'] as String? ?? '',
            ),
          ),
          (_) => false,
        );
      } else {
        // "Do not agree" ends the attempt; the start screen stays below.
        Navigator.of(context).pushAndRemoveUntil(
          MaterialPageRoute(builder: (_) => const _DeclinedSummaryScreen()),
          (route) => route.isFirst,
        );
      }
    } on ApiException catch (e) {
      final question = consentQuestion(e.code, e.details);
      setState(() {
        if (question == null) {
          _error = e.message;
        } else {
          // The text changed after this session was created: ask again.
          _consentText = question.text;
          _consentVersion = question.version;
          _error = 'The text changed. Please read it again.';
        }
      });
    } catch (e) {
      setState(() => _error = 'Could not record consent. Please try again.');
    } finally {
      if (mounted) setState(() => _loading = false);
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

  @override
  Widget build(BuildContext context) {
    return PopScope(
      canPop: false,
      // The screen reader speaks this label when the screen opens, so the full
      // text is read without a search on the screen.
      child: Semantics(
        scopesRoute: true,
        namesRoute: true,
        explicitChildNodes: true,
        label: '$consentTitle. $_consentText',
        child: _page(context),
      ),
    );
  }

  Widget _page(BuildContext context) {
    return Scaffold(
      appBar: AppBar(
        title: const Text(consentTitle),
        automaticallyImplyLeading: false,
      ),
      body: SafeArea(
        child: Padding(
          padding: const EdgeInsets.all(24.0),
          child: Column(
            crossAxisAlignment: CrossAxisAlignment.stretch,
            children: [
              Expanded(
                child: SingleChildScrollView(
                  child: Text(
                    _consentText,
                    style: Theme.of(context).textTheme.bodyLarge,
                  ),
                ),
              ),
              if (_error != null) ...[
                const SizedBox(height: 16),
                Semantics(
                  liveRegion: true,
                  child: Text(_error!, style: TextStyle(color: Theme.of(context).colorScheme.error)),
                ),
              ],
              const SizedBox(height: 16),
              if (_loading) ...[
                const LinearProgressIndicator(semanticsLabel: 'Starting the call'),
                const SizedBox(height: 12),
              ],
              ConsentButtons(onAnswer: _loading ? null : _submit),
            ],
          ),
        ),
      ),
    );
  }
}

class _DeclinedSummaryScreen extends StatelessWidget {
  const _DeclinedSummaryScreen();

  @override
  Widget build(BuildContext context) {
    return Scaffold(
      body: SafeArea(
        child: Padding(
          padding: const EdgeInsets.all(24.0),
          child: Column(
            mainAxisAlignment: MainAxisAlignment.center,
            crossAxisAlignment: CrossAxisAlignment.stretch,
            children: [
              Icon(Icons.mic_off_outlined, size: 64, color: Theme.of(context).colorScheme.error),
              const SizedBox(height: 16),
              Text(
                'This call needs your consent to be recorded.',
                textAlign: TextAlign.center,
                style: Theme.of(context).textTheme.headlineSmall,
              ),
              const SizedBox(height: 8),
              const Text(
                'You declined, so the session has ended. You can start a new one any time.',
                textAlign: TextAlign.center,
              ),
              const SizedBox(height: 24),
              FilledButton(
                onPressed: () => Navigator.of(context).popUntil((route) => route.isFirst),
                child: const Text('Back to start'),
              ),
            ],
          ),
        ),
      ),
    );
  }
}
