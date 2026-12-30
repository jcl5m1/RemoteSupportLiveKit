// The consent question (#2641): asked on every join, before the server gives a
// token. The wording comes from the server (backend/app/services/consent.py).
// Same dialog as mobile/lib/widgets/consent_dialog.dart, with another title.

import 'package:flutter/material.dart';

const consentTitle = 'Consent to translation';
const consentYesLabel = 'Agree and join';
const consentNoLabel = 'Do not agree';

/// Shows the question. Only the two buttons answer it: the back button and a
/// tap outside do nothing. Null if the screen is gone.
Future<bool?> askTranslationConsent(BuildContext context, String text) {
  const size = Size.fromHeight(52);
  return showDialog<bool>(
    context: context,
    barrierDismissible: false,
    builder: (context) => PopScope(
      canPop: false,
      child: AlertDialog(
        // TalkBack speaks the route label when the dialog opens, so the full
        // text is read without a search on the screen.
        semanticLabel: '$consentTitle. $text',
        scrollable: true,
        title: Semantics(header: true, child: const Text(consentTitle)),
        content: Text(text, style: Theme.of(context).textTheme.bodyLarge),
        actions: [
          Column(
            mainAxisSize: MainAxisSize.min,
            crossAxisAlignment: CrossAxisAlignment.stretch,
            children: [
              FilledButton(
                key: const Key('consentYes'),
                style: FilledButton.styleFrom(minimumSize: size),
                onPressed: () => Navigator.of(context).pop(true),
                child: const Text(consentYesLabel),
              ),
              const SizedBox(height: 12),
              OutlinedButton(
                key: const Key('consentNo'),
                style: OutlinedButton.styleFrom(minimumSize: size),
                onPressed: () => Navigator.of(context).pop(false),
                child: const Text(consentNoLabel),
              ),
            ],
          ),
        ],
      ),
    ),
  );
}
