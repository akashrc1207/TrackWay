import 'package:flutter/foundation.dart';

class TimeUtils {
  /// Safely parses an ISO-8601 timestamp string or legacy 12-hour clock string
  /// and returns a DateTime object converted to local device time.
  static DateTime? parseToLocal(String? timestamp) {
    if (timestamp == null || timestamp.trim().isEmpty) return null;
    final strInput = timestamp.trim();
    if (strInput == "Passed" || strInput == "Now" || strInput == "Departed" || strInput == "At Stop") {
      return null;
    }

    try {
      final parsed = DateTime.parse(strInput);
      final dtUtc = parsed.isUtc ? parsed : DateTime.utc(parsed.year, parsed.month, parsed.day, parsed.hour, parsed.minute, parsed.second);
      return dtUtc.toLocal();
    } catch (_) {
      final match = RegExp(r'^(\d{1,2}):(\d{2})\s*(AM|PM)$', caseSensitive: false).firstMatch(strInput);
      if (match != null) {
        int h = int.parse(match.group(1)!);
        final m = int.parse(match.group(2)!);
        final period = match.group(3)!.toUpperCase();
        if (period == "PM" && h < 12) h += 12;
        if (period == "AM" && h == 12) h = 0;

        final nowUtc = DateTime.now().toUtc();
        final dtUtc = DateTime.utc(nowUtc.year, nowUtc.month, nowUtc.day, h, m);
        return dtUtc.toLocal();
      }
      return null;
    }
  }

  /// Formats an ISO-8601 timestamp string, legacy 12-hour clock string, or DateTime object into
  /// a 12-hour local device clock time string (e.g. "4:00 PM" or "10:37 AM").
  /// Preserves special non-timestamp strings like "Passed", "Now", "Departed".
  static String formatLocalClockTime(dynamic timeInput) {
    if (timeInput == null) return "";
    
    final strInput = timeInput.toString().trim();
    if (strInput.isEmpty) return "";
    
    if (strInput == "Passed" || strInput == "Now" || strInput == "Departed" || strInput == "At Stop") {
      return strInput;
    }

    DateTime? dtUtc;
    if (timeInput is DateTime) {
      dtUtc = timeInput.toUtc();
    } else {
      try {
        final parsed = DateTime.parse(strInput);
        dtUtc = parsed.isUtc ? parsed : DateTime.utc(parsed.year, parsed.month, parsed.day, parsed.hour, parsed.minute, parsed.second);
      } catch (_) {
        final match = RegExp(r'^(\d{1,2}):(\d{2})\s*(AM|PM)$', caseSensitive: false).firstMatch(strInput);
        if (match != null) {
          int h = int.parse(match.group(1)!);
          final m = int.parse(match.group(2)!);
          final period = match.group(3)!.toUpperCase();
          if (period == "PM" && h < 12) h += 12;
          if (period == "AM" && h == 12) h = 0;

          final nowUtc = DateTime.now().toUtc();
          dtUtc = DateTime.utc(nowUtc.year, nowUtc.month, nowUtc.day, h, m);
        }
      }
    }

    if (dtUtc == null) return strInput;

    final dtLocal = dtUtc.toLocal();

    final hour = dtLocal.hour == 0 ? 12 : (dtLocal.hour > 12 ? dtLocal.hour - 12 : dtLocal.hour);
    final minute = dtLocal.minute.toString().padLeft(2, '0');
    final period = dtLocal.hour >= 12 ? "PM" : "AM";
    final formatted = "$hour:$minute $period";

    final now = DateTime.now();
    debugPrint("[ETA_DEBUG] raw arrival_time received: $strInput");
    debugPrint("[ETA_DEBUG] parsed UTC value: $dtUtc");
    debugPrint("[ETA_DEBUG] local DateTime after toLocal(): $dtLocal");
    debugPrint("[ETA_DEBUG] final displayed time: $formatted");
    debugPrint("[ETA_DEBUG] device DateTime.now(): $now");
    debugPrint("[ETA_DEBUG] device timezone/offset: ${now.timeZoneName} / ${now.timeZoneOffset}");

    return formatted;
  }
}
