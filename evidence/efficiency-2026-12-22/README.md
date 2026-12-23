# Efficiency measurements, 2026-12-22 and 2026-12-23

These files support the [efficiency review](../../docs/reviews/EFFICIENCY-REVIEW-2026-12-22.md) and the [efficiency plan](../../docs/project/EFFICIENCY-PLAN.md).

- `RESULTS.txt` holds the raw results in ten parts. Its first lines name the source commits, the machine and the conditions.
- `scripts/` holds the scripts, saved as text so that no tool runs or checks them. They are prototypes from one session, not supported tools. Phase 0 of the plan turns the useful ones into a benchmark command.

## Run a script again

1. Copy the scripts into an empty folder, without the ending `.txt`. The scripts call this folder `BENCH`.
2. Start a throwaway database with `pg_up.sh BENCH`. It writes its address to `BENCH/env`.
3. Set `PERF_DSN` from that file. For the model scripts, also set `PERF_MODELS` to the folder of the pinned model.
4. Run the scripts from the repository root with the project's Python. The first lines of a script show its arguments.

Everything runs against synthetic data. Remove the database container afterwards. `pg_up.sh` names it in `BENCH/env`.

## What each script measures

| Part of `RESULTS.txt` | Scripts |
|---|---|
| **Set-up** | `pg_up.sh`: database. `server.py`, `run_server.sh`: the real owner app with an instant model. `scale.py`: a year of history. `memories.py`: saved memories |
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
