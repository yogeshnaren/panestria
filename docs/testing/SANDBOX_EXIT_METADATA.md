# Stopped sandbox exit metadata

Hosted CI39465342810 observed the existing memory-pressure case exit137 with
Docker OOMKilled=false, producing process_failed instead of the case's required
memory_limit. The sandbox source blob was identical in the owner-terminal PR144
and its main base; the new terminal checks passed. The original failed JUnits
remain preserved. This is not permission to accept SIGKILL as an OOM proof.

After a normally observed attach/worker exit137 with no OOM flag, the controller
now briefly re-reads the exact stopped container's daemon metadata: at most four
read-only inspections within a1second window, each bounded to200ms. A later
explicit OOMKilled=true can refine the failed reason to memory_limit. If absent
or unavailable, process_failed remains. Wrong identity, a running/non-exited state
or contradictory exit metadata refuses confirmation. Known controller kills
(deadline/cancellation/output limit) do not enter this extra observation path.
No worker restart, resource widening, global container operation or outcome PASS
is added. Exact owned-container cleanup remains mandatory.

The existing real Docker memory case still requires memory_limit and an explicit
true OOM flag, bounded output/elapsed time and confirmed exact container removal.
It records before/after stopped metadata in JUnit. Real OS-process/pipe cases
separately substitute the daemon-state seam to prove a delayed explicit flag is
observed and an ordinary SIGKILL is never called OOM from its exit code alone.
Those substituted metadata observations do not constitute actual Docker evidence.

[Source-bound observations](../../evidence/sandbox-exit-observation-2026-10-20/report.json)
retain41-case transport checks and three bounded local diagnostics of the exact
memory-pressure case. Local diagnostics all had a real OOM flag already present;
they do not reproduce or prove the hosted failure's cause. The bounded re-read
handles the delayed-observation possibility conservatively. Passing full exact-
head hosted CI is still required before merging this correction or the dependent
terminal feature. Historical failed CI is never relabeled passed.

## Kernel cgroup OOM count (2026-11-26, revised 2026-12-23)

Without this change, hosted CI failed the AOS-008 memory case in 9 of 112 runs
from 2026-11-24 to 2026-12-23 11:21 UTC, 7 of them by 2026-11-27 (for example
run 45953363336: exit137, OOMKilled=false, process_failed after the bounded
re-read). A local reproduction found the cause upstream of Docker's state. In
real memory-limit kills with the case's limits on a loaded workstation, Docker
reported OOMKilled=false and emitted no `oom` event, even 1.5-2 s later, in 6
of 30 and 4 of 30 runs. (Those two batches were exploration: their rows were not
kept.) A host poller read the container's own cgroup v2 `memory.events` in every
run and saw `oom_kill 1`, including in the four Docker missed. The cgroup was removed a
few to tens of milliseconds after the count appeared, always before `docker
start --attach` returned. A later Docker re-read therefore cannot recover the
kill. containerd's cgroup v2 watcher reads `memory.events` only on inotify
notifications, which the kernel limits to one per file per 10 ms. From reading
its source (not instrumented), its forwarding goroutine can also return on the
closed error channel while the final reading is still buffered.

The controller now reads the kernel's `oom_kill` counter from the worker's own
cgroup, found by full container ID, while the worker runs. The Docker daemon
chooses the parent. The controller first tries `system.slice/docker-<id>.scope`
(systemd driver) and `docker/<id>` (cgroupfs driver) under `/sys/fs/cgroup`,
then searches the other slices and parents for the same name, four levels deep.
That covers a parent set for the whole daemon and rootless Docker. The hosted
run checked here (51298933206) used the systemd driver and `system.slice`, and
the count was read there. (An earlier revision of this section and of the code
named `/actions_job` as the parent on GitHub-hosted runners. That came from
public reports and was not checked.)

Another container's count is never used. The controller matches the full ID,
does not enter another container's cgroup, and reads only a cgroup that root or
its own user made. Any other local user can make a directory with the
container's name in their own slice, but their file is ignored.

The controller samples every millisecond while the file is changing. The kernel
increments this counter before signalling the victim, and only the OOM killer
increments it. Docker kill, deadline, cancellation, output/workspace stops and
self-SIGKILL leave it at zero, so those cases keep their reasons. Exit137 alone
still proves nothing. The receipt keeps `oom_killed` as Docker's own flag and
records the kernel count separately as `cgroup_oom_kills`. That field is None
when no reading was made: no host view of cgroup v2, a controller in a user
namespace that does not map root (Docker's cgroups have an unknown owner there,
so they are not read), or a cgroup that was gone before it was found. Then
Docker's flag alone decides, as before. Either source gives memory_limit.
process_failed remains when neither saw a kill. This replaces the earlier requirement of an explicit
Docker flag for the real memory cases. Those cases still require memory_limit
and record which source saw the kill. On a host with cgroup v2 the time and
memory cases also require that the count was read, so a parent the controller
cannot find fails the test instead of passing silently.

The read is best effort, not a guarantee: the host thread must run between the
count and the cgroup's removal, a few milliseconds. Docker's misses depend on
host load. A controller that is busy with its own Python work misses the count
more often, because its threads share one interpreter lock.

| Real memory-limit kills, 2026-12-23 | Docker's flag | Kernel count | Reported |
|---|---|---|---|
| Idle controller | 40 of 40 | 40 of 40 | memory_limit, 40 of 40 |
| Other parent (`user.slice`) | 40 of 40 | 40 of 40 | memory_limit, 40 of 40 |
| Eight at once | 60 of 60 | 60 of 60 | memory_limit, 60 of 60 |
| One busy thread in the controller | 40 of 40 | 36 of 40 | memory_limit, 40 of 40 |
| Two busy threads in the controller | 40 of 40 | 26 of 40 | memory_limit, 40 of 40 |

Docker's flag was set in every kill of these batches, so they show how often the
count is read, not that it was needed. In the source-bound batches of
2026-11-26, Docker missed 1 of 60 concurrent kills and the count classified it
memory_limit. Exploration before that, at load averages up to about 90 on 24
CPUs and without kept rows, saw 100 kills all classified memory_limit (Docker
missed 2, the count 1), and 3 of 40 reported as process_failed with the count
disabled. A wrong result needs both sources to miss the same kill, and it is
then process_failed, never a guessed memory_limit. Deadline, cancel and
self-SIGKILL runs kept their reasons with a count of zero.

Observations, limits and diagnostic scripts:
[2026-12-23](../../evidence/sandbox-cgroup-oom-2026-12-23/report.json), for the
present watcher and the last change to it, and
[2026-11-26](../../evidence/sandbox-cgroup-oom-2026-11-26/report.json), for the
first one. Both are local workstation evidence.
[What hosted CI showed](../../evidence/sandbox-cgroup-oom-2026-12-23/hosted.json)
is in a file of its own. None of them is live gate evidence.
