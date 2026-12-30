// The recording question (#2619): asked on every connect, before the server
// gives a room token. The wording comes from the server (services/consent.py).

import 'package:flutter/material.dart';

const consentTitle = 'Consent to recording';
const consentYesLabel = 'Agree and join';
const consentNoLabel = 'Do not agree';

/// Shows the question. Only the two buttons answer it: the back button and a
/// tap outside do nothing. Null if the screen is gone.
Future<bool?> askRecordingConsent(BuildContext context, String text) => showDialog<bool>(
      context: context,
      barrierDismissible: false,
      builder: (context) => PopScope(
        canPop: false,
        child: AlertDialog(
          // TalkBack and VoiceOver speak the route label when the dialog opens,
          // so the full text is read without a search on the screen.
          semanticLabel: '$consentTitle. $text',
          scrollable: true,
          title: Semantics(header: true, child: const Text(consentTitle)),
          content: Text(text, style: Theme.of(context).textTheme.bodyLarge),
          actions: [
            ConsentButtons(onAnswer: (accepted) => Navigator.of(context).pop(accepted)),
          ],
        ),
      ),
    );

/// "Agree and join" above "Do not agree", full width, at least 48 dp high.
class ConsentButtons extends StatelessWidget {
  final ValueChanged<bool>? onAnswer; // null: disabled
  const ConsentButtons({super.key, required this.onAnswer});

  @override
  Widget build(BuildContext context) {
    const size = Size.fromHeight(52);
    final answer = onAnswer;
    return Column(
      mainAxisSize: MainAxisSize.min,
      crossAxisAlignment: CrossAxisAlignment.stretch,
      children: [
        FilledButton(
          key: const Key('consentYes'),
          style: FilledButton.styleFrom(minimumSize: size),
          onPressed: answer == null ? null : () => answer(true),
          child: const Text(consentYesLabel),
        ),
        const SizedBox(height: 12),
        OutlinedButton(
          key: const Key('consentNo'),
          style: OutlinedButton.styleFrom(minimumSize: size),
          onPressed: answer == null ? null : () => answer(false),
          child: const Text(consentNoLabel),
        ),
      ],
    );
  }
}
