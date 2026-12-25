# Review a real PUBLIC Claude Build from the owner CLI

The owner CLI submits an explicit PUBLIC goal through canonical PostgreSQL state,
the admitted Claude subscription runtime, a separate Docker Bash worker, frozen
independent checks and exact owner review. It supports arbitrary task intent
within its documented bounds; it is no longer limited to the website's fixed
proposal. The website remains that separate demo.

Use a private checkout with frozen dependencies, Docker/the pinned worker image,
the existing private Claude profile and a PostgreSQL database migrated to current
head. Supply its existing credentials through `PANESTRIA_DATABASE_URL`; never
put database or provider credentials in the Build configuration. Do not run
tests against your review database. The integration suite uses its own disposable
database on 55439 and preserves owner databases/services.

Every command prints one JSON result on stdout. If it cannot confirm one, it
prints `{"status": "UNAVAILABLE", "reason": …}` on stderr instead; see
[exit codes and errors](CLI_EXIT_CODES.md).

## Prepare a fresh PUBLIC exercise

First [qualify the runtime](BUILD_RUNTIME_QUALIFICATION.md). This explicitly opts
into one PUBLIC synthetic subscription call and produces a private expiring
certificate. Requalify after package source, pinned CLI, worker image or profile
changes. A certificate alone grants no project permission.

```bash
umask 077
uv run --frozen panestria native qualify-build \
  --evidence-directory "$PWD/.panestria-runtime/native-qualification" \
  --public-subscription-smoke

uv run --frozen python tools/create_public_build_example.py \
  --directory "$HOME/panestria-public-build-review" \
  --qualification-directory "$PWD/.panestria-runtime/native-qualification"
```

Choose a fresh example directory; the helper refuses to replace one. It creates
a tiny PUBLIC source repo, a separate protected bare copy, reviewed checks,
private `build.json` and `contract.json`. It prints the expected base and goal ID.
It makes no database or provider call. Only this synthetic local source uses the
example Git identity; your configured author and existing repositories are
untouched. Keep the printed values for the commands below.

The generated owner/project scope is separate from the strict offline Ask scope.
Existing Ask services continue using their original policy. This CLI is a local
owner operation; it is not exposed as a model-callable/public API endpoint.

## Review the project grant

```bash
uv run --frozen panestria build prepare-policy \
  --config "$HOME/panestria-public-build-review/build.json" \
  --allow-public-native-build
```

Expect `PENDING`, a review ID, an effect digest and the full proposed policy.
Review it: only read/edit/Claude PUBLIC export may act; merge needs approval;
private cloud, spend, installation and deletion are not enabled. This command
creates a retained administrative policy-review record and makes no model call.
It does not approve its own proposal.

Replace `REVIEW_UUID` and `EFFECT_SHA` with that exact review's values, then
confirm it as the local owner:

```bash
uv run --frozen panestria build confirm-policy \
  --config "$HOME/panestria-public-build-review/build.json" \
  REVIEW_UUID EFFECT_SHA
```

Copy the returned `policy_ref` into `contract.json`'s `autonomy_profile_ref`.
Review that contract's intent, PUBLIC label, selected paths, zero API budget,
one attempt and required tests/path/approval checks. Keep the file private.
An incorrect digest, expired certificate or stale policy is refused. The same
prepare/confirm flow supports explicit certificate renewal; it never silently
widens another policy axis. Existing pending approvals are invalidated by a
policy change as usual.

## Submit, inspect and approve

After submission you may use the [keyboard review screen](BUILD_REVIEW_TUI.md)
instead of copying approval fields between commands. It reads the same goal,
checks and diff and requires separate confirmation of the frozen exact action.

Replace `BASE_SHA` with the helper's `expected_base`, and `GOAL_UUID` with the
contract's goal ID. Choose a stable submission key for this contract.

```bash
uv run --frozen panestria build submit \
  --config "$HOME/panestria-public-build-review/build.json" \
  --contract "$HOME/panestria-public-build-review/contract.json" \
  --select calculator.py --expected-base BASE_SHA \
  --idempotency-key public-build-review-1 --public-subscription-run

uv run --frozen panestria build status \
  --config "$HOME/panestria-public-build-review/build.json" GOAL_UUID --diff
```

The first command runs in the foreground, usually for seconds, with a hard
bounded deadline. Expect `WAITING_APPROVAL`, independent `PASS` checks, the exact
base/candidate commits, evidence hash and approval preview. Read the diff:
`calculator.py` changes from 42 to 43 and `notes/build.txt` contains
`bounded Bash build`. The protected main ref has not advanced. A worker claiming
success with incorrect code fails the independent check and creates no approval.
Failed check evidence remains inspectable through `status`.

Replace `APPROVAL_UUID`, `EFFECT_SHA` and `TASK_VERSION` with the values from
that approval. After reviewing the diff and checks:

```bash
uv run --frozen panestria build approve \
  --config "$HOME/panestria-public-build-review/build.json" \
  APPROVAL_UUID EFFECT_SHA TASK_VERSION public-build-approval-1
```

Expect `task_state: COMPLETED` only after the protected Git CAS is confirmed.
A wrong digest/version, moved base, changed verifier, revoked policy or expired
certificate cannot authorize a different merge. Approval advances only the
protected copy at `runtime/protected/OWNER_UUID/PROJECT_UUID/destination.git`.
The original `source` working checkout stays at 42. Inspect/import an approved
result into a working checkout separately; the CLI does not reset it.

