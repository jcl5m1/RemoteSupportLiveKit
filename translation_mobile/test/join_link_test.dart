import 'package:flutter_test/flutter_test.dart';
import 'package:translation_mobile/main.dart';

void main() {
  test('parses a full join link', () {
    final info = parseJoinLink(
      'translationmobile://join?server=https://example.com/livekit'
      '&call=team-1&name=Li%20Na&lang=zh',
    );
    expect(info, isNotNull);
    expect(info!.server, 'https://example.com/livekit');
    expect(info.callId, 'team-1');
    expect(info.name, 'Li Na');
    expect(info.language, 'zh');
  });

  test('defaults server, name and language', () {
    final info = parseJoinLink('translationmobile://join?call=team-1&lang=xx');
    expect(info!.server, defaultServer);
    expect(info.name, '');
    expect(info.language, 'en');
  });

  test('rejects missing params and wrong schemes', () {
    expect(parseJoinLink('translationmobile://join?server=https://x'), isNull);
    expect(parseJoinLink('https://join?server=a&call=b'), isNull);
    expect(parseJoinLink('not a uri at all'), isNull);
  });

  test('rejects an old link with a token: it would skip the question', () {
    expect(
      parseJoinLink('translationmobile://join?url=wss://x&token=a.b.c&identity=user-zh&lang=zh'),
      isNull,
    );
  });
}
