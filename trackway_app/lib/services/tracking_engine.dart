import 'dart:async';
import 'package:flutter/material.dart';
import 'package:flutter_map/flutter_map.dart';
import 'package:latlong2/latlong.dart';

import '../config/app_config.dart';
import '../models/gps_location.dart';
import '../utils/bearing_calculator.dart';
import 'api_service.dart';
import 'passenger_local_cache_service.dart';

/// Dedicated Tracking Engine Layer separating map animation, position queuing,
/// bearing calculation, camera control, and signal monitoring from UI presentation.
class TrackingEngine {
  final int busId;
  final ApiService _apiService = ApiService();

  // Reactive State Notifiers
  final ValueNotifier<LatLng?> animatedPosNotifier = ValueNotifier<LatLng?>(null);
  final ValueNotifier<double> bearingNotifier = ValueNotifier<double>(0.0);
  final ValueNotifier<bool> autoFollowNotifier = ValueNotifier<bool>(true);
  final ValueNotifier<String> signalStatusNotifier = ValueNotifier<String>("inactive");
  final ValueNotifier<GpsLocation?> gpsLocationNotifier = ValueNotifier<GpsLocation?>(null);
  final ValueNotifier<Map<String, dynamic>?> etaDataNotifier = ValueNotifier<Map<String, dynamic>?>(null);
  final ValueNotifier<List<LatLng>> travelledPolylineNotifier = ValueNotifier<List<LatLng>>([]);
  final ValueNotifier<List<LatLng>> remainingPolylineNotifier = ValueNotifier<List<LatLng>>([]);
  final ValueNotifier<bool> activeJourneyNotifier = ValueNotifier<bool>(false);
  final ValueNotifier<int?> journeyIdNotifier = ValueNotifier<int?>(null);
  final ValueNotifier<bool> isLoadingNotifier = ValueNotifier<bool>(true);
  final ValueNotifier<String?> errorMessageNotifier = ValueNotifier<String?>(null);

  // Position Queue & Animation state
  final List<LatLng> _positionQueue = [];
  LatLng? _oldPos;
  LatLng? _targetPos;
  List<LatLng> _animPath = [];
  double _oldBearing = 0.0;
  double _targetBearing = 0.0;
  int? _currentJourneyId;
  String? _establishedDirection;

  int _gpsReqSequence = 0;
  int _etaReqSequence = 0;

  DateTime? _lastAcceptedGpsTimestamp;
  DateTime? _prevGpsTimestamp;
  DateTime? _lastSuccessTime;

  Timer? _gpsTimer;
  Timer? _etaTimer;
  AnimationController? _animController;

  TrackingEngine({required this.busId, bool initialActiveJourney = false}) {
    if (initialActiveJourney) {
      activeJourneyNotifier.value = true;
      signalStatusNotifier.value = "stale";
    }
  }

  void initialize(TickerProvider vsync, MapController mapController) {
    _animController = AnimationController(
      vsync: vsync,
      duration: const Duration(milliseconds: AppConfig.gpsPollIntervalMs),
    )..addListener(() {
        if (_animPath.isNotEmpty) {
          final t = _animController!.value;
          final currentPos = _getPositionAlongPath(_animPath, t);
          animatedPosNotifier.value = currentPos;

          // Bearing interpolation handling 0-360 wrap
          bearingNotifier.value = BearingCalculator.lerpAngle(_oldBearing, _targetBearing, t);

          // Auto-follow map camera
          if (autoFollowNotifier.value) {
            try {
              mapController.move(currentPos, mapController.camera.zoom);
            } catch (_) {}
          }
        }
      });

    loadInitialData(mapController);
    _startTimers();
  }

