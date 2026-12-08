import 'package:flutter_test/flutter_test.dart';
import 'package:trackway_app/utils/time_utils.dart';

void main() {
  test('special strings pass through unchanged', () {
    expect(TimeUtils.formatLocalClockTime('Passed'), 'Passed');
    expect(TimeUtils.formatLocalClockTime('Now'), 'Now');
    expect(TimeUtils.formatLocalClockTime(''), '');
    expect(TimeUtils.formatLocalClockTime(null), '');
  });

  test('ISO timestamp is shown as a 12-hour clock time', () {
    final s = TimeUtils.formatLocalClockTime('2026-09-24T10:05:00Z');
    expect(RegExp(r'^\d{1,2}:\d{2} (AM|PM)$').hasMatch(s), isTrue);
  });

  test('parseToLocal ignores non-time strings', () {
    expect(TimeUtils.parseToLocal('Departed'), isNull);
    expect(TimeUtils.parseToLocal('2026-09-24T10:05:00Z'), isNotNull);
  });
}
