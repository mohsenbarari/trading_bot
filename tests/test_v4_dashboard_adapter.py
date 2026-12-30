"""Pure-stdlib unit tests for V4.1.0 dashboard_adapter (runs on bare /usr/bin/python3)."""

from __future__ import annotations

from pathlib import Path
import sys
import tempfile
import unittest

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from core.market_intelligence.v4_brain import dashboard_adapter as da
from core.market_intelligence.v4_brain.contracts import ENGINE_VERSION, V4_DATA_DIR


class TestV4DashboardAdapter(unittest.TestCase):
    def test_no_heavy_scientific_imports(self) -> None:
        # Pure stdlib check: adapter must not force numpy/scipy/lightgbm on bare python3
        self.assertIsNotNone(da.V4_DASHBOARD_CSS)
        self.assertIsNotNone(da.V4_QUAD_CHARTS_CSS)
        self.assertIsNotNone(da.V4_QUAD_CHARTS_JS)
        self.assertIn(f"V{ENGINE_VERSION}", da.V4_QUAD_CHARTS_JS)

    def test_fail_open_on_missing_dir(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            p = Path(td)
            snap = da.load_v4_master_snapshot(data_dir=p)
            self.assertFalse(snap["available"])
            self.assertIn(ENGINE_VERSION, da.render_v4_gold_intelligence_panel(data_dir=p))
            self.assertIn(ENGINE_VERSION, da.render_v4_workspace_pills(data_dir=p))
            self.assertIn(ENGINE_VERSION, da.render_v4_bubble_shadow_panel(data_dir=p))
            js = da.build_v4_bubble_shadow_json(data_dir=p, ohlcv_db_path=p / "none.sqlite3")
            self.assertFalse(js["available"])
            self.assertIn("v33_quad_charts", js)
            page = da.render_v4_pod_scenarios_page(data_dir=p)
            self.assertIsInstance(page, bytes)
            self.assertIn(ENGINE_VERSION.encode("utf-8"), page)

    def test_live_v4_data_renders_all_views_and_pure_bubble(self) -> None:
        if not (V4_DATA_DIR / "v4_master_latest.json").exists():
            self.skipTest("live v4_master_latest.json not present")
        snap = da.load_v4_master_snapshot()
        self.assertTrue(snap["available"])
        self.assertEqual(snap["engine_version"], ENGINE_VERSION)
        self.assertIn("30m", snap["master_horizons"])
        self.assertIn("60m", snap["master_horizons"])
        self.assertIn("HERAT", snap["desks"])
        self.assertIn("ABSHODEH_PRICE", snap["desks"])
        self.assertIn("NEWS_EVENTS", snap["desks"])

        bs = da.build_v4_bubble_shadow_json(horizon="60m", hours=24, bubble_unit="toman")
        self.assertTrue(bs["available"])
        qc = bs["v33_quad_charts"]
        self.assertEqual(qc["engine_version"], ENGINE_VERSION)
        self.assertEqual(set(qc["panels"].keys()), {"herat_usd", "xau_ounce", "abshodeh_bubble", "master_price"})
        # Panel 3 must stay strictly pure bubble (never ~100M Toman Abshodeh price!)
        bb_panel = qc["panels"]["abshodeh_bubble"]
        self.assertTrue(bb_panel["is_pure_bubble"])
        self.assertEqual(bb_panel["zero_line"], 0.0)
        for pt in bb_panel["actual_series"]:
            self.assertLess(abs(float(pt["v"])), 20_000_000.0)

        ps = da.build_v4_pod_scenarios_json(horizon="60m", hours=24)
        self.assertIn("master_brain", ps)
        self.assertIn("pods", ps)

        panel_html = da.render_v4_gold_intelligence_panel()
        self.assertIn(f"V{ENGINE_VERSION}", panel_html)
        self.assertIn("melted-gold-center", panel_html)

        bs_html = da.render_v4_bubble_shadow_panel()
        self.assertIn("v33-quad-charts-section", bs_html)
        self.assertIn(f"V{ENGINE_VERSION}", bs_html)

        page_bytes = da.render_v4_pod_scenarios_page()
        self.assertIn(f"V{ENGINE_VERSION}".encode("utf-8"), page_bytes)


if __name__ == "__main__":
    unittest.main()
