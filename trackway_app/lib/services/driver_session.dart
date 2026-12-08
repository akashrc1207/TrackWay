import 'package:shared_preferences/shared_preferences.dart';

/// Keys that belong to a logged-in driver's session.
const List<String> kDriverSessionKeys = [
  "token",
  "username",
  "remember_driver",
  "bus_name",
  "bus_number",
  "route_name",
  "selected_bus_id",
  "active_journey_id",
  "journey_start_time",
  "is_broadcasting",
  "offline_gps_queue",
];

/// Logs the driver out without wiping unrelated settings
/// (custom server URL, passenger saved state).
Future<void> clearDriverSession(SharedPreferences prefs) async {
  for (final key in kDriverSessionKeys) {
    await prefs.remove(key);
  }
}