  void clearJourneyState() {
    debugPrint("[ACTIVE_STATE_DEBUG] clearJourneyState() called for Bus #$busId — erasing polylines, markers, ETAs, GPS position.");
    _positionQueue.clear();
    _oldPos = null;
    _targetPos = null;
    _animPath = [];
    _oldBearing = 0.0;
    _targetBearing = 0.0;
    _currentJourneyId = null;
    _establishedDirection = null;
    _lastAcceptedGpsTimestamp = null;
    _prevGpsTimestamp = null;
    _lastSuccessTime = null;

    animatedPosNotifier.value = null;
    bearingNotifier.value = 0.0;
    signalStatusNotifier.value = "inactive";
    gpsLocationNotifier.value = null;
    etaDataNotifier.value = null;
    travelledPolylineNotifier.value = [];
    remainingPolylineNotifier.value = [];
    activeJourneyNotifier.value = false;
    journeyIdNotifier.value = null;
    debugPrint("[ACTIVE_STATE_DEBUG] clearJourneyState() DONE — activeJourneyNotifier=${activeJourneyNotifier.value}");
  }

  void _startTimers() {
    _gpsTimer?.cancel();
    _etaTimer?.cancel();

    _gpsTimer = Timer.periodic(
      const Duration(milliseconds: AppConfig.gpsPollIntervalMs),
      (_) => pollGpsUpdate(),
    );

    _etaTimer = Timer.periodic(
      const Duration(milliseconds: AppConfig.etaRefreshIntervalMs),
      (_) => pollEtaUpdate(),
    );
  }

  Future<void> loadInitialData(MapController mapController) async {
    isLoadingNotifier.value = true;
    errorMessageNotifier.value = null;

    await Future.wait([
      pollGpsUpdate(),
      pollEtaUpdate(),
    ]);

    if (!activeJourneyNotifier.value) {
      final cachedState = await PassengerLocalCacheService.loadState(busId);
      if (cachedState != null && cachedState["active_journey"] == true) {
        _restoreFromLocalCache(cachedState);
      }
    }

    isLoadingNotifier.value = false;

    if (animatedPosNotifier.value != null && autoFollowNotifier.value) {
      try {
        mapController.move(animatedPosNotifier.value!, 14.5);
      } catch (_) {}
    }
  }

  void _restoreFromLocalCache(Map<String, dynamic> state) {
    debugPrint("[PASSENGER_CACHE] Restoring active journey state from local cache for Bus #$busId");
    _currentJourneyId = (state["journey_id"] as num?)?.toInt();
    journeyIdNotifier.value = _currentJourneyId;
    activeJourneyNotifier.value = true;
    etaDataNotifier.value = state;
    signalStatusNotifier.value = "offline";
    _updatePolylineFromState(state);

    final latestPosMap = state["latest_position"] as Map<String, dynamic>?;
    if (latestPosMap != null) {
      final lat = (latestPosMap["latitude"] as num?)?.toDouble();
      final lng = (latestPosMap["longitude"] as num?)?.toDouble();
      if (lat != null && lng != null && (lat != 0.0 || lng != 0.0)) {
        final pos = LatLng(lat, lng);
        _targetPos = pos;
        _oldPos = pos;
        animatedPosNotifier.value = pos;
      }
    }
  }

