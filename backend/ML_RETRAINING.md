# Weekly self-retraining ETA model (champion–challenger)

Every week the server retrains the V5 LSTM on the GPS data drivers uploaded,
compares the new model (the **challenger**) with the model in use (the
**champion**) on trips neither model has seen, and switches only if the new
one is clearly and reliably better. Otherwise the current model stays.

The live app keeps working throughout. If anything fails, or no retrained
model exists, the server uses the original `eta_lstm_v5.keras` exactly as
before.

## How one weekly run works

```
GPSLog table
  │  1. split into one-direction trips (breaks at terminals and gaps > 10 min)
  │     reject bad trips: frozen timestamps, too short, speed sensor missing
  │  2. replay each trip through the SAME LiveETAPredictorV5 class the server
  │     uses → the exact 13×17 input the model would have seen (no skew)
  │  3. auto-label: true ETA = when the bus actually reached that next stop
  │     (first GPS point within 100 m) − sample time. No manual labelling.
  ▼
dataset ── split by trip and by time ─────────────────────────────────────
  holdout    = newest ~30% of this week's trips (unseen by BOTH models)
  validation = 15% random trips of the rest (early stopping + choosing)
  train      = everything else (+ original Colab data if provided)
  ▼
challenger A: warm-start (continue training the champion, lr 1e-4)
challenger B: from scratch (same architecture, new weights + new scaler)
  → the one with the lower validation MAE becomes the challenger
  ▼
champion vs challenger on the holdout. Promotion only if ALL of these pass:
  ✔ predictions finite and not collapsed (std ≥ 5 s)
  ✔ MAE at least 2 % better
  ✔ better in ≥ 90 % of 2,000 trip-level bootstrap resamples
  ✔ P90 error not more than 5 % worse
  ✔ neither direction more than 10 % worse
  ▼
promote: save → reload → verify → atomically switch registry/active.json
server: checks active.json once a minute and hot-swaps the model into the
running predictors (no restart, no lost GPS history)
```

## Files added or changed

| File | What it does |
|---|---|
| `api/ml_pipeline/config.py` | All thresholds (override with `TRACKWAY_RETRAIN = {...}` in settings.py) |
| `api/ml_pipeline/dataset.py` | Trips, replay through the live predictor, automatic ETA labels, feature cache |
| `api/ml_pipeline/trainer.py` | Keras training of the two challengers |
| `api/ml_pipeline/evaluation.py` | Metrics, trip-level block bootstrap, Wilcoxon, promotion rule |
| `api/ml_pipeline/registry.py` | Versioned models, atomic active pointer, rollback, run log, lock |
| `api/ml_pipeline/pipeline.py` | The weekly run from start to finish |
| `api/ml_pipeline/calibration.py` | Honest ETA ranges: weekly split-conformal calibration + promise check |
| `api/services/eta_interval.py` | Adds the range to each upcoming stop in `/api/buses/<id>/eta/` |
| `api/ml_pipeline/simulator.py` | Realistic simulated trips on the real road (demo / experiments) |
| `api/management/commands/retrain_eta_model.py` | `python manage.py retrain_eta_model` |
| `api/management/commands/eta_model.py` | status / versions / rollback / promote / export |
| `api/management/commands/simulate_gps_journeys.py` | Demo data on bus `SIM-001` |
| `api/views_ml.py` + `api/urls.py` | `GET /api/ml/model-status/` |
| `api/services/eta_service.py` | Loads the active model; hot-swaps within 60 s; falls back to base V5 |
| `api/test_retraining.py` | Tests (`python manage.py test api.test_retraining`) |
| `scripts/weekly_retrain.sh`, `.bat` | Scheduler entry points |

No database migration is needed. Model versions live in
`api/ml_models/registry/`. Keep that folder out of git.

## Commands

