import 'dart:async';
import 'package:flutter/foundation.dart' show defaultTargetPlatform;
import 'package:flutter/material.dart';
import 'package:geolocator/geolocator.dart';
import 'package:shared_preferences/shared_preferences.dart';

import '../config/app_config.dart';
import '../models/route_details.dart';
import 'api_service.dart';
import 'location_permission_service.dart';
import 'offline_gps_queue_service.dart';

/// Driver-side live location broadcaster.
///
/// 2026-10-01: the old version asked for a brand-new one-shot fix every 2 s
/// (getCurrentPosition, 4 s time limit) from a plain Dart timer. In a moving
/// bus the GPS often couldn't re-acquire inside 4 s, so it fell back to an old
/// "last known" position (old timestamp), and Android paused the timer
/// whenever the screen was off. Passengers then saw "SIGNAL WEAK"/"GPS LOST".
///
/// Now the GPS stays on continuously through a location STREAM that runs as an
/// Android foreground service (ongoing "trip in progress" notification). Each
/// fresh fix is saved to the offline queue and uploaded. A heartbeat retries
/// uploads and restarts the stream if it ever goes quiet.
class GpsBroadcastService extends ChangeNotifier {
  static final GpsBroadcastService _instance = GpsBroadcastService._internal();
  static GpsBroadcastService get instance => _instance;

  GpsBroadcastService._internal();

  final ApiService _apiService = ApiService();

  /// Minimum spacing between two uploaded fixes (phone clock).
  static const Duration _minUploadSpacing = Duration(milliseconds: 1800);

  /// Restart the location stream if no fix has arrived for this long.
  static const Duration _streamStallTimeout = Duration(seconds: 20);

  bool _isBroadcasting = false;
  int? _activeJourneyId;
  Position? _currentPosition;
  Position? _lastValidPosition;
  DateTime? _lastEnqueuedCapture;

  StreamSubscription<Position>? _positionSub;
  DateTime? _lastFixReceivedAt; // wall clock, when the stream last delivered a fix
  DateTime? _streamStartedAt;
  Timer? _heartbeat;
  Future<void> _processing = Future.value();
  int? _cachedBusId;

  bool get isBroadcasting => _isBroadcasting;
  int? get activeJourneyId => _activeJourneyId;
  Position? get currentPosition => _currentPosition;

  Future<void> init() async {
    try {
      final prefs = await SharedPreferences.getInstance();
      final token = prefs.getString("token");

      if (token != null && token.isNotEmpty) {
        final activeJourney = await _apiService.getActiveJourney();
        if (activeJourney != null) {
          if (activeJourney["has_active_journey"] == true) {
            _isBroadcasting = true;
            _activeJourneyId = int.tryParse(activeJourney["journey_id"].toString());
            await prefs.setBool("is_broadcasting", true);
            if (_activeJourneyId != null) {
              await prefs.setInt("active_journey_id", _activeJourneyId!);
            }
          } else {
            _isBroadcasting = false;
            _activeJourneyId = null;
            await prefs.setBool("is_broadcasting", false);
            await prefs.remove("active_journey_id");
            await _stopLocationUpdates();
          }
        } else {
          // Network error/timeout: retain cached broadcasting session state
          _isBroadcasting = prefs.getBool("is_broadcasting") ?? _isBroadcasting;
          _activeJourneyId = prefs.getInt("active_journey_id") ?? _activeJourneyId;
        }
      } else {
        _isBroadcasting = prefs.getBool("is_broadcasting") ?? false;
        _activeJourneyId = prefs.getInt("active_journey_id");
      }

      if (_isBroadcasting && _heartbeat == null) {
        debugPrint("Restoring active GPS broadcast session (Journey #$_activeJourneyId)...");
        await _startLocationUpdates();
      }
    } catch (e) {
      debugPrint("GpsBroadcastService init error: $e");
    }
  }

  Future<void> restoreActiveSession({
    required int activeJourneyId,
    required int busId,
    String? busName,
    String? busNumber,
    String? routeName,
  }) async {
    debugPrint("[DEBUG_LOG] restoreActiveSession ENTERED: activeJourneyId=$activeJourneyId, busId=$busId");
    _activeJourneyId = activeJourneyId;
    _isBroadcasting = true;
    _cachedBusId = busId;

    final prefs = await SharedPreferences.getInstance();
    await prefs.setBool("is_broadcasting", true);
    await prefs.setInt("active_journey_id", activeJourneyId);
    await prefs.setInt("selected_bus_id", busId);
    if (busName != null) await prefs.setString("bus_name", busName);
    if (busNumber != null) await prefs.setString("bus_number", busNumber);
    if (routeName != null) await prefs.setString("route_name", routeName);

    await _startLocationUpdates();
    notifyListeners();
    debugPrint("[DEBUG_LOG] restoreActiveSession FINISHED");
  }