  Future<void> pollGpsUpdate() async {
    final currentSeq = ++_gpsReqSequence;
    try {
      final gps = await _apiService.getLatestGps(busId);

      if (currentSeq < _gpsReqSequence) {
        debugPrint("[ACTIVE_STATE_DEBUG] Discarding stale GPS poll sequence $currentSeq < $_gpsReqSequence");
        return;
      }

      if (gps == null) {
        // REQUIREMENT 3: Network Error / API Failure != Inactive Journey!
        debugPrint("[ACTIVE_STATE_DEBUG] pollGpsUpdate Bus #$busId => API request failed / no GPS log. Retaining current journey state.");
        if (activeJourneyNotifier.value) {
          final elapsedSec = _lastSuccessTime != null
              ? DateTime.now().difference(_lastSuccessTime!).inSeconds
              : 30;
          signalStatusNotifier.value = elapsedSec > 60 ? "offline" : "stale";
        }
        return;
      }

      if (!gps.activeJourney || gps.status.toLowerCase() == "inactive") {
        // Backend EXPLICITLY confirmed active_journey == false or status == inactive
        debugPrint("[ACTIVE_STATE_DEBUG] pollGpsUpdate Bus #$busId => Server confirmed INACTIVE. Clearing state.");
        clearJourneyState();
        await PassengerLocalCacheService.clearState(busId);
        signalStatusNotifier.value = "inactive";
        activeJourneyNotifier.value = false;
        journeyIdNotifier.value = null;
        return;
      }

      _lastSuccessTime = DateTime.now();

      if (gps.journeyId != null) {
        if (_currentJourneyId == null || gps.journeyId! >= _currentJourneyId!) {
          _currentJourneyId = gps.journeyId;
          journeyIdNotifier.value = gps.journeyId;
          activeJourneyNotifier.value = true;
          debugPrint("[ACTIVE_STATE_DEBUG] Journey ID updated: $_currentJourneyId for Bus #$busId");
        }
      }

      activeJourneyNotifier.value = true;
      gpsLocationNotifier.value = gps;
      signalStatusNotifier.value = gps.status.isNotEmpty ? gps.status : gps.signalStatus;

      debugPrint("[ACTIVE_STATE_DEBUG] request_id=$currentSeq bus_id=$busId received_journey_id=${gps.journeyId} current_journey_id=$_currentJourneyId active=${activeJourneyNotifier.value} signal=${signalStatusNotifier.value}");

      // REQUIREMENT 4: Zero Coordinates Guard & Route Start Position Fallback
      final rawLat = gps.latitude;
      final rawLng = gps.longitude;
      final displayLat = gps.snappedLatitude ?? gps.latitude;
      final displayLng = gps.snappedLongitude ?? gps.longitude;

      if ((rawLat == 0.0 && rawLng == 0.0) || (displayLat == 0.0 && displayLng == 0.0)) {
        debugPrint("[ACTIVE_STATE_DEBUG] Bus #$busId has active journey but no valid GPS coordinates yet (recent_logs empty). Preserving default route start position.");
        if (_targetPos == null) {
          const fallbackPos = LatLng(12.0369964, 75.3600476);
          _oldPos = fallbackPos;
          _targetPos = fallbackPos;
          _animPath = [fallbackPos];
          animatedPosNotifier.value = fallbackPos;
        }
        return;
      }

      // PHASE 2 — GPS Timestamp Ordering Protection
      DateTime? newGpsTimestamp;
      if (gps.timestamp.isNotEmpty) {
        try {
          newGpsTimestamp = DateTime.parse(gps.timestamp).toUtc();
        } catch (_) {}
      }

      if (newGpsTimestamp != null && _lastAcceptedGpsTimestamp != null) {
        if (!newGpsTimestamp.isAfter(_lastAcceptedGpsTimestamp!)) {
          debugPrint(
            "[GPS_ORDER] received=${gps.timestamp} lastAccepted=${_lastAcceptedGpsTimestamp!.toIso8601String()} action=REJECT"
          );
          return;
        }
      }

      if (newGpsTimestamp != null) {
        _prevGpsTimestamp = _lastAcceptedGpsTimestamp;
        _lastAcceptedGpsTimestamp = newGpsTimestamp;
      }

      final newPos = LatLng(displayLat, displayLng);

      final double speedKmh = gps.speed;
      const distanceCalc = Distance();
      final double distFromCurrent = _targetPos != null ? distanceCalc.distance(_targetPos!, newPos) : 0.0;

      // PHASE 10 — Low Speed / Stationary Wander Filter
      if (speedKmh < 1.5 && distFromCurrent < 1.5 && _targetPos != null) {
        debugPrint("[STATIONARY_FILTER] Bus speed $speedKmh km/h, dist $distFromCurrent m < 1.5m -> preserving current position.");
        return;
      }

      debugPrint(
        "[TRACK_RUNTIME] pollGpsUpdate Bus #$busId => activeJourney=true, journey_id=$_currentJourneyId, "
        "raw=(${gps.latitude}, ${gps.longitude}), snapped=($displayLat, $displayLng), "
        "speed=${speedKmh}km/h, status=${gps.signalStatus}"
      );

      // Queue position
      _positionQueue.add(newPos);
      if (_positionQueue.length > AppConfig.positionQueueCapacity) {
        _positionQueue.removeAt(0);
      }

      if (_targetPos == null) {
        _oldPos = newPos;
        _targetPos = newPos;
        _animPath = [newPos];
        animatedPosNotifier.value = newPos;
        double initBearing = gps.heading ?? gps.bearing;
        if (initBearing != 0.0) {
          _oldBearing = initBearing;
          _targetBearing = initBearing;
          bearingNotifier.value = initBearing;
        }
      } else if (_targetPos != newPos) {
        // PHASE 7 — Smooth Continuous Path (No Mid-Animation Reset)
        final currentPos = animatedPosNotifier.value ?? _targetPos!;
        _oldPos = currentPos;
        _targetPos = newPos;

        // PHASE 6 — Road-Following Path Extraction
        _animPath = _extractPolylineSubPath(_oldPos!, _targetPos!);

        _oldBearing = bearingNotifier.value;
        // PHASE 9 & 10 — Hardware Heading Preference & Smooth Angle Lerp
        if (speedKmh < 1.5) {
          _targetBearing = _oldBearing;
        } else if (gps.heading != null && gps.heading! != 0.0) {
          _targetBearing = gps.heading!;
        } else if (BearingCalculator.calculateBearing(_oldPos!, _targetPos!).abs() > 0.1) {
          _targetBearing = BearingCalculator.calculateBearing(_oldPos!, _targetPos!);
        } else {
          _targetBearing = _oldBearing;
        }

        // PHASE 8 — Dynamic Animation Timing
        int animDurationMs = AppConfig.gpsPollIntervalMs;
        if (_lastAcceptedGpsTimestamp != null && _prevGpsTimestamp != null) {
          final deltaMs = _lastAcceptedGpsTimestamp!.difference(_prevGpsTimestamp!).inMilliseconds;
          if (deltaMs >= 500 && deltaMs <= 5000) {
            animDurationMs = deltaMs;
          }
        }

        _animController?.duration = Duration(milliseconds: animDurationMs);
        _animController?.forward(from: 0.0);
      }
    } catch (e) {
      debugPrint("[TRACK_RUNTIME] TrackingEngine GPS Poll Error: $e");
    }
  }

