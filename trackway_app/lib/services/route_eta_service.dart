import 'package:flutter/foundation.dart';

import '../models/bus.dart';
import 'api_service.dart';

/// The ETA a passenger should see for one stop.
class StopEta {
  final String text; // e.g. "8 mins", "6–9 min", "At Stop", "Departed"
  final double? minutes;
  final String status; // upcoming | arriving | departed | scheduled
  final int busId;
  final String busLabel;
  final bool rangeCalibrated;

  const StopEta({
    required this.text,
    required this.minutes,
    required this.status,
    required this.busId,
    required this.busLabel,
    this.rangeCalibrated = false,
  });

  bool get isDeparted => status == "departed" || text == "Departed" || text == "Passed";
}

/// ETAs for every stop of a route, from the buses that are running right now.
class RouteEtaSnapshot {
  final Map<int, StopEta> byStopId;
  final Map<int, StopEta> byStopOrder;
  final int activeBusCount;

  const RouteEtaSnapshot({
    required this.byStopId,
    required this.byStopOrder,
    required this.activeBusCount,
  });

  static const empty = RouteEtaSnapshot(byStopId: {}, byStopOrder: {}, activeBusCount: 0);

  StopEta? forStop({required int stopId, required int stopOrder}) =>
      byStopId[stopId] ?? byStopOrder[stopOrder];
}

/// 2026-10-01: Nearby Stops and Saved Routes used to ask for the ETA of the
/// FIRST bus in the list (often an inactive one), so they always showed
/// "AI ETA: Calculating...". This asks every bus that has an active journey
/// and, for each stop, keeps the soonest bus that hasn't passed it yet.
class RouteEtaService {
  static Future<RouteEtaSnapshot> fetch(
    ApiService api, {
    int? routeId,
    List<Bus>? buses,
    int? onlyBusId,
  }) async {
    try {
      final all = buses ?? await api.searchBus("");
      var active = all.where((b) => b.activeJourney).toList();
      if (routeId != null) {
        final onRoute = active.where((b) => b.routeId == routeId).toList();
        if (onRoute.isNotEmpty) active = onRoute;
      }
      if (onlyBusId != null) {
        final chosen = active.where((b) => b.id == onlyBusId).toList();
        if (chosen.isNotEmpty) active = chosen;
      }
      if (active.isEmpty) return RouteEtaSnapshot.empty;

      final results = await Future.wait(active.map((b) => api.fetchBusEta(b.id)));

      final byId = <int, StopEta>{};
      final byOrder = <int, StopEta>{};
      int running = 0;

      for (int i = 0; i < active.length; i++) {
        final bus = active[i];
        final data = results[i];
        if (data == null || data["active_journey"] != true) continue;
        running++;
        final stops = (data["stops_eta"] as List?) ?? const [];
        for (final raw in stops) {
          if (raw is! Map) continue;
          final text = raw["eta_text"]?.toString();
          if (text == null || text.isEmpty) continue;
          final eta = StopEta(
            text: text,
            minutes: (raw["eta_minutes"] as num?)?.toDouble(),
            status: (raw["status"] ?? "upcoming").toString(),
            busId: bus.id,
            busLabel: bus.busName.isNotEmpty ? bus.busName : bus.busNumber,
            rangeCalibrated: raw["eta_range_calibrated"] == true,
          );
          final sid = (raw["stop_id"] as num?)?.toInt();
          final sorder = (raw["stop_order"] as num?)?.toInt();
          if (sid != null) byId[sid] = _better(byId[sid], eta);
          if (sorder != null) byOrder[sorder] = _better(byOrder[sorder], eta);
        }
      }

      return RouteEtaSnapshot(byStopId: byId, byStopOrder: byOrder, activeBusCount: running);
    } catch (e) {
      debugPrint("[ROUTE_ETA] fetch error: $e");
      return RouteEtaSnapshot.empty;
    }
  }

  /// A bus still coming beats one that already passed; among coming buses
  /// the soonest wins.
  static StopEta _better(StopEta? a, StopEta b) {
    if (a == null) return b;
    if (a.isDeparted && !b.isDeparted) return b;
    if (!a.isDeparted && b.isDeparted) return a;
    final am = a.minutes ?? double.infinity;
    final bm = b.minutes ?? double.infinity;
    return bm < am ? b : a;
  }
}
