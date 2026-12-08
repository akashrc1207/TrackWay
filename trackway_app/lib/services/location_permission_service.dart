import 'package:flutter/material.dart';
import 'package:geolocator/geolocator.dart';

/// Centralised location permission handling.
///
/// Nothing in the app was previously requesting runtime location
/// permission, so `Geolocator` calls would silently fail (return null /
/// throw) on any device where the permission dialog hadn't already been
/// granted through some other means. Screens that need the device's
/// location should call [ensureLocationPermission] before calling into
/// `Geolocator`.
class LocationPermissionResult {
  final bool granted;
  final String? errorMessage;

  const LocationPermissionResult({required this.granted, this.errorMessage});
}

Future<LocationPermissionResult> ensureLocationPermission() async {
  try {
    final serviceEnabled = await Geolocator.isLocationServiceEnabled();
    if (!serviceEnabled) {
      return const LocationPermissionResult(
        granted: false,
        errorMessage: "Location services are turned off. Please enable GPS/location on your device.",
      );
    }

    LocationPermission permission = await Geolocator.checkPermission();

    if (permission == LocationPermission.denied) {
      permission = await Geolocator.requestPermission();
    }

    if (permission == LocationPermission.denied) {
      return const LocationPermissionResult(
        granted: false,
        errorMessage: "Location permission was denied. Please allow location access to continue.",
      );
    }

    if (permission == LocationPermission.deniedForever) {
      return const LocationPermissionResult(
        granted: false,
        errorMessage:
            "Location permission is permanently denied. Please enable it from your device's app settings.",
      );
    }

    return const LocationPermissionResult(granted: true);
  } catch (e) {
    return LocationPermissionResult(
      granted: false,
      errorMessage: "Location check error: $e",
    );
  }
}


/// True when the app may use location with the screen off / in the background
/// ("Allow all the time").
Future<bool> hasBackgroundLocationPermission() async {
  try {
    return await Geolocator.checkPermission() == LocationPermission.always;
  } catch (_) {
    return false;
  }
}

/// Asks the DRIVER for "Allow all the time" so the trip broadcast keeps
/// running with the screen off or while other apps are open.
///
/// Google Play requires an in-app explanation BEFORE the system prompt. On
/// Android 11+ the system never offers "Allow all the time" in a popup; the
/// user has to pick it on the app's Location settings page, so if the request
/// doesn't give us `always`, we explain that and open the settings page.
///
/// Returns true when "Allow all the time" is granted.
Future<bool> ensureBackgroundLocationPermission(BuildContext context) async {
  final base = await ensureLocationPermission();
  if (!base.granted) return false;
  if (await hasBackgroundLocationPermission()) return true;
  if (!context.mounted) return false;

  final proceed = await showDialog<bool>(
    context: context,
    builder: (ctx) => AlertDialog(
      shape: RoundedRectangleBorder(borderRadius: BorderRadius.circular(20)),
      title: const Row(
        children: [
          Icon(Icons.location_on_rounded, color: Colors.teal, size: 26),
          SizedBox(width: 10),
          Expanded(child: Text("Allow location all the time", style: TextStyle(fontSize: 17, fontWeight: FontWeight.bold))),
        ],
      ),
      content: const Text(
        "TrackWay collects this phone's location during a trip, even when the app is closed, "
        "the screen is off or you are using other apps, so passengers can see where the bus is "
        "and get arrival times.\n\n"
        "Location is only shared while a trip is running and stops when you end the trip.\n\n"
        "On the next screen choose \"Allow all the time\".",
      ),
      actions: [
        TextButton(onPressed: () => Navigator.pop(ctx, false), child: const Text("Not now")),
        ElevatedButton(onPressed: () => Navigator.pop(ctx, true), child: const Text("Continue")),
      ],
    ),
  );
  if (proceed != true) return false;

  // Android 10: this shows the dialog with "Allow all the time".
  // Android 11+: may do nothing or open settings; we check the result below.
  try {
    final p = await Geolocator.requestPermission();
    if (p == LocationPermission.always) return true;
  } catch (_) {}
  if (await hasBackgroundLocationPermission()) return true;
  if (!context.mounted) return false;

  final openSettings = await showDialog<bool>(
    context: context,
    builder: (ctx) => AlertDialog(
      shape: RoundedRectangleBorder(borderRadius: BorderRadius.circular(20)),
      title: const Text("One more step", style: TextStyle(fontWeight: FontWeight.bold)),
      content: const Text(
        "Android only lets you choose this in Settings.\n\n"
        "Tap Open Settings, then Permissions \u2192 Location \u2192 \"Allow all the time\", "
        "and come back to TrackWay.",
      ),
      actions: [
        TextButton(onPressed: () => Navigator.pop(ctx, false), child: const Text("Not now")),
        ElevatedButton(onPressed: () => Navigator.pop(ctx, true), child: const Text("Open Settings")),
      ],
    ),
  );
  if (openSettings == true) {
    await Geolocator.openAppSettings();
  }
  return false;
}
