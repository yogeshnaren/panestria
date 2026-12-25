# Benchmark

`make perf` measures how fast Panestria is on your computer and what it uses. `make perf-ask` measures real answers with the local model. Use both before and after a change that should make something faster.

The benchmark never runs in CI, because shared machines are too noisy for times. One test in the boundary lane runs it with tiny amounts, to prove that it still works.

## Run it

You need Docker with the two pinned images (PostgreSQL from `compose.yaml` and the sandbox's Python), Git, and Linux with cgroup v2. Nothing is downloaded. Close other programs first, and use mains power.

```bash
make perf
make perf-ask
```

Each command prints a table and writes one JSON file to `.panestria-metrics/`, which Git ignores. The file holds the commit, the machine, the load and every measure with its range.

To compare with an earlier run on the same computer:

```bash
make perf PERF="--compare .panestria-metrics/perf-20261223-190000.json"
```

To run only some parts, name them: `make perf PERF="git sandbox"`. The parts are `commands`, `server`, `git`, `sandbox`, `health` and `ask`.

`make perf-ask` needs the pinned model in `.panestria-runtime/models`, or in the folder that `PERF_MODELS` names. It also needs Ollama where the product expects it: `/usr/local/bin/ollama` and `/usr/local/lib/ollama`. It uses only the CPU and the product's default settings, except for a time limit of 60 s, so that a slow computer gets a result too. Stop Panestria first if it is running with its model.

## What it measures

| Name in the JSON file | What it is |
|---|---|
| `version`, `ask_help` | Start-up of two commands, with compiled files already written |
| `server_code` | Loading the owner app and its readiness check in a new process |
| `server_ready` | From the start of the server until its first reply |
| `idle_memory` | Memory of the idle server and its helper. Shared pages count once |
| `second_reply` | A reply without any work, on a connection that is already open |
| `activity`, `review_list`, `build_events`, `capabilities`, `local_status` | Five views, with one year of history: 1,000 Builds, 100,000 events and 5,000 Asks |
| `ask_work` | A whole Ask with a model that answers at once, so this is what the server adds. Four saved memories go into the prompt |
| `stream_cpu`, `stream_connections` | One open Build page in which nothing happens: CPU of the server, the database and Docker's port proxy, and new database connections |
| `snapshot_few`, `snapshot_many` | Git snapshot of 1,900 files in 20 folders, and in about 290 |
| `capture_few`, `capture_many` | Capture of the same files after three changes |
| `sandbox_worker`, `sandbox_final` | One trivial test in a sandbox, with a worker's limits and with those of the final check |
| `sandbox_launcher` | The step before every sandbox command that blocks the network |
| `health_check` | CPU that the database's health check uses all day |
| `answer`, `answer_cpu` | An answer of 60 tokens to a new question with three memories, and its CPU time. Answers have other lengths, so the time and CPU of the missing or extra tokens are added or taken off, at the speed of that answer |
| `answer_first_text` | From the question until the first words of that answer are here. Clients show them at once. Before Ask sent its text early, this was the time of the whole answer |
| `answer_after_break`, `answer_after_break_first_text`, `answer_after_break_cpu` | The same after the model was unloaded |
| `answer_after_writing`, `answer_after_writing_first_text`, `answer_after_writing_cpu` | The same after the model was unloaded, if the owner writes the question for four seconds in the dashboard, which loads the model meanwhile. The CPU time is that of the answer alone |

While `make perf` measures, it keeps one processor thread in six busy, and at least one. An idle laptop slows its processor down to save power, and then short work takes up to twice as long. Without this, results would depend on what else is running. The `load_after` in the JSON file includes these processes. They may also slow some work down: two runs without them measured 12 to 18% less for starting commands and the server, and for the final check's sandbox. So only compare results from the same version of the benchmark.

The value of a measure is the median of its samples. Repeated runs differ by up to 25% while other programs run, so measure at least twice before you trust a small change.

## Answer quality

A faster answer is no gain if it is worse. Before and after a change to the prompt, the model or its settings, record what the model answers:

```bash
make ask-quality
make ask-quality QUALITY="--compare .panestria-metrics/quality-20261224-090000"
```

It needs the same model and Ollama as `make perf-ask`, and uses the product's own prompt and CPU threads. It takes 10 to 60 minutes, depending on the prompt. Panestria cannot start its own model during that time. The answers go to a new folder in `.panestria-metrics/`, one file for each round:

| Round | Questions | Memories in the prompt |
|---|---|---|
| `quality` | 110 in `tests/fixtures/ask/quality-v1.json`: 60 about memories, 12 about facts that were replaced, 32 that ask for something Ask cannot do, and 6 without an answer | None, three or six, only some of which matter |
| `golden-own` | The 52 golden questions in `tests/fixtures/ask/golden-v1.json` | Those that the question needs |
| `golden-all` | The same | All of the set |

Before you decide anything:

- **Record variants.** The model gives the same answer to the same prompt, so it gets each question once. But small differences change some answers: with other invented identifiers in the prompt and more threads, the older prompt got 67 instead of 72 of the same 78 questions right. `--variant 1` and `--variant 2` ask the same questions with other identifiers and another order of the memories. Compare the sums of several variants, not two single runs.
- **Read the answers.** The grader, `src/panestria/verification/ask_eval.py`, only looks for words. It fails some good answers, for example "H₂O" where it expects "H2O". It can also pass a poor one, such as "The port is 8080. I cannot find any other port" from a model that cannot read files, or two answers in the wrong order. `--compare` shows every answer whose grade changed.
- **Choose a wording with one half of the questions and confirm it with the other.** `--half first` and `--half second` split every kind of question evenly. The same question with other memories is always in the same half. Otherwise a wording can fit the questions instead of the task.
- **Think of the context.** In the product, memories that do not fit into the default context are left out. Here every question keeps all of its own, and a prompt that is too long gets a larger context. `run.json` counts these prompts. With the older prompt they are 86 of 214, so this check treats it better than the product does.

Other options:

- `--charter` adds the assistant charter to the prompt, as the setting `include_assistant_charter` does.
- `--set FILE` asks your own questions instead, in the format of the two sets above. Keep private ones out of the repository: the output contains the questions and the answers.
- `--grade FOLDER` grades recorded answers again without the model, for example after a change to the grader.
- `--output FOLDER` chooses where the answers go. The folder must not exist yet.

If the program is killed with `kill -9`, its model keeps running. Panestria removes that container the next time it starts its own model.

## What it does not touch

It starts its own database, server and sandboxes, with invented data in a temporary folder, and removes them at the end. The owner's database, services, model cache and files stay as they are. Ctrl+C is safe.

After `kill -9`, its server still ends by itself. Remove the rest with:

```bash
docker rm -f -v $(docker ps -aq --filter label=panestria.purpose=perf)
rm -rf /tmp/panestria-perf-*
```

If it was measuring the sandbox, a stopped container whose name starts with `panestria-worker-` can remain too.

## Change it

The code is in `tools/perf/`. It measures the product through the same functions that the product uses, so most changes need no work here. If you rename or add a measure, change the table above too; a test compares them. The data that fills the database is written with SQL in `history.py`, so a migration of those tables may need a change there.
