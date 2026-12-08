# Paper notes: self-improving bus ETA prediction

## An honest note on novelty

"Retrain every week and keep the better model" is called **champion–challenger**
or **continuous training** in MLOps. Companies use it, so a reviewer won't
accept that idea alone as novel. What makes the paper stronger is *how* you
do it for a low-data bus system with crowd-sourced GPS, and showing with
experiments that each part matters. Frame the contributions like this:

1. **Label-free continual learning from raw GPS.** Ground-truth ETAs are
   generated automatically from logged trips (the time the bus actually
   reached its next stop). No manual labelling is needed, so the model can
   improve indefinitely from normal operation.
2. **Serving-consistent replay.** Training features are produced by
   replaying each trip through the *same* online feature code the server
   runs, which removes training/serving skew by construction.
3. **Statistically gated promotion for correlated data.** GPS samples within
   a trip are highly correlated, so a naive per-sample test is over-confident.
   We use a **trip-level block bootstrap** plus guardrails (P90 tail error,
   per-direction error) before any model swap, and a time-ordered holdout
   that is guaranteed unseen by both models.
4. **Dual-strategy challengers.** Warm-start fine-tuning vs. retraining from
   scratch, chosen on validation data, with an optional replay buffer of the
   original data against catastrophic forgetting.
5. **Honest ETA ranges with a checked guarantee.** Split conformal prediction,
   recalibrated every week on the same unseen trips, turns each ETA into a
   range ("5–8 min, 90% sure"). Each week the system measures whether last
   week's promise held (observed coverage vs. the 90% target).
6. **Zero-downtime, fail-safe deployment.** Atomic pointer swap, reload
   verification, hot-swap in running predictors, automatic fallback, and
   rollback.

Suggested title: *"Self-Improving and Self-Calibrating Bus Arrival Prediction
for Data-Scarce Rural Routes"*.

Related-work keywords: concept drift, continual/lifelong learning,
catastrophic forgetting, MLOps continuous training, champion–challenger,
A/B testing, block bootstrap, bus ETA / travel-time prediction with LSTM.

## Experiments to run (these make the paper)

Collect real trips for several weeks (or use `simulate_gps_journeys` for a
controlled study, and say clearly in the paper which results are simulated).

| Experiment | What it shows |
|---|---|
| **Static V5 vs self-retraining** over W weeks (weekly MAE plot) | the main result: error goes down or stays stable while the static model degrades |
| **Drift injection** (roadwork week via `--drift`) | how fast the system recovers after conditions change |
| **With vs without the statistical gate** (promote whenever MAE is lower) | the gate prevents harmful or noisy swaps (count bad promotions) |
| **Per-sample test vs trip-level bootstrap** | the naive test gives false "significant" wins |
| **Warm-start vs scratch vs best-of-both** | which strategy wins, and when |
| **With vs without replay buffer** | effect on forgetting the original trips |
| **ETA range coverage per week** (target 90%) and average range width | the ranges are honest *and* useful (not uselessly wide) |

`python manage.py eta_model export results.csv` gives one row per week with
champion/challenger MAE, P90, improvement, bootstrap win probability, 95% CI
and Wilcoxon p, ready for tables and plots.

Report MAE, RMSE, P90 absolute error, and "% of predictions within 60 s",
overall and per direction.
