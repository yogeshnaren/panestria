# Efficiency plan

**Status:** proposed 2026-12-22. No phase has started.

This plan turns the [efficiency review](../reviews/EFFICIENCY-REVIEW-2026-12-22.md) into seven phases. Item numbers (E1 to E38) and all "now" values come from that review. Each phase ends with a `/goal` line that starts it.

## Overview

| Phase | What you get | Items | Needs first |
|---|---|---|---|
| [0. Measure and protect](#phase-0-measure-and-protect) | A repeatable benchmark, a CI check against slowdowns, faster tests | E36, E37, E38 | nothing |
| [1. Quick fixes](#phase-1-quick-fixes) | Snapshots about 38 times faster, fast replies, fast commands | E4, E9, E10, E17, E19, E21, E25, E26, E27, E30 | phase 0 |
| [2. Fast answers](#phase-2-fast-answers) | Answers in about 3 s on the CPU, under 1 s on a GPU | E1, E2, E3, E5, E6, E7 | phase 1, decisions A and B |
| [3. Connections and live updates](#phase-3-connections-and-live-updates) | A dashboard that costs almost nothing while idle | E18, E20, E23, and E22 if needed | phase 1 |
| [4. Fast Builds](#phase-4-fast-builds) | Sandbox commands at least three times faster | E11 to E16 | phase 1 |
| [5. Disk and long-term growth](#phase-5-disk-and-long-term-growth) | Disk use that stays flat | E24, E28, E29, E31 to E35 | phase 4, decision C |
| [6. Compiled helper](#phase-6-compiled-helper-optional) | Possibly a compiled sandbox launcher | the launcher only | phase 4 |

**Order.** Run phases 0 and 1 first. Phases 2, 3 and 4 can then run at the same time. Phases 2 and 3 both change `api/local_server.py`, so the second to finish has to merge `main` into its branch first.

**Best value.** If you only do part of this, do phases 0, 1 and 2. Finish phase 2 before the 14-day owner trial, because it changes the answers that the trial is meant to judge.

**Fit with other plans.** Phase 3 completes readiness item 1.10. Phase 4 completes the watchdog part of 2.13. Phase 2 needs the hostile-memory cases of 1.24. Phase 5 completes 2.12 and part of 3.7. No phase starts R4 to R7 work.

## How to start a phase

1. Check that the phases it needs are merged.
2. Open a new Claude Code session in this repository. Choose auto mode if it should not ask before each command.
3. Copy the phase's whole `/goal` line, change the decisions in it if there are any, and send it.

Claude then keeps working until the goal is met. `/goal` alone shows the progress, and `/goal clear` stops it.

After every turn, a second model reads the conversation and decides whether the goal is met. It cannot open files or run commands, so every goal asks for proof in the final report. To limit a run, add words such as "or stop after 50 turns". [How goals work](https://code.claude.com/docs/en/goal).

## Decisions for the owner

A goal uses the default when you have not decided.

| | Question | Recommendation | Default |
|---|---|---|---|
| A | May Ask use the GPU? | Yes, as a setting that is off until you turn it on. It is the largest single gain, but Release 1 is only qualified on the CPU | Skip E3 |
| B | How much CPU and memory may the model use? | Up to six threads and at most half the logical cores. Load the model when a session opens, and unload it after five idle minutes as today. A loaded model holds about 2 GB | As recommended |
| C | How long should Panestria keep finished history? | Set periods for events, Asks and Builds, as readiness item 3.7 requires. Deleting history cannot be undone | Do not start E31 |

## Results

Each phase fills in the last column with values measured on the same machine as the baseline, together with the commit. A missed target stays visible, with its reason.

| Measure | Now | Target | Phase | Result |
|---|---|---|---|---|
| Whole answer, CPU only, new question with three memories | 16.2 s | 3.5 s or less | 2 | |
| CPU time for that answer | 32.4 core-seconds | 18 or less | 2 | |
| Correct answers to the review's 78 memory questions, CPU only | 62 | 70 or more | 2 | |
| The same answer on a GPU | not available | 1 s or less | 2, if A is yes | |
| First answer after a long break, CPU only | 19.1 s | 5.5 s or less | 2 | |
| Work the server adds to each Ask | 245 ms | 60 ms, then 20 ms or less | 1, then 3 | |
| Reply on a reused connection | 45 ms | 3 ms or less | 1 | |
| Activity view with one year of history | 147 ms | 10 ms or less | 1 and 3 | |
| New database connections for one idle event stream | 15.4 per second | 0 | 3 | |
| CPU for one idle event stream, all processes | 26% of a core | 4% or less | 3 | |
| Snapshot of 1,900 files | 6.4 s | 0.4 s or less | 1 | |
| Capture of 1,900 files with three changes | 5.4 s | 0.4 s or less | 1 | |
| One trivial check in a sandbox | 1.41 s | 0.5 s, then 0.35 s or less | 4 | |
| `panestria version` | 915 ms | 120 ms or less | 1 | |
| `panestria ask --help` | 966 ms | 250 ms or less | 1 | |
| Memory of the idle server and its helper | 118 MB | 75 MB or less | 1 | |
| Idle CPU for the database health check | 5.7% of a core | 1% or less | 1 | |
| Repository copies left after a finished Build | 3 to 8 | 0 | 5 | |
| Dashboard download | 285 KB | 90 KB or less | 5 | |
| Full migrations run by tests that do not test migrations | up to 248 | 0 | 0 | |

## Rules for every phase

1. Follow `AGENTS.md` and `docs/TASK_PR_WORKFLOW.md`. Each item is one `task/<name>` branch and one pull request, started from current `main`.
2. **Measure before and after** on the same machine, at least twice each, and put both in the pull request. If an item does not reach half of its expected gain, stop and explain instead of merging it.
3. **Change speed, not behaviour.** Every safety check, limit, refusal and audit record stays. If an item has to change one, that is a decision for the owner.
4. **Prove that results are identical** where the review says so. Run the old and the new code on the same input in a test.
5. **Merge only after an independent review** of the exact commit and green CI. The reviewer must not be the author.
6. **Migrations** join the existing migration order, one at a time. Only phase 5 contains any.
7. **Do not touch** the owner's database, services, model cache or existing containers. Use disposable ones, and remove them afterwards.
8. **Finish the phase** with a documentation pull request that fills in the results table.

## Phase 0: Measure and protect

Without this, later gains cannot be proven and can quietly disappear.

1. **Benchmark command.** Add `tools/perf/` and `make perf`. It covers server replies, idle streams, the work added to an Ask, the activity view with one year of history, snapshot and capture, one sandbox check, command start-up and idle memory. It writes one JSON file and prints a table. Start from the scripts in `evidence/efficiency-2026-12-22/scripts/`.
2. **Model benchmark.** `make perf-ask` measures real answers with the locally cached model and records CPU time. It never downloads anything, and it stays out of CI.
3. **CI check on counts, not times.** Shared CI machines are too noisy for timings. Check counts that do not vary: database connections and queries per request, git processes per snapshot, `docker` processes per sandbox command, modules loaded per command, dashboard file size. Limits live in one reviewed JSON file and may only go down without a written reason.
4. **Faster tests (E36).** Create one migrated template database per test session and copy it. Tests that check migrations keep running them.
5. **Trials (E37, E38).** Try parallel tests in one lane and one shared database container. Keep them only if ten runs in a row pass.

**Done when:** `make perf` reproduces the "now" column within 30%; a test shows that one extra database connection fails the CI check; and the lane times before and after E36 are recorded.

**Limits:**

- Each of the five parts is its own pull request.
- Product code does not change in this phase.
- Stop and ask if a part needs a new dependency, a model or image download, or a change to a required CI job.

```text
/goal Complete phase 0 of docs/project/EFFICIENCY-PLAN.md. First read AGENTS.md, docs/TASK_PR_WORKFLOW.md, docs/reviews/EFFICIENCY-REVIEW-2026-12-22.md and the whole plan, and follow its rules and this phase's limits. You may push branches, and merge a pull request once CI is green and an independent reviewer has approved that exact commit. The goal is met when your final report in this conversation shows, with command output, that every "Done when" condition of phase 0 holds or, with measurements, why one cannot be met, and also lists what merged, the numbers before and after, and anything left open. The goal also ends when everything left waits for a decision from me and you have asked me for it.
```

## Phase 1: Quick fixes

Ten small, independent changes. None needs a migration. Recommended order, with the largest gain first:

| Order | Item | What to prove |
|---|---|---|
| 1 | E9, one git process per snapshot | Same files, hashes and tree as the old code, including refused paths, size limits and unusual file names |
| 2 | E10, store only changed files | Same tree as the old code, and every new object exists in the repository |
| 3 | E17, immediate replies in all three servers | The second reply on one connection arrives in under 3 ms |
| 4 | E4, reuse a recent hardware check | A result older than 10 seconds, or one that said "wait", is never reused |
| 5 | E19, activity view, with JIT off | Same rows as the old query on seeded data, including ties and empty projects |
| 6 | E26, then E25, faster commands | The command list, help and exit codes do not change |
| 7 | E30, calmer database health check | `docker compose up --wait` is still fast |
| 8 | E21, readiness helper on demand | `/readyz` gives the same answers and still stops a stuck check. PR #277 has to merge first, because it changes the same file |
| 9 | E27, compile during installation | The first command after an installation takes about as long as the second |

**Done when:** all phase 1 targets are met, and the CI limits from phase 0 are lowered to the new values.

**Limits:**

- Phase 0 has to be merged first.
- Each item is its own pull request, in the order of the table, with `make perf` before and after.
- Skip E21 while PR #277 is open, and say so in the report.
- Stop and ask if an item needs a migration, changes a public API or command, or weakens a safety check.

```text
/goal Complete phase 1 of docs/project/EFFICIENCY-PLAN.md. First read AGENTS.md, docs/TASK_PR_WORKFLOW.md, docs/reviews/EFFICIENCY-REVIEW-2026-12-22.md and the whole plan, and follow its rules and this phase's limits. You may push branches, and merge a pull request once CI is green and an independent reviewer has approved that exact commit. The goal is met when your final report in this conversation shows, with command output, that every "Done when" condition of phase 1 holds or, with measurements, why one cannot be met, and also lists what merged, a before and after table, and anything skipped. The goal also ends when everything left waits for a decision from me and you have asked me for it.
```

## Phase 2: Fast answers

This is the largest visible gain. It changes what the model reads, so quality comes first.

1. **Quality baseline.** In the review, the new prompt answered more memory questions correctly than today's. Make that test permanent: add the 78 questions from `evidence/efficiency-2026-12-22/scripts/memory_questions.py.txt` to the test fixtures, because only 6 of the 52 golden questions use a memory. Record today's answers to both sets. Hostile memories are part of readiness item 1.24; do that item first, or together with this step. Until it lands, keep its questions and results out of the repository.
2. **E1, new prompt layout** as version 3 for normal Asks. Start from the version with a reminder after the question, which did best on the CPU. Compare a few wordings: choose with half of the memory questions and confirm with the other half. Version 2 stays readable for stored Asks and remains the version for encrypted-profile Asks. Citations map from short numbers to stored sources in code, and a number that does not exist is refused.
3. **E2, threads** chosen by the server at start-up under decision B. A request still cannot set them.
4. **E6, then E7,** so that Ask, planning and research share one running model and an unchanged model file is not read again.
5. **E5, load early** when a session opens.
6. **E3, GPU,** only if decision A is yes. A driver failure returns an error and never falls back silently.

**Done when:** the phase 2 targets are met; the new layout grades at least as well as the old one on the same machine and model; and no injected instruction is followed that the old layout resisted.

**If quality drops:** stop, and report the trade-off with example answers. Do not fall back to today's order with short identifiers: in the review, it gave replaced facts more often than the other versions.

**Limits:**

- Phase 1 has to be merged first.
- Each step is its own pull request, in the order above. Record the quality baseline before changing the prompt.
- Use only the model that is already on the machine.
- The review of E1 covers prompt injection as well as correctness.
- Stop and ask if the new prompt grades worse than the old one, or if a step needs a migration or a download.

```text
/goal Complete phase 2 of docs/project/EFFICIENCY-PLAN.md. My decisions: A (use the GPU): no; B (CPU and memory for the model): as recommended. First read AGENTS.md, docs/TASK_PR_WORKFLOW.md, docs/reviews/EFFICIENCY-REVIEW-2026-12-22.md and the whole plan, and follow its rules and this phase's limits. You may push branches, and merge a pull request once CI is green and an independent reviewer has approved that exact commit. The goal is met when your final report in this conversation shows, with command output, that every "Done when" condition of phase 2 holds or, with measurements, why one cannot be met, and also lists speed, CPU time and answer quality before and after, and three example answers side by side. The goal also ends when everything left waits for a decision from me and you have asked me for it.
```

## Phase 3: Connections and live updates

1. **E18, connection pool** for the server, with one pool per database role. Return connections with a rollback and `RESET ALL`. Closing the server closes the pool.
2. **E20, one session check per request,** inside the same transaction and never on the server's main loop. Open streams must still end as quickly as today when a session is revoked or expires.
3. **E23, fewer polls.** The dashboard refreshes when an event arrives, polls slowly as a fallback, and pauses while its tab is hidden.
4. **E22, one shared event reader,** only if five open streams still cost more than 10% of a core after step 1.

**Done when:** the phase 3 targets are met; a warm request opens no new database connection; and tests show that revoked sessions, database restarts and a full pool behave safely.

**Limits:**

- Phase 1 has to be merged first.
- E18, E20 and E23 are separate pull requests, in that order. E22 needs the measurement that justifies it.
- The reviews of E18 and E20 cover session revocation and data leaking from one request into another.
- Stop and ask if revoking a session would take longer than today, or if a change needs a migration or a new service.

```text
/goal Complete phase 3 of docs/project/EFFICIENCY-PLAN.md. First read AGENTS.md, docs/TASK_PR_WORKFLOW.md, docs/reviews/EFFICIENCY-REVIEW-2026-12-22.md and the whole plan, and follow its rules and this phase's limits. You may push branches, and merge a pull request once CI is green and an independent reviewer has approved that exact commit. The goal is met when your final report in this conversation shows, with command output, that every "Done when" condition of phase 3 holds or, with measurements, why one cannot be met, and also lists what merged, a before and after table, and how session revocation and database restarts were tested. The goal also ends when everything left waits for a decision from me and you have asked me for it.
```

## Phase 4: Fast Builds

The sandbox protects the owner's machine, so this phase moves more carefully than the others.

1. **E14, one connection per watchdog.** A short database pause must not stop a healthy tool run, and a real loss of permission must still stop it in time.
2. **E11, ready-compiled Python** from the pinned image, checked by hash and mounted read-only.
3. **E12, one CPU** as the default for sandbox commands.
4. **E15, remember the pinned program's hash** until its size, times, inode or device change.
5. **E16, no repeated snapshot checks** where no untrusted code ran in between. The pull request lists every check that stays and every check that goes.
6. **E13, Docker without helper programs,** last and on its own. Keep the old path behind a setting until a full release has used the new one.

**Done when:** the phase 4 targets are met; the boundary lane passes unchanged; and a one-second database pause during a tool run does not end the run.

**Limits:**

- Phase 1 has to be merged first.
- Each item is its own pull request, in the order above.
- Existing sandbox boundary tests are not edited. New ones may be added.
- No live Claude Code Build, because it would spend the owner's subscription.
- Every review includes a security review of the sandbox changes.
- Stop and ask before merging E13, and whenever a change would relax a sandbox limit other than the CPU share.

```text
/goal Complete phase 4 of docs/project/EFFICIENCY-PLAN.md. First read AGENTS.md, docs/TASK_PR_WORKFLOW.md, docs/reviews/EFFICIENCY-REVIEW-2026-12-22.md and the whole plan, and follow its rules and this phase's limits. You may push branches, and merge a pull request once CI is green and an independent reviewer has approved that exact commit, except E13: ask me before merging it. The goal is met when your final report in this conversation shows, with command output, that every "Done when" condition of phase 4 holds or, with measurements, why one cannot be met, and also lists what merged, a before and after table, the checks that E16 removed, and any remaining risk in E13. The goal also ends when everything left waits for a decision from me and you have asked me for it.
```

## Phase 5: Disk and long-term growth

1. **E29 and E33, clean up Builds.** Share one read-only base copy per commit, delete workspaces when a Build ends, and tidy the Build repository. Evidence stays.
2. **E32, two indexes** for the activity view (migration).
3. **E31, scheduled removal of old history,** only after decision C. It starts with a dry run that lists what would go, and it adds the indexes that deletion needs (migration).
4. **E24, compressed and cached dashboard files.** Pages with personal data must still never be cached.
5. **E28, E34 and E35:** the optional package, the CPU-only installation guide, and no new raw test reports in git.

**Done when:** disk use is flat over 50 Builds; the phase 5 targets are met; and, if decision C has been made, six simulated months stay within its limits.

**Limits:**

- Phase 4 has to be merged first.
- Each item is its own pull request, in the order above.
- Nothing is deleted from the owner's real database, Build folder or existing evidence. Every deletion is tested on disposable data only.
- Stop and ask if a clean-up could remove evidence or an unfinished Build.

```text
/goal Complete phase 5 of docs/project/EFFICIENCY-PLAN.md. My decision C (how long to keep finished history): not decided yet, so skip E31. First read AGENTS.md, docs/TASK_PR_WORKFLOW.md, docs/reviews/EFFICIENCY-REVIEW-2026-12-22.md and the whole plan, and follow its rules and this phase's limits. You may push branches, and merge a pull request once CI is green and an independent reviewer has approved that exact commit. The goal is met when your final report in this conversation shows, with command output, that every "Done when" condition of phase 5 holds or, with measurements, why one cannot be met, and also lists what merged, a before and after table, exactly what gets deleted and when, and anything that waits for decision C. The goal also ends when everything left waits for a decision from me and you have asked me for it.
```

## Phase 6: Compiled helper (optional)

After phase 4, run `make perf` and look at the sandbox launcher alone. In the review's prototype, a compiled launcher took 1.4 ms, against 17 ms for Python with ready-compiled files.

- **20 ms or less per command:** record the measurement in this plan, close the phase and change no code.
- **More than 20 ms:** write a one-page proposal that covers the language, build, reproducibility, signing and audit, and wait for the owner's decision. A compiled helper adds a build toolchain, a reproducible binary and a second language to audit.

**Done when:** the plan contains the measurement and either a closed phase or a proposal that waits for a decision.

**Limits:**

- Phase 4 has to be merged first.
- No compiler and no compiled file is added without the owner's approval.

```text
/goal Complete phase 6 of docs/project/EFFICIENCY-PLAN.md. First read AGENTS.md, docs/TASK_PR_WORKFLOW.md, docs/reviews/EFFICIENCY-REVIEW-2026-12-22.md and the whole plan, and follow its rules and this phase's limits. You may push branches, and merge a pull request once CI is green and an independent reviewer has approved that exact commit. The goal is met when your final report in this conversation shows, with command output, that every "Done when" condition of phase 6 holds or, with measurements, why one cannot be met, and also lists the measurement and the outcome. The goal also ends when everything left waits for a decision from me and you have asked me for it.
```

## Run everything as one goal

This runs phases 0 to 5 in order with the default decisions. Change the decisions first if you want the GPU or automatic removal of history.

```text
/goal Complete phases 0 to 5 of docs/project/EFFICIENCY-PLAN.md, in order. My decisions: A (use the GPU): no; B (CPU and memory for the model): as recommended; C (how long to keep finished history): not decided yet, so skip E31. First read AGENTS.md, docs/TASK_PR_WORKFLOW.md, docs/reviews/EFFICIENCY-REVIEW-2026-12-22.md and the whole plan, and follow its rules and each phase's limits. Do not start a phase before the previous one meets its "Done when" conditions. After each phase, update the results table and give me a five-line summary. You may push branches, and merge a pull request once CI is green and an independent reviewer has approved that exact commit, except E13: ask me before merging it. If one item waits for me, continue with items that do not depend on it. The goal is met when your final report in this conversation shows, with command output, that every "Done when" condition of phases 0 to 5 holds or, with measurements, why one cannot be met, and also lists the complete before and after table, what merged, and what was skipped. The goal also ends when everything left waits for a decision from me and you have asked me for it.
```
