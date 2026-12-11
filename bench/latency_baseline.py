"""延迟基线快测：不依赖 pytest，直接量化 process 的稳态与尾延迟。

用途：在机器空闲时运行，确认 p50/p99 余量；高负载机器上墙钟会被等比放大。
用法：python3 bench/latency_baseline.py
"""

import statistics
import sys
import time
import tracemalloc
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from web import pipeline  # noqa: E402


def _batch(n=25000, seed=11):
    import random

    rnd = random.Random(seed)
    return [{"values": [rnd.randrange(48) for _ in range(9)]} for _ in range(n)]


def main(rounds=15):
    batch = _batch()
    medians, worsts, peaks = [], [], []
    for _ in range(rounds):
        runs = []
        tracemalloc.start()
        for _ in range(3):
            t0 = time.perf_counter()
            pipeline.process(batch)
            runs.append((time.perf_counter() - t0) * 1000.0)
        _, peak = tracemalloc.get_traced_memory()
        tracemalloc.stop()
        medians.append(statistics.median(runs))
        worsts.append(max(runs))
        peaks.append(peak / 1048576)

    medians.sort()
    print(f"轮数={rounds}  每轮 3 次 process(25000 条)，tracemalloc 开启")
    print(f"p50 中位={statistics.median(medians):6.1f}ms  p90={medians[int(rounds*0.9)-1]:6.1f}ms  最差={medians[-1]:6.1f}ms  (目标 30)")
    print(f"单轮最差(p99 代理) 最大={max(worsts):6.1f}ms  (目标 80)")
    print(f"峰值内存={max(peaks):5.1f}MB  (目标 128)")

    # 无追踪纯计算基线，用于区分实现耗时与测量钩子/调度开销。
    t0 = time.perf_counter()
    pipeline.process(batch)
    print(f"无 tracemalloc 单次={ (time.perf_counter()-t0)*1000:6.1f}ms")


if __name__ == "__main__":
    main()
