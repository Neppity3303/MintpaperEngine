import threading
import unittest
from types import SimpleNamespace

from engine import nvidia
from engine.modules.gpu_stats import GpuStatsModule


class GpuQueryTest(unittest.TestCase):
    def test_parse_includes_temperature(self):
        infos = nvidia.parse_gpu_query("37, 812, 2048, 60\n")
        self.assertEqual(infos, [nvidia.GpuInfo(37.0, 812.0, 2048.0, 60.0)])

    def test_parse_handles_missing_temperature(self):
        infos = nvidia.parse_gpu_query("37, 812, 2048, [N/A]\n")
        self.assertIsNone(infos[0].temp_c)

    def test_parse_accepts_legacy_three_columns(self):
        infos = nvidia.parse_gpu_query("37, 812, 2048\n")
        self.assertEqual(infos, [nvidia.GpuInfo(37.0, 812.0, 2048.0, None)])

    def test_summarize_adds_temperature_and_vram_details(self):
        infos = [nvidia.GpuInfo(37.0, 812.0, 2048.0, 60.0)]
        self.assertEqual(
            nvidia.summarize_gpu_query(infos),
            {
                "gpu": 37.0,
                "vram": 39.6,
                "gpu_temp": 60.0,
                "vram_used": 812,
                "vram_total": 2048,
            },
        )

    def test_summarize_multiple_gpus(self):
        infos = [
            nvidia.GpuInfo(10.0, 1000.0, 4000.0, 50.0),
            nvidia.GpuInfo(80.0, 2000.0, 6000.0, 70.0),
        ]
        self.assertEqual(
            nvidia.summarize_gpu_query(infos),
            {
                "gpu": 80.0,
                "vram": 30.0,
                "gpu_temp": 70.0,
                "vram_used": 3000,
                "vram_total": 10000,
            },
        )

    def test_summarize_omits_missing_temperature(self):
        infos = [nvidia.GpuInfo(37.0, 812.0, 2048.0, None)]
        summary = nvidia.summarize_gpu_query(infos)
        self.assertNotIn("gpu_temp", summary)
        self.assertEqual(summary["gpu"], 37.0)
        self.assertEqual(summary["vram"], 39.6)
        self.assertEqual(summary["vram_used"], 812)
        self.assertEqual(summary["vram_total"], 2048)

    def test_summarize_empty(self):
        self.assertEqual(nvidia.summarize_gpu_query([]), {})


class GpuStatsModuleTest(unittest.TestCase):
    def test_query_requests_temperature(self):
        self.assertEqual(
            GpuStatsModule.ARGS[0],
            "--query-gpu=utilization.gpu,memory.used,memory.total,temperature.gpu",
        )

    def test_apply_sets_and_clears_all_gpu_fields(self):
        mod = GpuStatsModule()
        mod._ctx = SimpleNamespace(stats_extra={})
        mod._gen = 1
        summary = {
            "gpu": 37.0,
            "vram": 39.6,
            "gpu_temp": 60.0,
            "vram_used": 812,
            "vram_total": 2048,
        }
        mod._apply(1, summary)
        self.assertEqual(mod._ctx.stats_extra, summary)
        mod._apply(1, {"gpu": 10.0, "vram": 5.0})
        self.assertEqual(mod._ctx.stats_extra, {"gpu": 10.0, "vram": 5.0})
        mod._apply(1, None)
        self.assertEqual(mod._ctx.stats_extra, {})

    def test_stop_clears_all_gpu_fields(self):
        mod = GpuStatsModule()
        mod._ctx = SimpleNamespace(
            stats_extra={
                "gpu": 1.0,
                "vram": 2.0,
                "gpu_temp": 3.0,
                "vram_used": 4,
                "vram_total": 5,
            }
        )
        mod._stop_evt = threading.Event()
        mod.stop()
        self.assertEqual(mod._ctx.stats_extra, {})


if __name__ == "__main__":
    unittest.main()
