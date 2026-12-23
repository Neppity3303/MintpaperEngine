"""gpu_stats module: system GPU use for presets (NVIDIA, opt-in).

A worker thread runs nvidia-smi every 2 s; results are merged into the
SYS_STATS payload that sys_stats sends.
"""

import threading

from engine import nvidia
from engine.modules.registry import EngineModule

STAT_KEYS = ("gpu", "vram", "gpu_temp", "vram_used", "vram_total")


class GpuStatsModule(EngineModule):
    id = "gpu_stats"
    title = "GPU stats"
    description = ("Sends GPU use, video memory and temperature to wallpapers "
                   "(NVIDIA only). Runs nvidia-smi every 2 s.")
    cost = "high"
    sessions = frozenset({"x11"})
    provides = frozenset({"SYS_STATS.gpu", "SYS_STATS.vram", "SYS_STATS.gpu_temp",
                          "SYS_STATS.vram_used", "SYS_STATS.vram_total"})
    requires = frozenset({"sys_stats"})
    default_enabled = False
    INTERVAL_S = 2.0
    TIMEOUT_S = 1.5
    MAX_STRIKES = 3
    ARGS = ("--query-gpu=utilization.gpu,memory.used,memory.total,temperature.gpu",
            "--format=csv,noheader,nounits")

    def __init__(self, runner=None):
        self._run = runner or nvidia.run
        self._ctx = None
        self._stop_evt = None
        self._gen = 0
        self._proc = None
        self._lock = threading.Lock()

    def available(self, session):
        ok, why = super().available(session)
        if not ok:
            return ok, why
        if nvidia.find() is None:
            return False, "nvidia-smi not found (needs an NVIDIA driver)"
        return True, ""

    def start(self, ctx):
        self._ctx = ctx
        self._gen += 1
        self._stop_evt = threading.Event()
        threading.Thread(target=self._worker, args=(self._gen, self._stop_evt),
                         name="mp-gpu-stats", daemon=True).start()

    def stop(self):
        if self._stop_evt is None:
            return
        self._stop_evt.set()
        self._stop_evt = None
        self._gen += 1                 # drops any in-flight result
        with self._lock:
            proc = self._proc
        if proc is not None:
            try:
                proc.terminate()
            except Exception:
                pass
        if self._ctx is not None:
            for key in STAT_KEYS:
                self._ctx.stats_extra.pop(key, None)

    def _set_proc(self, proc):
        with self._lock:
            self._proc = proc

    def _worker(self, gen, stop_evt):
        strikes = 0
        while not stop_evt.wait(self.INTERVAL_S):
            try:
                text = self._run(list(self.ARGS), timeout=self.TIMEOUT_S,
                                 on_proc=self._set_proc)
                summary = nvidia.summarize_gpu_query(nvidia.parse_gpu_query(text))
                if not summary:
                    raise nvidia.NvidiaError("no GPU data")
                strikes = 0
                self._ctx.idle(self._apply, gen, summary)
            except Exception as e:
                if stop_evt.is_set():
                    return
                strikes += 1
                if strikes >= self.MAX_STRIKES:
                    self._ctx.idle(self._fail, gen, f"nvidia-smi: {e}")
                    return

    def _fail(self, gen, reason):
        # Main thread; a worker from an earlier start must not fail this one.
        if gen != self._gen:
            return False
        self._apply(gen, None)
        self._ctx.module_failed(self.id, reason)
        return False

    def _apply(self, gen, summary):
        if gen != self._gen:
            return False
        extra = self._ctx.stats_extra
        for key in STAT_KEYS:
            extra.pop(key, None)
        if summary is not None:
            extra.update(summary)
        return False
