"""Mintpaper self-usage: pure aggregation and formatting. No ``gi``.

The sampler (engine/usage_sampler.py) collects ``ProcSample``s for the
Mintpaper process tree and pmon rows; this module turns them into the numbers
and strings the editor's status panel shows.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

ROLES = ("core", "web", "network", "other")
ROLE_LABELS = {
    "core": "Core + video (GTK, mpv)",
    "web": "Web content",
    "network": "Network",
    "other": "Other",
}

MIB = 1024 * 1024


@dataclass(frozen=True)
class ProcSample:
    pid: int
    name: str
    cpu: float | None     # % of one core since the last sample; None = priming
    pss: int | None       # bytes
    uss: int | None
    rss: int | None
    threads: int = 0


def role_of(name: str, pid: int, main_pid: int) -> str:
    if pid == main_pid:
        return "core"
    n = name or ""
    # /proc comm is truncated to 15 chars ("WebKitWebProces"): prefix match.
    if n.startswith("WebKitWebProc") or n.startswith("WebKitGPUProc"):
        return "web"
    if n.startswith("WebKitNetwork"):
        return "network"
    return "other"


@dataclass(frozen=True)
class RoleTotals:
    role: str
    count: int
    cpu: float | None
    mem: int          # bytes, PSS (or RSS where PSS was unavailable)
    rss: int
    uss: int
    approx: bool
    threads: int


@dataclass(frozen=True)
class UsageTotals:
    cpu: float | None          # % of one core, summed
    cpu_share: float | None    # % of the whole machine
    ncpu: int
    mem: int
    rss: int
    uss: int
    approx: bool
    roles: tuple               # RoleTotals, ROLES order, empty roles omitted
    nprocs: int


def _sum_role(role, samples):
    cpus = [s.cpu for s in samples if s.cpu is not None]
    approx = any(s.pss is None for s in samples)
    mem = sum((s.pss if s.pss is not None else (s.rss or 0)) for s in samples)
    return RoleTotals(role=role, count=len(samples),
                      cpu=sum(cpus) if cpus else None,
                      mem=mem, rss=sum(s.rss or 0 for s in samples),
                      uss=sum(s.uss or 0 for s in samples), approx=approx,
                      threads=sum(s.threads for s in samples))


def aggregate(samples, main_pid: int, ncpu: int) -> UsageTotals:
    by_role = {r: [] for r in ROLES}
    for s in samples:
        by_role[role_of(s.name, s.pid, main_pid)].append(s)
    roles = tuple(_sum_role(r, by_role[r]) for r in ROLES if by_role[r])
    cpus = [r.cpu for r in roles if r.cpu is not None]
    cpu = sum(cpus) if cpus else None
    ncpu = max(1, int(ncpu or 1))
    return UsageTotals(cpu=cpu, cpu_share=(cpu / ncpu if cpu is not None else None),
                       ncpu=ncpu, mem=sum(r.mem for r in roles),
                       rss=sum(r.rss for r in roles), uss=sum(r.uss for r in roles),
                       approx=any(r.approx for r in roles), roles=roles,
                       nprocs=sum(r.count for r in roles))


@dataclass(frozen=True)
class GpuLine:
    gpu: int
    sm: float
    enc: float
    dec: float
    fb_mib: float


@dataclass(frozen=True)
class GpuReport:
    ok: bool
    error: str = ""
    per_gpu: tuple = ()        # GpuLine for GPUs with any of our pids
    per_role: dict = field(default_factory=dict)   # role -> GpuLine-like dict

    @property
    def used(self) -> bool:
        return bool(self.per_gpu)


def attribute_gpu(pmon, pid_roles: dict) -> GpuReport:
    """pmon: engine.nvidia.PmonResult; pid_roles: {pid: role} for our tree."""
    if pmon is None:
        return GpuReport(ok=False, error="not measured yet")
    if not pmon.ok:
        return GpuReport(ok=False, error=pmon.error or "unavailable")
    gpus = {}
    roles = {}
    for row in pmon.rows:
        role = pid_roles.get(row.pid)
        if role is None:
            continue
        vals = (row.sm or 0.0, row.enc or 0.0, row.dec or 0.0, row.fb_mib or 0.0)
        for key, table in ((row.gpu, gpus), (role, roles)):
            acc = table.setdefault(key, [0.0, 0.0, 0.0, 0.0])
            for i, v in enumerate(vals):
                acc[i] += v
    per_gpu = tuple(GpuLine(g, *gpus[g]) for g in sorted(gpus))
    per_role = {r: {"sm": v[0], "enc": v[1], "dec": v[2], "fb_mib": v[3]}
                for r, v in roles.items()}
    return GpuReport(ok=True, per_gpu=per_gpu, per_role=per_role)


@dataclass(frozen=True)
class Snapshot:
    totals: UsageTotals | None
    gpu: GpuReport | None
    error: str = ""


# --- formatting ---------------------------------------------------------------

def fmt_bytes(n: int) -> str:
    if n is None:
        return "?"
    if n >= 1024 * MIB:
        return f"{n / (1024 * MIB):.2f} GiB"
    return f"{n / MIB:.0f} MiB"


def fmt_cpu(cpu, share, ncpu) -> str:
    if cpu is None:
        return "measuring…"
    return f"{cpu:.0f}% of one core ({share:.1f}% of {ncpu} cores)"


def fmt_gpu_line(line) -> str:
    sm = line["sm"] if isinstance(line, dict) else line.sm
    enc = line["enc"] if isinstance(line, dict) else line.enc
    dec = line["dec"] if isinstance(line, dict) else line.dec
    fb = line["fb_mib"] if isinstance(line, dict) else line.fb_mib
    parts = [f"{sm:.0f}% busy"]
    if enc > 0:
        parts.append(f"encode {enc:.0f}%")
    if dec > 0:
        parts.append(f"video decode {dec:.0f}%")
    parts.append(f"{fb:.0f} MiB VRAM")
    return ", ".join(parts)


def format_snapshot(snap: Snapshot | None) -> dict:
    """Every label string the panel shows, keyed by widget."""
    out = {"cpu": "measuring…", "mem": "measuring…", "mem_tip": "",
           "gpu": "measuring…", "rows": []}
    if snap is None:
        return out
    t = snap.totals
    if t is None:
        out["cpu"] = out["mem"] = f"unavailable: {snap.error or 'no data'}"
    else:
        out["cpu"] = fmt_cpu(t.cpu, t.cpu_share, t.ncpu)
        out["mem"] = fmt_bytes(t.mem) + (" (approx)" if t.approx else "")
        out["mem_tip"] = (f"Proportional memory (PSS) across {t.nprocs} processes.\n"
                          f"Resident (RSS, counts shared pages twice): {fmt_bytes(t.rss)}\n"
                          f"Private only (USS): {fmt_bytes(t.uss)}")
    g = snap.gpu
    if g is None:
        out["gpu"] = "measuring…"
    elif not g.ok:
        out["gpu"] = f"unavailable: {g.error}"
    elif not g.used:
        out["gpu"] = "not using the GPU"
    elif len(g.per_gpu) == 1:
        out["gpu"] = fmt_gpu_line(g.per_gpu[0])
    else:
        out["gpu"] = "\n".join(f"GPU {l.gpu}: {fmt_gpu_line(l)}" for l in g.per_gpu)
    if t is not None:
        for r in t.roles:
            label = ROLE_LABELS[r.role] + (f" ×{r.count}" if r.count > 1 else "")
            cpu = "…" if r.cpu is None else f"{r.cpu:.0f}%"
            mem = fmt_bytes(r.mem) + ("*" if r.approx else "")
            gl = g.per_role.get(r.role) if (g is not None and g.ok) else None
            gpu = "–" if gl is None else f"{gl['sm']:.0f}% · {gl['fb_mib']:.0f} MiB"
            out["rows"].append((label, cpu, mem, gpu))
        cpu = "…" if t.cpu is None else f"{t.cpu:.0f}%"
        gpu_tot = "–"
        if g is not None and g.ok and g.used:
            gpu_tot = (f"{sum(l.sm for l in g.per_gpu):.0f}% · "
                       f"{sum(l.fb_mib for l in g.per_gpu):.0f} MiB")
        out["rows"].append(("Total", cpu, fmt_bytes(t.mem), gpu_tot))
    return out


# --- what each monitor is doing ----------------------------------------------

def preset_name(path) -> str:
    if not path:
        return ""
    p = Path(str(path))
    stem = p.stem
    parent = p.parent.name
    if parent and (stem.lower() == "index" or stem == parent):
        return parent
    return stem


@dataclass(frozen=True)
class MonitorLine:
    connector: str
    kind: str        # "web" | "video" | ""
    name: str
    state: str
    audio: str

    def text(self) -> str:
        what = f"{self.kind} · {self.name}" if self.name else "no wallpaper"
        return f"{self.connector} · {what} · {self.state} · {self.audio}"


def describe_monitor(connector, preset_path, user_mute, volume, runtime,
                     has_plugin, name=None, staging=None) -> MonitorLine:
    rt = runtime or {}
    path = str(preset_path or "")
    ext = Path(path).suffix.lower()
    kind = "web" if ext in (".html", ".htm") else ("video" if path else "")
    status = rt.get("load_status", "")
    if status == "failed":
        reason = str(rt.get("load_error") or "unknown error")
        if len(reason) > 80:
            reason = reason[:79] + "…"
        state = f"failed to load: {reason}"
    elif status == "loading" or (has_plugin and not rt.get("plugin_ready", True)):
        state = "loading"
    elif not has_plugin:
        state = "no wallpaper"
    elif rt.get("paused"):
        state = "paused (covered by windows)"
    else:
        state = "playing"
    if staging and status != "failed":
        state += f" (switching to {staging})"
    covered = bool(rt.get("occluded_mute"))
    if user_mute and covered:
        audio = "muted by you; also covered"
    elif user_mute:
        audio = "muted by you"
    elif covered:
        audio = "muted (covered by a window)"
    else:
        audio = f"audio on, volume {int(volume)}%"
    return MonitorLine(connector=connector, kind=kind, name=name or preset_name(path),
                       state=state, audio=audio)
