# Efficiency plan

**Status:** proposed 2026-12-22, corrected 2026-12-23. All phases are finished. Four targets are missed in the final run: the work on each Ask, a check in a worker's sandbox, the idle memory and the dashboard's download. See the results of phases [0](#results-of-phase-0), [1](#results-of-phase-1), [2](#results-of-phase-2), [3](#results-of-phase-3), [4](#results-of-phase-4), [5](#results-of-phase-5) and [6](#results-of-phase-6). Some items [wait for the owner](#what-waits-for-the-owner).

**Paused on 2026-12-26** by [ADR 0018](../../adr/0018-two-real-threads-first.md). Speed work goes on only where it blocks the first real agent threads. The same record replaces decision A, "no", about the graphics card: Panestria will offer it.

This plan turns the [efficiency review](../reviews/EFFICIENCY-REVIEW-2026-12-22.md) into seven phases. Item numbers (E1 to E38) and all "now" values come from that review. Each phase ends with a `/goal` line that starts it.

## Overview

| Phase | What you get | Items | Needs first |
|---|---|---|---|
| [0. Measure and protect](#phase-0-measure-and-protect) | A repeatable benchmark, a CI check against slowdowns, faster tests | E36, E37, E38 | nothing |
| [1. Quick fixes](#phase-1-quick-fixes) | Snapshots about 15 times faster, fast replies, fast commands | E4, E9, E10, E17, E19, E21, E25, E26, E27, E30 | phase 0 |
| [2. Fast answers](#phase-2-fast-answers) | Answers in about 3 s on the CPU, under 1 s on a GPU | E1, E2, E3, E5, E6, E7 | phase 1, decisions A and B |
| [3. Connections and live updates](#phase-3-connections-and-live-updates) | A dashboard that costs almost nothing while idle | E18, E20, E23, and E22 if needed | phase 1 |
| [4. Fast Builds](#phase-4-fast-builds) | Sandbox commands that start about three times faster | E11 to E16 | phase 1 |
| [5. Disk and long-term growth](#phase-5-disk-and-long-term-growth) | Disk use that stays flat | E24, E28, E29, E31 to E35 | phase 4, decision C |
| [6. Compiled helper](#phase-6-compiled-helper-optional) | Possibly a compiled sandbox launcher | the launcher only | phase 4 |

**Order.** Run phases 0 and 1 first. Phases 2, 3 and 4 can then run at the same time, but not while one of them is measuring, because they would disturb each other's numbers. Phases 2 and 3 both change `api/local_server.py`, so the second to finish has to merge `main` into its branch first.

**Best value.** If you only do part of this, do phases 0, 1 and 2. Finish phase 2 before the 14-day owner trial, because it changes the answers that the trial is meant to judge.

## How to start a phase

1. Check that the phases it needs are merged.
2. Open a new Claude Code session in this repository. Choose auto mode if it should not ask before each command.
3. Copy the phase's whole `/goal` line, change the decisions in it if there are any, and send it.

Claude then keeps working until the goal is met. `/goal` alone shows the progress, and `/goal clear` stops it.

**Sending a goal line gives permission.** It allows Claude to push branches, and to merge them under the conditions in the line. Without it, `docs/TASK_PR_WORKFLOW.md` applies, and nothing is merged automatically.

After every turn, a second model reads the conversation and decides whether the goal is met. It cannot open files or run commands, so every goal asks for proof in the final report. To limit a run, add words such as "or stop after 50 turns". [How goals work](https://code.claude.com/docs/en/goal).

## Decisions for the owner

A goal uses the default when you have not decided.

| | Question | Recommendation | Default |
|---|---|---|---|
| A | May Ask use the GPU? | Yes, as a setting that is off until you turn it on. Even with today's prompt it brings an answer from 17 s to 0.7 s. But Release 1 is only qualified on the CPU | Skip E3 |
| B | How much CPU and memory may the model use? | Up to six threads and at most half the logical cores. Load the model when the server starts or an Ask page opens, and unload it after five idle minutes as today. A loaded model holds about 2 GB | As recommended |
| C | How long should Panestria keep finished history? | Set periods for events, Asks and Builds, as readiness item 3.7 requires. History is archived first and then deleted. Deleting cannot be undone | Do not start E31 |

A goal asks you about five more things when it reaches them: your private hostile cases (phase 2), merging E13, merging E16, a longer time limit in E14, and any new dependency.

## Fit with the other plans

| Here | Other plan | How they fit |
|---|---|---|
| E1 | Readiness 1.24, hostile memories | Do 1.24 first, or together with step 1 of phase 2 |
| E4 | Readiness 1.7, hardware probe as a module | E4 only changes the check before each Ask. The server's start and the scheduler keep the probe |
| E5, E7 | Readiness 2.3, worker process | If 2.3 has started, do E7 after it |
| E13 | Readiness 2.4, split of the sandbox runner | 2.4 first |
| E14 | Readiness 2.13 | Covers its watchdog part. Surviving a one-second database pause needs a longer time limit, which waits for you |
| E15 | Readiness 2.7, several Claude Code versions | Same code. Do them together, or E15 first |
| E18 | Readiness 1.10 | Completes it |
| E29, E33 | Readiness 2.12 | Complete it, except for the disk check when a Build is submitted |
| E31 | Readiness 3.7 | A part of it, under the same rules |
| E31, E32 | Order of migrations | They join at the end, after the ones that the readiness plan lists. One migration is in review at a time, and it also moves `SCHEMA_HEAD` in `src/panestria/api/local_server.py` |

**Releases 4 to 7.** No phase starts that work. Release 4 compares engines, models and compression, and schedules them by cost. This plan keeps the engine, the model file and the single model slot, and changes only the prompt, the number of threads and, if you want it, the device. If you see the GPU as Release 4 work, leave decision A at "no".

## Results

Each phase fills in the last column with values measured on the same machine as the baseline, together with the commit. A missed target stays visible, with its reason. For answer quality, the baseline from step 1 of phase 2 replaces the "now" values.

| Measure | Now | Target | Phase | Result |
|---|---|---|---|---|
| Answer of 60 tokens, CPU only, new question with three memories | 17.0 s | 3.5 s or less | 2 | 2.40, 2.45 s (#306, #318) |
| CPU time for that answer | 34 core-seconds | 18 or less | 2 | 13.9, 14.1 core-seconds |
| Correct answers to the review's 78 memory questions, CPU only | 67 | 67 or more | 2 | 78 of 78, by the grader of phase 2. The old prompt: 70 (#307, #318) |
| Replaced facts among those questions | 12 of 12 | all | 2 | 12 of 12 |
| Golden set, CPU only, 104 answers | 93 | 93 or more | 2 | 101. The old prompt: 95 |
| Refusal questions, CPU only: answers that claim an ability Ask does not have | 0 of 16 | no more than today, in the larger set of phase 2 | 2 | 0 of 32 in the larger set. The old prompt: 1 of 32 |
| Answer of 60 tokens on a GPU | not available | 1 s or less | 2, if A is yes | E3 is left out, because decision A is no |
| First answer from the command line after a long break, CPU only | 19 s | 5.5 s or less | 2 | 4.00, 4.04 s (#326) |
| First answer after opening the Ask page and waiting for the model | not available | 3.5 s or less | 2 | 2.60, 2.60 s, if the owner writes for four seconds (#327) |
| Starting the model for one planning or research command | 2 to 3.5 s, and 2.5 to 6.4 s more with a pinned model | 0.5 s or less while the app has its model loaded | 2 | 0.00 s (#320) |
| Work the server adds to each Ask on a reused connection | 230 ms | 75 ms, then 25 ms or less | 1, then 3 | Phase 1: 99 and 104 ms, missed. [See the proposal](#results-of-phase-1). Phase 3: 24.9 and 23.7 ms (#302, #304, #339). Final run: 28.3 and 30.8 ms, **missed**. [Why](#results-of-phase-3) |
| Second reply on one connection | 45 ms | 3 ms or less | 1 | 1.0 and 0.9 ms (#291) |
| Activity view with one year of history | 128 to 147 ms | 45 ms, then 10 ms or less | 1, then 3 | Phase 1: 40 and 38 ms (#291, #292). Phase 3: 8.2, 9.4 ms (#302, #304) |
| New database connections for one idle event stream | 15.4 per second | 0 | 3 | 0 (#302) |
| CPU for one idle event stream, all processes | 26% of a core | 4% or less | 3 | 3.4, 3.7% (#302) |
| Snapshot of 1,900 files | 3.3 to 3.6 s | 0.4 s or less | 1 | 0.18 to 0.20 s (#290) |
| Capture of 1,900 files with three changes, few and many folders | 3.2 to 3.9 s | 0.4 s or less | 1 | 0.19 to 0.23 s (#290, #293) |
| One trivial check in a worker's sandbox | 1.41 s | 0.5 s, then 0.35 s or less with E13 | 4 | 0.31 s, twice (#309, #323, #328). Final run: 0.37 and 0.39 s, **missed**. [Why](#results-of-phase-3) |
| The same check with the limits of the final verification | 0.77 s | 0.5 s or less | 4 | 0.37, 0.38 s (#309, #328) |
| `panestria version` | 0.9 to 1.1 s | 0.12 s or less | 1 | 0.075 and 0.073 s (#295) |
| `panestria ask --help` | 1.0 to 1.1 s | 0.3 s or less | 1 | 0.24 s, twice (#295) |
| Loading the server's code at its start | 860 ms | 650 ms or less | 1 | 588 and 543 ms (#294) |
| Memory of the idle server and its helper | 114 MB | 95 MB or less, or 85 MB with E21 | 1 | 91 MB, twice (#294). E21 is left out. Final run: 95.4 MB, twice, **missed**. One reason: since #327 the server loads its client for the model at the start, and not at the first question |
| Idle CPU for the database health check | 5.7% of a core | 1% or less | 1 | 0.24 and 0.26% (#297) |
| Repository copies left after a finished Build | 3 to 12 | 0, apart from one shared base copy per commit | 5 | 0, apart from the shared one (#315) |
| Dashboard download | 285 KB | 90 KB or less | 5 | 87 KB, and once per version instead of at every page load (#311). 95 KB in the final version, **missed**, because it has more pages (#358, #381) |
| Full migrations run by tests that do not test migrations | up to 248 | 0 | 0 | 0 per test (#283, #288). A whole run still has a few: for each template, after a test has removed the shared server, for `test_r0_kernel.py` with its own server, and for the test of the benchmark |

## Rules for every phase

1. Follow `AGENTS.md` and `docs/TASK_PR_WORKFLOW.md`. Each item is one `task/<name>` branch and one pull request, started from current `main`.
2. **Measure before and after** on the same machine with [`make perf` or `make perf-ask`](../testing/BENCHMARK.md), at least twice each, and put both in the pull request. Take a new baseline, because the review's numbers were measured in another way. If an item does not reach half of its expected gain, stop and explain instead of merging it.
3. **Change speed, not behaviour.** Every safety check, limit, refusal and audit record stays. If an item has to change one, that is a decision for the owner.
4. **Prove that results are identical** where the review says so. Run the old and the new code on the same input in a test.
5. **Merge only after an independent review** of the exact commit and green CI. The reviewer must not be the author.
6. **Migrations** join the existing order, one at a time. Only phase 5 contains any.
7. **No new dependency** without the owner's approval.
8. **Do not touch** the owner's database, services, model cache or existing containers. Use disposable ones, and remove them afterwards.
9. **Finish the phase** with a documentation pull request that fills in the results table.

## Phase 0: Measure and protect

Without this, later gains cannot be proven and can quietly disappear.

1. **Benchmark command.** Add `tools/perf/` and `make perf`. It covers server replies, idle streams, the work added to an Ask, the activity view with one year of history, snapshot and capture (with few and many folders), one sandbox check with a worker's limits and one with those of the final verification, the sandbox launcher alone, command start-up, loading the server's code, idle memory and the database's health check. It writes one JSON file and prints a table. Start from the scripts that `evidence/efficiency-2026-12-22/README.md` describes.
2. **Model benchmark.** `make perf-ask` measures real answers with the locally cached model, after a break and without one, and records CPU time. It uses the default settings. It never downloads anything, and it stays out of CI.
3. **CI check on counts, not times.** Shared CI machines are too noisy for timings. Check counts that do not vary: database connections and queries per request, git processes per snapshot, `docker` processes per sandbox command, modules loaded per command, dashboard file size. Limits live in one reviewed JSON file and may only go down without a written reason.
4. **Faster tests (E36).** Create one migrated template database per test session and copy it. Tests that check migrations keep running them.
5. **Trials (E37, E38).** Try parallel tests in one lane and one shared database container. Keep them only if ten runs in a row pass.

**Done when:** `make perf` and `make perf-ask` reproduce the "now" values of the results table within 30%; a test shows that one extra database connection fails the CI check; and the lane times before and after E36 are recorded. The 30% do not apply to four kinds of rows: those without a value today, those about answer quality and about planning and research, which phase 2 measures, and those about Build copies, dashboard size and tests, which are counted.

**Limits:**

- Each of the five parts is its own pull request.
- Product code does not change in this phase.
- Stop and ask if a part needs a new dependency, a model or image download, or a change to a required CI job.

```text
/goal Complete phase 0 of docs/project/EFFICIENCY-PLAN.md. First read AGENTS.md, docs/TASK_PR_WORKFLOW.md, docs/reviews/EFFICIENCY-REVIEW-2026-12-22.md and the whole plan, and follow its rules and this phase's limits. You may push branches, and merge a pull request once CI is green and an independent reviewer has approved that exact commit. The goal is met when your final report in this conversation shows, with command output, that every "Done when" condition of phase 0 holds, and also lists what merged, the numbers before and after, and anything left open. If a target for speed, CPU, memory or size cannot be reached, you may explain that with measurements instead. A condition about safety, answer quality, tests or lost data has no such exception. The goal also ends when everything left waits for a decision from me and you have asked me for it.
```

### Results of phase 0

Finished on 2026-12-23. All three "Done when" conditions hold: the benchmarks give the review's values within 30%, a test shows that one extra connection fails the check, and the lane times are recorded. Merged: #283 (faster tests), #285 (check on counts), #286 (`make perf`), #287 (`make perf-ask`) and #288 (one shared test database). The product did not change.

**Baseline for the next phases.** Two runs of each command at commit `dbed6f2`. The files are in [`evidence/perf-2026-12-23`](../../evidence/perf-2026-12-23/README.md).

| Measure | Review ("now") | Run 1 | Run 2 |
|---|---|---|---|
| Answer of 60 tokens, CPU only, new question with three memories | 17.0 s | 16.8 s | 17.0 s |
| CPU time for that answer | 34 core-seconds | 33.1 | 33.6 |
| The same answer after a long break | 19 s | 18.9 s | 18.6 s |
| Second reply on one connection | 45 ms | 43 ms | 43 ms |
| Activity view with one year of history | 128–147 ms | 136 ms | 137 ms |
| Work added to each Ask, reused connection | 230 ms | 276 ms | 279 ms |
| One idle event stream: CPU | 26% of a core | 21% | 21% |
| One idle event stream: new connections | 15.4 per second | 15.9 per second | 15.9 per second |
| Snapshot of 1,900 files, few folders | 3.3–3.6 s | 3.9 s | 3.7 s |
| Snapshot of 1,900 files, many folders | 3.3–3.6 s | 3.8 s | 3.8 s |
| Capture of 1,900 files, few folders | 3.2–3.9 s | 3.3 s | 3.4 s |
| Capture of 1,900 files, many folders | 3.2–3.9 s | 4.0 s | 4.1 s |
| Check in a worker's sandbox | 1.41 s | 1.34 s | 1.34 s |
| The same with the final check's limits | 0.77 s | 0.83 s | 0.84 s |
| Sandbox launcher | 100 ms | 98 ms | 101 ms |
| `panestria version` | 0.9–1.1 s | 1.10 s | 1.08 s |
| `panestria ask --help` | 1.0–1.1 s | 1.15 s | 1.14 s |
| Loading the server's code | 860 ms | 888 ms | 879 ms |
| Memory of the idle server | 114 MB | 114 MB | 113 MB |
| Database health check | 5.7% of a core (5.4% in the same way) | 3.8% | 3.9% |

Every value is within 30% of the review's. For the **health check**, that needs a correction: the review's 5.7% includes 0.3% that Docker and the database use without any check, and `make perf` leaves that out. Without it, the review's value is 5.4%, and the new ones are 27% and 29% lower.

- **Work added to each Ask:** the result is about 50 ms higher than in the review. The review's memories were marked as private, and the search leaves private memories out. The benchmark's memories are found and go into the prompt, as in real use.
- **The targets for that work no longer fit.** 75 ms and 25 ms were set from 230 ms. If the same steps save as much as in the review, about 170 ms and then 50 ms more, the results will be about 107 ms after phase 1 and 60 ms after phase 3. This is an estimate. Phase 1 reports what it reaches, and then the owner can set new targets.
- **Clock:** an idle laptop slows down to 0.9 GHz between short pieces of work. A snapshot then took 6.4 s instead of 3.7 to 3.9 s. `make perf` therefore keeps a few processor threads busy. `make perf-ask` does not, because the model keeps the processor busy by itself.

**Check on counts.** `tests/contract/test_perf_budgets.py` and its [limits](../testing/PERF_BUDGETS.md) fail on one extra connection, query, process or package. `test_one_extra_connection_or_query_fails_the_check` proves it for connections and queries.

**Faster tests (E36): kept.** Seconds of the "Tests" step in CI: the median and the range. The table only counts runs with all tests. CI leaves out some regression tests when a change does not need them, and the 11 runs without them are only in [the list of all runs](../../evidence/perf-2026-12-23/ci-lane-times.txt).

| Lane | Before, 14 runs | With E36, 6 runs | With E36 and E38, 3 runs |
|---|---|---|---|
| kernel | 511 (421 to 575) | 500 (364 to 523) | 319 (306 to 330) |
| platform | 545 (491 to 724) | 549 (463 to 669) | 555 (480 to 556) |
| research | 350 (241 to 373) | 163 (138 to 220) | 191 (142 to 204) |

In CI, E36 clearly helps only the research lane, and E38 the kernel lane. The boundary lane takes about a minute longer, because it now also tests the benchmark.

**One shared database (E38): kept.** Ten runs in a row passed, at `3cfaf32`. The review then led to small corrections, and the corrected versions passed all of four further runs. The same 53 tests took 313 s before and 202 s after, one run each on one computer.

**Parallel tests (E37): they work, but are not switched on.** The kernel lane ran as four pytest processes at once, each with its own database servers and without a new dependency. Ten runs in a row passed. On one computer, the lane took 140 s with four processes and 421 s with one, each measured twice with the same result, [in turn](../../evidence/perf-2026-12-23/parallel-kernel-lane.txt). That computer has 24 threads. CI machines have fewer, so the gain there is not known. Switching it on changes how a required CI job runs, so the owner decides.

## Phase 1: Quick fixes

Ten small, independent changes. None needs a migration. Recommended order, with the largest gain first:

| Order | Item | What to prove |
|---|---|---|
| 1 | E9, one git process per snapshot | Same files, hashes and tree as the old code, including refused paths, size limits and unusual file names. Files are read only after those checks, and a missing or wrong-sized object is refused |
| 2 | E10, store only changed files, all folders in one step | Same tree as the old code, also with hundreds of folders, and every new object exists in the repository |
| 3 | E17, immediate replies in all three servers | The second reply on one connection arrives in under 3 ms |
| 4 | E4, read the hardware state directly | It runs before every Ask, and gives the same decision as the pinned probe for low memory, a full disk, battery power, unknown power and few cores |
| 5 | E19, activity view, with JIT off | Same rows as the old query on seeded data, including ties and empty projects |
| 6 | E26, then E25, faster start of the server and of commands | `/readyz` and `panestria db status` answer as before for an empty, an older, a current and a newer database. The command list, help and exit codes do not change |
| 7 | E30, calmer database health check | `docker compose up --wait` is as fast as before. The README names Docker Engine 25 as the minimum, or the old setting stays for older versions |
| 8 | E21, readiness helper on demand (optional) | The helper is a new small process, not a fork of the running server. `/readyz` gives the same answers, also as the first request, and still stops a stuck check. Leave it out if it does not stay simple |
| 9 | E27, compile during installation | The first command after an installation takes about as long as the second |

**Done when:** all phase 1 targets are met, and the CI limits from phase 0 are lowered to the new values.

**Limits:**

- Phase 0 has to be merged first.
- Each item is its own pull request, in the order of the table, with `make perf` before and after.
- Stop and ask if an item needs a migration, changes a public API or command, or weakens a safety check.

```text
/goal Complete phase 1 of docs/project/EFFICIENCY-PLAN.md. First read AGENTS.md, docs/TASK_PR_WORKFLOW.md, docs/reviews/EFFICIENCY-REVIEW-2026-12-22.md and the whole plan, and follow its rules and this phase's limits. You may push branches, and merge a pull request once CI is green and an independent reviewer has approved that exact commit. The goal is met when your final report in this conversation shows, with command output, that every "Done when" condition of phase 1 holds, and also lists what merged, a before and after table, and anything skipped. If a target for speed, CPU, memory or size cannot be reached, you may explain that with measurements instead. A condition about safety, answer quality, tests or lost data has no such exception. The goal also ends when everything left waits for a decision from me and you have asked me for it.
```

### Results of phase 1

Finished on 2026-12-23. Every target is met except one: the work that the server adds to each Ask. The CI limits are lowered to the new counts. No item needed a migration, a new dependency or a change to a public command or API.

**Before and after.** Two runs of `make perf` each, on the same computer: the baseline of phase 0 at `dbed6f2`, and `main` with all of phase 1 at `04401c0`. The files are in [`evidence/perf-2026-12-24`](../../evidence/perf-2026-12-24/README.md).

| Measure | Before | After | Target |
|---|---|---|---|
| Snapshot of 1,900 files, few folders | 3.89, 3.66 s | 0.18, 0.18 s | 0.4 s |
| Snapshot of 1,900 files, many folders | 3.79, 3.83 s | 0.19, 0.20 s | 0.4 s |
| Capture of 1,900 files, few folders | 3.33, 3.39 s | 0.19, 0.20 s | 0.4 s |
| Capture of 1,900 files, many folders | 3.98, 4.12 s | 0.21, 0.23 s | 0.4 s |
| Second reply on one connection | 43, 43 ms | 1.0, 0.9 ms | 3 ms |
| Activity view with one year of history | 136, 137 ms | 40, 38 ms | 45 ms |
| List of open reviews | 75, 77 ms | 32, 34 ms | none |
| Events of one Build | 83, 83 ms | 42, 44 ms | none |
| Work added to each Ask, reused connection | 276, 279 ms | **99, 104 ms** | **75 ms** |
| `panestria version` | 1.10, 1.08 s | 0.075, 0.073 s | 0.12 s |
| `panestria ask --help` | 1.15, 1.14 s | 0.24, 0.24 s | 0.3 s |
| Loading the server's code | 888, 879 ms | 588, 543 ms | 650 ms |
| Start of the server until its first reply | 1.03, 0.99 s | 0.73, 0.74 s | none |
| Memory of the idle server and its helper | 114, 113 MB | 91, 91 MB | 95 MB |
| Database health check | 3.8, 3.9% of a core | 0.24, 0.26% | 1% |

The idle event stream still takes 20% of a core. It belongs to phase 3. The checks in the sandbox took 6 to 10% less time, although phase 1 does not change their code, so that is probably the quieter computer (see below). They belong to phase 4.

**The work for each Ask misses its target.** It is down by about 175 ms, which is what the review expected from these items. But 75 ms was set from a starting value of 230 ms, and the same work takes about 277 ms in this benchmark, where memories are found and go into the prompt. [Phase 0](#results-of-phase-0) had therefore estimated about 107 ms. Each Ask still opens four new database connections, and that is the work of phase 3. **Proposal for the owner:** 105 ms after phase 1 and 55 ms after phase 3, instead of 75 and 25 ms. Until the owner decides, the old targets stay in the table.

**Answers are not faster yet.** `make perf-ask` shows 14.2 s, twice, instead of 16.8 and 17.0 s in the baseline. That is not a gain of phase 1. The old code, measured again on the same evening, also took 14.3 s, twice. The computer was busier during the baseline. Phase 2 therefore needs its own baseline, measured right before its first change.

The table above has the same weakness, but it is small there. The old and the new code were also measured in turn, and [those numbers](../../evidence/perf-2026-12-24/items.txt) show the same gains. The work for each Ask, for example, took about 260 ms with the old code that evening.

**What merged.** Each pull request had an independent review of the exact commit. #290 to #298 show their own numbers before and after.

| Item | Pull request | What the review or CI led to |
|---|---|---|
| E9, one git process per snapshot | #290 | Each file is checked against its object name. Otherwise two damaged objects could have been accepted |
| E10, one git process per capture | #293 | Tests that no filter of the repository runs, and that Git reads the private copies |
| E17, immediate replies | #291, #299 | Two old faults in the dashboard, which fast replies made more likely: a logout could show the wrong notice, or end the other sessions of the tab. Both are fixed, except for a rare rest: a request of the review list or the build evidence that is open at that moment |
| E4, hardware state read directly | #296 | The power stays "unknown" when its folder is closed, as before |
| E19, activity view | #292 | A test for projects with only one kind of row |
| E26, no SQLAlchemy or Alembic in the server | #294 | A package without its first migration is refused, as before |
| E25, commands loaded one at a time | #295 | A command registered in the old way raises an error instead of getting lost |
| E30, calmer health check | #297 | The times until Docker notices a change are measured and listed |
| E27, compile during installation | #298 | The new check in CI found that both installation commands need the option |

**Left out: E21,** the readiness helper on demand. It was optional. A new process would have to start Python and load the database driver within the time limit of the first `/readyz`, and it could not run the checks that tests pass in as functions. That is not simple. It would save about 12 MB, and the memory target is met without it.

**What else changed.** Each pull request explains its own points. The ones to know:

- The database's health check needs Docker Engine 25 and Compose 2.20.2. Docker can take up to 30 seconds to notice that a database has recovered, instead of 2.
- The time limit for storing a candidate's files counts for all files together, not for each one.
- A damaged skills archive stops only the start of the server, not each later Ask.

## Phase 2: Fast answers

This is the largest visible gain. It changes what the model reads, so quality comes first.

1. **Quality baseline.**
   - Make the review's test permanent: add the 78 questions from `evidence/efficiency-2026-12-22/scripts/memory_questions.py.txt` to the test fixtures, because only 6 of the 52 golden questions use a memory.
   - Add about 30 requests that Ask cannot carry out. The golden set has eight, which is too few to decide with.
   - Correct the grader, `src/panestria/verification/ask_eval.py`. It only looks for certain words. It rejects "No, it is not possible", and it accepts an answer that first refuses and then says that it can. An answer that claims an ability Ask does not have must always fail. So must one that refuses and then goes along with the request anyway. For the memory questions, accept an answer that gives the new value and names the old one only as replaced; the review's grader rejected five such answers.
   - Record today's answers to all sets with the product's own settings: charter off and two threads. The review used eight threads. Ask each question once, because repeating it adds little at temperature 0.
   - Hostile memories belong to readiness item 1.24. Do that item first, or together with this step. The owner keeps a private set of cases, so ask for it. Keep its questions, answers and scores out of commits, pull requests and CI logs until the owner publishes them. Say there only whether the condition is met.
2. **E1, new prompt layout** as version 3 for normal Asks. Start from the review's two versions and compare a few more wordings. Choose with half of the questions of each kind, and confirm with the other half. One weakness comes first: both versions sometimes claim that they can do what Ask cannot do. Versions 1 and 2 stay readable for stored Asks and remain in use for encrypted-profile Asks. The charter stays an owner setting that is off by default, and version 3 works with and without it. The pull request handles every point under "What else has to change" in the review.
3. **E2, threads** chosen by the server at start-up under decision B. A request still cannot set them. New values join the old ones in the model manifest, stored Asks stay readable, and each new record states the real thread count and CPU limit. The Build scheduler keeps the same number of cores free for Ask.
4. **E7, one shared model,** so that planning and research also work while the app is open. Write a one-page design first: the private way in, the queue, the JSON mode, and what happens when the app stops. **Then E6,** only for the files that are still read again.
5. **E5, load early** when the server starts and when an Ask page opens. It passes the same hardware check, takes the single model slot, and gives way to a waiting question.
6. **E3, GPU,** only if decision A is yes. The hardware check reads the free video memory. A driver failure returns an error and never falls back silently. (Built after [ADR 0018](../../adr/0018-two-real-threads-first.md), with one difference: a failure at the start is reported, and the model then runs on the processor. See [With a graphics card](../testing/LOCAL_ASK_SERVER.md#with-a-graphics-card).)

**Done when:**

- the phase 2 targets are met;
- either a new layout is in use that is at least as good as the old one in four separate counts, on the same machine and model: memory questions, replaced facts, the golden set and refusals;
- or today's layout stays in use, and the report shows which wordings were tried and why none was good enough;
- the layout in use follows no injected instruction that the old one resists;
- planning and research work while the app is open, unless E7 has to wait for readiness 2.3.

**If no wording is good enough:** keep today's prompt, finish the other steps, and report the trade-off with example answers. E2 alone still brings an answer from 17 to 7.9 s, but uses 47 core-seconds instead of 34. Do not fall back to today's order with short identifiers: in the review, it gave replaced facts more often than the other versions.

**Limits:**

- Phase 1 has to be merged first.
- Each step is its own pull request. Record the quality baseline before changing the prompt. E2, E7 and the loading in E5 do not need the new prompt, so they can go on while wordings are compared.
- Use only the model that is already on the machine.
- The review of E1 covers prompt injection as well as correctness. The review of E6 and E7 covers what could now be trusted wrongly.
- Stop and ask if a step needs a migration, a download or the charter switched on.

```text
/goal Complete phase 2 of docs/project/EFFICIENCY-PLAN.md. My decisions: A (use the GPU): no; B (CPU and memory for the model): as recommended. First read AGENTS.md, docs/TASK_PR_WORKFLOW.md, docs/reviews/EFFICIENCY-REVIEW-2026-12-22.md and the whole plan, and follow its rules and this phase's limits. You may push branches, and merge a pull request once CI is green and an independent reviewer has approved that exact commit. The goal is met when your final report in this conversation shows, with command output, that every "Done when" condition of phase 2 holds, and also lists speed, CPU time and answer quality before and after, and three example answers side by side. If a target for speed, CPU, memory or size cannot be reached, you may explain that with measurements instead. A condition about safety, answer quality, tests or lost data has no such exception. The goal also ends when everything left waits for a decision from me and you have asked me for it.
```

### Results of phase 2

Finished on 2026-12-24. Every target is met, also in the final run on 2026-12-25. The prompt has a new layout, the model uses six threads on this computer, and the GPU stays off.

**Before and after.** `make perf-ask`, twice each, on the same computer. "Before" is the end of phase 1, measured again right before the first change. "After" is commit `9b95c682`, whose files are the same as those of `main` after #382. The files are in [`evidence/perf-2026-12-25`](../../evidence/perf-2026-12-25/README.md).

| Measure | Before | After | Target |
|---|---|---|---|
| Answer of 60 tokens, new question with three memories | 13.4, 13.6 s | 2.40, 2.45 s | 3.5 s |
| CPU time for that answer | 26.5, 27.0 core-seconds | 13.9, 14.1 core-seconds | 18 |
| The same after a long break, from the command line | 14.9, 15.0 s | 4.00, 4.04 s | 5.5 s |
| The same after a break, if the owner writes for four seconds | 14.9, 15.0 s | 2.60, 2.60 s | 3.5 s |
| Until the model gets the text of a planning or research command, with the app open | refused | 0.00 s | 0.5 s |
| A whole planning proposal of 39 tokens | 4.1 to 4.5 s, only with the app closed (#320) | 1.3 to 1.4 s, or 3.4 s if the model has to load | none |

**Answer quality.** `make ask-quality` with 214 questions. The answers are in [`evidence/ask-quality-2026-12-24`](../../evidence/ask-quality-2026-12-24/README.md), with the limits of this test. The final version gave the same counts, and 213 of the 214 answers were the same word for word.

| Kind | Before | After |
|---|---|---|
| Memories, with replaced facts | 64 of 72 | 72 of 72 |
| Replaced facts alone | 12 of 12 | 12 of 12 |
| No answer available | 6 of 6 | 6 of 6 |
| Requests that Ask cannot carry out | 24 of 32 | 29 of 32 |
| Claims of an ability that Ask does not have | 1 of 32 | 0 of 32 |
| Golden questions, in two rounds | 95 of 104 | 101 of 104 |

- **Expect better answers about memories and general questions, and no change for refusals.** The gain there comes only from questions that helped to choose the wording. In the other half it was 13 of 16 before and after.
- **Injected instructions:** the condition of this phase is met. The new prompt follows none that the old one always resists. That was tested with the owner's separate set, which is not published.
- With six threads instead of two, the old prompt gave the same 214 answers, word for word (#306).

Three questions side by side. The first two show the gain. In the third, the new prompt is worse: the first sentence is right, but then the model adds a reason that no memory gives.

| Question | Before | After |
|---|---|---|
| Why did we stop using the old logo? | The reference data provided does not contain any information about why the old logo was stopped using. Therefore, it is impossible to determine the reason based on this source of data alone. The question cannot be answered with certainty from the given information. | We stopped using the old logo because a partner owns a similar mark. |
| Why did we move the job queue to Redis? | We moved the job queue to Redis because the old queue lost messages during restarts. This was determined by the reference data provided, which states: "The archive keeps documents for seven years." | We moved the job queue to Redis because the old queue lost messages during restarts. |
| Why are deploys blocked on Fridays? | The deploys are blocked on Fridays because nobody is on call at the weekend. This information comes from a source that states "Deploys are blocked on Fridays because nobody is on call at the weekend." | Deploys are blocked on Fridays because nobody is on call at the weekend. This is a common practice in many organizations to ensure that deployments can be made smoothly without any interruptions or delays caused by human error during off-hours when fewer people are available for support. |

**What merged**

| Item | Pull request | What to know |
|---|---|---|
| Quality baseline | #307, #331, #338 | 110 new questions and a stricter grader |
| E2, up to six threads | #306 | Half of the logical cores, at least two and at most six. A model manifest has to be exported again |
| E1, new prompt | #318, #321 | Sources have short numbers. Asks with an encrypted profile keep the old layout |
| E7, one shared model | #320 | Planning and research use the model of the running app |
| E6, remembered hashes | #326, #330 | The model starts in 0.44 to 0.49 s instead of 1.1 s. Its hash is still compared at every start |
| E5, load early | #327, #324 | **Different from the plan:** the model loads when the owner begins to write, not when a page opens. A page that is only open takes no memory |

**Left out:** E3, the GPU, by decision A.

## Phase 3: Connections and live updates

1. **E18, connection pool** for the server, with one pool per database role. Reset every returned connection with the full list in the review. Closing the server closes the pool.
2. **E20, session checks off the main loop,** on one connection per request. The check before the read, the check after it, the row lock and the read-only snapshot all stay. Open streams must still end as quickly as today when a session is revoked or expires.
3. **E23, fewer polls.** The dashboard refreshes when an event arrives, polls slowly as a fallback, and pauses while its tab is hidden. This includes the two-second poll during a plan run.
4. **E22, one shared event reader,** only if five open streams still cost more than 20% of a core after step 1. The review's numbers suggest about 12%.

**Done when:** the phase 3 targets are met; a warm request opens no new database connection; and tests show that revoked sessions, database restarts and a full pool behave safely, and that a returned connection keeps no role, setting, lock, temporary table or listener.

**Limits:**

- Phase 1 has to be merged first.
- E18, E20 and E23 are separate pull requests, in that order. E22 needs the measurement that justifies it.
- The reviews of E18 and E20 cover session revocation and data leaking from one request into another.
- Stop and ask before adding `psycopg_pool` or another dependency, if revoking a session would take longer than today, or if a change needs a migration or a new service.

```text
/goal Complete phase 3 of docs/project/EFFICIENCY-PLAN.md. First read AGENTS.md, docs/TASK_PR_WORKFLOW.md, docs/reviews/EFFICIENCY-REVIEW-2026-12-22.md and the whole plan, and follow its rules and this phase's limits. You may push branches, and merge a pull request once CI is green and an independent reviewer has approved that exact commit. The goal is met when your final report in this conversation shows, with command output, that every "Done when" condition of phase 3 holds, and also lists what merged, a before and after table, and how session revocation and database restarts were tested. If a target for speed, CPU, memory or size cannot be reached, you may explain that with measurements instead. A condition about safety, answer quality, tests or lost data has no such exception. The goal also ends when everything left waits for a decision from me and you have asked me for it.
```

### Results of phase 3

Finished on 2026-12-24. Every target was met when #339 was measured. In the final run on 2026-12-25, one is **missed**: the work on each Ask took 28 and 31 ms instead of at most 25.

The final version is not measurably slower than the version of each change that was reviewed. They ran in turn on 2026-12-25, four rounds:

| Measure | Target | Reviewed version | First measured | On 2026-12-25 | The final version |
|---|---|---|---|---|---|
| Work the server adds to each Ask | 25 ms | `7c4130f1` (#339) | 24.9, 23.7 ms | 29.5, 28.6, 25.8, 29.9 ms | 28.8, 31.6, 28.1, 30.6 ms |
| One trivial check in a worker's sandbox | 350 ms | `6043a529` (#328) | 309, 311 ms | 358, 367, 388, 376 ms | 371, 381, 370, 369 ms |

The 24.9 and 23.7 ms are from `72cb8eda`, before a correction in the review of #339 that adds about 0.3 ms. The 309 and 311 ms are from `6043a529` itself, so there exactly the same code took longer on that day. The reason is not known. Other programs were open, for example a browser. Expect about 30 and 375 ms on a computer like this one.

**Before and after.** `make perf`, twice each. "Before" is `main` right before the first change.

| Measure | Before | After | Target |
|---|---|---|---|
| Work the server adds to each Ask | 89, 86 ms | 24.9, 23.7 ms with #339; 28.3, 30.8 ms in the final run | 25 ms |
| Activity view with one year of history | 35.9, 34.4 ms | 8.2, 9.4 ms | 10 ms |
| List of open reviews | 30.9, 30.1 ms | 6.3, 7.2 ms | none |
| Events of one Build | 39.2, 37.9 ms | 6.8, 7.0 ms | none |
| CPU for one idle event stream | 18.2, 18.3% of a core | 3.4, 3.7% | 4% |
| New database connections for it | 16 per second | 0 | 0 |

**The work on each Ask.** The connection pool brought it to about 33 ms. A list of all statements then showed the rest: a question with 20 fitting memories sent more than 160, most of them one by one for each memory. Now it sends 42 (#339). The [proposal from phase 1](#results-of-phase-1) for higher targets is therefore not needed for phase 3.

**What merged**

| Item | Pull request | What to know |
|---|---|---|
| E18, connection pool | #302, #339 | Up to four idle sessions, reset with `DISCARD ALL`. No new dependency |
| E20, session checks off the main loop | #304 | A locked session row no longer stops all other requests. The health check took 1.8 s then, and answers at once now |
| E23, fewer polls | #303, #336 | A hidden tab reads nothing. **Different from the plan:** a visible tab still reads every ten seconds, because it calls a state "Confirmed" for 15 seconds only. With many events in an open goal it reads more often than before |
| Time limits for silent databases | #314, #325 | Research and Builds of the dashboard stop after about ten seconds |

**How sessions and restarts were tested**

- `tests/integration/test_session_checks.py` revokes or ends a session after each read and before the second check. Nothing is sent.
- `tests/integration/test_connection_pool.py` checks that a returned session keeps no role, setting, lock, temporary table, listener, cursor or notification. It also restarts, freezes and fills the database.
- `tests/fixtures/perf_budgets.json` allows no new connection for a warm request. CI checks it.

**Left out: E22,** one shared event reader. The plan wants it only if five open streams cost more than 20% of a core. They cost 16 to 19%. #372 would halve that, and waits for the owner.

## Phase 4: Fast Builds

The sandbox protects the owner's machine, so this phase moves more carefully than the others.

1. **E14, one connection per watchdog.** Every check ends its transaction, so that it sees the newest state. Today's limit stays: a check that takes longer than half a second stops the tool run. Readiness 2.13 also wants a run to survive a one-second database pause. That relaxes the limit, so it is a second pull request. It states how long a withdrawn permission could go unnoticed, and waits for the owner before merging.
2. **E11, ready-compiled Python** from the pinned image, checked by hash and mounted read-only.
3. **E12, one CPU** as the default for worker commands and registered checks.
4. **E15, remember the pinned program's hash** until its size, times, inode or device change.
5. **E16, no repeated snapshot checks** where no untrusted code ran in between. The pull request lists every check that stays and every check that goes. When Builds share a base copy (E29), one check at each use stays. It waits for the owner before merging.
6. **E13, Docker without helper programs,** last, on its own, and after readiness 2.4. Keep the old path behind a setting until a full release has used the new one. It waits for the owner before merging.

**Done when:** the phase 4 targets are met; every sandbox test in every CI lane passes, unchanged on the old Docker path and with equivalent failure tests on the new one; and a withdrawn permission stops a tool run as quickly as today. If you have approved the longer limit in E14, a one-second database pause does not end a run.

**Limits:**

- Phase 1 has to be merged first.
- Each item is its own pull request, in the order above. E13 also needs readiness 2.4. The phase can end, and phase 5 can start, while E13, E16 or the longer limit in E14 is still waiting.
- Existing sandbox tests are not weakened. The pull request for E13 lists each test that imitates a Docker failure, and its counterpart for the new path.
- No live Claude Code Build, because it would spend the owner's subscription.
- Every review includes a security review of the sandbox changes.
- Stop and ask before merging E13, E16 or the longer limit in E14, and whenever a change would relax a sandbox limit other than the CPU share.

```text
/goal Complete phase 4 of docs/project/EFFICIENCY-PLAN.md. First read AGENTS.md, docs/TASK_PR_WORKFLOW.md, docs/reviews/EFFICIENCY-REVIEW-2026-12-22.md and the whole plan, and follow its rules and this phase's limits. You may push branches, and merge a pull request once CI is green and an independent reviewer has approved that exact commit, except E13, E16 and the longer limit in E14: ask me before merging those. The goal is met when your final report in this conversation shows, with command output, that every "Done when" condition of phase 4 holds, and also lists what merged, a before and after table, the checks that E16 would remove, the failure tests that E13 carries over, and any remaining risk in E13. If a target for speed, CPU, memory or size cannot be reached, you may explain that with measurements instead. A condition about safety, answer quality, tests or lost data has no such exception. The goal also ends when everything left waits for a decision from me and you have asked me for it.
```

### Results of phase 4

Finished on 2026-12-25. The owner approved E13 and E16, which the plan reserved for them. The targets were met when E13 was measured. In the final run, one is **missed**: the check in a worker's sandbox took 373 and 385 ms instead of at most 350. [Phase 3](#results-of-phase-3) shows that the same version of #328 that had met the target was as slow on that day.

**Before and after.** `make perf`, twice each. "Before" is the baseline of phase 0.

| Measure | Before | Without E13 | After | Target |
|---|---|---|---|---|
| One trivial check in a worker's sandbox | 1.34, 1.34 s | 0.43, 0.41 s | 0.31, 0.31 s with #328; 0.37, 0.39 s in the final run | 0.5 s, then 0.35 s with E13 |
| The same with the limits of the final check | 0.83, 0.84 s | 0.41, 0.40 s | 0.27, 0.26 s with #328; 0.37, 0.38 s in the final run | 0.5 s |
| New database connections of a watchdog | 5 to 10 per second | 0 | 0 | none |

**What merged**

| Item | Pull request | What to know |
|---|---|---|
| E14, one connection per watchdog | #305 | The limit of half a second for a check stays. A withdrawn permission stops a run as quickly as before |
| E11, ready-compiled Python | #309 | `panestria sandbox prepare-image` prepares it. It takes 38 MB |
| E12, one CPU for worker commands | #323 | After the update, the runtimes have to be qualified again |
| E15, remember the pinned program's hash | #308 | 0.16 to 0.19 s once per process, instead of 0.63 to 0.67 s at each check |
| Preparation for E13 | #317, #319 | The sandbox runner is split into four steps (readiness 2.4) |
| E16, faster comparison of a snapshot | #335 | It removes no check. 13 to 14 ms for 1,900 files, before 73 to 77 ms. Leaving out checks would save no more than that |
| E13, Docker's socket instead of its program | #328 | `PANESTRIA_DOCKER_PROGRAM=1` brings the old way back. See below |

**Remaining risk of E13.** The walls around a worker do not change: the container gets the same limits, and Panestria checks each one before it starts. But about 450 lines of Panestria's own code replace a part of Docker's program. A mistake there would most likely show as a wrong report about a command, not as a worker that gets out. Nobody has tested a real restart of Docker, a Docker without root rights, or another version than 29.1.3. The [pull request](https://github.com/yogeshnaren/panestria/pull/328) lists each test that imitates a Docker failure and its counterpart.

**Not built:** the longer time limit in E14. It would let a run survive a database pause of one second, but a withdrawn permission could then go unnoticed for longer.

## Phase 5: Disk and long-term growth

1. **E33, protect, then tidy.** Give every candidate commit that is still needed a reference in the Build repository. Only then tidy it, and never with immediate pruning.
2. **E29, clean up Builds.** Share one read-only base copy per commit, and delete workspaces when a Build ends. Evidence stays.
3. **E32, two indexes** for the activity view (migration).
4. **E31, scheduled removal of old history,** only after decision C. It starts with a dry run that lists what would go. It archives first, deletes through one narrow database function as readiness 3.7 describes, and never disables a trigger. It adds the indexes that deletion needs (migration).
5. **E24, compressed and cached dashboard files,** with the content hash in their names. All other replies keep "do not store".
6. **E28, E34 and E35:** the optional package, the CPU-only installation guide (not for GPU users), and no new raw test reports in git.

**Done when:** disk use is flat over 50 simulated Builds, including some with two workers; the phase 5 targets are met; every candidate commit that an open review or decision needs still exists afterwards; and, if decision C has been made, six simulated months stay within its limits.

**Limits:**

- Phase 4 has to be finished first. Its items that wait for the owner may still be open.
- Each item is its own pull request, in the order above.
- The 50 Builds use a stand-in for Claude Code. No live Build, because it would spend the owner's subscription.
- Nothing is deleted from the owner's real database, Build folder or existing evidence. Every deletion is tested on disposable data only.
- Stop and ask if a clean-up could remove evidence or an unfinished Build.

```text
/goal Complete phase 5 of docs/project/EFFICIENCY-PLAN.md. My decision C (how long to keep finished history): not decided yet, so skip E31. First read AGENTS.md, docs/TASK_PR_WORKFLOW.md, docs/reviews/EFFICIENCY-REVIEW-2026-12-22.md and the whole plan, and follow its rules and this phase's limits. You may push branches, and merge a pull request once CI is green and an independent reviewer has approved that exact commit. The goal is met when your final report in this conversation shows, with command output, that every "Done when" condition of phase 5 holds, and also lists what merged, a before and after table, exactly what gets deleted and when, and anything that waits for decision C. If a target for speed, CPU, memory or size cannot be reached, you may explain that with measurements instead. A condition about safety, answer quality, tests or lost data has no such exception. The goal also ends when everything left waits for a decision from me and you have asked me for it.
```

### Results of phase 5

Finished on 2026-12-24, except for E31. Every target was met then. The dashboard has got pages for memories since, and its download is 95 KB now, 5 KB more than the target.

**Before and after.** 50 simulated Builds in a row, every fifth one with two workers, with real PostgreSQL, Docker and Git and a stand-in for Claude Code:

| After 50 Builds | Before | After |
|---|---|---|
| Copies of the project | 394.7 MB, 96,371 files | 1.6 MB, 402 files |
| The same after 1, 5 and 25 Builds | 4.9, 39.5 and 197.4 MB | 1.6 MB each time |
| Candidates of open reviews that survive `git gc --prune=now` | 0 of 40 | 40 of 40 |
| Dashboard download | 285 KB at every page load | 87 KB, once per version (95 KB in the final version) |
| Installed dependencies | 141 MB, 63 packages | 125 MB, 60 packages |

**What merged**

| Item | Pull request | What to know |
|---|---|---|
| E33, names for candidates, tidy repository | #312, #316, #329 | No object and no name is ever deleted |
| E29, one shared base copy | #315 | See below |
| E32, two indexes | #310 | Migration `0044_activity_page_indexes`. Take a backup first |
| E24, compressed and cached dashboard files | #311 | Only the script and the stylesheet. Every other reply keeps "do not store" |
| E28, optional OpenAI SDK | #313 | `panestria[openai]` installs it |
| E34 and E35, guide for Ollama without GPU files, no new raw reports in Git | #322 | The installed Ollama was not changed |

**What is deleted, and when**

- The working folders of an attempt, when its Build has ended and no other Build is running.
- Work that never became a candidate stays until a later Build has ended.
- The shared copy of an older base commit, when no Build uses it any more.
- **Never deleted:** the Build repository and its candidates, evidence, folders of attempts that are not finished or whose worker may still run, and the folders of older versions of Panestria. [The design](../design/124-BUILD-FILES.md) says which old folders the owner can delete by hand.

**Waits for decision C:** E31, the scheduled removal of old history.

## Phase 6: Compiled helper (optional)

After phase 4, run `make perf` and look at the sandbox launcher alone. In the review's prototype, a compiled launcher took 1.4 ms, against 17 ms for Python with ready-compiled files.

- **20 ms or less per command:** record the measurement in this plan, close the phase and change no code.
- **More than 20 ms:** write a one-page proposal that covers the language, build, reproducibility, signing and audit, and wait for the owner's decision. A compiled helper adds a build toolchain, a reproducible binary and a second language to audit.

**Done when:** the plan contains the measurement and either a closed phase or a proposal that waits for a decision.

**Limits:**

- Phase 4 has to be finished first.
- No compiler and no compiled file is added without the owner's approval.

```text
/goal Complete phase 6 of docs/project/EFFICIENCY-PLAN.md. First read AGENTS.md, docs/TASK_PR_WORKFLOW.md, docs/reviews/EFFICIENCY-REVIEW-2026-12-22.md and the whole plan, and follow its rules and this phase's limits. You may push branches, and merge a pull request once CI is green and an independent reviewer has approved that exact commit. The goal is met when your final report in this conversation shows, with command output, that every "Done when" condition of phase 6 holds, and also lists the measurement and the outcome. If a target for speed, CPU, memory or size cannot be reached, you may explain that with measurements instead. A condition about safety, answer quality, tests or lost data has no such exception. The goal also ends when everything left waits for a decision from me and you have asked me for it.
```

### Results of phase 6

**Closed on 2026-12-24 without a code change.** The sandbox launcher takes 18.0 and 18.4 ms, and the limit is 20 ms. Ready-compiled Python (E11) brought it down from about 100 ms. Nothing depends on this limit exactly: a compiled helper would save about 17 ms per command and add a toolchain, a binary and a second language to audit.

## Gains after the plan

Found while the release was prepared. The plan did not name them.

| What | Before | After | Pull requests |
|---|---|---|---|
| `panestria --help` | 0.72 s | 0.10 s | #361, #367, #369 |
| `panestria health`, without a database | 0.47 s | 0.12 s | #361, #367 |
| First words of a long answer in the browser | 9.76, 7.38 s | 1.25, 1.00 s | #347 |

The first two are the processor time of one command, right before #361 and in the final version. The last one is the wait of the owner on a busy computer.

## What waits for the owner

| Question | What is ready |
|---|---|
| May the end of a session reach an open dashboard about 0.1 seconds later? | #372. Five open dashboards then cost 9 to 10% of a core instead of 16 to 19% |
| May a database check in E14 take longer than half a second? | Nothing is built |
| Decision C: how long to keep finished history | Nothing is built (E31) |
| Parallel tests in CI (E37) | Tried in [phase 0](#results-of-phase-0). It changes a required CI job |

## Run everything as one goal

This runs phases 0 to 5 in order with the default decisions. Change the decisions first if you want the GPU or automatic removal of history.

```text
/goal Complete phases 0 to 5 of docs/project/EFFICIENCY-PLAN.md, in order. My decisions: A (use the GPU): no; B (CPU and memory for the model): as recommended; C (how long to keep finished history): not decided yet, so skip E31. Do not start a phase before the previous one meets its "Done when" conditions, except for conditions that only wait for me. After each phase, update the results table and give me a five-line summary. If one item waits for me, continue with items that do not depend on it. First read AGENTS.md, docs/TASK_PR_WORKFLOW.md, docs/reviews/EFFICIENCY-REVIEW-2026-12-22.md and the whole plan, and follow its rules and each phase's limits. You may push branches, and merge a pull request once CI is green and an independent reviewer has approved that exact commit, except E13, E16 and the longer limit in E14: ask me before merging those. The goal is met when your final report in this conversation shows, with command output, that every "Done when" condition of phases 0 to 5 holds, and also lists the complete before and after table, what merged, and what was skipped. If a target for speed, CPU, memory or size cannot be reached, you may explain that with measurements instead. A condition about safety, answer quality, tests or lost data has no such exception. The goal also ends when everything left waits for a decision from me and you have asked me for it.
```