  // ---------------------------------------------------------------------------
  // Continuous location stream (foreground service on Android)
  // ---------------------------------------------------------------------------

  LocationSettings _streamSettings() {
    if (defaultTargetPlatform == TargetPlatform.android) {
      return AndroidSettings(
        accuracy: LocationAccuracy.high,
        distanceFilter: 0,
        intervalDuration: const Duration(seconds: 2),
        // Runs the stream inside geolocator's location foreground service, so
        // Android keeps delivering fixes with the screen off / app in background.
        foregroundNotificationConfig: const ForegroundNotificationConfig(
          notificationTitle: "TrackWay: trip in progress",
          notificationText: "Sharing the bus location with passengers",
          notificationChannelName: "Live bus location",
          enableWakeLock: true,
          setOngoing: true,
        ),
      );
    }
    return const LocationSettings(accuracy: LocationAccuracy.high, distanceFilter: 0);
  }

  Future<void> _startLocationUpdates() async {
    _heartbeat?.cancel();
    _heartbeat = Timer.periodic(const Duration(seconds: 3), (_) => _onHeartbeat());
    await _startStream();
    // Get a first point out quickly instead of waiting for the stream.
    unawaited(sendGps());
  }

  Future<void> _startStream() async {
    if (!_isBroadcasting) return;
    final permissionResult = await ensureLocationPermission();
    if (!permissionResult.granted) {
      debugPrint("[GPS_DEBUG] Location permission unavailable: ${permissionResult.errorMessage}. Stream not started.");
      return;
    }
    await _positionSub?.cancel();
    _streamStartedAt = DateTime.now();
    try {
      _positionSub = Geolocator.getPositionStream(locationSettings: _streamSettings()).listen(
        (pos) => _enqueuePosition(pos),
        onError: (Object e) {
          debugPrint("[GPS_DEBUG] Location stream error: $e (heartbeat will restart it)");
          _positionSub = null;
        },
        cancelOnError: true,
      );
      debugPrint("[GPS_DEBUG] Continuous location stream started.");
    } catch (e) {
      debugPrint("[GPS_DEBUG] Could not start location stream: $e");
      _positionSub = null;
    }
  }

  Future<void> _stopLocationUpdates() async {
    _heartbeat?.cancel();
    _heartbeat = null;
    try {
      await _positionSub?.cancel();
    } catch (_) {}
    _positionSub = null;
    _lastFixReceivedAt = null;
    _streamStartedAt = null;
  }

  void _onHeartbeat() {
    if (!_isBroadcasting) return;
    // Retry anything that couldn't be uploaded yet (no network, timeout...).
    unawaited(OfflineGpsQueueService.flushQueue(_apiService));

    final now = DateTime.now();
    final lastActivity = _lastFixReceivedAt ?? _streamStartedAt;
    final stalled = _positionSub == null ||
        lastActivity == null ||
        now.difference(lastActivity) > _streamStallTimeout;
    if (stalled) {
      debugPrint("[GPS_DEBUG] No fix from the location stream for ${_streamStallTimeout.inSeconds}s; restarting it.");
      unawaited(_startStream());
    }
  }

  /// Serialises processing so fixes are queued in order.
  void _enqueuePosition(Position position) {
    _lastFixReceivedAt = DateTime.now();
    _processing = _processing.then((_) => _handlePosition(position)).catchError((e) {
      debugPrint("[GPS_DEBUG] Error handling position: $e");
    });
  }

  /// One-shot fix (used right after starting so the first point goes out
  /// immediately). Never falls back to an old "last known" position: an old
  /// fix with an old timestamp is exactly what made passengers see GPS LOST.
  Future<void> sendGps() async {
    if (!_isBroadcasting) return;
    try {
      final permissionResult = await ensureLocationPermission();
      if (!permissionResult.granted) return;
      final position = await Geolocator.getCurrentPosition(
        locationSettings: const LocationSettings(
          accuracy: LocationAccuracy.high,
          timeLimit: Duration(seconds: 10),
        ),
      );
      _enqueuePosition(position);
    } catch (e) {
      debugPrint("[GPS_DEBUG] One-shot fix unavailable ($e); waiting for the location stream.");
    }
  }