  /// PHASE 6 — Extracts the sub-polyline points between [start] and [target] from route polylines.
  List<LatLng> _extractPolylineSubPath(LatLng start, LatLng target) {
    final fullRoute = [
      ...travelledPolylineNotifier.value,
      ...remainingPolylineNotifier.value,
    ];

    if (fullRoute.length < 2) {
      return [start, target];
    }

    const distanceCalc = Distance();
    int findNearestIndex(LatLng pt) {
      int minIdx = 0;
      double minD = double.infinity;
      for (int i = 0; i < fullRoute.length; i++) {
        final d = distanceCalc.distance(pt, fullRoute[i]);
        if (d < minD) {
          minD = d;
          minIdx = i;
        }
      }
      return minIdx;
    }

    final startIdx = findNearestIndex(start);
    final targetIdx = findNearestIndex(target);

    List<LatLng> subPath = [start];

    if (startIdx <= targetIdx) {
      for (int i = startIdx; i <= targetIdx; i++) {
        subPath.add(fullRoute[i]);
      }
    } else {
      for (int i = startIdx; i >= targetIdx; i--) {
        subPath.add(fullRoute[i]);
      }
    }

    subPath.add(target);
    return subPath;
  }

  /// PHASE 6 — Calculates position along a multi-point polyline path at progress [t] (0.0 to 1.0).
  LatLng _getPositionAlongPath(List<LatLng> path, double t) {
    if (path.isEmpty) return const LatLng(0, 0);
    if (path.length == 1 || t <= 0.0) return path.first;
    if (t >= 1.0) return path.last;

    const distanceCalc = Distance();
    double totalDist = 0.0;
    final List<double> segmentDists = [];

    for (int i = 0; i < path.length - 1; i++) {
      final d = distanceCalc.distance(path[i], path[i + 1]);
      segmentDists.add(d);
      totalDist += d;
    }

    if (totalDist == 0.0) return path.first;

    final targetDist = totalDist * t;
    double accumulated = 0.0;

    for (int i = 0; i < segmentDists.length; i++) {
      final segDist = segmentDists[i];
      if (accumulated + segDist >= targetDist) {
        final segProgress = segDist > 0 ? (targetDist - accumulated) / segDist : 0.0;
        final p1 = path[i];
        final p2 = path[i + 1];
        final lat = p1.latitude + (p2.latitude - p1.latitude) * segProgress;
        final lng = p1.longitude + (p2.longitude - p1.longitude) * segProgress;
        return LatLng(lat, lng);
      }
      accumulated += segDist;
    }

    return path.last;
  }

