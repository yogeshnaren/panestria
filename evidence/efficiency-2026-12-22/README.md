# Efficiency measurements, 2026-12-22 and 2026-12-23

These files support the [efficiency review](../../docs/reviews/EFFICIENCY-REVIEW-2026-12-22.md) and the [efficiency plan](../../docs/project/EFFICIENCY-PLAN.md).

- `RESULTS.txt` holds the raw results in ten parts. Its first lines name the source commits, the machine and the conditions.
- `scripts/` holds the scripts, saved as text so that no tool runs or checks them. They are prototypes from one session, not supported tools. Phase 0 of the plan turns the useful ones into a benchmark command.

## Run a script again

Run these commands from the repository root. `B` is a new, empty folder outside the repository.

1. Copy the scripts without the ending `.txt`:

   ```bash
   B=/tmp/panestria-perf; mkdir "$B"; for f in evidence/efficiency-2026-12-22/scripts/*.txt; do cp "$f" "$B/$(basename "$f" .txt)"; done
   ```

2. Build the dashboard, if `apps/mission-control/dist` does not exist yet: `(cd apps/mission-control && npm ci && npm run build)`.
3. Start a throwaway database with all tables, and load the addresses that it writes to `$B/env`:

   ```bash
   bash "$B/set_up.sh" "$PWD" "$B"; set -a; . "$B/env"; set +a
   ```

4. For the server scripts, start the server. `ask_overhead.sh`, `activity_phases.sh` and `idle_memory.sh` start and stop it themselves, but only after it has run once. `scale.py` adds a year of history to its database. Its memories have no valid checksum, so Ask refuses them; run `memories.py "$B" 200` before you measure Asks again. `growth.py` can stop with "Broken pipe" right after `scale.py`; start it again then.

   ```bash
   bash "$B/run_server.sh" "$PWD" "$B" "$B/work" build; sleep 5
   .venv/bin/python "$B/client.py" "$B" 60
   kill "$(cat "$B/server.pid")"
   .venv/bin/python "$B/scale.py" "$B" 1000 5000 2000
   bash "$B/activity_phases.sh" "$PWD" "$B" "$B/work" 2
   ```

5. For the model scripts, set `PERF_MODELS` to the folder of the pinned model and create the inputs. This example uses six threads and no GPU:

   ```bash
   bash "$B/make_inputs.sh" "$PWD" "$B"
   bash "$B/combined_run.sh" "$B" 6 6 0 reminder_changing
   ```

6. For `sandbox_parts.py` and `launch_time.py`, run `bash "$B/sandbox_files.sh" "$B"` first. It needs a C compiler.
7. Remove the database container. `set_up.sh` prints the command.

The first lines of every script show its arguments. All data is synthetic. The container images and the model must already be on the machine, because the scripts download nothing.

## What each script measures

| Part of `RESULTS.txt` | Scripts |
|---|---|
| **Set-up** | `set_up.sh`, `pg_up.sh`: database. `make_inputs.sh`: input of the model scripts. `sandbox_files.sh`: compiled files for the sandbox scripts. `server.py`, `run_server.sh`: the real owner app with an instant model. `scale.py`: a year of history. `memories.py`: saved memories |
| **1 and 2. Ask, speed** | `make_prompts.py`, `prompt_sizes.py`: the prompts. `combined_run.sh`, `all_speed.sh`: each prompt by thread count and on the GPU. `cold_run.sh`: first answer after unloading. `model_run.sh`, `prompts_run.sh`, `changing_run.sh`: earlier runs. Each `*_run.sh` starts the `*_inside.py` of the same name in a container without network |
| **1 and 2. Ask, quality** | `golden_prompts.py`, `memory_questions.py`: the questions. `quality_run.sh`: the answers. `golden_grade.py`, `memory_grade.py`, `quality_section.sh`: the grades. `refusal_kinds.py`: what the refusals really say |
| **1. Ask, server work** | `ask_overhead.sh`, `ask_db_time.py`, `headroom.py` (hardware check), `engine_files.py` (reading the pinned model) |
| **3. Build** | `snapshot.py`, `capture.py`: Git copies. `sandbox_parts.py`, `docker_api.py`: one sandbox command. `launch_time.py`, `launcher.c`: the launcher. `runtime_parts.py`: hashing |
| **4. Server** | `client.py`: every endpoint. `activity_sql.py`, `activity_phases.sh`: the activity view. `sse.py`: idle event streams. `conn.py`: database connections. `server_start.py`: start-up. `idle_server.py`, `idle_pair.sh`: idle memory |
| **5. Command line** | `lazy_cli.py`, `lazy_time.py`, `stub.py` |
| **6. Database and disk** | `growth.py`: disk per Ask. `health_start.sh`: health check |
| **7. Tests and CI** | `template.py`, `lane_count.py` |
| **8. Small costs** | `micro.py`: pure Python work. `small_costs.py`: HTTP client and Docker's port proxy |
| **9. Read by hand** | `model_mem_run.sh`, `model_mem.py`: memory of the model container |
| **10. Replaced** | `idle_memory.sh`: idle memory by another method |

Two scripts have no part of their own. `nplus1.py` lists database calls and process starts inside loops, as a guide for reading the code. `final_quiet.sh` ran everything that needs a quiet machine, one script after the other.

## Limits

- One laptop, with other programs running. Repeated runs differed by about 25%.
- Not measured: a complete Build with Claude Code, research on the public web, and other machines.
- Memories with hostile instructions were tested too. The cases and results are kept private, as readiness item 1.24 requires.