  Future<void> _handlePosition(Position position) async {
    if (!_isBroadcasting) return;

    final ageSec = DateTime.now().difference(position.timestamp).inMilliseconds / 1000.0;
    debugPrint(
      "[GPS_DEBUG] raw lat=${position.latitude}, "
      "lng=${position.longitude}, "
      "accuracy=${position.accuracy.toStringAsFixed(1)}m, "
      "speed=${position.speed.toStringAsFixed(1)}m/s, "
      "heading=${position.heading.toStringAsFixed(1)}°, "
      "age=${ageSec.toStringAsFixed(1)}s"
    );

    _currentPosition = position;

    // 0. Same or older than what we already sent (e.g. one-shot + stream overlap).
    if (_lastEnqueuedCapture != null) {
      final gap = position.timestamp.difference(_lastEnqueuedCapture!);
      if (gap < _minUploadSpacing) {
        return;
      }
    }

    // 1. Accuracy Check
    if (position.accuracy > AppConfig.maxGpsAccuracyMeters) {
      debugPrint("[GPS_DEBUG] Rejected GPS: Low accuracy (${position.accuracy.toStringAsFixed(1)}m > ${AppConfig.maxGpsAccuracyMeters}m)");
      notifyListeners();
      return;
    }

    // 2. Jump and Implied Speed Check against last valid upload
    if (_lastValidPosition != null) {
      final distMeters = Geolocator.distanceBetween(
        _lastValidPosition!.latitude,
        _lastValidPosition!.longitude,
        position.latitude,
        position.longitude,
      );
      final dtSec = position.timestamp.difference(_lastValidPosition!.timestamp).inMilliseconds / 1000.0;

      if (dtSec > 0 && dtSec <= 120.0 && distMeters <= 10000.0) {
        final impliedSpeedKmh = (distMeters / dtSec) * 3.6;
        if (impliedSpeedKmh > AppConfig.maxSpeedKmh) {
          debugPrint("[GPS_DEBUG] Rejected GPS: Implied speed impossible (${impliedSpeedKmh.toStringAsFixed(1)} km/h > ${AppConfig.maxSpeedKmh} km/h)");
          return;
        }
        if (dtSec <= 3.5 && distMeters > AppConfig.maxJumpMetersPer3Sec) {
          debugPrint("[GPS_DEBUG] Rejected GPS: Distance jump impossible (${distMeters.toStringAsFixed(1)}m > ${AppConfig.maxJumpMetersPer3Sec}m in ${dtSec.toStringAsFixed(1)}s)");
          return;
        }
      }
    }

    _lastValidPosition = position;
    _lastEnqueuedCapture = position.timestamp;
    final double rawSpeed = (position.speed.isNaN || position.speed.isInfinite || position.speed < 0) ? 0.0 : position.speed;
    final speedKmh = double.parse((rawSpeed * 3.6).toStringAsFixed(1));

    int busId = _cachedBusId ?? 0;
    if (busId == 0) {
      final prefs = await SharedPreferences.getInstance();
      busId = prefs.getInt("selected_bus_id") ?? 1;
      _cachedBusId = busId;
    }

    // Every valid GPS sample is persisted locally on the DRIVER DEVICE first...
    await OfflineGpsQueueService.enqueue(
      busId: busId,
      journeyId: _activeJourneyId,
      latitude: position.latitude,
      longitude: position.longitude,
      speed: speedKmh,
      accuracy: position.accuracy,
      heading: position.heading,
      capturedAt: position.timestamp,
    );

    // ...then uploaded without blocking the next fix (a slow network must not
    // hold up the GPS).
    unawaited(OfflineGpsQueueService.flushQueue(_apiService));

    notifyListeners();
  }

  RouteDetails? _cachedRouteDetails;
  RouteDetails? get cachedRouteDetails => _cachedRouteDetails;
  void setCachedRouteDetails(RouteDetails details) {
    _cachedRouteDetails = details;
  }

