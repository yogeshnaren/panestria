# Benchmark runs, 2026-12-24

`main` with all of phase 1 of the [efficiency plan](../../docs/project/EFFICIENCY-PLAN.md), at commit `04401c0`. Its [results of phase 1](../../docs/project/EFFICIENCY-PLAN.md#results-of-phase-1) compare these runs with the [baseline](../perf-2026-12-23/README.md) from the same computer. The dates are in UTC.

- `perf-1.json` and `perf-2.json` come from `make perf`.
- `perf-ask-1.json` and `perf-ask-2.json` come from `make perf-ask`.
- `perf-ask-old-code-1.json` and `perf-ask-old-code-2.json` are the baseline's commit `dbed6f2`, measured again right afterwards. They show that answers did not become faster: the computer was busier during the baseline.
- `items.txt` holds measurements of the single items, with the old and the new code in turn. #290 and #293 show other runs. E9 is only measured together with E10 here, and E26 together with E25.

[The guide](../../docs/testing/BENCHMARK.md) explains every measure. To compare a new run on the same machine:

```bash
make perf PERF="--compare evidence/perf-2026-12-24/perf-1.json"
```
