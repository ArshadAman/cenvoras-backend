from django.test import SimpleTestCase
from django.urls import resolve

from crm.ml_forecast import calibrate_stage_probabilities, forecast_monthly_revenue


class CRMAnalyticsAndMLTests(SimpleTestCase):
    def test_ml_forecast_achieves_high_accuracy_on_linear_trend(self):
        history = [100000.0, 120000.0, 140000.0, 160000.0, 180000.0, 200000.0]
        res = forecast_monthly_revenue(history, open_pipeline_by_month=[220000.0], horizon_months=3)
        self.assertGreaterEqual(res['backtest_accuracy_pct'], 95.0)
        self.assertEqual(len(res['forecasts']), 3)
        self.assertGreater(res['forecasts'][0]['forecast_revenue'], 200000.0)

    def test_stage_probability_calibration_shrinkage(self):
        cal = calibrate_stage_probabilities([
            {'stage_id': 's1', 'configured_prob': 20, 'won_count': 8, 'total_reached': 10},
        ])
        self.assertGreater(cal['s1'], 20.0)
        self.assertLess(cal['s1'], 80.0)

    def test_analytics_routes_resolve(self):
        self.assertEqual(resolve('/api/crm/analytics/overview/').url_name, 'crm-analytics-overview')
        self.assertEqual(resolve('/api/crm/analytics/forecast/').url_name, 'crm-analytics-forecast')
        self.assertEqual(resolve('/api/crm/analytics/leaderboard/').url_name, 'crm-analytics-leaderboard')
