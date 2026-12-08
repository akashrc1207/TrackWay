"""
Fair, statistically-gated comparison of champion vs challenger.

Both models are scored on the *same* holdout trips: the most recent trips of
the new week, which neither model was trained on. GPS samples from one trip
are strongly correlated, so treating them as independent would make any
small difference look "significant". We therefore use a **trip-level
(block) bootstrap**: we resample whole trips with replacement and count how
often the challenger's MAE beats the champion's.
"""

from typing import Dict, List

import numpy as np
import pandas as pd


def regression_metrics(y_true, y_pred, meta: pd.DataFrame = None) -> Dict:
    y_true = np.asarray(y_true, dtype=float)
    y_pred = np.asarray(y_pred, dtype=float)
    err = np.abs(y_true - y_pred)
    out = {
        "n": int(len(err)),
        "mae_sec": float(err.mean()) if len(err) else None,
        "rmse_sec": float(np.sqrt(np.mean((y_true - y_pred) ** 2))) if len(err) else None,
        "median_ae_sec": float(np.median(err)) if len(err) else None,
        "p90_ae_sec": float(np.percentile(err, 90)) if len(err) else None,
        "within_60s_pct": float((err <= 60).mean() * 100) if len(err) else None,
        "pred_std_sec": float(np.std(y_pred)) if len(err) else None,
        "all_finite": bool(np.isfinite(y_pred).all()),
    }
    if meta is not None and len(meta) == len(err) and "direction" in meta:
        out["by_direction"] = {
            str(d): float(err[(meta["direction"] == d).to_numpy()].mean())
            for d in sorted(meta["direction"].unique())
        }
    return out


def block_bootstrap(err_champion, err_challenger, groups, rounds=2000, seed=0) -> Dict:
    """
    Resample trips (groups) with replacement. Returns the probability that
    the challenger has lower MAE, and a 95% CI of
    (challenger MAE - champion MAE); negative means the challenger is better.
    """
    err_champion = np.asarray(err_champion, dtype=float)
    err_challenger = np.asarray(err_challenger, dtype=float)
    groups = np.asarray(groups)
    uniq = np.unique(groups)
    idx_by_group = [np.nonzero(groups == g)[0] for g in uniq]
    sum_a = np.array([err_champion[i].sum() for i in idx_by_group])
    sum_b = np.array([err_challenger[i].sum() for i in idx_by_group])
    cnt = np.array([len(i) for i in idx_by_group], dtype=float)

    rng = np.random.default_rng(seed)
    draws = rng.integers(0, len(uniq), size=(rounds, len(uniq)))
    n = cnt[draws].sum(axis=1)
    mae_a = sum_a[draws].sum(axis=1) / n
    mae_b = sum_b[draws].sum(axis=1) / n
    diff = mae_b - mae_a
    return {
        "trips": int(len(uniq)),
        "rounds": int(rounds),
        "win_probability": float((diff < 0).mean()),
        "mae_diff_mean_sec": float(diff.mean()),
        "mae_diff_ci95_sec": [float(np.percentile(diff, 2.5)), float(np.percentile(diff, 97.5))],
    }


def wilcoxon_pvalue(err_champion, err_challenger):
    """One-sided paired test (challenger errors smaller). Reported for the
    paper; the promotion decision uses the block bootstrap."""
    try:
        from scipy.stats import wilcoxon

        d = np.asarray(err_champion) - np.asarray(err_challenger)
        if np.allclose(d, 0):
            return 1.0
        return float(wilcoxon(d, alternative="greater").pvalue)
    except Exception:
        return None


def decide_promotion(champion: Dict, challenger: Dict, bootstrap: Dict, cfg) -> Dict:
    """Every check must pass for the challenger to replace the champion."""
    checks: List[Dict] = []

    def check(name, passed, detail):
        checks.append({"check": name, "passed": bool(passed), "detail": detail})

    check(
        "sane_predictions",
        challenger["all_finite"] and (challenger["pred_std_sec"] or 0) >= cfg.MIN_PREDICTION_STD_SEC,
        f"finite={challenger['all_finite']}, prediction std={challenger['pred_std_sec']:.1f}s "
        f"(min {cfg.MIN_PREDICTION_STD_SEC}s)",
    )

    rel = (champion["mae_sec"] - challenger["mae_sec"]) / max(champion["mae_sec"], 1e-9)
    check(
        "mae_improvement",
        rel >= cfg.MIN_RELATIVE_IMPROVEMENT,
        f"MAE {champion['mae_sec']:.1f}s -> {challenger['mae_sec']:.1f}s "
        f"({rel * 100:+.1f}%, need >= {cfg.MIN_RELATIVE_IMPROVEMENT * 100:.1f}%)",
    )

    check(
        "statistically_reliable",
        bootstrap["win_probability"] >= cfg.MIN_BOOTSTRAP_WIN_PROB,
        f"challenger better in {bootstrap['win_probability'] * 100:.1f}% of "
        f"{bootstrap['rounds']} trip-level bootstrap rounds (need >= "
        f"{cfg.MIN_BOOTSTRAP_WIN_PROB * 100:.0f}%)",
    )

    p90_change = (challenger["p90_ae_sec"] - champion["p90_ae_sec"]) / max(champion["p90_ae_sec"], 1e-9)
    check(
        "no_tail_regression",
        p90_change <= cfg.MAX_P90_DEGRADATION,
        f"P90 error {champion['p90_ae_sec']:.1f}s -> {challenger['p90_ae_sec']:.1f}s "
        f"({p90_change * 100:+.1f}%, max +{cfg.MAX_P90_DEGRADATION * 100:.0f}%)",
    )

    worst = []
    for d, champ_mae in (champion.get("by_direction") or {}).items():
        chal_mae = (challenger.get("by_direction") or {}).get(d)
        if chal_mae is None:
            continue
        change = (chal_mae - champ_mae) / max(champ_mae, 1e-9)
        worst.append((change, d, champ_mae, chal_mae))
    if worst:
        change, d, a, b = max(worst)
        check(
            "no_direction_regression",
            change <= cfg.MAX_DIRECTION_DEGRADATION,
            f"worst direction '{d}': {a:.1f}s -> {b:.1f}s ({change * 100:+.1f}%, "
            f"max +{cfg.MAX_DIRECTION_DEGRADATION * 100:.0f}%)",
        )

    return {"promote": all(c["passed"] for c in checks), "checks": checks,
            "relative_improvement": float(rel)}