Repeating `submit` with its original key returns canonical state with
`replayed: true`; it does not spend another subscription turn. An unavailable,
cancelled or uncertain invocation is not automatically retried. Inspect state
before deciding on fresh work. If a worker was stopped because the disk is
nearly full or its folder became too large, the command
[says so](../design/126-WORKSPACE-LIMIT.md#what-the-owner-sees) on the error
output. To cancel during execution, use another terminal
and the current task `row_version` from `status`:

```bash
uv run --frozen panestria build cancel \
  --config "$HOME/panestria-public-build-review/build.json" \
  GOAL_UUID TASK_VERSION
```

Revocation does not wait for the submission lock. It stops new actions; already
started effects retain their normal reconciliation semantics.

## After a crash

A Build can end in the middle: its process was killed, or the computer stopped.
Its container can then stay on the computer, and `status` still says `RUNNING`.

Start another Build with `build submit` or `plan run`, or start Mission Control with
Builds. First Panestria looks for interrupted Builds in this Build folder. For each
one it

- removes exactly the containers that were recorded for it, and no other container,
- keeps everything that was recorded: events, reports and evidence,
- gives its place back, so that another worker can start,
- sets the task to `FAILED`. `status` then shows `"reason": "build_interrupted"`.

The same start completes a plan that you cancelled, or stopped with Ctrl-C, if its
process ended before it knew how all its workers had ended. Its places are free
then, and its tasks are `CANCELLED`.

An interrupted Build does not continue. Submit the work again with a new goal ID
and a new key. The unfinished files of the worker stay in
`root/workspaces/ATTEMPT_UUID/work` until another Build is done.
If `status` says `not_found`, the Build was killed before it was recorded, and left
nothing. Repeat the same `submit`.

This happens only with proof that the old process has ended. Every Build holds a
lock on the file `root/files.lock` while it runs, and so does its Claude process.
Linux removes the lock when they end, also after `kill -9`. It does not remove it
because a computer is slow or a lease has expired. So a Build that still runs in
another terminal or server is never touched. While one runs, nothing is cleaned
up; a later start does it.

Do not delete or replace `root/files.lock` while a Build runs. Others then cannot
see that Build. It is still not touched, because Panestria also records which file
it had locked. But it may not begin more work: a plan finishes the workers that
run and stops with `build_lock_replaced`. Run the plan again for the rest.

Without the proof, everything stays as it is, and `status` shows the reason:

| Reason | What it means |
| --- | --- |
| `controller_in_another_pid_namespace` | The Build ran in a container, or in another one than now. |
| `controller_on_another_computer` | The Build folder is shared with, or came from, another computer. Or this computer was restarted and has no valid `/etc/machine-id`. |
| `controller_used_another_folder` | This is a copy of the Build folder, or `files.lock` was replaced. The original may still be in use. |
| `controller_used_another_docker` | `DOCKER_HOST` or the Docker context was a different one. Set it as it was. |
| `controller_not_recorded` | The Build is from a version of Panestria that did not record this, or the record is damaged. |
| `container_still_runs` | The computer was restarted, but the container runs. Perhaps it was another computer. |
| `container_unconfirmed`, `end_unconfirmed` | Docker or the database did not answer. The next start tries again. |
| `another_container_unconfirmed` | Not tried, because Docker did not confirm the container of another Build. The next start tries again. |

If you know that the old process has ended, `build cancel` withdraws such a Build.
Its container then stays until you remove it yourself. In a plan, the places of the
workers that had started also stay taken until a start has the proof.

## Bounds and observed validation

V1 permits PUBLIC-only context, at most 16 selected UTF-8 files / 16 KiB prompt,
one Bash job and one attempt, zero SDK money and a 30–120 second contract wall
budget (native inference at most 90 seconds). Bash output is metadata-only to
Claude. The source snapshot has the existing 2,000-file / 32 MiB limits and
rejects secret/config/link/special paths. Reviewed Python check scripts reside
alone in private `root/reviewed`, outside worker writes, with hashes pinned in
the private config. Every configured check must be required in the contract,
alongside a required path check and exact merge-policy check. Unsupported checks
are not silently treated as passing.

For a different PUBLIC source, prepare a fresh private config and separate
protected bare copy using the same layout, a reviewed independent check bundle
and an owner-authored contract. Do not classify private repositories as PUBLIC to
make this pilot accept them. The implementation does not add interactive shell
debugging, private repository cloud support or other provider agents.

At clean `966b694`, the [source-bound report](../../evidence/r1-owner-build-cli-2026-10-18/report.json)
records 9 default checks with labeled transport/certificate fixtures, including
remaining verifier wall-budget enforcement, 11 actual runtime conformance passes
and one actual owner CLI journey using the real operator-issued certificate and
Claude subscription. Earlier `7c4aef5` evidence is preserved separately. The live journey is a scripted
synthetic owner decision, not human acceptance. To repeat only the changed-path
live check after deliberate opt-in:

```bash
PANESTRIA_NATIVE_QUALIFICATION_DIRECTORY="$PWD/.panestria-runtime/native-qualification" \
  uv run --frozen pytest \
  tests/integration/test_owner_build_cli.py::test_actual_owner_cli_uses_real_operator_certificate_and_native_subscription \
  -m live -q
```

No Anthropic SDK key, OpenAI call, new credential, download, paid overflow or
fallback is used. SDK TC04 remains deferred, not passed. Full cumulative G1 and
the R3 owner trial/acceptance remain separate requirements.
