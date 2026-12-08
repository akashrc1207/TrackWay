"""Read-only status of the self-retraining ETA model (for dashboards/demo)."""

from rest_framework.decorators import api_view
from rest_framework.response import Response

from .ml_pipeline.registry import ModelRegistry


@api_view(["GET"])
def model_status(request):
    reg = ModelRegistry()
    active = reg.get_active()
    runs = []
    for r in reg.runs()[-10:]:
        h = r.get("holdout") or {}
        runs.append({
            "run_at": r.get("run_at"),
            "status": r.get("status"),
            "reason": r.get("reason"),
            "champion_version": r.get("champion_version"),
            "challenger_version": r.get("challenger_version"),
            "champion_mae_sec": (h.get("champion") or {}).get("mae_sec"),
            "challenger_mae_sec": (h.get("challenger") or {}).get("mae_sec"),
            "bootstrap_win_probability": (h.get("bootstrap") or {}).get("win_probability"),
        })
    try:
        from .services.eta_service import get_active_model_version
        serving = get_active_model_version()
    except Exception:
        serving = None
    return Response({
        "active_version": active["version"],
        "serving_version_this_worker": serving,
        "activated_at": active.get("activated_at"),
        "active_holdout_metrics": active.get("holdout_metrics"),
        "recent_runs": runs,
    })
