// The caller asked for a support person (#2666). The backend says what happened;
// the text on the screen must say only that. States: docs/04-api-contract.md.

class PersonRequest {
  final String state;
  final int people;
  final Duration answerTime;
  final bool noAnswer; // the answer time is over and nobody joined

  const PersonRequest({
    required this.state,
    this.people = 0,
    this.answerTime = const Duration(minutes: 2),
    this.noAnswer = false,
  });

  /// From the answer of the server or from the room metadata; null if it is not valid.
  static PersonRequest? fromJson(Object? json) {
    if (json is! Map<String, dynamic> || json['state'] is! String) return null;
    return PersonRequest(
      state: json['state'] as String,
      people: (json['people'] as num?)?.toInt() ?? 0,
      answerTime: Duration(seconds: (json['answer_seconds'] as num?)?.toInt() ?? 120),
    );
  }

  PersonRequest get withoutAnswer =>
      PersonRequest(state: state, people: people, answerTime: answerTime, noAnswer: true);

  /// Also when the answer of the server got lost: the alert can have gone out.
  static const unknownText = 'It is not known if the alert went out. Ask again in two minutes.';

  String get text {
    if (noAnswer) return 'Nobody has joined yet. You can ask again.';
    final persons = people == 1 ? 'one support person' : '$people support persons';
    return switch (state) {
      'alerted' => 'An alert went to $persons.',
      'waiting' => 'An alert already went to $persons. Please wait a little longer.',
      'nobody_on_duty' =>
        'No support person is on duty now, so nobody got an alert. You are on the waiting list.',
      'not_reached' =>
        'The alert did not reach anybody. You are on the waiting list. Ask again in two minutes.',
      'sending' => 'The alert is on its way.',
      'unknown' => unknownText,
      'limit' => 'No more alerts are possible now. You stay on the waiting list.',
      'joined' =>
        'A supporter already joined this call, and nobody else can join it. If that person does not come back, start a new call.',
      _ => 'The server got your request.',
    };
  }
}
