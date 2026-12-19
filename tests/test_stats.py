import unittest
from unittest.mock import MagicMock, patch

from engine.stats import get_gpu_stats


class GpuStatsTest(unittest.TestCase):
    def test_parses_nvidia_smi_output(self):
        out = "37, 812, 2048, 60\n"
        with patch("engine.stats.subprocess.run") as run:
            run.return_value = MagicMock(returncode=0, stdout=out)
            self.assertEqual(get_gpu_stats(), {
                "util": 37, "vram_used": 812, "vram_total": 2048, "temp": 60,
            })

    def test_returns_none_on_failure(self):
        with patch("engine.stats.subprocess.run", side_effect=FileNotFoundError):
            self.assertIsNone(get_gpu_stats())
        with patch("engine.stats.subprocess.run") as run:
            run.return_value = MagicMock(returncode=1, stdout="")
            self.assertIsNone(get_gpu_stats())
        with patch("engine.stats.subprocess.run") as run:
            run.return_value = MagicMock(returncode=0, stdout="garbage")
            self.assertIsNone(get_gpu_stats())


if __name__ == "__main__":
    unittest.main()