  Future<Map<String, dynamic>> validateTerminalProximity({int? busId, int? routeId}) async {
    if (_isBroadcasting) {
      return {
        "valid": false,
        "reason": "already_broadcasting",
        "error": "An active journey is already running. Please end your current trip first.",
      };
    }

    final permissionResult = await ensureLocationPermission();
    if (!permissionResult.granted) {
      return {
        "valid": false,
        "reason": "permission_denied",
        "error": permissionResult.errorMessage ?? "Location permission is required to verify terminal proximity.",
      };
    }

    Position? position;
    try {
      position = await Geolocator.getCurrentPosition(
        locationSettings: const LocationSettings(
          accuracy: LocationAccuracy.high,
          timeLimit: Duration(seconds: 10),
        ),
      );
    } catch (_) {
      try {
        position = await Geolocator.getLastKnownPosition();
      } catch (_) {}
    }

    if (position == null) {
      return {
        "valid": false,
        "reason": "no_gps",
        "error": "Acquiring satellite GPS signal... Please try again in a few seconds.",
      };
    }

    RouteDetails? routeDetails = _cachedRouteDetails;
    if (routeDetails == null) {
      final targetRouteId = routeId ?? 1;
      routeDetails = await _apiService.getRouteDetails(targetRouteId);
      if (routeDetails != null) {
        _cachedRouteDetails = routeDetails;
      }
    }

    if (routeDetails == null || routeDetails.stops.isEmpty) {
      return {
        "valid": false,
        "reason": "no_route_details",
        "error": "Could not retrieve route terminal information from server.",
      };
    }

    final firstStop = routeDetails.stops.first;
    final lastStop = routeDetails.stops.last;

    final double distToFirstExact = Geolocator.distanceBetween(
      position.latitude,
      position.longitude,
      firstStop.latitude,
      firstStop.longitude,
    );

    final double distToLastExact = Geolocator.distanceBetween(
      position.latitude,
      position.longitude,
      lastStop.latitude,
      lastStop.longitude,
    );

    final int distToFirst = distToFirstExact.round();
    final int distToLast = distToLastExact.round();
    final int accuracyRounded = position.accuracy.round();

    final bool isNearFirst = distToFirstExact <= AppConfig.startRadiusMeters;
    final bool isNearLast = distToLastExact <= AppConfig.startRadiusMeters;

    if (!isNearFirst && !isNearLast) {
      return {
        "valid": false,
        "reason": "out_of_bounds",
        "distToFirst": distToFirst,
        "distToLast": distToLast,
        "firstStop": firstStop.stopName,
        "lastStop": lastStop.stopName,
        "accuracy": accuracyRounded,
        "requiredRadius": AppConfig.startRadiusMeters.round(),
      };
    }

    final String direction = isNearFirst ? "forward" : "reverse";
    final String directionLabel = isNearFirst
        ? "Forward (${firstStop.stopName} ➔ ${lastStop.stopName})"
        : "Reverse (${lastStop.stopName} ➔ ${firstStop.stopName})";
    final String terminalName = isNearFirst ? firstStop.stopName : lastStop.stopName;
    final int distMeters = isNearFirst ? distToFirst : distToLast;

    return {
      "valid": true,
      "direction": direction,
      "directionLabel": directionLabel,
      "terminalName": terminalName,
      "distMeters": distMeters,
      "accuracy": accuracyRounded,
      "currentPosition": position,
    };
  }

  Future<Map<String, dynamic>> startBroadcast({
    int? busId,
    Position? position,
    String? direction,
  }) async {
    try {
      final permissionResult = await ensureLocationPermission();
      if (!permissionResult.granted) {
        return {
          "success": false,
          "error": permissionResult.errorMessage ?? "Location permission is required to start broadcasting.",
        };
      }

      Position? pos = position;
      if (pos == null) {
        try {
          pos = await Geolocator.getCurrentPosition(
            locationSettings: const LocationSettings(
              accuracy: LocationAccuracy.high,
              timeLimit: Duration(seconds: 10),
            ),
          );
        } catch (_) {
          try {
            pos = await Geolocator.getLastKnownPosition();
          } catch (_) {}
        }
      }

      final result = await _apiService.startJourney(
        busId: busId,
        latitude: pos?.latitude,
        longitude: pos?.longitude,
        direction: direction,
      );

      if (result["success"] == true) {
        _activeJourneyId = result["id"] != null ? int.tryParse(result["id"].toString()) : null;
        _isBroadcasting = true;

        final prefs = await SharedPreferences.getInstance();
        await prefs.setBool("is_broadcasting", true);
        if (_activeJourneyId != null) {
          await prefs.setInt("active_journey_id", _activeJourneyId!);
        }

        _cachedBusId = busId;
        if (busId != null) {
          await prefs.setInt("selected_bus_id", busId);
        }
        _lastEnqueuedCapture = null;
        _lastValidPosition = null;
        await _startLocationUpdates();
        notifyListeners();
      }

      return result;
    } catch (e, stack) {
      debugPrint("startBroadcast Exception: $e\n$stack");
      return {
        "success": false,
        "error": "Failed to start broadcast: ${e.toString()}",
      };
    }
  }

  Future<bool> stopBroadcast() async {
    final stopped = await _apiService.stopJourney();

    if (stopped) {
      await _stopLocationUpdates();
      _isBroadcasting = false;
      _activeJourneyId = null;
      _cachedBusId = null;
      _lastEnqueuedCapture = null;
      _lastValidPosition = null;

      final prefs = await SharedPreferences.getInstance();
      await prefs.setBool("is_broadcasting", false);
      await prefs.remove("active_journey_id");

      notifyListeners();
    }

    return stopped;
  }
}
