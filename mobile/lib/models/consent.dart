/// One person's answer to the recording question, sent with a join request.
class ConsentAnswer {
  final bool accepted;
  final String textVersion;
  const ConsentAnswer({required this.accepted, required this.textVersion});

  Map<String, Object> toJson() => {'accepted': accepted, 'consent_text_version': textVersion};
}

/// Shows the consent text; null if the screen is gone.
typedef AskConsent = Future<bool?> Function(String text);

/// The question in the `details` of a `consent_required` error, or null.
({String text, String version})? consentQuestion(String code, Map<String, dynamic>? details) {
  final text = details?['consent_text'], version = details?['consent_text_version'];
  if (code != 'consent_required' || text is! String || version is! String) return null;
  return (text: text, version: version);
}
