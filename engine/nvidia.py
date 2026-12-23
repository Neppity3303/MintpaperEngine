"""nvidia-smi access. Pure parsers plus one runner; no ``gi``.

``run`` is the only place in Mintpaper that spawns a process. Call it from a
worker thread, never from the GTK main loop: spawning from the running app
blocks whatever thread does it.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from dataclasses import dataclass, field


class NvidiaError(Exception):
    """nvidia-smi missing, timed out, or failed; the message is user-facing."""


def find() -> str | None:
    return shutil.which("nvidia-smi")


def run(args, timeout: float, on_proc=None) -> str:
    """Run nvidia-smi with ``args``; return stdout. Kills the child on timeout.

    ``on_proc(proc_or_None)`` is called with the child right after spawn and
    with None once it has exited, so another thread can terminate it.
    """
    exe = find()
    if exe is None:
        raise NvidiaError("nvidia-smi not found")
    env = dict(os.environ, LC_ALL="C")
    try:
        proc = subprocess.Popen([exe, *args], stdin=subprocess.DEVNULL,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                close_fds=True, env=env, text=True)
    except OSError as e:
        raise NvidiaError(f"could not start nvidia-smi: {e.strerror or e}") from None
    if on_proc is not None:
        on_proc(proc)
    try:
        try:
            out, err = proc.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.communicate()
            raise NvidiaError("timed out") from None
    finally:
        if on_proc is not None:
            on_proc(None)
    if proc.returncode != 0:
        msg = (err or out or "").strip().splitlines()
        raise NvidiaError(msg[0][:120] if msg else f"exit status {proc.returncode}")
    return out


# --- pmon -------------------------------------------------------------------

@dataclass(frozen=True)
class PmonRow:
    gpu: int
    pid: int
    type: str
    sm: float | None
    mem: float | None
    enc: float | None
    dec: float | None
    fb_mib: float | None
    command: str


@dataclass(frozen=True)
class PmonResult:
    ok: bool
    rows: tuple = ()
    error: str = ""
    skipped: int = 0


def _num(tok):
    if tok in ("-", "", "[N/A]", "N/A"):
        return None
    try:
        return float(tok)
    except ValueError:
        return None


def parse_pmon(text: str) -> PmonResult:
    """Parse ``nvidia-smi pmon -c 1 -s um`` output (header-driven)."""
    if not text or not text.strip():
        return PmonResult(ok=False, error="no output")
    header = None
    rows = []
    skipped = 0
    for line in text.splitlines():
        s = line.strip()
        if not s:
            continue
        if s.startswith("#"):
            cols = s[1:].split()
            # The names line starts with "gpu"; the units line ("Idx # C/G...")
            # is ignored. A repeated header simply re-sets the columns.
            if cols and cols[0].lower() == "gpu" and "pid" in cols:
                header = [c.lower() for c in cols]
            continue
        if header is None:
            return PmonResult(ok=False, error=s[:120])
        parts = s.split(None, len(header) - 1)
        if len(parts) < len(header) - 1:
            skipped += 1
            continue
        rec = dict(zip(header, parts))
        pid_tok = rec.get("pid", "-")
        if pid_tok == "-":
            continue  # idle GPU line
        try:
            gpu = int(rec.get("gpu", "0"))
            pid = int(pid_tok)
        except ValueError:
            skipped += 1
            continue
        rows.append(PmonRow(gpu=gpu, pid=pid, type=rec.get("type", "-"),
                            sm=_num(rec.get("sm", "-")), mem=_num(rec.get("mem", "-")),
                            enc=_num(rec.get("enc", "-")), dec=_num(rec.get("dec", "-")),
                            fb_mib=_num(rec.get("fb", "-")),
                            command=rec.get("command", "").strip()))
    if header is None:
        return PmonResult(ok=False, error="unrecognized output")
    return PmonResult(ok=True, rows=tuple(rows), skipped=skipped)


# --- query-gpu ---------------------------------------------------------------

@dataclass(frozen=True)
class GpuInfo:
    util: float | None
    used_mib: float | None
    total_mib: float | None
    temp_c: float | None = None


def parse_gpu_query(text: str) -> list:
    """Parse ``--query-gpu=utilization.gpu,memory.used,memory.total,temperature.gpu
    --format=csv,noheader,nounits`` (one line per GPU).

    A missing fourth column (older queries) leaves ``temp_c`` as None."""
    out = []
    for line in (text or "").splitlines():
        if not line.strip():
            continue
        parts = [p.strip() for p in line.split(",")]
        if len(parts) < 3:
            continue
        vals = [_num(p) for p in parts[:4]]
        while len(vals) < 4:
            vals.append(None)
        out.append(GpuInfo(*vals))
    return out


def summarize_gpu_query(infos) -> dict:
    """{'gpu': max util %, 'vram': used/total %, 'gpu_temp': max temp C,
    'vram_used' / 'vram_total': MiB summed} over GPUs with data."""
    utils = [g.util for g in infos if g.util is not None]
    used = sum(g.used_mib for g in infos if g.used_mib is not None and g.total_mib)
    total = sum(g.total_mib for g in infos if g.used_mib is not None and g.total_mib)
    temps = [g.temp_c for g in infos if g.temp_c is not None]
    out = {}
    if utils:
        out["gpu"] = float(max(utils))
    if total:
        out["vram"] = round(100.0 * used / total, 1)
        out["vram_used"] = round(used)
        out["vram_total"] = round(total)
    if temps:
        out["gpu_temp"] = float(max(temps))
    return out
