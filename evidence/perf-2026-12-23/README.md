# Benchmark runs, 2026-12-23

The baseline for the [efficiency plan](../../docs/project/EFFICIENCY-PLAN.md) from phase 1 on. Its [results of phase 0](../../docs/project/EFFICIENCY-PLAN.md#results-of-phase-0) compare these runs with the review.

- `perf-1.json` and `perf-2.json` come from `make perf`.
- `perf-ask-1.json` and `perf-ask-2.json` come from `make perf-ask`.
- `ci-lane-times.txt` holds the times of the CI lanes before and after the faster tests (E36, E38), for every complete run between 09:00 and 21:02 UTC.
- `parallel-kernel-lane.txt` holds the trial with parallel tests (E37).
- `quiet-laptop-1.json` and `quiet-laptop-2.json` show why `make perf` keeps some processor threads busy. Do not use them as a baseline.
- `other-measurements.txt` holds the numbers that the results name and that are in no other file here.

Each JSON file names its commit, the machine and the load. [The guide](../../docs/testing/BENCHMARK.md) explains every measure. To compare a new run on the same machine:

```bash
make perf PERF="--compare evidence/perf-2026-12-23/perf-1.json"
```
