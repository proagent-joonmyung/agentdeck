import unittest
from unittest import mock

import grafana


class GrafanaTilesTest(unittest.TestCase):
    def test_tiles_from_panel_series(self):
        spec = {"tiles": [
            {"label": "요청/분", "dashboard": "d", "panel": "rate", "series": "prod", "scale": 60},
            {"label": "5xx", "dashboard": "d", "panel": "err", "series": "prod (5xx)", "agg": "sum", "warn": 1},
            {"label": "CPU", "dashboard": "d", "panel": "cpu", "series": "prod", "pct": True, "warn": 0.8},
        ]}
        data = {"rate": {"svc-prod": [0.1, None, 0.5]}, "err": {"svc-prod (4xx)": [3]}, "cpu": {"svc-prod": [0.9]}}
        with mock.patch.dict(grafana.GF, spec, clear=True), \
                mock.patch.object(grafana, "_series", side_effect=lambda d, p: data[p]):
            rate, err, cpu = grafana.collect()
        self.assertEqual(rate.text, "30")
        self.assertEqual((err.text, err.warn), ("0", False))  # 시리즈 없음 = 0건
        self.assertEqual((cpu.text, cpu.warn, cpu.ratio), ("90%", True, 0.9))

    def test_unreachable_is_none(self):
        with mock.patch.dict(grafana.GF, {"tiles": [{"label": "x", "dashboard": "d", "panel": "p", "series": "s"}]}), \
                mock.patch.object(grafana, "_series", side_effect=OSError):
            self.assertIsNone(grafana.collect())


if __name__ == "__main__":
    unittest.main()
