// The caller's button "Ask for a person" and the result (#2666).

import 'package:flutter/material.dart';

import '../models/call_state.dart';

class AskPersonWidget extends StatelessWidget {
  final CallState state;
  final VoidCallback onAsk;

  const AskPersonWidget({super.key, required this.state, required this.onAsk});

  @override
  Widget build(BuildContext context) {
    final error = state.askPersonError;
    final text = error ?? state.personRequest?.text;
    return Column(
      crossAxisAlignment: CrossAxisAlignment.stretch,
      children: [
        FilledButton.icon(
          key: const Key('askPerson'),
          style: FilledButton.styleFrom(minimumSize: const Size.fromHeight(52)),
          onPressed: state.askingPerson ? null : onAsk,
          icon: const Icon(Icons.support_agent),
          label: Text(state.askingPerson ? 'Sending the alert…' : 'Ask for a person'),
        ),
        if (text != null)
          Padding(
            padding: const EdgeInsets.only(top: 8),
            // The assistant says the result. Without the assistant, the screen
            // reader does; both at the same moment are hard to understand.
            child: Semantics(
              liveRegion: error != null || state.agent == null,
              child: Text(
                text,
                key: const Key('askPersonResult'),
                style: Theme.of(context).textTheme.bodyLarge?.copyWith(
                      color: error != null ? Theme.of(context).colorScheme.error : null,
                    ),
              ),
            ),
          ),
      ],
    );
  }
}
