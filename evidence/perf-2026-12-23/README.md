# Benchmark runs, 2026-12-23

The baseline for the [efficiency plan](../../docs/project/EFFICIENCY-PLAN.md) from phase 1 on. Its [results of phase 0](../../docs/project/EFFICIENCY-PLAN.md#results-of-phase-0) compare these runs with the review.

- `perf-1.json` and `perf-2.json` come from `make perf`.
- `perf-ask-1.json` and `perf-ask-2.json` come from `make perf-ask`.
- `ci-lane-times.txt` holds the times of the CI lanes before and after the faster tests (E36, E38).
- `parallel-kernel-lane.txt` holds the ten runs of the trial with parallel tests (E37), at commit `e938b06`.

Each JSON file names its commit, the machine and the load. [The guide](../../docs/testing/BENCHMARK.md) explains every measure. To compare a new run on the same machine:

```bash
make perf PERF="--compare evidence/perf-2026-12-23/perf-1.json"
```
