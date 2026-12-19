"""Optional engine modules: mouse input, system stats, GPU stats."""


def build_modules():
    """All modules in start order. Imports are light: no pynput, no psutil."""
    from engine.modules.sys_stats import SysStatsModule
    from engine.modules.mouse import MouseModule
    from engine.modules.gpu_stats import GpuStatsModule
    mods = (SysStatsModule(), MouseModule(), GpuStatsModule())
    return {m.id: m for m in mods}
