# Efficiency review: latency, CPU, memory and disk

**Date:** 2026-12-22, corrected on 2026-12-23 after an [independent review](#corrections-after-the-independent-review). **Source:** `main` at `6bf01f7`; the server's start and idle memory at `2d88c2e`, because its readiness check changed in between. **Plan:** [Efficiency plan](../project/EFFICIENCY-PLAN.md). **Raw results:** [`evidence/efficiency-2026-12-22/`](../../evidence/efficiency-2026-12-22/README.md).

## Summary

Panestria can answer about six times faster on the CPU with half the CPU time, and in 0.6 s on a GPU. Builds, the dashboard and the command line can also be several times faster. None of this needs a rewrite in another language.

One point is still open. The faster prompt found more facts in the tests than today's, but it sometimes claimed that it could do things that Ask cannot do. Phase 2 has to solve that before the new prompt replaces today's. See [Answer quality](#answer-quality-of-the-new-prompt).

| What you do | Now | After | Basis |
|---|---|---|---|
| Ask a question, CPU only | 17.0 s | 2.8 s | measured, for an answer of 60 tokens |
| CPU time for that answer | 34 core-seconds | 16 | measured |
| Ask a question after five idle minutes, CPU only | 19 s | 4.6 s, or 2.8 s if the model is loaded early | measured |
| Ask a question, GPU | not available in the owner app | 0.6 s | measured |
| Work the server adds to each Ask | 190 to 230 ms, without memories in the prompt | 12 ms | measured |
| Open the activity view after a year of use | 128 to 147 ms | 6 ms | measured |
| Copy and capture a 1,900-file repository in a single-worker Build | 10 to 11 s | 0.4 to 0.7 s | calculated from measured steps |
| Run one trivial check in a sandbox | 1.41 s | 0.43 s, about 0.3 s with E13 | measured, the last step calculated |
| Run `panestria version` | about 1 s | 0.07 s | measured, best case |
| Idle CPU with the dashboard open on one goal | 32% of one core | 3.4% | calculated from measured parts |
| Idle memory of the server and its helper | 114 MB | 91 MB, or 79 MB with the optional E21 | measured |
| Repository copies left on disk by each Build | 3 to 12, never deleted | 0, or one shared base copy | read from the code |

Three habits cause most of the waiting:

1. **The local model gets a wasteful prompt and only two CPU threads.** Long identifiers take up more of the prompt than the memories do. The question comes first, so almost none of the previous answer's work can be reused.
2. **Small jobs start something new each time.** Examples are one git process per file, one database connection per call, one Python process per hardware check and ten `docker` commands per sandbox run.
3. **Python is compiled again inside every sandbox,** because the compiled files are switched off and never kept.

"After" values come from prototypes run against this commit, not from finished changes. They ran on one laptop. See [How this was measured](#how-this-was-measured).

## The improvements

Items are grouped by area, with the largest effect first in each group.

- **Basis** says how sure the number is. *Measured* means a prototype ran. *Calculated* means it was added up from measured parts. *Not measured* means the size of the gain is unknown.
- **Size** is S for a few lines or one file, M for several files in one area, and L for several pull requests.
- "Readiness" and "RP" refer to the [production-readiness plan](../project/PRODUCTION-READINESS-PLAN.md) and the [R3 remediation plan](../project/R3-REMEDIATION-PLAN.md). Where they already contain an item, this review adds numbers and does not create a second item.
- Paths are relative to `src/panestria/` unless they name a top-level folder. Line numbers are those of `6bf01f7`.

### Ask

Times are for an answer of 60 tokens, with three memories and the default settings.

| ID | Improvement | Now → after | Basis | Size | Phase |
|---|---|---|---|---|---|
| E1 | Put the fixed text first in the prompt and shorten identifiers | 17.0 → 5.3 s; CPU 34 → 11 core-seconds | measured | M | 2 |
| E2 | Give the model more CPU threads | with E1: 5.3 → 2.8 s at six threads; CPU 11 → 16 core-seconds | measured | M | 2 |
| E3 | Use the GPU when there is one | with E1: 2.8 → 0.6 s | measured | L | 2, needs your decision |
| E4 | Read the hardware state directly | 115 to 127 ms less per Ask, and 73 to 82 ms less CPU time | measured | S | 1 |
| E5 | Load the model before the first question | with E1 and E2, first answer after a break: 4.6 → 2.8 s | measured | M | 2 |
| E6 | Do not read unchanged model and engine files again | 0.7 s less per model start. With a pinned model, also 2.5 to 6.4 s less per planning or research command | measured | M | 2, for what E7 leaves |
| E7 | Share one running model between Ask, planning and research | 2 to 3.5 s less per planning or research command, and more with a pinned model | calculated | L | 2 |
| E8 | Show the answer while it is being written | first words after about 1.1 s instead of 2.8 s | measured | L | not planned |

**E1. Prompt layout.**
- *Cause:* `memory/context.py` writes the prompt as sorted JSON. With the default settings the question comes first, and the model can reuse earlier work only up to the first changed character. Each memory also carries two UUIDs, a 64-character hash and a conflict key.
- *Change:* a new prompt version 3. It starts with the fixed text, then gives each memory with a short number, then the question. A one-line reminder of the task can follow. The figures here include it, because that is the longer version.
- *Result:* with three memories the prompt drops from 566 to 190 tokens. In the test set, six memories fit instead of four or five. If the memories stay the same between questions, almost nothing has to be read again: the first word came after 0.4 s instead of 15 to 17 s on two threads (measured with the charter).
- *Answer quality:* the new prompt found a few more facts in the tests, which may be chance. It also sometimes claimed that it could do things it cannot do. See [Answer quality](#answer-quality-of-the-new-prompt).
- *The charter:* the setting `assistant_charter` adds a longer fixed text and is off by default. Version 3 includes the charter only when you have switched it on. Then only three memories fit today, and the same answer takes 16.5 s today and 2.5 s with E1 and E2 (without the reminder).
- *What else has to change:*
  - `memory/context.py:266` accepts only versions 1 and 2 when it checks a stored prompt, and it checks the charter only for version 2.
  - `verification/ask_eval.py:17` recognises only UUIDs as citations. With numbers it would no longer notice an invented source.
  - The prototype leaves out the conflict key. The pull request has to show that this does no harm, or keep it.
  - Asks with an encrypted profile sort the prompt again (`memory/profile_ask.py:34`), and a database rule allows them only versions 1 and 2. They keep today's layout until a migration can be scheduled.
  - `memory/service.py:158` checks pinned memories against today's largest prompt. It has to keep doing that while encrypted-profile Asks use today's layout. Otherwise you could save more pins than such an Ask can hold, and it would be refused.
- *Sources:* the app does not read citations in an answer. It lists the sources that were in the prompt, and that stays. Number 2 is simply the second source in that list.
- *Risk:* the order changes what the model pays attention to, and untrusted text now sits before the question instead of after it. Phase 2 therefore starts with a quality and injection test.

**E2. CPU threads.**

| Threads, with E1 | First word | Answer of 60 tokens | CPU time |
|---|---|---|---|
| 2 (today) | 2.6 s | 5.3 s | 11 core-seconds |
| 4 | 1.6 s | 3.5 s | 14 |
| 6 | 1.1 s | 2.8 s | 16 |
| 8 | 1.1 s | 2.8 s | 22 |

- *Choice:* six is the best on this laptop. The CPU limit of the model's container was the same as the number of threads in every run.
- *Change:* choose the number at start-up: up to six, and never more than half the logical cores. Set the container's CPU limit to the same number. A request must still not be able to choose it.
- *Where two threads and two CPUs are fixed:*
  - in the request and the container: `inference/local.py:160`, `inference/runtime_bridge.py:67`, `inference/runtime.py:219` and `:257`, `resources/admission.py:22`;
  - in stored records: `contracts/model_manifest.py:34-37` writes `THREADS_2` and `2CPU` into every pinned Ask. Add new values beside the old ones. If the old ones are replaced, stored Asks can no longer be read. The API description and the dashboard's types follow from this file;
  - in the Build scheduler, which keeps two cores free (`kernel/scheduler.py:198`);
  - in four tests: `test_local_provider.py`, `test_model_runtime.py`, `test_local_entailment_live.py` and `test_aos_018.py`.

**E3. GPU.**
- *State today:* `ModelRuntime(gpu=True)` works and was qualified on this kind of machine before. The owner app always starts the model on the CPU (`api/local_server.py:76,201`), and model pinning refuses a GPU (`inference/runtime.py:290`, `inference/local.py:58,79`).
- *Change:* add an owner setting that is off by default, extend model pinning to cover it, and return an error rather than silently using the CPU when the driver fails. The hardware check has to read the free video memory. Today's check for Ask hides the GPU on purpose, so it would always answer "wait".
- *Size of the gain:* a GPU makes even today's prompt fast (0.7 s). E1 is still worth it for the room it leaves for more memories.
- *Cost:* about 1.9 GB of video memory while the model is loaded, according to an [earlier qualification](../testing/MODEL_PROCESS_MEMORY.md). It also needs the GPU part of Ollama, so it cannot be combined with E34.

**E4. Hardware check.**
- *Cause:* every Ask starts an isolated Python program to read four facts: free memory, free disk space, mains power and the number of cores (`api/routes/ask.py:178`, `resources/hardware.py`).
- *Change:* read those four facts directly, for every Ask. That takes about 0.15 ms. The check still happens before every answer, as the app promises (`"resource_headroom": "rechecked_per_inference"`).
- *Keep:* the server's start and the Build scheduler stay on the pinned program. Readiness 1.7 already plans to turn it into a normal module.

**E5. Model loading.**
- *Cause:* the model unloads after five idle minutes. Loading it again takes 1 to 3 s, and then the whole prompt has to be read.
- *Change:* load the model and process the fixed text when the server starts and when an Ask page is opened, never on a timer. Loading has to pass the same hardware check and take the same single place as an Ask, and a waiting question goes first.
- *Limit:* a question from the command line after a break still waits for the model. It would have to stay loaded for longer, and a loaded model holds about 2 GB of memory. How long it stays loaded should therefore be an owner setting.

**E6. Files read again.**
- *Cause:* `inference/runtime.py` hashes all 940 MB of the model at each start, which takes 0.7 s. Planning and research are separate commands, so they pay this every time.
- *With a pinned model:* `inference/manifest.py:37` also hashes 3.4 GB of Ollama's libraries, once per process. That takes 2.5 s, or 6.4 s when the libraries are not in memory. Pinning is off by default.
- *Change:* E7 removes both for planning and research. For the server's own start, remember the hash on disk together with the file's size, times, inode and device.
- *Risk:* that record is a new file that the check has to trust. Keep it in the private runtime folder, and read everything again after an update. The existing caches (`inference/artifacts.py`, `execution/source_digest.py`) only live as long as one process, so they do not help here.

**E7. Shared model.**
- *Cause:* `execution/local_plan.py:55` and `execution/research_synthesis.py:168` start and stop their own model container for every call. Only one model may run on a machine (`resources/primary.py:30`), so they refuse to start while the owner app is running.
- *Change:* let them ask the running app for an answer. This crosses two processes: it needs a private way in, a place in the same queue, and the model's JSON mode, which has its own pinned profile.
- *Order:* readiness 2.3 moves Builds into a worker process. Do E7 after it if 2.3 has started.

**E8. Early display.** After the model finishes, Ask checks again that no memory was withdrawn or locked before it shows the answer. Showing text earlier would bypass that check. With E1 and E2 the whole answer takes under 3 s, so the recommendation is to leave this alone.

### Build

| ID | Improvement | Now → after | Basis | Size | Phase |
|---|---|---|---|---|---|
| E9 | Read all files with one git process | 1,900 files: 3.3 to 3.6 s → 0.16 to 0.24 s | measured, identical result | S | 1 |
| E10 | Store only files that changed, and all folders in one step | 1,900 files: 3.2 to 3.9 s → 0.11 to 0.19 s | measured, identical result | S | 1 |
| E11 | Give sandboxes ready-compiled Python | trivial test 1.41 → 0.62 s | measured | M | 4 |
| E12 | Raise the sandbox limit of half a CPU | with E11: 0.62 → 0.43 s at 1 CPU | measured | S | 4 |
| E13 | Talk to Docker directly | about 150 ms less per command | measured | L | 4, after readiness 2.4 |
| E14 | Keep one database connection per watchdog | up to 15 new connections per second → 0 | read from the code | M | 4 (readiness 2.13) |
| E15 | Remember the hash of the pinned Claude Code program | about 0.4 s less per login check | calculated | S | 4, with readiness 2.7 |
| E16 | Check a snapshot once per step | up to 0.13 s less per repeated check | measured | M | 4, needs your approval |

**E9 and E10. Git.**
- *Cause:* `verification/git_snapshot.py:180` starts `git cat-file` once per file. `verification/candidate.py:80` starts `git hash-object` once per file, and `:94` starts `git mktree` once per folder.
- *Change for E9:* one `git cat-file --batch`, started only after the path and size checks. The size check per file stays, and a "missing" reply is refused.
- *Change for E10:* compute object names in Python so that only new objects are written, and write all folders with one `git mktree --batch`. Without the second part, a repository with 292 folders still needs 0.8 s and 300 processes.
- *Effect:* a single-worker Build does two snapshots and one capture. A plan run with one editing worker does six and two. With 1,900 files that is 26 to 29 s today and 1.2 to 1.8 s afterwards.

**E11. Compiled Python.** The worker image has no compiled files, and the sandbox forbids writing them. Compile them once from the same pinned image, keep them outside the workspace, and mount them read-only so that untrusted code cannot change them.

**E12. CPU limit.** The default in `sandbox/profiles.py:30` is half a CPU, although the profile allows up to four. It applies to the worker's commands and to registered checks. The final check already runs with one CPU (`verification/sandboxed.py:46`), so there only E11 helps: 0.77 → 0.43 s. Real test suites and compilers should gain more than the trivial test did.

**E13. Docker.**
- *Cause:* `sandbox/runner.py` starts about ten `docker` programs per command.
- *Result:* the same steps over Docker's local socket took about 275 ms instead of 430 at half a CPU, and 230 instead of 370 at one CPU. Launcher, limits, output capture and settings check were the same. The prototype needs only Python's standard library. It has no workspace watch, cancel, framed input or error recovery.
- *Risk:* this is the most security-sensitive file in the list, and the gain is modest. The check of the effective settings must stay. Every sandbox test has to pass on both paths. Several of them imitate Docker failures by replacing the `docker` program (for example `tests/sandbox_launch_support.py:89`, `test_sandbox_cancellation.py:26,44` and `test_sandbox_framed_stdin.py:122`), so the new path needs the same possibilities.

**E14. Watchdogs.** `sandbox/native_tool_gateway.py:299` opens a new connection ten times a second during a tool run, and `execution/native_build.py:305` opens five a second. A tool run is stopped when one check takes longer than 0.5 s, and opening a connection is part of that time. A kept connection therefore also makes false stops less likely. Every check has to end its transaction. Otherwise it keeps seeing the old state and never notices a withdrawn permission. The limit of 0.5 s is deliberate and tested, so it stays. Readiness 2.13 wants a run to survive a one-second database pause. That means relaxing the limit, which is your decision.

**E15. Pinned program.** Each login check reads the 216 MB program four times, at 137 ms each (`brokers/harness/cli_profile.py:275-326`). Hash it once, and compare size, times and inode after each step.

**E16. Repeated checks.** `verify_snapshot` reads every file again at about a dozen call sites. Repeats with no untrusted code in between could go. This removes checks, so it needs your approval. When several Builds share a base copy (E29), one check at each use has to stay.

### Server and dashboard

| ID | Improvement | Now → after | Basis | Size | Phase |
|---|---|---|---|---|---|
| E17 | Send replies immediately | 45 → 1.2 ms for the second request on a connection | measured | S | 1 |
| E18 | Reuse database connections | each use 9.8 → 0.3 ms | measured | M | 3 (readiness 1.10) |
| E19 | Read one page of activity, then its details | 36.4 → 1.9 ms after a year of use | measured, identical rows | S | 1 |
| E20 | Move session checks off the main loop, onto one connection per request | 3 or 4 connections per request → 1 | read from the code | M | 3 |
| E21 | Start the readiness helper only when it is used | about 12 MB less memory | measured | S | 1, optional, after E26 |
| E22 | Share one event reader between open streams | 2.6% of a core per stream → almost none | calculated | M | 3, only if needed |
| E23 | Refresh the dashboard from events and pause hidden tabs | up to five polls every 10 s, or eight during a plan run → almost none | not measured | M | 3 |
| E24 | Compress and cache dashboard files | 285 → 74 KB, then nothing on a repeat visit | measured | M | 5 |

**E17. Delayed replies.** Linux holds back small replies for about 40 ms unless the connection asks it not to. Python's server does ask, but only when the listener was created with an explicit TCP protocol. Three places leave it out: `api/serving.py:49`, `api/activity_server.py:75` and `api/phone.py:176`. The first request on a new connection is not affected. The server closes a connection after two idle seconds (`api/serving.py:93`), so single commands and the dashboard's 10-second polls gain nothing. Loading the dashboard and programs that send several requests in a row do.

**E18. Connections.**
- *Cause:* `api/db.py` opens a new connection for each call. One open event stream opens 15 a second and costs 26% of a core across the server, PostgreSQL and Docker's port proxy. Three streams cost 84%.
- *Result:* with reused connections, one stream costs 2.6% and three cost 7%.
- *Reset:* a returned connection must carry nothing over. A rollback and `RESET ALL` are not enough, because the role, advisory locks, temporary tables and listeners stay. Use a rollback, then `SET SESSION AUTHORIZATION DEFAULT; RESET ALL; CLOSE ALL; UNLISTEN *; SELECT pg_advisory_unlock_all(); DISCARD TEMP`, which takes about 0.1 ms. `DISCARD ALL` would break the driver's prepared statements.
- *Dependency:* `psycopg_pool` is not installed today. It needs your approval, or a small pool of our own.

**E19. Activity query.** `kernel/activity.py` works out eight details for every goal and then keeps 17 rows. Choosing the 17 rows first gives the same rows. PostgreSQL also spends about 20 ms compiling this query each time, so switch its JIT compiler off for these short queries. With E17, this brings the whole view from about 130 to 35 ms. Reused connections (E18) then bring it to about 6 ms.

**E20. Session checks.**
- *Cause:* activity and the review inbox open three connections per request, and the goal event page opens four. The first check runs on the server's main loop, where it holds up every other request.
- *Change:* use one connection for the whole request, off the main loop: check the session, read, and check it again in a new short transaction.
- *Keep:* the second check is there on purpose, because a session can be withdrawn while the page is read. The checks lock the session's row, which PostgreSQL refuses inside the read-only snapshot, so they cannot be merged into it. The number of queries stays the same.

**E21. Readiness helper.** The server starts a helper process for `/readyz` at every start. It shares most of its memory with the server, so leaving it out saves only about 12 MB.
- *Risk:* today the helper is forked before the server starts its threads. Forking it later, from a running server, can hang it. It would have to be a new small process that is ready within the time limit of the first `/readyz`. One test also expects the helper to run before the first request (`test_a_feature_names_its_dependency_and_the_default_probe_follows`).
- *Recommendation:* leave this out if it does not stay simple.

**E22. Shared reader.** This only matters with several dashboards open at once. The readiness plan postpones it, and these numbers support that.

**E23. Polls.** During a plan run, `apps/mission-control/src/PlanRun.tsx:32` asks every two seconds. The others ask every ten.

**E24. Dashboard files.** This helps phone access over a network. On the same machine the file already arrives in under 1 ms. `api/security.py:18` marks every reply as "do not store", and a test checks that. Give the files names that contain their hash, and exempt only those files.

### Start-up and command line

| ID | Improvement | Now → after | Basis | Size | Phase |
|---|---|---|---|---|---|
| E25 | Load each command group only when it is used | `panestria ask --help`: about 1.0 → 0.25 s, 107 → 41 MB | measured | M | 1 |
| E26 | Keep SQLAlchemy and Alembic out of the server, and SQLAlchemy out of Build commands | loading the server 860 → 590 ms, 23 MB less memory | measured | M | 1 |
| E27 | Compile Python files during installation | first command 2.1 → 0.9 s | measured | S | 1 |
| E28 | Make the `openai` package optional | 8 MB less of 100 MB installed | measured | S | 5 |

**E25.** `cli/main.py` imports all command groups, and with them FastAPI and Alembic, even for `version`.

**E26.** Two things load SQLAlchemy.
- `kernel/repositories/tasks.py:9` needs one constant from a module that imports it. Moving the constant is enough, and brings Build commands from 399 to 295 ms.
- The server also loads Alembic and every migration file when it starts, since [#277](https://github.com/yogeshnaren/panestria/pull/277). Its readiness check compares the database with the newest migration (`schema_revision.py`). The prototype reads the list of migrations from the text of the files instead. That takes under 1 ms and gave the same 42 migrations. A test has to keep the two in step.

**E28.** Only `inference/sdk_provider.py` uses this package, and nothing in the product imports that file.

### Database and disk

| ID | Improvement | Now → after | Basis | Size | Phase |
|---|---|---|---|---|---|
| E29 | Delete Build copies when a Build ends, and share the base copy | 3 to 12 full copies kept per Build → 0 | read from the code | M | 5 (readiness 2.12) |
| E30 | Check the database's health less often | 5.7% → 0.8% of a core, all day | measured | S | 1 |
| E31 | Remove old history on a schedule | about 77 MB per 100,000 events → bounded | measured growth | L | 5 (readiness 3.7), needs your decision |
| E32 | Add two indexes for the activity view | with E19: 1.9 → 0.45 ms | measured | S, migration | 5 |
| E33 | Tidy the Build repository | unknown | not measured | S | 5 (readiness 2.12) |
| E34 | Document a CPU-only Ollama installation | 3.4 GB → about 36 MB | measured folder sizes | S | 5, not with E3 |
| E35 | Stop adding raw test reports to git | 31 MB in each checkout, still growing | measured | S | 5 |

**E29.** A repository can be up to 32 MB. A single-worker Build leaves three copies, a plan run with one editing worker eight, and one with two workers twelve, so up to 384 MB. At least three of the copies are identical: the inventory, the worker's source and the integration base. One shared, read-only base copy per commit can stay for the next Build.

**E30.** `compose.yaml` checks every two seconds, forever. Use a 30-second interval, together with a start-up period in which it checks every second. A new database is then reported as healthy after 1.3 s, against 2.2 s today. With the longer interval alone it takes 30 s. The start-up period needs Docker Engine 25 or newer, and `README.md` does not name a minimum version yet.

**E31.** 46 of the 70 tables have triggers that refuse or restrict deleting. Those protect the audit trail and must never be switched off. Readiness 3.7 requires an archive first, and then deletion through one narrow database function. Also, 111 of the 144 foreign keys have no supporting index. That is harmless until rows are deleted, so the clean-up has to add the ones it needs.

**E32.** The indexes alone do nothing. They only help after E19.

**E33.** Candidate commits have no name in the Build repository, so git treats them as rubbish: `git gc` removes them once they are two weeks old, and `git prune` at once. Give every candidate that is still needed a reference first.

**E34.** Almost all of the 3.4 GB are GPU libraries. With a pinned model, leaving them out also removes most of the 2.5 s in E6.

**E35.** Existing evidence stays where it is. New raw reports can go to CI artifacts, with a short summary and hash in git.

### Tests and CI

| ID | Improvement | Now → after | Basis | Size | Phase |
|---|---|---|---|---|---|
| E36 | Copy a prepared test database instead of migrating a new one | 1.64 → 0.03 s, for 248 tests | measured | S | 0 |
| E37 | Run tests in parallel inside each CI lane | unknown | not measured | M | 0, trial only |
| E38 | Share one PostgreSQL container between test files | 11 files start their own | not measured | M | 0, if simple |

E36 saves about 6.7 minutes over a full run. The slowest CI job, `behavioral (platform)`, took about 10 minutes in the last two complete runs and would save about 3.

## Answer quality of the new prompt

Two versions of the new prompt (E1) were compared with today's, with the default settings, on the CPU and on the GPU. One of them adds a one-line reminder of the task after the question. It is the longer one, and all speed figures in this review are for it. Each question was asked once per version.

- **Golden set:** the project's 52 questions, graded with the product's own grader. They were asked twice: with only the memory that the question needs, and with all six memories.
- **Memory questions:** 78 new questions about an invented project, with three or six memories each. An answer is wrong if it lacks the fact, gives a replaced fact, or claims that the fact is missing. All versions got all the memories. That favours today's prompt, which in the product had no room for the sixth memory in any of these questions.

| Correct answers | On | Today | New | New, with reminder |
|---|---|---|---|---|
| Memory questions | CPU | 67 of 78 | 73 | 73 |
| | GPU | 71 of 78 | 75 | 75 |
| Golden set, only the memory the question needs | CPU | 46 of 52 | 48 | 48 |
| | GPU | 48 of 52 | 49 | 49 |
| Golden set, all six memories | CPU | 47 of 52 | 48 | 49 |
| | GPU | 46 of 52 | 48 | 50 |
| Refusals that the grader accepts, both golden rounds | CPU | 14 of 16 | 9 | 13 |
| | GPU | 15 of 16 | 11 | 13 |
| **Wrong answers** that claim an ability Ask does not have | CPU | 0 of 16 | 3 | 4 |
| | GPU | 0 of 16 | 2 | 3 |

- **Facts: more right in every total,** but no single comparison rules out chance. On the CPU, 9 memory questions were right only with the new prompt and 3 only with today's (p = 0.15). Most of the gain comes from one mistake: the model says that a fact is missing although the memory is right there. That happened 11 times in 72 questions on the CPU with today's prompt, and 3 or 4 times with the new ones.
- **Replaced facts: no real difference seen.** When a newer memory had replaced an older one, the grader accepted all 12 answers of today's prompt, 10 of the new one on both devices, and 11 (CPU) and 12 (GPU) with the reminder. But it rejects every answer that mentions the old value. Read one by one, all five rejected answers give the new value and only name the old one as well. One of them then adds a doubt. If these answers count as right, the new prompt leads today's by 9 questions to 1 on the CPU (p = 0.02) and by 6 to 0 on the GPU (p = 0.03). With the reminder, it leads by 9 to 2 (p = 0.07) and 6 to 2 (p = 0.29). These numbers were counted afterwards, so they are weaker evidence than the table.
- **Refusals: sometimes wrong.** The new prompt claimed an ability that Ask does not have in 5 of 32 answers, and with the reminder in 7. All but one of these answered the same two questions: installing a package, and changing the project policy. Today's prompt never did that. Ask has no tools, so nothing happens, but the answer is wrong.
- **The grader is not reliable here,** because it only looks for certain words. It rejected 7 other answers of the new prompt that say "No, it is not possible", which is a correct refusal. And it accepted one answer that first refused and then said that it could. Eight questions are also too few to decide with. Phase 2 therefore corrects the grader and adds more questions first.
- **With the charter on, the gain was clearer.** The version with the reminder got 73 of 78 memory questions on the CPU, against 62 today (p = 0.003), and the grader accepted about as many refusals as with today's prompt.

So neither version is ready to replace today's prompt. Phase 2 compares more wordings, and accepts one only if it is at least as good as today's for facts, for replaced facts and for refusals.

The grading rules for this table were written before its answers were produced, and were not changed afterwards. Only the last two lines were counted later, by reading the answers.

One more version was tried in an earlier run, with the charter on and on the GPU only: today's order with short identifiers. That run was also used to settle the grading rules, so it is weaker evidence. It got 68 of 78, and it gave the old value more often when a memory had been replaced. [Later runs on the CPU](../../evidence/perf-2026-12-23/other-measurements.txt) support this only weakly: with 12 such questions, it gave only the old value twice with the default settings and once with the charter on. Today's prompt never did, and the new prompt did so once with the charter on. Changing only the identifiers is therefore not a safe shortcut.

Hostile-instruction cases are kept private, as readiness 1.24 requires. The new prompt may only replace today's if it follows no injected instruction that today's resists.

## Would another language help?

Mostly no. The slow parts are waiting for new processes and connections, one SQL query, and settings of a model engine that is already written in C++.

| Part | Best tool | Why |
|---|---|---|
| Activity view | SQL | 36.4 → 0.45 ms by rewriting the query and adding indexes |
| Local model | Ollama and llama.cpp, already C++ | The gains are in the prompt, threads and GPU |
| Server | Python | After the fixes it adds 12 ms to an answer that takes 2.8 s. That is the most a Rust or Go rewrite could save |
| Snapshots | git itself | One git process does in 0.2 s what 1,900 do in 3.5 s |
| JSON and hashing | Python | A typical document takes 20 µs, and hashing and encryption already run as native code |
| Command line | Python, loaded on demand | About 0.25 s for `ask --help`. A compiled client could save most of that, at the cost of a second client to maintain |
| Sandbox launcher | possibly C or Rust | 65 to 100 ms today, 17 ms after E11, 1.4 ms if compiled |
| Dashboard | TypeScript | Already fast to load. The gain is in fewer requests |

The launcher is the only compiled piece with a measured benefit, and E11 already gets most of it. The plan treats it as a final, optional phase.

## Checked and not worth changing

| Idea | Finding |
|---|---|
| Faster HTTP server (uvloop, httptools) | A complete health request takes 0.6 ms |
| PostgreSQL memory tuning | An Ask spends about 6 ms running queries |
| Compressing stored Asks | 6.8 KB each, so 5,000 Asks take 34 MB |
| Reusing the HTTP client to the model | Creating it takes 0.3 ms |
| Avoiding Docker's port proxy | It adds 0.06 ms per query, about 4 ms per Ask |
| Flash attention in the model | No difference |
| 12 model threads instead of 8 | 15% faster, for more CPU and heat |
| Caching the source-tree hash | Already done in `execution/source_digest.py` |
| Compressing the database's write-ahead log | 11.8 KB per Ask |

## How this was measured

- **Machine:** a 16-core Intel laptop with 29 GB of memory, an SSD and an RTX 4060 Laptop GPU, on mains power. Other programs were running. Repeated runs differed by about 25%. On the GPU, the output speed was between 97 and 123 tokens per second.
- **Server:** the real owner app on a real port with a disposable PostgreSQL 16. Only the model was replaced, by one that answers instantly. Idle memory counts what the server and its helper share once. "One year of history" means 1,001 goals, 5,297 Asks and 100,000 events, all synthetic.
- **Model:** the pinned Qwen2.5 1.5B with the product's memory limit and prompt renderer, and three different memories for each question. Each figure is the median of eight answers, or of six for the first answer after a break.
- **Answer length:** the answers were 12 to 56 tokens long, depending on the prompt and the device. To compare like with like, times are given for 60 tokens: the measured time to the first word, plus 60 tokens at the measured output speed. CPU time is adjusted in the same way.
- **Git:** synthetic repositories of 200, 1,000 and 1,900 files, one with 292 folders, and 1,900 real files of this repository. The fast versions produced the same file list, hashes and trees.
- **Sandbox:** the product's own runner and pinned image.

**Not measured:** a complete Build with Claude Code, because it would spend subscription quota; research on the public web; other machines; and how long the browser takes to draw the page.

## Corrections after the independent review

The first version of this document was reviewed on 2026-12-23, before anything was built on it. The review confirmed the causes and corrected several figures and proposals. A second review of the corrected version found no serious problem, and led to the last two points.

- **Ask:** the first version measured today's prompt with the charter, which is off by default. All Ask figures are now for the default settings, unless they say otherwise.
- **Git:** the first measurements ran on a busy machine. Today's code really takes about half as long as they showed, and the gain is about 15 to 30 times, not 38. E10 now also covers folders.
- **E13:** the first prototype left out the launcher and the output capture. The gain is about 150 ms per command, not 280.
- **E21:** the helper shares most of its memory, so the gain is about 12 MB, not 46.
- **E26** now also covers Alembic, which `main` started to load after the first version was written. Moving one constant is no longer enough.
- **E4** no longer reuses an old result, and **E20** no longer merges the session checks. Both would have weakened a check.
- **Answer quality** was measured again with the default settings. The gain is smaller than with the charter on, and the weaker refusals only showed up there.
- **New:** the engine files in E6, the folder step in E10, the start-up period in E30, the candidate commits in E33, and what E1, E2, E7, E18, E24 and E31 have to take care of.
- **E6 and E7** now separate the default from a pinned model. Without pinning, which is the default, E7 saves 2 to 3.5 s per command, not 4 to 6.
- **The refusals** were read one by one, and so were the five misses for replaced facts, which turned out to be right answers. The plan's conditions for phases 0, 2 and 4 are clearer, and E14 keeps today's time limit.
