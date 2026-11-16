"""Track the time and sampled resident memory of each query stage.

A per-stage 20ms sampler catches transient RSS spikes. The result is not a
historical peak for the Python process (ru_maxrss), and is only a sampled peak.
"""
from __future__ import annotations
from contextlib import contextmanager
import threading
import time


def _rss_mb():
    try:
        import psutil
        return psutil.Process().memory_info().rss / (1024 * 1024)
    except (ImportError, OSError):
        return None


class StageTimer:
    def _sample(self, ctx):
        value = _rss_mb()
        if value is not None:
            ctx.peak_rss_mb = max(ctx.peak_rss_mb or 0., value)

    @contextmanager
    def stage(self, ctx, name: str):
        start = time.perf_counter()
        stop = threading.Event()
        self._sample(ctx)

        def poll():
            while not stop.wait(.02):
                self._sample(ctx)

        worker = threading.Thread(target=poll, daemon=True)
        worker.start()
        try:
            yield
        finally:
            stop.set()
            worker.join()
            self._sample(ctx)
            ctx.timing_ms[name] = round((time.perf_counter() - start) * 1000, 3)
