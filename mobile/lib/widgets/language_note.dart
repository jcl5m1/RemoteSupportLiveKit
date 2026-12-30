// The AI assistant understands only English: say so before a caller speaks to it
// in another language, and name the way that needs no speech (#2772).
//
// The app has no translations. The locale of each part makes the screen reader
// read it with the voice of that language, if the phone has one.

import 'package:flutter/material.dart';

const _en = Locale('en');
const _es = Locale('es');

class LanguageNote extends StatelessWidget {
  const LanguageNote({super.key});

  @override
  Widget build(BuildContext context) {
    final style = Theme.of(context).textTheme.bodyLarge;
    return Column(
      crossAxisAlignment: CrossAxisAlignment.stretch,
      children: [
        // The name of the button stays English here, as on the button.
        Text.rich(
          const TextSpan(
            locale: _es,
            children: [
              TextSpan(
                text: 'El asistente de IA solo entiende inglés. Para pedir una persona, pulse «',
                locale: _es,
              ),
              TextSpan(text: 'Ask for a person', locale: _en),
              TextSpan(text: '». Es posible que esa persona solo hable inglés.', locale: _es),
            ],
          ),
          key: const Key('languageNoteEs'),
          style: style,
        ),
        const SizedBox(height: 8),
        Text.rich(
          const TextSpan(
            text: 'The AI assistant understands only English. To ask for a person, press '
                '“Ask for a person”. That person may speak only English.',
            locale: _en,
          ),
          key: const Key('languageNoteEn'),
          style: style,
        ),
      ],
    );
  }
}
