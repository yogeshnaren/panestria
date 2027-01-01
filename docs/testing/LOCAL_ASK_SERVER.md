# Run the local Ask application

Use current main after the local-server task is merged. This is the supported
offline Ask process; the R0 synthetic server and the native proposal demo are
separate. Do not start it in the owner's historical review checkout or reuse
the review database without explicitly selecting that scope.

Prerequisites: Linux/nonroot user, Docker with the existing pinned runtime image,
installed Ollama, a dedicated existing pinned public Qwen2.5 1.5B model cache,
enough free disk space and processor cores (see
[resource admission](#resource-admission)), and a dedicated current PostgreSQL database.
Nothing downloads models/images, creates provider credentials or uses paid APIs.
Missing or busy prerequisites return an error; there is no fallback, with one exception:
a [graphics card](#with-a-graphics-card) that cannot be used at the start. On battery, or
with too little free memory, the server starts, and Ask waits.

The server runs the model on the processor, unless the owner has chosen the
[graphics card](#with-a-graphics-card). A GPU `ModelRuntime` must first pass bounded, read-only CUDA compute
initialization. `gpu_initialization_unavailable` means the driver could not
initialize, find a compute device, or complete the probe within five seconds.
GPU inventory from `nvidia-smi` alone is insufficient. The controller refuses
before enumerating or changing model containers and releases its primary lease;
it does not silently switch a requested GPU run to CPU or reload driver modules.
Retry GPU qualification after the owner restores host compute availability.
An explicit CPU run has its own measured performance; it cannot establish the
GPU latency or pressure acceptance cases. A successful host probe is only a
prerequisite: actual container offload and performance still require live proof.

1. Set your existing database connection in `PANESTRIA_DATABASE_URL` outside Git.
   Apply migrations and run [explicit owner setup](LOCAL_ASK_SETUP.md). Retain
   the same owner/project UUIDs. Setup is an uncertified local-read-only scope.
2. Create a private local configuration directory (mode 700). Create a local
   loopback token with `uv run --frozen panestria local token-create --token-file
   /ABSOLUTE/PRIVATE/DIRECTORY/local.token`. It refuses overwrite and never prints
   the value. This token is unrelated to Claude/Cursor/provider credentials.
3. Save the following as a private mode-600 JSON file. Replace all placeholders
   with absolute paths and your retained UUIDs. The model cache must contain only
   its `blobs` and `manifests` directories; no personal/project files. Use a new
   private runtime directory separate from that cache and configuration.

```json
{
  "schema_version": 1,
  "owner_id": "YOUR_OWNER_UUID",
  "project_id": "YOUR_PROJECT_UUID",
  "bind_host": "127.0.0.1",
  "bind_port": 8766,
  "token_file": "/ABSOLUTE/PRIVATE/DIRECTORY/local.token",
  "model_cache": "/ABSOLUTE/PUBLIC/OLLAMA/CACHE",
  "runtime_directory": "/ABSOLUTE/PRIVATE/RUNTIME/local-ask"
}
```

4. Run the server in one terminal:

```sh
uv run --frozen panestria local serve --config /ABSOLUTE/PRIVATE/DIRECTORY/local.json
```

The command says when the server answers. If its output goes to a program or a
file, it prints one JSON line with `STARTING` at the start instead. It stays in
the foreground while you use Ask from another terminal. Ctrl+C gracefully stops its owned model/container
and socket. Closing the terminal does the same, unless `nohup` started the server.
Other listeners, models, DBs and the preserved demo are not stopped.
Port conflicts fail as `local_bind_unavailable` before a model starts. The model of
a program that still runs is preserved, and the server does not start beside it.
What a killed server left is removed; see [after a crash](#after-a-crash).
Do not use reload/multiple workers or expose/forward this loopback port publicly.

5. Ask from a second terminal using the same project UUID and token file:

```sh
uv run --frozen panestria ask 'Reply with only READY.' \
  --project YOUR_PROJECT_UUID --base-url http://127.0.0.1:8766 \
  --token-file /ABSOLUTE/PRIVATE/DIRECTORY/local.token --json
```

Expect a COMPLETED offline receipt plus the answer and actual usage/provenance.
The text appears only in this response and is not retained automatically. A
repeat of the same request ID returns its receipt without rerunning the model.
Ordinary CLI invocations generate a new request ID.

Without `--json`, a terminal shows the answer while the model writes it. The answer
is complete when the `Request: … | COMPLETED | offline` line follows. If the model,
the server or the database fails in the middle, or you press Ctrl+C, the command
says that the text above is incomplete or unconfirmed, and fails. Do not rely on
that text. If the answer reached its maximum length, the command says that it was
cut. With `--json`, or if the output goes to a file or another program, the whole
answer is written at the end, as before.

Your own program can get the text early too. Send `Accept: text/event-stream` with
`POST /v1/ask`:

| Event | Data | Meaning |
|---|---|---|
| `text` | `{"text": "..."}` | The next part of the text, at most about ten times a second. It is neither complete nor confirmed |
| `answer` | The same JSON as without this header | The complete answer with its receipt. Replace the parts by its `text` |
| `error` | The usual error body with `code` | There is no answer. Discard the parts or mark them |

Each stream ends with exactly one `answer` or `error`. If it ends without either of
them, the answer is incomplete: read `GET /v1/ask/{request_id}` before you ask
again. A request that ends before there is any text, for example a refused one or a
repeated request ID, gets the ordinary JSON reply with its ordinary status. So look
at the `Content-Type` of the reply. The server checks your access again before it
sends text. If you close the connection, the model stops. `POST /v2/ask` never sends
text early, because the profile is checked once more before its answer is published.

The server loads the model as soon as it starts, and again when you begin to
write a question in Mission Control, on the Ask page or in the terminal app. It
does not wait for this. It loads the model early only if the question then still
finds the 4.5 GB of free memory that it needs. The model leaves the memory after
five minutes in which nobody asks or writes a question. The next `panestria ask`
then has to load it first, which takes a few seconds more; the configured
model/request deadline remains enforced. Missing model or resource pressure
produces an unavailable/wait reason, never a cloud answer.

Authenticated `GET /v1/local/status` reports DB/policy/socket/admission facts.
Pairing uses the existing one-use code/session/CSRF API; stable token-derived
signing preserves sessions across restart. Rotate the local token to invalidate
them. `/healthz` is liveness. `/readyz` is 200 only when the database answers, its
schema is at the packaged head and the owned model socket accepts a connection;
the executor stays not configured ([readiness](READINESS.md)). Neither
establishes release acceptance or completed inference. All refusals and failures
have [one format](API_ERRORS.md).
Profiles are **disabled**, and no goal/Build/merge/tool routes are mounted by this
entrypoint. Owner memory/learning routes still require explicit scoped requests.

The default tests use actual PostgreSQL/TCP HTTP with explicitly labeled model
fixtures. The separate [actual CLI/runtime evidence](../../evidence/local-server-2026-10-15/report.json)
proves one synthetic real local-model Ask, CSRF, restart/session/receipt continuity,
port-conflict preservation, output redaction and owned-resource shutdown. It is
not a full A-1, browser/phone trial, measured resource peak or R1/G1/R3 pass.

```sh
uv run --frozen pytest tests/integration/test_local_server.py -q
PANESTRIA_PROFILE_TEST_MODEL_CACHE=/ABSOLUTE/PUBLIC/OLLAMA/CACHE \
  uv run --frozen pytest tests/integration/test_local_server_live.py -m live -q
```

## After a crash

If the server is killed, or the computer loses power, start the same command again.
There is nothing to remove by hand. This holds for `panestria serve` and
`panestria local serve`. The new server first cleans up:

- **The model container of the killed server, and its socket.** The container names the
  process that started it, the time when that process began, the start of the computer
  (Linux's boot ID) and the PID namespace. The server removes the container only if it
  holds the lock of the model, the container belongs to the same user, and that process
  has ended. A process ID that another program has now does not matter. A socket on
  which somebody still listens stays.
- **Questions without an answer.** Another server, also on another computer, may use
  the same database and still work on a question. So a question ends ten seconds after
  its deadline, which is at most 70 seconds after it was asked. The server does this
  while it already runs, and tries again later if the database is busy. Until then
  such a question still says `PREPARED` or `RUNNING`; new questions do not wait for it.
  Then it is `UNAVAILABLE` with the code `server_stopped_before_answer`, and has the
  same outcome record as every other question. If you repeat a request with its old
  ID, you get this receipt; the question is not asked again. Ask it with a new ID.

| Refusal | Meaning |
|---|---|
| `primary_in_use` | Another Panestria program of this user runs the model right now. Without a model: this installation has a server already |
| `existing_model_service_preserved` | There is a model container that may be in use, that belongs to another user, or that does not prove whose it is. It stays untouched. `docker ps -a --filter label=panestria.purpose=local-model` shows it |
| `model_socket_directory_not_private_or_busy` | The folder `model` in `runtime_directory` is open to other users, or something else is at the place of the socket |

In three cases the server cannot see whether the process of a container still runs, and
so refuses it. If you know that its server has ended, remove that one container with
`docker rm --force` and its ID:

- The server ran in another PID namespace, for example in a dev container that uses the
  Docker of this computer, or in another WSL distribution.
- The container runs, but names another start of a computer. Then another computer uses
  the same Docker, for example through `DOCKER_HOST` or a Docker context. After a real
  restart of this computer no model container runs, so its old one is removed.
- The container runs, and an older version of Panestria started it.

The tests kill real servers with synthetic models in real containers:

```sh
uv run --frozen pytest tests/integration/test_ask_crash_recovery.py -m "not live" -q
```

## Resource admission

The server checks the host once when it starts and again before every Ask; both
`panestria local serve` and the [owner app](OWNER_APP.md) (`panestria serve`) use
the same rules. On battery, or with too little free memory, the server starts and
prints `{"notice": "ask_waits", "code": …}` on stderr. Each question is refused with
that reason until this is over. With any other reason the startup exits. An Ask that
must wait is retried for up to five seconds, then fails with the same reason. Nothing
falls back to a cloud model.

| Check | Admitted when | Otherwise |
|---|---|---|
| Memory | at least 4.5 GiB available: the 2.5 GiB model ceiling plus a 2 GiB foreground reserve | wait, `foreground_ram_pressure` |
| Disk | at least 2 GiB free on the filesystem of `runtime_directory` **and** on that of `model_cache` | wait, `disk_pressure` |
| Memory and disk known | always required; a missing or unreadable runtime directory or model cache counts as unknown | unavailable, `capacity_unknown` |
| Power | not observed running on battery, or `allow_battery` is set | unavailable, `battery_or_power_unknown` |
| CPU | at least 4 logical cores | unavailable, `cpu_headroom_unknown_or_insufficient` |

The model runs with half of the logical cores, but at least two and at most six.
Its container may use as many CPUs. The server chooses the number when it starts,
and a request cannot change it. With `pin_model_manifest`, each Ask records it. The
Build scheduler keeps the same number of cores free for Ask, besides two for each
Build worker. If Docker itself may use fewer CPUs than this number, the model does
not start, and the server reports `model_runtime_operation_failed`.

Disk is the space your user may write (`statvfs` available blocks) on the two
directories in `local.json`, measured on every check. The PostgreSQL server's own
storage is not measured here; watch it with
[storage awareness](STORAGE_AWARENESS.md).

A desktop without a battery, and usually a virtual machine, shows no mains supply, so
its power is unknown. Ask runs there by default. To run only while AC power is
actually observed, for example on a laptop, add one Boolean to your existing
private `local.json`, keeping every other field and its mode 600:

```json
"require_ac_power": true
```

Restart the server. Unknown power is then refused at startup and before each Ask
with `power_unknown_ac_required`. Do not use this on a laptop that shows no mains
supply while it charges, as some do that are charged only through USB-C: Ask would
never run there. `cat /sys/class/power_supply/*/type` lists `Mains` if there is one.

A question uses up to six processor threads for some seconds, so by default Ask
does not answer on battery. To let it, add this instead, and restart the server:

```json
"allow_battery": true
```

Authenticated `GET /v1/local/status` reports `power_admission` as `AC_REQUIRED`,
`BATTERY_ALLOWED`, or `UNKNOWN_ALLOWED` when both settings are false or omitted.
Both together, or any value other than `true` or `false`, are rejected as
`invalid_local_configuration`.

`allow_battery` is for questions only. `panestria plan propose-local` and
`panestria research synthesize` are refused on battery in any case. While this server
runs, they use its model, and with it `require_ac_power` and the measurement of the
volumes. Otherwise they do not read the settings, allow unknown power, and take free
disk space from the hardware probe's own temporary directory.
A Build does not read the settings either: it waits with `foreground_capacity_wait` on
battery, and starts if the power is unknown.

A laptop that is charged only through USB-C may show no mains supply. Then its
battery decides: while it is discharging, the computer runs on battery. In a virtual
machine the power stays unknown, also on a laptop that runs on battery.

### With a graphics card

`"graphics_card": true` in `local.json` lets questions use the first Nvidia graphics card. `panestria setup` offers it
once to a person at a terminal, if the card has at least 3.5 GiB of memory and its driver computes; Enter alone is a no.
With `--yes` it does not ask. `panestria model graphics-card on` and `off` change it, from the next start on. After a
restore from a backup, setup asks again, because it can be another computer.

- At the start the server asks the driver. If the card cannot be used, the model runs on the processor. At
  the start, the server prints `{"notice": "graphics_card_not_used", "code": …}`, `/v1/local/status` has the code as
  `graphics_card` (otherwise `ENABLED` or `DISABLED`), and `panestria doctor` shows a problem. This differs from item E3
  of the [efficiency plan](../project/EFFICIENCY-PLAN.md), which wanted an error: one update of the driver would take the
  whole page away.
- If the driver stops working while the server runs, questions are refused with `gpu_initialization_unavailable`.
  After a restart of Panestria the model runs on the processor.
- Before a question, 3.5 GiB of the card's memory must be free, unless the model is there already. Otherwise the
  question waits up to five seconds, then fails with `gpu_pressure_or_unknown`. The rules for the computer's own memory,
  disk and power stay the same.
- Plans and research always run on the processor, because their pinned model is only defined there. Ollama then
  loads the model again, and once more for the next question, which needs the free memory of the card for that.
- It cannot be used together with `pin_model_manifest`.

The tests use a made-up card. No answer from a real card was measured with this setting.

Temperature is not observed: the pinned hardware probe has no thermal reading,
so no Ask check uses it and the manifest's `thermal_state` is always `UNKNOWN`.

### Without a model

A computer with fewer than 4 logical cores, or with less than 4.5 GiB of memory in all, never passes these checks. So
the server runs there without a model: it prints `{"notice": "ask_is_off", "code": "computer_too_small_for_model"}`,
starts no container for it, and refuses each question with this code. `/v1/local/status` has the code as
`model_refusal`, and `/readyz` does not wait for a model. The dashboard, agents, memories and single Builds work. Accepted plans
and background runs wait for ever with `foreground_capacity_wait`, because the scheduler keeps the room for Ask free
also there. Local plan drafts and research answers are refused, but their commands do not show this code. `panestria
setup` does not download the model there, and `panestria doctor` does not ask for Ollama. On a larger computer, run
`panestria setup` again.

The rules and reasons have deterministic tests without a model or database; the
server tests above cover startup and Ask refusals, a battery-less host, and a
nearly full runtime or model volume:

```sh
uv run --frozen pytest tests/unit/test_resource_admission_properties.py \
  tests/integration/test_resource_admission.py -q
```
