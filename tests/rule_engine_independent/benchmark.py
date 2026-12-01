"""Run with PYTHONPATH=backend:. python3 tests/rule_engine_independent/benchmark.py."""

from concurrent.futures import ThreadPoolExecutor
from math import ceil
from statistics import mean, median
from time import perf_counter_ns
import tracemalloc

from app.services.rules.engine import RuleEngine
from conftest import make_context


def main():
    print("checkpoints,mean_ms,median_ms,p95_ms,max_ms,peak_kib,retained_kib_20_runs,parallel_wall_ms_20_runs")
    engine = RuleEngine()
    for count in (1, 10, 50, 100, 250, 500, 1000):
        context = make_context(engine, count)
        assert engine.evaluate_context(context).verdict == "ACCEPT"
        times = []
        for _ in range(40):
            start = perf_counter_ns()
            result = engine.evaluate_context(context)
            times.append((perf_counter_ns() - start) / 1e6)
            assert result.verdict == "ACCEPT"
        tracemalloc.start()
        for _ in range(20):
            assert engine.evaluate_context(context).verdict == "ACCEPT"
        retained, peak = tracemalloc.get_traced_memory()
        tracemalloc.stop()
        with ThreadPoolExecutor(max_workers=4) as pool:
            start = perf_counter_ns()
            results = list(pool.map(engine.evaluate_context, [context] * 20))
            parallel = (perf_counter_ns() - start) / 1e6
        assert all(r.verdict == "ACCEPT" for r in results)
        p95 = sorted(times)[ceil(len(times) * .95) - 1]
        print(f"{count},{mean(times):.3f},{median(times):.3f},{p95:.3f},{max(times):.3f},"
              f"{peak / 1024:.1f},{retained / 1024:.1f},{parallel:.3f}")


if __name__ == "__main__":
    main()
