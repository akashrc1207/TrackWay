import 'dart:convert';
import 'package:flutter/foundation.dart';
import 'package:shared_preferences/shared_preferences.dart';
import 'api_service.dart';

class OfflineGpsQueueService {
  static const String _queueKey = "offline_gps_queue";
  static bool _isFlushing = false;
  static const int _maxQueued = 300;

  /// Generate a unique idempotency key for every recorded GPS point.
  static String generateRecordId({required int busId, required int? journeyId, required DateTime timestamp}) {
    final journeyStr = journeyId != null ? "j${journeyId}_" : "";
    return "bus${busId}_$journeyStr${timestamp.millisecondsSinceEpoch}_${(timestamp.microsecond % 1000)}";
  }

  /// Persist a GPS point locally BEFORE attempting network transmission.
  static Future<Map<String, dynamic>> enqueue({
    required int busId,
    required int? journeyId,
    required double latitude,
    required double longitude,
    required double speed,
    required double accuracy,
    required double? heading,
    required DateTime capturedAt,
  }) async {
    final deviceRecordId = generateRecordId(
      busId: busId,
      journeyId: journeyId,
      timestamp: capturedAt,
    );

    final record = <String, dynamic>{
      "device_record_id": deviceRecordId,
      "bus_id": busId,
      "journey_id": journeyId,
      "latitude": latitude,
      "longitude": longitude,
      "speed": speed,
      "accuracy": accuracy,
      "heading": heading,
      "captured_at": capturedAt.toUtc().toIso8601String(),
    };

    try {
      final prefs = await SharedPreferences.getInstance();
      List<String> rawQueue = prefs.getStringList(_queueKey) ?? [];
      rawQueue.add(jsonEncode(record));
      // Keep up to ~10 minutes of fixes (one every ~2 s) while there is no
      // network, so a trip through a dead zone still arrives complete.
      if (rawQueue.length > _maxQueued) {
        rawQueue = rawQueue.sublist(rawQueue.length - _maxQueued);
      }
      await prefs.setStringList(_queueKey, rawQueue);
      debugPrint("[GPS_QUEUE] Enqueued local record $deviceRecordId (Total pending: ${rawQueue.length})");
    } catch (e) {
      debugPrint("[GPS_QUEUE] Error enqueuing record locally: $e");
    }

    return record;
  }

  /// Flush pending queued points to backend via batch API.
  static Future<void> flushQueue(ApiService apiService) async {
    if (_isFlushing) return;
    _isFlushing = true;

    try {
      final prefs = await SharedPreferences.getInstance();
      final List<String> rawQueue = prefs.getStringList(_queueKey) ?? [];

      if (rawQueue.isEmpty) {
        _isFlushing = false;
        return;
      }

      debugPrint("[GPS_QUEUE] Attempting to flush ${rawQueue.length} pending offline GPS records...");

      List<Map<String, dynamic>> pendingRecords = [];
      for (String item in rawQueue) {
        try {
          pendingRecords.add(jsonDecode(item) as Map<String, dynamic>);
        } catch (_) {}
      }

      if (pendingRecords.isEmpty) {
        await prefs.setStringList(_queueKey, []);
        _isFlushing = false;
        return;
      }

      // Batch upload in chunks of 50
      const int batchSize = 50;
      for (int i = 0; i < pendingRecords.length; i += batchSize) {
        final chunk = pendingRecords.sublist(
          i,
          (i + batchSize < pendingRecords.length) ? i + batchSize : pendingRecords.length,
        );

        final result = await apiService.uploadGpsBatch(chunk);
        if (result != null && result["success"] == true) {
          final Set<String> ackedIds = {};
          final accepted = (result["accepted_ids"] as List?) ?? [];
          final duplicates = (result["duplicate_ids"] as List?) ?? [];

          for (var id in accepted) {
            if (id != null) ackedIds.add(id.toString());
          }
          for (var id in duplicates) {
            if (id != null) ackedIds.add(id.toString());
          }

          // If backend didn't return explicit ID lists, fallback to remove all chunk items
          if (ackedIds.isEmpty && result["accepted_count"] != null) {
            for (var rec in chunk) {
              final recId = rec["device_record_id"]?.toString();
              if (recId != null) ackedIds.add(recId);
            }
          }

          // Remove ACKed items from SharedPreferences
          final currentRaw = prefs.getStringList(_queueKey) ?? [];
          final updatedRaw = currentRaw.where((itemStr) {
            try {
              final map = jsonDecode(itemStr) as Map<String, dynamic>;
              final rId = map["device_record_id"]?.toString();
              return rId != null && !ackedIds.contains(rId);
            } catch (_) {
              return false;
            }
          }).toList();

          await prefs.setStringList(_queueKey, updatedRaw);
          debugPrint("[GPS_QUEUE] Batch chunk uploaded successfully. ACKed: ${ackedIds.length}, Remaining in queue: ${updatedRaw.length}");
        } else {
          debugPrint("[GPS_QUEUE] Batch upload failed/timed out. Keeping pending records in local queue for retry.");
          break;
        }
      }
    } catch (e) {
      debugPrint("[GPS_QUEUE] Error during flushQueue: $e");
    } finally {
      _isFlushing = false;
    }
  }

  /// Get pending queue count.
  static Future<int> getPendingCount() async {
    try {
      final prefs = await SharedPreferences.getInstance();
      final List<String> rawQueue = prefs.getStringList(_queueKey) ?? [];
      return rawQueue.length;
    } catch (_) {
      return 0;
    }
  }
}
