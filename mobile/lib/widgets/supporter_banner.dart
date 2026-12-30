// Shows the caller who joined, and if the person signed in (#2624). The agent
// also says it; this is the text for the screen and for TalkBack.

import 'package:flutter/material.dart';

/// Name and mark of a supporter. Both come from the token that the server
/// signed. Without the mark, the person is not verified.
class Supporter {
  final String name;
  final bool verified;
  const Supporter({required this.name, required this.verified});

  factory Supporter.fromToken(String name, Map<String, String> attributes) =>
      Supporter(name: name.isEmpty ? 'No name' : name, verified: attributes['verified'] == 'true');

  String get mark => verified ? 'Signed in' : 'Not verified';

  /// "Not verified" first: a long name cannot hide it.
  String get announcement => verified
      ? '$name joined the call. Signed in.'
      : 'Not verified. A person without sign-in joined the call. Name: $name. '
          'To end the call, use the End call button.';
}

/// For a supporter without sign-in, until the caller heard who joined.
const waitForNoticeText =
    'The assistant tells the caller who you are. Wait: the caller cannot hear you yet.';
const canSpeakText = 'You can speak now.';

class WaitForNoticeBanner extends StatelessWidget {
  const WaitForNoticeBanner({super.key});

  @override
  Widget build(BuildContext context) => Container(
        key: const Key('waitForNotice'),
        padding: const EdgeInsets.symmetric(horizontal: 12, vertical: 8),
        decoration: BoxDecoration(color: const Color(0xFF5C2B00), borderRadius: BorderRadius.circular(8)),
        child: const Text(waitForNoticeText, style: TextStyle(color: Colors.white)),
      );
}

class SupporterBanner extends StatelessWidget {
  final Supporter supporter;
  const SupporterBanner({super.key, required this.supporter});

  @override
  Widget build(BuildContext context) {
    final verified = supporter.verified;
    return Semantics(
      container: true,
      label: 'Supporter: ${supporter.name}. ${supporter.mark}.',
      excludeSemantics: true,
      child: Container(
        key: const Key('supporterBanner'),
        padding: const EdgeInsets.symmetric(horizontal: 12, vertical: 8),
        decoration: BoxDecoration(
          color: verified ? const Color(0xFF1E4620) : const Color(0xFF5C2B00),
          borderRadius: BorderRadius.circular(8),
        ),
        child: Row(children: [
          Icon(verified ? Icons.verified_user : Icons.warning_amber, color: Colors.white, size: 20),
          const SizedBox(width: 8),
          Text(supporter.mark, style: const TextStyle(color: Colors.white, fontWeight: FontWeight.bold)),
          const SizedBox(width: 8),
          Expanded(
            child: Text(
              supporter.name,
              maxLines: 1,
              overflow: TextOverflow.ellipsis,
              style: const TextStyle(color: Colors.white),
            ),
          ),
        ]),
      ),
    );
  }
}
