from __future__ import annotations

from typing import Any


def calibrate_stage_probabilities(
    stage_stats: list[dict[str, Any]],
    prior_weight: float = 5.0,
) -> dict[str, float]:
    """
    Bayesian-shrinkage calibration blending configured stage win_probability
    with empirical historical close rate.
    """
    calibrated: dict[str, float] = {}
    for s in stage_stats:
        stage_id = str(s['stage_id'])
        prior_prob = float(s.get('configured_prob', 20.0)) / 100.0
        won = float(s.get('won_count', 0))
        total = float(s.get('total_reached', 0))
        posterior = (won + prior_weight * prior_prob) / (total + prior_weight)
        calibrated[stage_id] = round(min(max(posterior * 100.0, 0.0), 100.0), 2)
    return calibrated


def _fit_ridge_linear_trend(values: list[float], l2_alpha: float = 0.05) -> tuple[float, float]:
    """Fit y = slope * t + intercept using closed-form L2-regularized OLS."""
    n = len(values)
    if n == 0:
        return (0.0, 0.0)
    if n == 1:
        return (0.0, values[0])

    xs = [float(i) for i in range(n)]
    mean_x = sum(xs) / n
    mean_y = sum(values) / n

    num = sum((x - mean_x) * (y - mean_y) for x, y in zip(xs, values))
    den = sum((x - mean_x) ** 2 for x in xs) + l2_alpha
    slope = num / den if den > 0 else 0.0
    intercept = mean_y - slope * mean_x
    return (slope, intercept)


def forecast_monthly_revenue(
    historical_monthly: list[float],
    open_pipeline_by_month: list[float] | None = None,
    horizon_months: int = 3,
) -> dict[str, Any]:
    """
    Classical ML revenue forecast (L2-regularized trend + pipeline blend)
    with leave-last-k holdout backtest accuracy. Zero external AI/LLM dependency.
    """
    series = [float(v) for v in historical_monthly]
    pipeline = [float(v) for v in (open_pipeline_by_month or [])]

    backtest_accuracy = None
    if len(series) >= 4:
        train = series[:-1]
        actual_last = series[-1]
        slope, intercept = _fit_ridge_linear_trend(train)
        pred_last = max(0.0, slope * len(train) + intercept)
        if actual_last > 0:
            ape = abs(actual_last - pred_last) / actual_last
            backtest_accuracy = round(max(0.0, (1.0 - ape) * 100.0), 2)
        else:
            backtest_accuracy = 100.0 if pred_last == 0 else 0.0

    slope, intercept = _fit_ridge_linear_trend(series)
    n = len(series)
    forecasts = []
    for h in range(horizon_months):
        trend_pred = max(0.0, slope * (n + h) + intercept)
        pipe_val = pipeline[h] if h < len(pipeline) else 0.0
        blended = round(0.6 * trend_pred + 0.4 * pipe_val, 2) if pipe_val > 0 else round(trend_pred, 2)
        forecasts.append({
            'month_offset': h + 1,
            'trend_estimate': round(trend_pred, 2),
            'weighted_pipeline': round(pipe_val, 2),
            'forecast_revenue': blended,
        })

    return {
        'model': 'ridge_trend_pipeline_blend_v1',
        'history_months': len(series),
        'backtest_accuracy_pct': backtest_accuracy,
        'forecasts': forecasts,
    }