```bash
python manage.py retrain_eta_model --dry-run     # try it; changes nothing
python manage.py retrain_eta_model               # the real weekly run
python manage.py eta_model status                # active model + last runs
python manage.py eta_model versions
python manage.py eta_model rollback              # back to previous model
python manage.py eta_model rollback --to v5-base # back to the original
python manage.py eta_model export results.csv    # table for the paper
python manage.py eta_model selftest              # checks the TensorFlow steps; changes nothing
```

## Schedule it (every Sunday 02:00 IST, when no buses run)

**Linux server** (`crontab -e`). GCP VMs run on UTC, so Saturday 20:30 UTC = Sunday 02:00 IST:

```
30 20 * * 6  /path/to/TrackWay/backend/scripts/weekly_retrain.sh
```

Output goes to `backend/logs/retrain.log`. Training runs with `nice` and 2
TensorFlow threads so the API stays responsive.

**Windows (for testing on your laptop)**, run once in an admin terminal:

```
schtasks /Create /SC WEEKLY /D SUN /ST 02:00 /TN "TrackWay ETA Retrain" /TR "D:\TrackWay\backend\scripts\weekly_retrain.bat"
```

## Demo without waiting for real data

```bash
python manage.py simulate_gps_journeys --weeks 3 --trips-per-day 4 --drift
python manage.py retrain_eta_model --include-simulated
python manage.py eta_model status
python manage.py simulate_gps_journeys --clear
```

`--drift` adds a roadwork slow zone and longer stops to the latest week, so
the challenger has something new to learn. The first run replays every trip
(about 20 s each); later runs reuse the feature cache.

## Things to know about your current data

* The existing rows in `db.sqlite3` can't be used for training. Journey 8
  has all 1,903 points with the same `captured_at`, and journey 36 reports
  `speed = 0` for every point. The pipeline detects and skips both. Real
  trips recorded by the app with correct timestamps and speed will work.
* The V5 features need a GPS point about every 2–4 s (points 30 s and
  60 s back must exist within ±4 s). If the app sends less often, V5 can't
  predict live either, and the run reports this.
* The live server always passes `accuracy_m = 3.0` to V5
  (`eta_service.predict_eta_with_ml`). Training does the same, so they
  match. If you later pass real accuracy there, set
  `SERVING_ACCURACY_M = None` too.
* Optional replay buffer: export the original V5 training arrays from Colab
  as `np.savez("base_training_data.npz", X=X_unscaled, y=y)` (shape
  N×13×17, **unscaled**) into `api/ml_models/`. Every run then mixes them
  in, so the model doesn't forget the original trips.

## Honest ETA ranges (conformal prediction)

After each weekly run, the job also calibrates **ETA ranges** for whichever
model is active. It uses that model's errors on the unseen holdout trips:

* score = |true − predicted| / (predicted + 60 s), bucketed by predicted ETA
  (< 3 min, 3–8, 8–15, > 15 min)
* q = the conformal 90% quantile of those scores
* range = predicted ± q × (predicted + 60 s)

The result goes to `api/ml_models/registry/calibration.json`. The ETA
endpoint then adds these fields to every upcoming stop:

```
eta_low_minutes, eta_high_minutes, eta_range_text ("5–8 min"),
eta_range_calibrated (true), eta_range_coverage (0.9), eta_point_text ("6 mins")
```

It also puts the range into `eta_text`, so the existing app shows it without
changes. The next stop in the app's stop list says "• 90% sure". Set
`TRACKWAY_ETA_RANGE_IN_TEXT = False` in settings to keep a single number.

**Promise check (for the paper):** before recalibrating, each run measures how
many of this week's real arrivals fell inside *last week's* ranges
(`observed_coverage_last_week` in `runs.jsonl`). That number should stay close
to 90%.

Ranges are only shown when `calibration.json` belongs to the model that is
serving. After a rollback, or before the first run, the app shows the plain
ETA as before.

Limitation: the ranges are calibrated on the model's raw next-stop
predictions. The served ETA is additionally smoothed and bounded by road
physics, and far stops use the same normalised quantile. Report this as a
limitation, or measure coverage on the served ETAs as future work.
