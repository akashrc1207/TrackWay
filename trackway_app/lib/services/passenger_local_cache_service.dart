import 'dart:convert';
import 'package:flutter/foundation.dart';
import 'package:shared_preferences/shared_preferences.dart';

class PassengerLocalCacheService {
  static String _keyForBus(int busId) => "passenger_last_known_state_bus_$busId";

  /// Save last known bus state locally on passenger device.
  static Future<void> saveState(int busId, Map<String, dynamic> state) async {
    try {
      final prefs = await SharedPreferences.getInstance();
      final record = Map<String, dynamic>.from(state);
      record["cached_at_device"] = DateTime.now().toUtc().toIso8601String();
      await prefs.setString(_keyForBus(busId), jsonEncode(record));
      debugPrint("[PASSENGER_CACHE] Saved last known state for Bus #$busId (journey_id=${record['journey_id']})");
    } catch (e) {
      debugPrint("[PASSENGER_CACHE] Error saving state for Bus #$busId: $e");
    }
  }

  /// Load last known bus state from local storage.
  static Future<Map<String, dynamic>?> loadState(int busId) async {
    try {
      final prefs = await SharedPreferences.getInstance();
      final raw = prefs.getString(_keyForBus(busId));
      if (raw != null && raw.isNotEmpty) {
        final data = jsonDecode(raw) as Map<String, dynamic>;
        debugPrint("[PASSENGER_CACHE] Loaded last known state for Bus #$busId (journey_id=${data['journey_id']}, cached_at=${data['cached_at_device']})");
        return data;
      }
    } catch (e) {
      debugPrint("[PASSENGER_CACHE] Error loading state for Bus #$busId: $e");
    }
    return null;
  }

  /// Clear stored state for bus when journey explicitly ends.
  static Future<void> clearState(int busId) async {
    try {
      final prefs = await SharedPreferences.getInstance();
      await prefs.remove(_keyForBus(busId));
      debugPrint("[PASSENGER_CACHE] Cleared cached state for Bus #$busId");
    } catch (e) {
      debugPrint("[PASSENGER_CACHE] Error clearing state for Bus #$busId: $e");
    }
  }
}
