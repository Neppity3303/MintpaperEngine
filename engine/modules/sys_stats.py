"""sys_stats module: system CPU/RAM for presets via SYS_STATS."""

import time

from engine.modules.registry import EngineModule


class SysStatsModule(EngineModule):
    id = "sys_stats"
    title = "System stats"
    description = ("Sends system CPU and memory use to wallpapers every 2 s "
                   "(window.updateStats).")
    cost = "low"
    sessions = frozenset({"x11", "wayland"})
    provides = frozenset({"SYS_STATS.cpu", "SYS_STATS.ram", "SYS_STATS.ram_total"})
    default_enabled = True
    INTERVAL_S = 2

    def __init__(self):
        self._ctx = None
        self._source = None
        self._psutil = None

    def start(self, ctx):
        import psutil
        self._psutil = psutil
        self._ctx = ctx
        psutil.cpu_percent(interval=None)     # prime: the first call returns 0.0
        self._source = ctx.timeout_s(self.INTERVAL_S, self.tick)

    def payload(self):
        vm = self._psutil.virtual_memory()
        out = {"cpu": float(self._psutil.cpu_percent(interval=None)),
               "ram": float(vm.percent), "ram_total": int(vm.total)}
        out.update(self._ctx.stats_extra)
        return out

    def tick(self):
        if self._source is None:
            return False
        t0 = time.perf_counter()
        self._ctx.broadcast("SYS_STATS", self.payload())
        if self._ctx.log:
            self._ctx.log(f"SYSSTATS tick_ms={(time.perf_counter() - t0) * 1000:.2f}")
        return True

    def stop(self):
        if self._source is not None:
            self._ctx.remove_source(self._source)
            self._source = None
