"""
Weekly champion-challenger retraining run.

    GPSLog (DB) --> trips --> replay + auto-label --> dataset
        |
        |   split by trip, by time:
        |     holdout    = newest trips of the week, unseen by both models
        |     validation = random trips from the rest (early stopping + choice)
        |     train      = everything else (+ optional original V5 data)
        v
    challenger A (warm-start)  \
                                > best on validation = challenger
    challenger B (from scratch)/
        |
        v
    champion vs challenger on holdout: MAE, P90, per-direction,
    trip-level bootstrap  -->  promote (atomic swap)  or  keep champion
"""

import logging
import math
import shutil
import tempfile
import time
import traceback
from typing import Callable, Dict, Optional

import numpy as np
import pandas as pd

from .config import BASE_DATASET_PATH, RetrainConfig
from .dataset import Dataset, build_dataset, load_base_dataset, load_logs_from_db, load_stops
from .evaluation import block_bootstrap, decide_promotion, regression_metrics, wilcoxon_pvalue
from .calibration import fit_calibration, load_calibration, observed_coverage, save_calibration
from .registry import ModelRegistry, _now_iso

logger = logging.getLogger("trackway.retrain")


class _Skip(Exception):
    pass


def _split(ds: Dataset, now: pd.Timestamp, cfg: RetrainConfig, champion_data_end):
    trips = (
        ds.meta.groupby("leg_id")
        .agg(start=("leg_start", "min"), n=("leg_id", "size"))
        .sort_values("start")
    )
    new_cut = now - pd.Timedelta(days=cfg.NEW_DATA_DAYS)
    new_trips = trips[trips["start"] >= new_cut]
    # A trip may only be used for the holdout if the champion can't have
    # been trained on it.
    eligible = new_trips
    if champion_data_end is not None:
        eligible = new_trips[new_trips["start"] > champion_data_end]
    n_hold = min(len(eligible), max(cfg.MIN_HOLDOUT_JOURNEYS,
                                    int(math.ceil(len(eligible) * cfg.HOLDOUT_FRACTION))))
    if len(eligible) - n_hold < 1 and len(eligible) > cfg.MIN_HOLDOUT_JOURNEYS:
        n_hold = len(eligible) - 1  # keep at least one new trip for training
    holdout_ids = set(eligible.index[-n_hold:]) if n_hold > 0 else set()

    pool = [t for t in trips.index if t not in holdout_ids]
    rng = np.random.default_rng(cfg.RANDOM_SEED)
    n_val = max(1, int(round(len(pool) * cfg.VALIDATION_FRACTION))) if len(pool) > 1 else 0
    val_ids = set(rng.choice(pool, size=n_val, replace=False)) if n_val else set()
    train_ids = set(pool) - val_ids

    leg = ds.meta["leg_id"]
    return {
        "train": ds.subset(leg.isin(train_ids)),
        "val": ds.subset(leg.isin(val_ids)),
        "holdout": ds.subset(leg.isin(holdout_ids)),
        "new_trips": int(len(new_trips)),
        "eligible_new_trips": int(len(eligible)),
        "train_data_end": trips.loc[list(train_ids | val_ids), "start"].max() if (train_ids | val_ids) else None,
    }


