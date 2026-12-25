# Benchmark runs, 2026-12-25

The final version of phases 2 to 6 of the [efficiency plan](../../docs/project/EFFICIENCY-PLAN.md), at commit `9b95c682`. Its files are the same as those of `main` after #382. The plan compares these runs with the earlier ones from the same computer. The dates are in UTC.

- `perf-1.json` and `perf-2.json` come from `make perf`.
- `perf-ask-1.json` and `perf-ask-2.json` come from `make perf-ask`.
- `ask-quality.txt` is the result of `make ask-quality`. The answers themselves are in [another folder](../ask-quality-2026-12-24/README.md); all but one are the same.
- `in-turn.txt` has the server and the sandbox of three versions in turn: the ones that had met the targets for the work on each Ask and for a check in a sandbox, and the final one. On that day, the older ones missed these targets too. A browser and other programs were open.
- `dashboard.txt` has the size of the dashboard's files.
- `fifty-builds.txt` has the files that 50 simulated Builds leave, one after the other.
- `planning.txt` has planning proposals with a model of their own and with the one of the running app.
- `health.txt` has the processor time of two commands, before and after.

[The guide](../../docs/testing/BENCHMARK.md) explains every measure of `make perf`.
