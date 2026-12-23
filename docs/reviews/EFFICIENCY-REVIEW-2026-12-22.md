# Efficiency review: latency, CPU, memory and disk

**Date:** 2026-12-22. **Source:** `main` at `6bf01f7`. **Plan:** [Efficiency plan](../project/EFFICIENCY-PLAN.md). **Raw results:** [`evidence/efficiency-2026-12-22/`](../../evidence/efficiency-2026-12-22/RESULTS.txt).

## Summary

Panestria can answer about six times faster on the CPU, and about 36 times faster on a GPU, while using less than half the CPU time per answer. Builds, the dashboard and the command line can also be several times faster. None of this needs a rewrite in another language.

| What you do | Now | After | Basis |
|---|---|---|---|
| Ask a question, CPU only | 16.2 s | 2.7 s | measured |
| Ask a question, GPU | not available in the owner app | 0.44 s | measured |
| Correct answers to 78 questions about saved memories, CPU only | 62 | 70, or 73 with a short reminder that adds about 0.3 s | [measured](#answer-quality-of-the-new-prompt) |
| CPU time used by that answer | 32.4 core-seconds | 15.6 on the CPU, 0.5 with a GPU | measured |
| Work the server adds to each Ask | about 245 ms | about 11 ms | measured |
| Open the activity view after a year of use | 147 ms | 6 ms | measured |
| Copy and capture a 1,900-file repository in a single-worker Build | 18.2 s | 0.5 s | calculated from measured steps |
| Run one trivial check in a sandbox | 1.41 s | 0.43 s, less with E13 | measured |
| Run `panestria version` | 0.92 s | 0.06 s | measured, best case |
| Idle CPU with the dashboard open on one goal | 32% of one core | 3.4% | calculated from measured parts |
| Idle memory of the server and its helper | 118 MB | about 63 MB | calculated |
| Repository copies left on disk by each Build | 3 to 8, never deleted | 0 | read from the code |

Three habits cause most of the waiting:

1. **The local model gets a wasteful prompt and only two CPU threads.** Long identifiers take up more of the prompt than the memories do. The question comes before the memories, so very little of the previous answer's work can be reused.
2. **Small jobs start something new each time.** Examples are one git process per file, one database connection per call, one Python process per hardware check and ten `docker` commands per sandbox run.
3. **Python is compiled again inside every sandbox,** because the compiled files are switched off and never kept.

"After" values come from prototypes run against this commit, not from finished changes. They ran on one laptop. See [How this was measured](#how-this-was-measured).

## The improvements

Items are grouped by area, with the largest effect first in each group.

- **Basis** says how sure the number is. *Measured* means a prototype ran. *Calculated* means it was added up from measured parts. *Not measured* means the size of the gain is unknown.
- **Size** is S for a few lines or one file, M for several files in one area, and L for several pull requests.
- "Readiness" and "RP" refer to the [production-readiness plan](../project/PRODUCTION-READINESS-PLAN.md) and the [R3 remediation plan](../project/R3-REMEDIATION-PLAN.md). Where they already contain an item, this review adds numbers and does not create a second item.
- Paths are relative to `src/panestria/` unless they name a top-level folder.

### Ask

| ID | Improvement | Now → after | Basis | Size | Phase |
|---|---|---|---|---|---|
| E1 | Put the fixed text first in the prompt and shorten identifiers | whole answer 16.2 → 5.0 s; CPU 32.4 → 9.8 core-seconds | measured | M | 2 |
| E2 | Give the model more CPU threads | with E1: 5.0 → 2.7 s at 6 threads | measured | M | 2 |
| E3 | Use the GPU when there is one | with E1: 2.7 → 0.44 s | measured | M | 2, needs your decision |
| E4 | Reuse a recent hardware check | about 105 ms and 70 ms of CPU less per Ask | measured | S | 1 |
| E5 | Load the model before the first question | first answer after a break: about 2 s less | measured | M | 2 |
| E6 | Do not read the whole model file again when it has not changed | 0.66 s less per model start | measured | S | 2 |
| E7 | Share one running model between Ask, planning and research | about 3 s less per planning or research call | calculated | M | 2 |
| E8 | Show the answer while it is being written | first words after about 0.8 s instead of 2.7 s | measured | L | not planned |

**E1. Prompt layout.**
- *Cause:* `memory/context.py` writes the prompt as sorted JSON, so the order is charter, question, rules, memories. The model can reuse earlier work only up to the first changed character, and the question changes every time. Each memory also carries two UUIDs and a 64-character hash.
- *Change:* order it as charter, rules, memories, question. Give each memory a short number and map that number back to its source in code.
- *Result:* the prompt drops from 658 to 254 tokens with the same three memories. In the test set, six memories fit instead of three. If the memories stay the same between questions, the first word arrives in 0.4 s instead of 15 s on two threads.
- *Answer quality:* better, most reliably with a short reminder after the question. With today's prompt, the model often says that a saved fact is missing. The new prompt makes that much rarer, but does not end it. See [Answer quality](#answer-quality-of-the-new-prompt).
- *Risk:* the order changes what the model pays attention to, and untrusted text now sits before the question instead of after it. Phase 2 therefore starts with a quality and injection test.
- *Database:* normal Asks need no migration. Encrypted-profile Asks have a rule that allows only prompt versions 1 and 2, so they stay on version 2 until a migration can be scheduled.

**E2. CPU threads.**
- *Cause:* two threads are fixed in four places: `inference/local.py:160`, `inference/runtime_bridge.py:67`, `inference/runtime.py:219` and `resources/admission.py:22`.
- *Result with E1:* 4 threads give 3.4 s for 13.0 core-seconds, 6 give 2.7 s for 15.6, and 8 give 2.7 s for 20.7. Six is the best choice on this laptop.
- *Change:* choose the number at start-up, up to six and never more than half the logical cores. Requests must still not be able to choose it.

**E3. GPU.**
- *State today:* `ModelRuntime(gpu=True)` works and was qualified on this kind of machine before. The owner app always starts the model on the CPU, and model pinning refuses a GPU (`inference/runtime.py:290`, `inference/local.py:58,79`).
- *Change:* add an owner setting that is off by default, extend model pinning to cover it, and return an error rather than silently using the CPU when the driver fails.
- *Cost:* about 1.9 GB of video memory while the model is loaded.

**E4. Hardware check.**
- *Cause:* every Ask starts an isolated Python program to read memory, disk and power state (`api/routes/ask.py:178`, `resources/hardware.py`).
- *Change:* reuse a result for up to 10 seconds if it allowed the previous Ask. If the answer was "wait", measure again. The scheduler already accepts results up to 30 seconds old.

**E5. Model loading.** The model unloads after five minutes, and loading it again takes about 2 s. Load it, and process the fixed part of the prompt, when the server starts or a dashboard session opens. A loaded model holds about 2 GB of memory, so the time it stays loaded should be an owner setting.

**E6. Model file check.** `inference/runtime.py` hashes all 940 MB at each start. Remember the result together with the file's size, times, inode and device, as `execution/source_digest.py` already does for source files. A changed file is still checked and refused.

**E7. Shared model.** `execution/local_plan.py:55` and `execution/research_synthesis.py:168` start and stop their own model container for every call.

**E8. Early display.** After the model finishes, Ask checks again that no memory was withdrawn or locked before it shows the answer. Showing text earlier would bypass that check. With E1 and E2 the whole answer takes under 3 s, so the recommendation is to leave this alone.

### Build

| ID | Improvement | Now → after | Basis | Size | Phase |
|---|---|---|---|---|---|
| E9 | Read all files with one git process | 1,900 files: 6.40 → 0.17 s | measured, identical result | S | 1 |
| E10 | Store only files that changed | 1,900 files: 5.40 → 0.21 s | measured, identical result | S | 1 |
| E11 | Give sandboxes ready-compiled Python | trivial test 1.41 → 0.62 s | measured | M | 4 |
| E12 | Raise the sandbox limit of half a CPU | with E11: 0.62 → 0.43 s at 1 CPU | measured | S | 4 |
| E13 | Talk to Docker directly | 435 → 156 ms per command | measured | L | 4 |
| E14 | Keep one database connection per watchdog | up to 15 new connections per second → 0 | read from the code | M | 4 (readiness 2.13) |
| E15 | Remember the hash of the pinned Claude Code program | at least 0.55 s less per login check | calculated | S | 4 |
| E16 | Check a snapshot once per step | up to 94 ms less per repeated check | measured | M | 4 |

**E9 and E10. Git.**
- *Cause:* `verification/git_snapshot.py:180` starts `git cat-file` once per file, and `verification/candidate.py:80` starts `git hash-object` once per file.
- *Change:* use one `git cat-file --batch`, and compute object names in Python so that only new objects are written.
- *Effect:* a single-worker Build does two snapshots and one capture. A plan run with one editing worker does six and two, which is 49 s for 1,900 files today and about 1.4 s afterwards.

**E11. Compiled Python.** The worker image has no compiled files, and the sandbox forbids writing them. Compile them once from the same pinned image, keep them outside the workspace, and mount them read-only so that untrusted code cannot change them.

**E12. CPU limit.** The default in `sandbox/profiles.py:30` is half a CPU, although the profile allows up to four. Real test suites and compilers should gain more than the trivial test did.

**E13. Docker.** `sandbox/runner.py` starts about ten `docker` programs per command. The same steps over Docker's local socket need only Python's standard library. This is the most security-sensitive file in the list. The effective-settings check after start and every boundary test must stay as they are.

**E14. Watchdogs.** `sandbox/native_tool_gateway.py:299` opens a new connection ten times a second during a tool run, and `execution/native_build.py:305` opens five a second. If one connection takes longer than 0.5 s, a healthy tool run is stopped, so this is also a reliability fix.

**E15. Pinned program.** Each login check reads the 216 MB program at least four times, at 137 ms each (`brokers/harness/cli_profile.py:275-326`).

**E16. Repeated checks.** `verify_snapshot` reads every file again at about a dozen call sites. Remove only the repeats with no untrusted code in between.

### Server and dashboard

| ID | Improvement | Now → after | Basis | Size | Phase |
|---|---|---|---|---|---|
| E17 | Send replies immediately | 45 → 1.2 ms on a reused connection | measured | S | 1 |
| E18 | Reuse database connections | each use 9.8 → 0.3 ms | measured | M | 3 (readiness 1.10) |
| E19 | Read one page of activity, then its details | 36.4 → 1.9 ms after a year of use | measured, identical rows | S | 1 |
| E20 | Check the session once per request | activity: 12 → about 9 queries, 3 → 1 connections | calculated | M | 3 |
| E21 | Start the readiness helper only when it is used | 46 MB less memory | measured | S | 1, after PR #277 |
| E22 | Share one event reader between open streams | 2.6% of a core per stream → almost none | calculated | M | 3, only if needed |
| E23 | Refresh the dashboard from events and pause hidden tabs | up to five polls every 10 s → almost none | not measured | M | 3 |
| E24 | Compress and cache dashboard files | 285 → 74 KB, then nothing on a repeat visit | measured | S | 5 |

**E17. Delayed replies.** Linux holds back small replies for about 40 ms unless the connection asks it not to. Python's server does ask, but only when the listener was created with an explicit TCP protocol. Three places leave it out: `api/serving.py:49`, `api/activity_server.py:75` and `api/phone.py:176`. The first request on a new connection is not affected, so single commands gain nothing. The dashboard gains on every later request.

**E18. Connections.**
- *Cause:* `api/db.py` opens a new connection for each call. One open event stream opens 15 a second and costs 26% of a core across the server, PostgreSQL and Docker's port proxy. Three streams cost 84%.
- *Result:* with reused connections, one stream costs 2.6% and three cost 7%.
- *Watch out:* `DISCARD ALL` breaks the driver's prepared statements. Reset a returned connection with a rollback and `RESET ALL`.

**E19. Activity query.** `kernel/activity.py` works out eight details for every goal and then keeps 17 rows. Choosing the 17 rows first gives the same rows. PostgreSQL also spends about 20 ms compiling this query each time, so switch its JIT compiler off for these short queries.

**E20. Session checks.** Activity and the review inbox open three connections per request, and the goal event page opens four. Some of these checks also run on the server's main loop, where they hold up every other request.

**E22. Shared reader.** This only matters with several dashboards open at once. The readiness plan postpones it, and these numbers support that.

**E24. Dashboard files.** This helps phone access over a network. On the same machine the file already arrives in under 1 ms.

### Start-up and command line

| ID | Improvement | Now → after | Basis | Size | Phase |
|---|---|---|---|---|---|
| E25 | Load each command group only when it is used | `panestria ask`: 966 → about 155 ms, 106 → 34 MB | measured | M | 1 |
| E26 | Keep SQLAlchemy out of the server and Build commands | server start 600 → 490 ms, 10 MB less | measured | S | 1 |
| E27 | Compile Python files during installation | first command 2.1 → 0.9 s | measured | S | 1 |
| E28 | Make the `openai` package optional | 8 MB less of 100 MB installed | measured | S | 5 |

**E25.** `cli/main.py` imports all command groups, and with them FastAPI and Alembic, even for `version`.

**E26.** `kernel/repositories/tasks.py:9` needs one constant from a module that imports SQLAlchemy. Moving the constant is enough. Build commands drop from 399 to 295 ms.

**E28.** Only `inference/sdk_provider.py` uses this package, and nothing in the product imports that file.

### Database and disk

| ID | Improvement | Now → after | Basis | Size | Phase |
|---|---|---|---|---|---|
| E29 | Delete Build copies when a Build ends, and share the base copy | 3 to 8 full copies kept per Build → 0 | read from the code | M | 5 (readiness 2.12) |
| E30 | Check the database's health less often | 5.7% → 0.8% of a core, all day | measured | S | 1 |
| E31 | Remove old history on a schedule | about 77 MB per 100,000 events → bounded | measured growth | L | 5 (readiness 3.7) |
| E32 | Add two indexes for the activity view | with E19: 1.9 → 0.45 ms | measured | S, migration | 5 |
| E33 | Tidy the Build repository | unknown | not measured | S | 5 (readiness 2.12) |
| E34 | Document a CPU-only Ollama installation | 3.2 GB → about 36 MB | measured folder sizes | S | 5 |
| E35 | Stop adding raw test reports to git | 31 MB in each checkout, still growing | measured | S | 5 |

**E29.** A repository can be up to 32 MB, so one plan run can leave 256 MB behind. At least three of the eight copies are identical: the inventory, the worker's source and the integration base.

**E30.** `compose.yaml` checks every two seconds, forever. Use a 30-second interval and a fast check only during start-up. Fast start-up checks need Docker Engine 25 or newer.

**E31.** 111 foreign keys have no supporting index. That is harmless until rows are deleted, so add the ones the clean-up needs together with it.

**E32.** The indexes alone do nothing. They only help after E19.

**E35.** Existing evidence stays where it is. New raw reports can go to CI artifacts, with a short summary and hash in git.

### Tests and CI

| ID | Improvement | Now → after | Basis | Size | Phase |
|---|---|---|---|---|---|
| E36 | Copy a prepared test database instead of migrating a new one | 1.64 → 0.03 s, for 248 tests | measured | S | 0 |
| E37 | Run tests in parallel inside each CI lane | unknown | not measured | M | 0, trial only |
| E38 | Share one PostgreSQL container between test files | 11 files start their own | not measured | M | 0, if simple |

E36 saves about 6.7 minutes over a full run. The slowest CI job, `behavioral (platform)`, took 12 minutes in the run checked for this review and would save about 3.

## Answer quality of the new prompt

Two versions of the new prompt (E1) were compared with today's, on the CPU and on the GPU. One of them adds a one-line reminder of the task after the question. Each question was asked once per version.

- **Golden set:** the project's 52 questions, graded with the product's own grader.
- **Memory questions:** 78 new questions about an invented project, with three or six memories each. An answer is wrong if it lacks the fact, gives a replaced fact, or claims that the fact is missing. All versions got all the memories. That favours today's prompt, which has room for only about three of the six in the product.

| Correct answers | On | Today | New | New, with reminder |
|---|---|---|---|---|
| Golden set, only the memory the question needs | CPU | 49 of 52 | 49 | 49 |
| | GPU | 49 of 52 | 48 | 49 |
| Golden set, all six memories | CPU | 47 of 52 | 49 | 50 |
| | GPU | 46 of 52 | 49 | 49 |
| Memory questions | CPU | 62 of 78 | 70 | 73 |
| | GPU | 62 of 78 | 75 | 74 |

**The new prompt got more memory questions right, most reliably with the reminder.** With it, the gain is clear on both. On the CPU, 12 questions were right only with the new prompt and 1 only with today's (p = 0.003). On the GPU it was 13 against 1 (p = 0.002). Without the reminder it was 15 against 2 on the GPU (p = 0.002), but 14 against 6 on the CPU, which could still be chance (p = 0.12).

The reminder adds about 27 tokens, or about 0.3 s per question on six threads (calculated). Phase 2 starts from that version.

Most of the gain comes from one mistake: the model says that a fact is missing although the memory is right there. Out of 72 questions, that happened 15 times on the CPU and 16 on the GPU with today's prompt, and 2 to 5 times with the new ones. A model this small still makes the mistake, so Phase 2 should compare a few wordings before it settles on one.

The grading rules were fixed before any CPU answer to the memory questions was read.

One more version was tried on the GPU only: today's order with short identifiers. It got 68 of 78, and it gave the old value more often when a memory had been replaced. Changing only the identifiers is therefore not a safe shortcut.

Memories that contain hostile instructions were tested as well. Their results are not published here, because the [readiness plan](../project/PRODUCTION-READINESS-PLAN.md) keeps open security details private. Phase 2 has to repeat that test.

## Would another language help?

Mostly no. The slow parts are waiting for new processes and connections, one SQL query, and settings of a model engine that is already written in C++.

| Part | Best tool | Why |
|---|---|---|
| Activity view | SQL | 36.4 → 0.45 ms by rewriting the query and adding indexes |
| Local model | Ollama and llama.cpp, already C++ | The gains are in the prompt, threads and GPU |
| Server | Python | After the fixes it adds 11 ms to an answer that takes 2.7 s. That is the most a Rust or Go rewrite could save |
| Snapshots | git itself | One git process does in 0.17 s what 1,900 do in 6.4 s |
| JSON and hashing | Python | A typical document takes 20 µs, and hashing and encryption already run as native code |
| Command line | Python, loaded on demand | About 155 ms for `ask`. A compiled client could save most of that, at the cost of a second client to maintain |
| Sandbox launcher | possibly C or Rust | 65 to 100 ms today, 17 ms after E11, 1.4 ms if compiled |
| Dashboard | TypeScript | Already fast to load. The gain is in fewer requests |

The launcher is the only compiled piece with a measured benefit, and E11 already gets most of it. The plan treats it as a final, optional phase.

## Checked and not worth changing

| Idea | Finding |
|---|---|
| Faster HTTP server (uvloop, httptools) | A complete health request takes 0.6 ms |
| PostgreSQL memory tuning | A whole Ask spends 5 to 9 ms in the database |
| Compressing stored Asks | 6.8 KB each, so 5,000 Asks take 34 MB |
| Reusing the HTTP client to the model | Creating it takes 0.29 ms |
| Avoiding Docker's port proxy | No difference when opening a connection |
| Flash attention in the model | No difference |
| 12 model threads instead of 8 | 15% faster, for more CPU and heat |
| Caching the source-tree hash | Already done in `execution/source_digest.py` |
| Compressing the database's write-ahead log | 11.8 KB per Ask |

## How this was measured

- **Machine:** a 16-core Intel laptop with 29 GB of memory, an SSD and an RTX 4060 Laptop GPU, on mains power. Other programs were running. Repeated runs differed by about 25%, and GPU output speed by about a factor of two.
- **Server:** the real owner app on a real port with a disposable PostgreSQL 16. Only the model was replaced, by one that answers instantly. "One year of history" means 1,001 goals, 5,297 Asks and 100,000 events, all synthetic.
- **Model:** the pinned Qwen2.5 1.5B with the product's container limits and prompt renderer. Each figure is the median of eight answers. Answers were 52 to 70 tokens long, so compare whole-answer times with that in mind.
- **Git:** synthetic repositories of 200, 1,000 and 1,900 files. The fast versions produced the same file list, hashes and trees.
- **Sandbox:** the product's own runner and pinned image.

**Not measured:** a complete Build with Claude Code, because it would spend subscription quota; research on the public web; other machines; and how long the browser takes to draw the page.
