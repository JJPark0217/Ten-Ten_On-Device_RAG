"""Track stage time and the highest measured process memory use."""
from __future__ import annotations

from contextlib import contextmanager
import sys
import time


def _peak_rss_mb():
    samples = []
    try:
        import psutil
        mem = psutil.Process().memory_info()
        samples.append(mem.rss / (1024 * 1024))
        # Windows exposes peak working set in some psutil builds.
        if getattr(mem, "peak_wset", None) is not None:
            samples.append(mem.peak_wset / (1024 * 1024))
    except (ImportError, OSError):
        pass
    try:
        import resource
        peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        # macOS reports bytes; Linux reports KiB.
        samples.append(peak / (1024 * 1024 if sys.platform == "darwin" else 1024))
    except (ImportError, OSError, ValueError):
        pass
    return max(samples) if samples else None


class StageTimer:
    @contextmanager
    def stage(self, ctx, name: str):
        start = time.perf_counter()
        try:
            yield
        finally:
            ctx.timing_ms[name] = round((time.perf_counter() - start) * 1000, 3)
            peak = _peak_rss_mb()
            if peak is not None:
                ctx.peak_rss_mb = max(ctx.peak_rss_mb or 0.0, peak)