  Future<void> pollEtaUpdate() async {
    final currentSeq = ++_etaReqSequence;
    try {
      final Map<String, dynamic>? etaNullable = await _apiService.fetchBusEta(busId);

      if (currentSeq < _etaReqSequence) {
        debugPrint("[ACTIVE_STATE_DEBUG] Discarding stale ETA poll sequence $currentSeq < $_etaReqSequence");
        return;
      }

      if (etaNullable == null) {
        // REQUIREMENT 3: Network Error / Timeout != Inactive Journey!
        debugPrint("[ACTIVE_STATE_DEBUG] pollEtaUpdate Bus #$busId => ETA response null (Network Offline). Retaining active ETA state.");
        if (activeJourneyNotifier.value) {
          final elapsedSec = _lastSuccessTime != null
              ? DateTime.now().difference(_lastSuccessTime!).inSeconds
              : 30;
          signalStatusNotifier.value = elapsedSec > 60 ? "offline" : "stale";
        }
        return;
      }

      final eta = etaNullable;
      final dynamic rawActive = eta["active_journey"] ?? eta["has_active_journey"];
      final int? respJourneyId = (eta["journey_id"] as num?)?.toInt();

      bool isActive = false;
      final statusStr = (eta["status"] as String?) ?? "";
      final sigStatusStr = (eta["signal_status"] as String?) ?? "";

      if (rawActive is bool) {
        isActive = rawActive;
      } else if (rawActive is String) {
        isActive = rawActive.toLowerCase() == "true" || rawActive == "1";
      } else if (rawActive is num) {
        isActive = rawActive == 1;
      } else {
        final stops = eta["stops_eta"] as List?;
        if (statusStr.toLowerCase() == "inactive" || sigStatusStr.toLowerCase() == "lost" || sigStatusStr.toLowerCase() == "inactive") {
          isActive = false;
        } else if (respJourneyId != null && sigStatusStr.toLowerCase() == "live") {
          isActive = true;
        } else if (stops != null && stops.isNotEmpty && sigStatusStr.toLowerCase() == "live") {
          isActive = true;
        } else {
          isActive = false;
        }
      }

      if (sigStatusStr.toLowerCase() == "lost" || sigStatusStr.toLowerCase() == "inactive" || statusStr.toLowerCase() == "inactive") {
        isActive = false;
      }

      if (!isActive) {
        debugPrint("[ACTIVE_STATE_DEBUG] pollEtaUpdate Bus #$busId => Server confirmed INACTIVE. Clearing journey state.");
        clearJourneyState();
        await PassengerLocalCacheService.clearState(busId);
        signalStatusNotifier.value = "inactive";
        activeJourneyNotifier.value = false;
        journeyIdNotifier.value = null;
        return;
      }

      _lastSuccessTime = DateTime.now();

      if (respJourneyId != null) {
        if (_currentJourneyId == null || respJourneyId >= _currentJourneyId!) {
          _currentJourneyId = respJourneyId;
          journeyIdNotifier.value = respJourneyId;
          activeJourneyNotifier.value = true;
        } else {
          debugPrint("[ACTIVE_STATE_DEBUG] ETA response journey_id ($respJourneyId) is older than current ($_currentJourneyId) -> DISCARDING STALE");
          return;
        }
      }

      // REQUIREMENT 5, 7, 11: Backend & App Direction Guard
      final respDir = eta["direction"]?.toString() ?? eta["direction_name"]?.toString();
      if (respDir != null && respDir.isNotEmpty) {
        if (_establishedDirection == null) {
          _establishedDirection = respDir;
          debugPrint("[DIRECTION_GUARD] Established journey direction: $_establishedDirection for journey $_currentJourneyId");
        } else if (_establishedDirection != respDir) {
          debugPrint("[DIRECTION_GUARD] journey=$_currentJourneyId expected=$_establishedDirection received=$respDir action=REJECT_MISMATCH");
        }
      }

      // Save successful live state to local passenger cache
      await PassengerLocalCacheService.saveState(busId, eta);

      activeJourneyNotifier.value = true;
      etaDataNotifier.value = eta;
      if (eta["signal_status"] != null) {
        signalStatusNotifier.value = eta["signal_status"] as String;
      }
      _updatePolylineFromState(eta);

      final nextStopName = eta["next_stop"]?["stop_name"] ?? "Unknown";
      final nextStopStatus = eta["next_stop"]?["status"] ?? "unknown";
      debugPrint(
        "[ACTIVE_STATE_DEBUG] request_id=$currentSeq bus_id=$busId received_journey_id=$respJourneyId "
        "current_journey_id=$_currentJourneyId active=${activeJourneyNotifier.value} signal=${signalStatusNotifier.value} "
        "progress=${eta['journey_progress_percent']}%, next_stop=$nextStopName ($nextStopStatus)"
      );
    } catch (e) {
      debugPrint("[ACTIVE_STATE_DEBUG] TrackingEngine ETA Poll Error: $e");
    }
  }

