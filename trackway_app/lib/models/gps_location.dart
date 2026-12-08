import '../config/app_config.dart';

class GpsLocation {
  final double latitude;
  final double longitude;
  final double speed;
  final double bearing;
  final String timestamp;
  final double? snappedLatitude;
  final double? snappedLongitude;
  final bool activeJourney;
  final int? journeyId;
  final String status;

  final double? heading;

  /// Direction of the road at the snapped bus position (backend map-matching).
  final double? roadBearing;

  /// 0 = Thaliparamba -> Cherupuzha, 1 = Cherupuzha -> Thaliparamba.
  final int? directionFlag;

  GpsLocation({
    required this.latitude,
    required this.longitude,
    required this.speed,
    this.bearing = 0.0,
    this.heading,
    required this.timestamp,
    this.snappedLatitude,
    this.snappedLongitude,
    this.activeJourney = true,
    this.journeyId,
    this.status = "live",
    this.roadBearing,
    this.directionFlag,
  });

  factory GpsLocation.inactive() {
    return GpsLocation(
      latitude: 0.0,
      longitude: 0.0,
      speed: 0.0,
      timestamp: "",
      activeJourney: false,
      status: "inactive",
    );
  }

  factory GpsLocation.fromJson(Map<String, dynamic> json) {
    final dynamic rawActive = json["active_journey"] ?? json["is_active"];
    final int? jId = (json["journey_id"] as num?)?.toInt() ?? (json["journey"] as num?)?.toInt();
    final String statusStr = (json["status"] as String?) ?? "";
    bool parsedActiveJourney = false;
    if (rawActive is bool) {
      parsedActiveJourney = rawActive;
    } else if (rawActive is String) {
      parsedActiveJourney = rawActive.toLowerCase() == "true" || rawActive == "1";
    } else if (rawActive is num) {
      parsedActiveJourney = rawActive == 1;
    } else {
      final String sigStatusStr = (json["signal_status"] as String?) ?? "";
      if (statusStr.toLowerCase() == "inactive" || sigStatusStr.toLowerCase() == "lost" || sigStatusStr.toLowerCase() == "inactive") {
        parsedActiveJourney = false;
      } else {
        parsedActiveJourney = statusStr.toLowerCase() == "live" || statusStr.toLowerCase() == "active" || sigStatusStr.toLowerCase() == "live";
      }
    }

    return GpsLocation(
      latitude: (json["latitude"] as num? ?? 0.0).toDouble(),
      longitude: (json["longitude"] as num? ?? 0.0).toDouble(),
      speed: (json["speed"] as num? ?? 0.0).toDouble(),
      bearing: (json["bearing"] as num? ?? 0.0).toDouble(),
      heading: (json["heading"] as num?)?.toDouble(),
      timestamp: (json["timestamp"] as String?) ?? "",
      snappedLatitude: (json["snapped_latitude"] as num?)?.toDouble(),
      snappedLongitude: (json["snapped_longitude"] as num?)?.toDouble(),
      activeJourney: parsedActiveJourney,
      journeyId: jId,
      status: (json["status"] as String?) ?? "live",
      roadBearing: (json["road_bearing"] as num?)?.toDouble(),
      directionFlag: (json["direction_flag"] as num?)?.toInt() ??
          (json["direction"] == "REVERSE" ? 1 : (json["direction"] == "FORWARD" ? 0 : null)),
    );
  }

  String get signalStatus {
    if (timestamp.isEmpty) return "lost";
    try {
      final dt = DateTime.parse(timestamp).toUtc();
      final elapsed = DateTime.now().toUtc().difference(dt).inSeconds;
      if (elapsed <= AppConfig.signalStaleThresholdSec) return "live";
      if (elapsed <= AppConfig.signalLostThresholdSec) return "stale";
      return "lost";
    } catch (_) {
      return "live";
    }
  }
}
