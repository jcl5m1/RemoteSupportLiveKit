// Join-code normalization utilities. See docs/07-flutter-app.md § SupportJoin.

/// The code in a link of a caller (`https://<host>/j/<code>`, `?join=<code>` or
/// `remotesupport://join?code=<code>`), or null if the text is not such a link.
String? joinCodeFromLink(String text) {
  final uri = Uri.tryParse(text.trim());
  if (uri == null || !uri.hasScheme) return null;
  final segments = uri.pathSegments;
  final j = segments.indexOf('j');
  if (j >= 0 && j + 1 < segments.length) return segments[j + 1];
  final isJoin = uri.scheme == 'remotesupport' && uri.host == 'join';
  final code = uri.queryParameters['join'] ?? (isJoin ? uri.queryParameters['code'] : null);
  return code == null || code.isEmpty ? null : code;
}

/// One character at a time, so a screen reader does not read the code as a word.
String spelledJoinCode(String code) => code.split('').join(' ');

/// Maps ambiguous characters to unambiguous ones (FR-1.3):
///   I, L → 1; O → 0; U → V.
/// The result is upper-cased. Non-alphanumeric input is left in place so the
/// caller can decide whether to reject based on length.
String normalizeJoinCode(String raw) {
  return raw
      .toUpperCase()
      .replaceAll('I', '1')
      .replaceAll('L', '1')
      .replaceAll('O', '0')
      .replaceAll('U', 'V');
}