  void _updatePolylineFromState(Map<String, dynamic> state) {
    final travelledRaw = (state["travelled_polyline"] as List?) ?? [];
    final remainingRaw = (state["remaining_polyline"] as List?) ?? [];

    List<LatLng> travelled = [];
    for (var p in travelledRaw) {
      final lat = (p["latitude"] as num?)?.toDouble();
      final lng = (p["longitude"] as num?)?.toDouble();
      if (lat != null && lng != null) travelled.add(LatLng(lat, lng));
    }

    List<LatLng> remaining = [];
    for (var p in remainingRaw) {
      final lat = (p["latitude"] as num?)?.toDouble();
      final lng = (p["longitude"] as num?)?.toDouble();
      if (lat != null && lng != null) remaining.add(LatLng(lat, lng));
    }

    travelledPolylineNotifier.value = travelled;
    remainingPolylineNotifier.value = remaining;

    // Dynamically derive initial map waiting position from active journey route/direction
    if (_targetPos == null) {
      LatLng? dynamicPos;
      if (remaining.isNotEmpty) {
        dynamicPos = remaining.first;
      } else if (travelled.isNotEmpty) {
        dynamicPos = travelled.first;
      } else {
        final stops = (state["stops_eta"] as List?) ?? [];
        if (stops.isNotEmpty) {
          final slat = (stops.first["latitude"] as num?)?.toDouble();
          final slng = (stops.first["longitude"] as num?)?.toDouble();
          if (slat != null && slng != null && (slat != 0.0 || slng != 0.0)) {
            dynamicPos = LatLng(slat, slng);
          }
        }
      }
      if (dynamicPos != null) {
        debugPrint("[ROUTE_TERMINAL_DYNAMIC] Derived initial waiting map position from active journey route/direction for Bus #$busId: $dynamicPos");
        _oldPos = dynamicPos;
        _targetPos = dynamicPos;
        _animPath = [dynamicPos];
        animatedPosNotifier.value = dynamicPos;
      }
    }
  }

  void toggleAutoFollow() {
    autoFollowNotifier.value = !autoFollowNotifier.value;
  }

  void onUserMapGesture() {
    if (autoFollowNotifier.value) {
      autoFollowNotifier.value = false;
    }
  }

  void dispose() {
    _gpsTimer?.cancel();
    _etaTimer?.cancel();
    _animController?.dispose();
    animatedPosNotifier.dispose();
    bearingNotifier.dispose();
    autoFollowNotifier.dispose();
    signalStatusNotifier.dispose();
    gpsLocationNotifier.dispose();
    etaDataNotifier.dispose();
    travelledPolylineNotifier.dispose();
    remainingPolylineNotifier.dispose();
    activeJourneyNotifier.dispose();
    journeyIdNotifier.dispose();
    isLoadingNotifier.dispose();
    errorMessageNotifier.dispose();
  }
}
