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

  /// Smoothed bus speed for display (km/h). Drops to 0 when the signal is stale/lost.
  final ValueNotifier<double> speedKmhNotifier = ValueNotifier<double>(0.0);

  // Position Queue & Animation state
  final List<LatLng> _positionQueue = [];
  LatLng? _oldPos;
  LatLng? _targetPos;
  List<LatLng> _animPath = [];
  double _oldBearing = 0.0;
  double _targetBearing = 0.0;
  int? _currentJourneyId;
  String? _establishedDirection;

  /// Full route polyline in ORIGINAL road order (index 0 = Thaliparamba,
  /// last = Cherupuzha), rebuilt from travelled/remaining for either direction.
  List<LatLng> _routeOrdered = [];

  /// 0 = Thaliparamba -> Cherupuzha, 1 = Cherupuzha -> Thaliparamba, null = unknown.
  int? _directionFlag;

  /// Index on [_routeOrdered] of the last marker target (for local, forward-only matching).
  int? _lastRouteIdx;

  // Speed smoothing state
  double _smoothedSpeed = 0.0;
  LatLng? _lastSpeedPos;
  DateTime? _lastSpeedTs;

  static const LatLng _thaliparambaTerminal = LatLng(12.0369964, 75.3600476);
  static const LatLng _cherupuzhaTerminal = LatLng(12.2744919, 75.3636561);

  int _gpsReqSequence = 0;
  int _etaReqSequence = 0;

  /// Consecutive polls in which the server EXPLICITLY said "no active journey".
  /// The journey is only cleared after [_inactiveConfirmations] in a row, so a
  /// single odd response can never wipe the map. A weak/lost GPS signal is NOT
  /// "inactive": the bus keeps its last position, route and ETAs on screen.
  int _inactiveStreak = 0;
  static const int _inactiveConfirmations = 2;

  /// Backward moves larger than the jitter tolerance are only accepted once
  /// they have been seen on this many consecutive polls (a real reversal),
  /// so one bad fix can't pull the marker back down the road.
  int _backwardStreak = 0;
  DateTime? _backwardSince;
  static const int _backwardConfirmations = 5;
  static const Duration _backwardMinDuration = Duration(seconds: 12);

  /// A server-snapped point further than this from the raw GPS fix is treated
  /// as a stale road match and replaced by a local match of the raw fix.
  static const double _maxSnapGapMeters = 200.0;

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
    _routeOrdered = [];
    _directionFlag = null;
    _lastRouteIdx = null;
    _backwardStreak = 0;
    _backwardSince = null;
    _smoothedSpeed = 0.0;
    _lastSpeedPos = null;
    _lastSpeedTs = null;
    speedKmhNotifier.value = 0.0;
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
          _setSpeedStale();
        }
        return;
      }

      if (!gps.activeJourney) {
        // Backend EXPLICITLY confirmed active_journey == false (driver ended the trip).
        await _onServerSaysInactive("pollGpsUpdate");
        return;
      }

      _inactiveStreak = 0;
      _lastSuccessTime = DateTime.now();

      if (gps.directionFlag != null) {
        _directionFlag ??= gps.directionFlag;
      }

      if (gps.journeyId != null) {
        if (_currentJourneyId != null && gps.journeyId! > _currentJourneyId!) {
          // A NEW journey started (e.g. the return trip) — forget the old direction/route.
          _establishedDirection = null;
          _directionFlag = gps.directionFlag;
          _lastRouteIdx = null;
        }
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
      double displayLat = gps.snappedLatitude ?? gps.latitude;
      double displayLng = gps.snappedLongitude ?? gps.longitude;

      // Guard against a stale server-side road match (2026-10-02: one server
      // worker kept snapping Nayana to Chenayannur while the phone's GPS was
      // kilometres ahead). If the snapped point is far from the raw fix, trust
      // the raw fix and match it to the route locally instead.
      if (gps.snappedLatitude != null &&
          gps.snappedLongitude != null &&
          (rawLat != 0.0 || rawLng != 0.0)) {
        const guardCalc = Distance();
        final snapGap = guardCalc.distance(LatLng(rawLat, rawLng), LatLng(displayLat, displayLng));
        if (snapGap > _maxSnapGapMeters) {
          final local = _localRoadMatch(LatLng(rawLat, rawLng));
          debugPrint("[SNAP_GUARD] Bus #$busId server snap is ${snapGap.toStringAsFixed(0)} m from raw GPS -> using local road match");
          displayLat = local.latitude;
          displayLng = local.longitude;
        }
      }

      if ((rawLat == 0.0 && rawLng == 0.0) || (displayLat == 0.0 && displayLng == 0.0)) {
        debugPrint("[ACTIVE_STATE_DEBUG] Bus #$busId has active journey but no valid GPS coordinates yet (recent_logs empty). Preserving default route start position.");
        if (_targetPos == null && _directionFlag != null) {
          // Waiting at the START terminal of THIS journey's direction.
          final fallbackPos = _directionFlag == 1 ? _cherupuzhaTerminal : _thaliparambaTerminal;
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

      _updateDisplaySpeed(gps, newPos, newGpsTimestamp);
      final double speedKmh = gps.speed;
      const distanceCalc = Distance();
      final double distFromCurrent = _targetPos != null ? distanceCalc.distance(_targetPos!, newPos) : 0.0;

      // PHASE 10 — Low Speed / Stationary Wander Filter
      if (speedKmh < 1.5 && distFromCurrent < 1.5 && _targetPos != null) {
        debugPrint("[STATIONARY_FILTER] Bus speed $speedKmh km/h, dist $distFromCurrent m < 1.5m -> preserving current position.");
        return;
      }

      // Forward-only: ignore backward GPS jitter (marker must not twitch back).
      // Small backward moves (<= 40 m) are always ignored; larger ones only
      // count once they persist for several polls (a genuine reversal).
      if (_targetPos != null) {
        final back = _backwardDistance(_targetPos!, newPos);
        if (back != null) {
          if (back <= 40.0) {
            debugPrint("[BACKWARD_FILTER] Ignoring small backward move (${back.toStringAsFixed(0)} m) for Bus #$busId");
            return;
          }
          _backwardStreak++;
          _backwardSince ??= DateTime.now();
          final heldFor = DateTime.now().difference(_backwardSince!);
          if (_backwardStreak < _backwardConfirmations || heldFor < _backwardMinDuration) {
            debugPrint("[BACKWARD_FILTER] Holding marker: backward ${back.toStringAsFixed(0)} m (seen $_backwardStreak/$_backwardConfirmations, ${heldFor.inSeconds}s)");
            return;
          }
        }
        _backwardStreak = 0;
        _backwardSince = null;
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
        _lastRouteIdx = _nearestRouteIndex(newPos);
        double initBearing = _roadBearingAtRouteIdx(_lastRouteIdx) ?? gps.roadBearing ?? gps.heading ?? gps.bearing;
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
        // Marker arrow = direction of the ROAD at the bus position (in travel direction).
        // Raw phone heading is only a last resort (it is noisy / stale at low speed).
        final double? roadBearing = _roadBearingAtRouteIdx(_lastRouteIdx) ?? gps.roadBearing;
        if (roadBearing != null) {
          _targetBearing = roadBearing;
        } else if (speedKmh < 1.5) {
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

  /// Nearest index on the ordered route. Searches locally around the last known
  /// index first (fast, and can't latch onto a far-away part of the road).
  int? _nearestRouteIndex(LatLng pt, {int? around, int window = 150}) {
    final route = _routeOrdered;
    if (route.isEmpty) return null;
    const distanceCalc = Distance();
    int lo = 0, hi = route.length - 1;
    if (around != null) {
      lo = (around - window).clamp(0, route.length - 1).toInt();
      hi = (around + window).clamp(0, route.length - 1).toInt();
    }
    int best = lo;
    double bestD = double.infinity;
    for (int i = lo; i <= hi; i++) {
      final d = distanceCalc.distance(pt, route[i]);
      if (d < bestD) {
        bestD = d;
        best = i;
      }
    }
    if (around != null && bestD > 60.0) {
      // Out of the local window (signal gap) — fall back to a full search.
      return _nearestRouteIndex(pt);
    }
    return best;
  }

  /// Raw GPS matched to the nearest point of the ordered route (or the raw
  /// point itself when the route isn't loaded or the fix is off the road).
  LatLng _localRoadMatch(LatLng raw) {
    final route = _routeOrdered;
    if (route.length < 2) return raw;
    final idx = _nearestRouteIndex(raw);
    if (idx == null) return raw;
    const distanceCalc = Distance();
    return distanceCalc.distance(raw, route[idx]) <= 150.0 ? route[idx] : raw;
  }

  /// Road bearing at [idx] looking a few points ahead in the direction of travel.
  double? _roadBearingAtRouteIdx(int? idx) {
    final route = _routeOrdered;
    if (idx == null || route.length < 2 || _directionFlag == null) return null;
    final n = route.length;
    final i = idx.clamp(0, n - 1).toInt();
    int a, b;
    if (_directionFlag == 1) {
      a = i;
      b = (i - 3).clamp(0, n - 1).toInt();
      if (a == b) {
        a = (i + 1).clamp(0, n - 1).toInt();
        b = i;
      }
    } else {
      a = i;
      b = (i + 3).clamp(0, n - 1).toInt();
      if (a == b) {
        a = (i - 1).clamp(0, n - 1).toInt();
        b = i;
      }
    }
    if (a == b) return null;
    return BearingCalculator.calculateBearing(route[a], route[b]);
  }

  /// PHASE 6 — Road-following animation path from [start] to [target].
  /// Uses the route in its ORIGINAL order (works for both directions) and only
  /// moves FORWARD along the journey direction; small backward GPS jitter is ignored.
  List<LatLng> _extractPolylineSubPath(LatLng start, LatLng target) {
    final route = _routeOrdered;
    if (route.length < 2) {
      return [start, target];
    }

    final startIdx = _nearestRouteIndex(start, around: _lastRouteIdx) ?? 0;
    final targetIdx = _nearestRouteIndex(target, around: startIdx) ?? startIdx;
    _lastRouteIdx = targetIdx;

    final List<LatLng> subPath = [start];
    if (startIdx < targetIdx) {
      for (int i = startIdx + 1; i <= targetIdx; i++) {
        subPath.add(route[i]);
      }
    } else if (startIdx > targetIdx) {
      for (int i = startIdx - 1; i >= targetIdx; i--) {
        subPath.add(route[i]);
      }
    }
    subPath.add(target);

    // Safety net: never animate along a path wildly longer than the real move.
    const distanceCalc = Distance();
    double pathLen = 0.0;
    for (int i = 0; i < subPath.length - 1; i++) {
      pathLen += distanceCalc.distance(subPath[i], subPath[i + 1]);
    }
    final direct = distanceCalc.distance(start, target);
    if (pathLen > direct * 3 + 300.0) {
      debugPrint("[ANIM_PATH] path ${pathLen.toStringAsFixed(0)}m vs direct ${direct.toStringAsFixed(0)}m -> using direct move");
      return [start, target];
    }
    return subPath;
  }

  /// Straight-line distance (m) when [target] is BEHIND [current] along the
  /// journey direction, otherwise null.
  double? _backwardDistance(LatLng current, LatLng target) {
    if (_routeOrdered.length < 2 || _directionFlag == null) return null;
    final ci = _nearestRouteIndex(current, around: _lastRouteIdx);
    final ti = _nearestRouteIndex(target, around: ci);
    if (ci == null || ti == null) return null;
    final backwards = _directionFlag == 1 ? ti > ci : ti < ci;
    if (!backwards) return null;
    const distanceCalc = Distance();
    return distanceCalc.distance(current, target);
  }

  /// The server explicitly reported no active journey. Clear only after it
  /// has said so on consecutive polls.
  Future<void> _onServerSaysInactive(String source) async {
    _inactiveStreak++;
    if (activeJourneyNotifier.value && _inactiveStreak < _inactiveConfirmations) {
      debugPrint("[ACTIVE_STATE_DEBUG] $source Bus #$busId => server says inactive ($_inactiveStreak/$_inactiveConfirmations), waiting for confirmation.");
      return;
    }
    debugPrint("[ACTIVE_STATE_DEBUG] $source Bus #$busId => Server confirmed INACTIVE. Clearing journey state.");
    clearJourneyState();
    await PassengerLocalCacheService.clearState(busId);
    signalStatusNotifier.value = "inactive";
    activeJourneyNotifier.value = false;
    journeyIdNotifier.value = null;
  }

  void _updateDisplaySpeed(GpsLocation gps, LatLng pos, DateTime? ts) {
    final sig = (gps.status.isNotEmpty ? gps.status : gps.signalStatus).toLowerCase();
    if (sig == "stale" || sig == "lost" || sig == "offline" || sig == "inactive") {
      _setSpeedStale();
      return;
    }

    double speed = gps.speed.isFinite && gps.speed > 0 ? gps.speed : 0.0;

    // Many phones report 0 m/s when the Doppler speed is unavailable. If the bus
    // clearly moved between two fixes, use distance / time instead.
    if (_lastSpeedPos != null && _lastSpeedTs != null && ts != null) {
      final dt = ts.difference(_lastSpeedTs!).inMilliseconds / 1000.0;
      if (dt >= 1.0 && dt <= 30.0) {
        const distanceCalc = Distance();
        final implied = distanceCalc.distance(_lastSpeedPos!, pos) / dt * 3.6;
        if (speed < 1.0 && implied >= 5.0 && implied <= AppConfig.maxSpeedKmh) {
          speed = implied;
        }
      }
    }
    if (ts != null) {
      _lastSpeedPos = pos;
      _lastSpeedTs = ts;
    }

    if (speed > AppConfig.maxSpeedKmh) speed = _smoothedSpeed;

    // Exponential smoothing so the number doesn't jump around every poll.
    _smoothedSpeed = _smoothedSpeed == 0.0 ? speed : (_smoothedSpeed * 0.6 + speed * 0.4);
    if (_smoothedSpeed < 2.0) _smoothedSpeed = 0.0; // stopped / GPS noise
    speedKmhNotifier.value = double.parse(_smoothedSpeed.toStringAsFixed(0));
  }

  void _setSpeedStale() {
    _smoothedSpeed = 0.0;
    _lastSpeedPos = null;
    _lastSpeedTs = null;
    speedKmhNotifier.value = 0.0;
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
          _setSpeedStale();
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
        if (statusStr.toLowerCase() == "inactive" || sigStatusStr.toLowerCase() == "inactive") {
          isActive = false;
        } else if (respJourneyId != null) {
          isActive = true;
        } else if (stops != null && stops.isNotEmpty) {
          isActive = true;
        } else {
          isActive = false;
        }
      }

      // NOTE: signal_status "lost" only means the driver's phone hasn't sent a
      // fix for a while (tunnel, no network, phone asleep). The trip is still
      // running, so it must NOT be treated as inactive. Only an explicit
      // active_journey == false (or status "inactive" without a journey) ends it.
      if (rawActive == null && respJourneyId != null && sigStatusStr.toLowerCase() != "inactive") {
        isActive = true;
      }

      if (!isActive) {
        await _onServerSaysInactive("pollEtaUpdate");
        return;
      }

      _inactiveStreak = 0;
      _lastSuccessTime = DateTime.now();

      if (respJourneyId != null) {
        if (_currentJourneyId != null && respJourneyId > _currentJourneyId!) {
          // New journey (e.g. return trip) — its direction is allowed to differ.
          _establishedDirection = null;
          _directionFlag = null;
          _lastRouteIdx = null;
        }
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
          return; // Do NOT let a wrong-direction payload switch the route on screen.
        }
      }

      // Save successful live state to local passenger cache
      await PassengerLocalCacheService.saveState(busId, eta);

      activeJourneyNotifier.value = true;
      etaDataNotifier.value = eta;
      if (eta["signal_status"] != null) {
        signalStatusNotifier.value = eta["signal_status"] as String;
        final sig = (eta["signal_status"] as String).toLowerCase();
        if (sig == "stale" || sig == "lost" || sig == "offline") _setSpeedStale();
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

    // Journey direction from the backend (locked per journey).
    final dynamic dFlag = state["direction_flag"];
    final String? dStr = state["direction"]?.toString();
    if (dFlag is num) {
      _directionFlag = dFlag.toInt();
    } else if (dStr == "REVERSE") {
      _directionFlag = 1;
    } else if (dStr == "FORWARD") {
      _directionFlag = 0;
    }

    // Rebuild the route in ORIGINAL road order (Thaliparamba -> Cherupuzha).
    // Forward leg:  travelled = poly[0..seg],  remaining = poly[seg..end]
    // Reverse leg:  travelled = poly[seg..end], remaining = poly[0..seg]
    List<LatLng> ordered;
    if (_directionFlag == 1) {
      ordered = [...remaining, ...travelled.skip(remaining.isNotEmpty ? 1 : 0)];
    } else {
      ordered = [...travelled, ...remaining.skip(travelled.isNotEmpty ? 1 : 0)];
    }
    if (ordered.length >= 2) {
      _routeOrdered = ordered;
    }

    // Dynamically derive initial map waiting position from active journey route/direction
    if (_targetPos == null) {
      LatLng? dynamicPos;
      final latest = state["latest_position"];
      final lLat = (latest is Map) ? (latest["latitude"] as num?)?.toDouble() : null;
      final lLng = (latest is Map) ? (latest["longitude"] as num?)?.toDouble() : null;
      if (lLat != null && lLng != null && (lLat != 0.0 || lLng != 0.0)) {
        dynamicPos = LatLng(lLat, lLng);
      } else if (_routeOrdered.isNotEmpty && _directionFlag != null) {
        // Start terminal of THIS journey's direction.
        dynamicPos = _directionFlag == 1 ? _routeOrdered.last : _routeOrdered.first;
      } else if (remaining.isNotEmpty) {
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
        _lastRouteIdx = _nearestRouteIndex(dynamicPos);
        final b = _roadBearingAtRouteIdx(_lastRouteIdx);
        if (b != null) {
          _oldBearing = b;
          _targetBearing = b;
          bearingNotifier.value = b;
        }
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
    speedKmhNotifier.dispose();
  }
}