def run_retraining(
    cfg: Optional[RetrainConfig] = None,
    backend=None,
    registry: Optional[ModelRegistry] = None,
    logs: Optional[pd.DataFrame] = None,
    now: Optional[pd.Timestamp] = None,
    dry_run: bool = False,
    include_simulated: bool = False,
    use_cache: bool = True,
    progress: Callable[[str], None] = None,
) -> Dict:
    cfg = cfg or RetrainConfig()
    registry = registry or ModelRegistry()
    registry.ensure()
    say = progress or (lambda m: logger.info(m))
    now = pd.Timestamp(now) if now is not None else pd.Timestamp.now(tz="UTC")
    if now.tzinfo is None:
        now = now.tz_localize("UTC")

    t0 = time.time()
    report: Dict = {
        "run_at": _now_iso(),
        "as_of": now.isoformat(),
        "dry_run": dry_run,
        "status": "running",
        "champion_version": None,
        "challenger_version": None,
        "decision": None,
    }

    try:
        with registry.lock():
            # ---------------- champion
            active = registry.get_active()
            champ_card = registry.read_card(active["version"])
            champ_end = champ_card.get("train_data_end")
            champ_end = pd.Timestamp(champ_end) if champ_end else None
            report["champion_version"] = active["version"]
            say(f"Champion (active model): {active['version']}")

            # ---------------- data
            if logs is None:
                since = None
                if cfg.TRAINING_WINDOW_DAYS:
                    since = (now - pd.Timedelta(days=cfg.TRAINING_WINDOW_DAYS)).to_pydatetime()
                logs = load_logs_from_db(since=since, include_simulated=include_simulated, cfg=cfg)
            logs = logs[logs["time"] <= now] if len(logs) else logs
            say(f"Loaded {len(logs)} GPS points; building trips and labels...")
            stops = load_stops()
            ds = build_dataset(logs, stops, cfg, cache_dir=registry.cache_dir if use_cache else None)
            r = ds.report
            report["data"] = {
                "gps_points": r.raw_points, "trips_found": r.legs_total, "trips_used": r.legs_used,
                "trips_rejected": r.rejected, "labelled_samples": r.samples,
                "samples_without_arrival": r.samples_dropped_no_arrival,
                "median_gps_interval_sec": r.median_gps_interval_sec,
            }
            say(f"{r.legs_used} usable trips, {r.samples} labelled samples "
                f"(rejected: {r.rejected or 'none'})")
            if len(ds) == 0:
                hint = ""
                if r.median_gps_interval_sec and r.median_gps_interval_sec > 4:
                    hint = (f" GPS points arrive every ~{r.median_gps_interval_sec:.0f}s; the V5 "
                            "features need a point at least every ~4s.")
                raise _Skip("No labelled samples could be built." + hint)

            split = _split(ds, now, cfg, champ_end)
            tr, va, ho = split["train"], split["val"], split["holdout"]
            report["split"] = {
                "new_trips_this_week": split["new_trips"],
                "train_samples": len(tr), "val_samples": len(va), "holdout_samples": len(ho),
                "holdout_trips": int(ho.meta["leg_id"].nunique()) if len(ho) else 0,
            }
            say(f"Split: train={len(tr)}, val={len(va)}, holdout={len(ho)} samples "
                f"({report['split']['holdout_trips']} holdout trips)")

            if split["new_trips"] < cfg.MIN_NEW_JOURNEYS:
                raise _Skip(f"Only {split['new_trips']} new trips in the last {cfg.NEW_DATA_DAYS} days "
                            f"(need {cfg.MIN_NEW_JOURNEYS}).")
            if report["split"]["holdout_trips"] < cfg.MIN_HOLDOUT_JOURNEYS or len(ho) < cfg.MIN_HOLDOUT_SAMPLES:
                raise _Skip("Not enough unseen holdout trips for a fair comparison.")
            if len(va) == 0:
                raise _Skip("Not enough trips to form a validation set.")

            Xtr, ytr = tr.X, tr.y
            base = load_base_dataset(BASE_DATASET_PATH)
            if base is not None:
                Xtr = np.concatenate([Xtr, base[0]])
                ytr = np.concatenate([ytr, base[1]])
                report["split"]["replay_buffer_samples"] = int(len(base[1]))
                say(f"Added {len(base[1])} samples from the original V5 training set (replay buffer)")
            if len(ytr) < cfg.MIN_TRAIN_SAMPLES:
                raise _Skip(f"Only {len(ytr)} training samples (need {cfg.MIN_TRAIN_SAMPLES}).")

            # ---------------- backend
            if backend is None:
                from .trainer import KerasBackend
                backend = KerasBackend(cfg)
            champ_model, champ_scaler = backend.load(active["model_path"], active["scaler_path"])

            # ---------------- challengers
            candidates = []
            for name, fn in (
                ("warm_start", lambda: backend.train_warm_start(active["model_path"], champ_scaler,
                                                                Xtr, ytr, va.X, va.y)),
                ("from_scratch", lambda: backend.train_from_scratch(active["model_path"],
                                                                    Xtr, ytr, va.X, va.y)),
            ):
                say(f"Training challenger '{name}'...")
                try:
                    model, scaler, info = fn()
                    val_mae = regression_metrics(va.y, backend.predict(model, scaler, va.X))["mae_sec"]
                    info.update({"strategy": name, "val_mae_sec": val_mae})
                    candidates.append((val_mae, name, model, scaler, info))
                    say(f"  {name}: validation MAE {val_mae:.1f}s")
                except Exception as exc:
                    logger.exception("Challenger %s failed", name)
                    say(f"  {name} failed: {exc}")
            if not candidates:
                raise RuntimeError("Both challengers failed to train.")
            champ_val_mae = regression_metrics(va.y, backend.predict(champ_model, champ_scaler, va.X))["mae_sec"]
            report["challengers"] = [c[4] for c in candidates]
            report["champion_val_mae_sec"] = champ_val_mae
            candidates.sort(key=lambda c: c[0])
            _, strategy, chal_model, chal_scaler, _ = candidates[0]

            # ---------------- save + integrity check
            version_id = registry.new_version_id()
            tmpdir = tempfile.mkdtemp(prefix="trackway_chal_") if dry_run else None
            vdir = tmpdir or registry.version_dir(version_id)
            backend.save(chal_model, chal_scaler, vdir)
            reloaded_model, reloaded_scaler = backend.load(*_paths(vdir))
            pred_mem = backend.predict(chal_model, chal_scaler, ho.X)
            pred_disk = backend.predict(reloaded_model, reloaded_scaler, ho.X)
            if not np.allclose(pred_mem, pred_disk, atol=0.5):
                raise RuntimeError("Saved challenger does not reproduce its predictions; not promoting.")

            # ---------------- head-to-head on the holdout
            pred_champ = backend.predict(champ_model, champ_scaler, ho.X)
            pred_chal = pred_disk
            m_champ = regression_metrics(ho.y, pred_champ, ho.meta)
            m_chal = regression_metrics(ho.y, pred_chal, ho.meta)
            err_a = np.abs(ho.y - pred_champ)
            err_b = np.abs(ho.y - pred_chal)
            boot = block_bootstrap(err_a, err_b, ho.meta["leg_id"].to_numpy(),
                                   rounds=cfg.BOOTSTRAP_ROUNDS, seed=cfg.RANDOM_SEED)
            decision = decide_promotion(m_champ, m_chal, boot, cfg)
            decision["wilcoxon_p"] = wilcoxon_pvalue(err_a, err_b)

            # ---------------- honest ETA ranges: did last week's promise hold?
            prev_calib = load_calibration(registry.root)
            calib_report = {"coverage_target": cfg.ETA_RANGE_COVERAGE}
            if prev_calib and prev_calib.get("model_version") == active["version"]:
                cov = observed_coverage(prev_calib, ho.y, pred_champ)
                calib_report["observed_coverage_last_week"] = cov
                say(f"ETA range promise check: {cov * 100:.1f}% of this week's arrivals fell inside "
                    f"last week's {cfg.ETA_RANGE_COVERAGE * 100:.0f}% ranges")
            report["calibration"] = calib_report
            report.update({
                "challenger_version": version_id,
                "challenger_strategy": strategy,
                "holdout": {"champion": m_champ, "challenger": m_chal, "bootstrap": boot},
                "decision": decision,
            })
            say(f"Holdout MAE: champion {m_champ['mae_sec']:.1f}s vs challenger {m_chal['mae_sec']:.1f}s")
            for c in decision["checks"]:
                say(f"  [{'PASS' if c['passed'] else 'FAIL'}] {c['check']}: {c['detail']}")

            card = {
                "version": version_id,
                "parent_version": active["version"],
                "strategy": strategy,
                "created_at": _now_iso(),
                "train_data_end": str(split["train_data_end"]) if split["train_data_end"] is not None else None,
                "train_samples": int(len(ytr)),
                "val_mae_sec": candidates[0][0],
                "holdout": report["holdout"],
                "decision": decision,
                "status": "candidate",
            }

            if dry_run:
                shutil.rmtree(tmpdir, ignore_errors=True)
                report["status"] = "dry_run_promote" if decision["promote"] else "dry_run_keep"
                say("Dry run: nothing was changed.")
            else:
                registry.write_card(version_id, card)
                if decision["promote"]:
                    registry.set_active(version_id, reason="weekly retraining: challenger won",
                                        metrics=m_chal)
                    report["status"] = "promoted"
                    say(f"PROMOTED {version_id}. The server will pick it up within a minute.")
                else:
                    card["status"] = "rejected"
                    registry.write_card(version_id, card)
                    report["status"] = "kept_champion"
                    say(f"Kept champion {active['version']}; challenger {version_id} rejected.")
                registry.cleanup_rejected(keep=cfg.KEEP_REJECTED_VERSIONS)

                # Recalibrate the ETA ranges for whichever model is now active.
                promoted = report["status"] == "promoted"
                calib = fit_calibration(
                    ho.y, pred_chal if promoted else pred_champ,
                    coverage=cfg.ETA_RANGE_COVERAGE,
                    model_version=version_id if promoted else active["version"],
                )
                if "observed_coverage_last_week" in calib_report:
                    calib["observed_coverage_last_week"] = calib_report["observed_coverage_last_week"]
                save_calibration(registry.root, calib)
                calib_report.update({"model_version": calib["model_version"], "global_q": calib["global_q"],
                                     "n": calib["n"]})
                say(f"ETA ranges recalibrated for {calib['model_version']} on {calib['n']} holdout predictions")

    except _Skip as skip:
        report["status"] = "skipped"
        report["reason"] = str(skip)
        say(f"Skipped: {skip} The current model stays active.")
    except Exception as exc:
        report["status"] = "failed"
        report["reason"] = f"{type(exc).__name__}: {exc}"
        report["traceback"] = traceback.format_exc()
        logger.exception("Retraining failed")
        say(f"FAILED: {report['reason']}. The current model stays active.")
    finally:
        report["duration_sec"] = round(time.time() - t0, 1)
        if not (dry_run and report["status"] == "running"):
            try:
                registry.log_run(report)
            except Exception:
                logger.exception("Could not write runs.jsonl")
    return report


def _paths(vdir):
    import os
    return os.path.join(vdir, "model.keras"), os.path.join(vdir, "scaler.joblib")
