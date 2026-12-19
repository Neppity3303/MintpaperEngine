"""Worker thread that samples Mintpaper's own resource use. No ``gi``.

Runs only while the editor's status panel is visible. ``deliver(snapshot)``
is injected and called from the worker thread; the panel passes a function
that hops to the GTK main loop with GLib.idle_add(priority=PRIORITY_DEFAULT).
"""

from __future__ import annotations

import os
import threading

from engine import nvidia
from engine.usage import ProcSample, Snapshot, aggregate, attribute_gpu, role_of


class TreeCollector:
    """Samples os.getpid() and its descendants with psutil.

    Process objects are cached by (pid, create_time) because cpu_percent()
    keeps its baseline on the instance.
    """

    def __init__(self, main_pid=None):
        import psutil
        self._ps = psutil
        self.main_pid = main_pid or os.getpid()
        self._cache = {}
        self.ncpu = psutil.cpu_count() or os.cpu_count() or 1

    def _procs(self, exclude):
        ps = self._ps
        main = ps.Process(self.main_pid)
        found = [main] + main.children(recursive=True)
        live = {}
        for p in found:
            if p.pid in exclude:
                continue
            try:
                if p.name().startswith("nvidia-smi"):
                    continue      # our own short-lived probes (sampler, gpu_stats)
            except (ps.NoSuchProcess, ps.AccessDenied, ps.ZombieProcess):
                continue
            try:
                key = (p.pid, p.create_time())
            except (ps.NoSuchProcess, ps.AccessDenied, ps.ZombieProcess):
                continue
            live[key] = self._cache.get(key, p)
        self._cache = live
        return list(live.values())

    def prime(self, exclude=()):
        for p in self._procs(set(exclude)):
            try:
                p.cpu_percent(None)
            except Exception:
                pass

    def collect(self, exclude=()):
        ps = self._ps
        out = []
        for p in self._procs(set(exclude)):
            try:
                with p.oneshot():
                    name = p.name()
                    cpu = p.cpu_percent(None)
                    threads = p.num_threads()
                    try:
                        m = p.memory_full_info()
                        pss = getattr(m, "pss", None)
                        uss, rss = getattr(m, "uss", None), m.rss
                    except (ps.AccessDenied, OSError):
                        pss = uss = None
                        rss = p.memory_info().rss
            except (ps.NoSuchProcess, ps.AccessDenied, ps.ZombieProcess):
                continue
            out.append(ProcSample(pid=p.pid, name=name, cpu=cpu, pss=pss,
                                  uss=uss, rss=rss, threads=threads))
        return out


def run_pmon(on_proc=None):
    return nvidia.parse_pmon(nvidia.run(["pmon", "-c", "1", "-s", "um"],
                                        timeout=3.0, on_proc=on_proc))


class UsageSampler:
    PRIME_S = 1.0

    def __init__(self, deliver, collector=None, pmon=None, interval_s=2.0,
                 gpu_every=2, log=None):
        self._deliver = deliver
        self._collector = collector
        self._pmon = pmon or run_pmon
        self.interval_s = interval_s
        self.gpu_every = max(1, int(gpu_every))
        self._log = log
        self._gen = 0
        self._stop_evt = None
        self._lock = threading.Lock()
        self._child = None

    @property
    def generation(self):
        return self._gen

    def running(self):
        return self._stop_evt is not None

    def start(self):
        if self._stop_evt is not None:
            return
        self._gen += 1
        self._stop_evt = threading.Event()
        if self._log:
            self._log(f"USAGE start gen={self._gen}")
        threading.Thread(target=self._worker, args=(self._gen, self._stop_evt),
                         name="mp-usage", daemon=True).start()

    def stop(self):
        if self._stop_evt is None:
            return
        self._stop_evt.set()
        self._stop_evt = None
        self._gen += 1
        with self._lock:
            child = self._child
        if child is not None:
            try:
                child.terminate()
            except Exception:
                pass
        if self._log:
            self._log("USAGE stop")

    def _set_child(self, gen, proc):
        # Per generation: a finishing worker from before a hide/show must not
        # clear the current worker's child.
        with self._lock:
            if gen == self._gen:
                self._child = proc

    def _child_pids(self):
        with self._lock:
            c = self._child
        return {c.pid} if c is not None else set()

    def _worker(self, gen, stop_evt):
        try:
            col = self._collector or TreeCollector()
        except Exception as e:
            self._emit(gen, stop_evt, Snapshot(None, None, f"psutil: {e}"))
            return
        try:
            col.prime(self._child_pids())
        except Exception:
            pass
        if stop_evt.wait(self.PRIME_S):
            return
        tick = 0
        gpu = None
        while True:
            try:
                samples = col.collect(self._child_pids())
                totals = aggregate(samples, col.main_pid, col.ncpu)
                if tick % self.gpu_every == 0:
                    roles = {s.pid: role_of(s.name, s.pid, col.main_pid) for s in samples}
                    if stop_evt.is_set():
                        return
                    try:
                        gpu = attribute_gpu(self._pmon(
                            on_proc=lambda p, g=gen: self._set_child(g, p)), roles)
                    except Exception as e:
                        gpu = attribute_gpu(nvidia.PmonResult(ok=False, error=str(e)), {})
                snap = Snapshot(totals, gpu)
            except Exception as e:
                snap = Snapshot(None, gpu, f"{e.__class__.__name__}: {e}")
            if not self._emit(gen, stop_evt, snap):
                return
            tick += 1
            if stop_evt.wait(self.interval_s):
                return

    def _emit(self, gen, stop_evt, snap):
        if stop_evt.is_set() or gen != self._gen:
            return False
        self._deliver(gen, snap)
        return True
