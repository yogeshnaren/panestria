# 126: How much disk space a worker may take

A worker writes into a folder of this computer. Its profile says how many bytes the files there may have together:
`SandboxProfile.workspace_bytes`, 1 GiB unless a caller says otherwise. A filesystem that limits one folder needs root
rights or a special disk. So the runner follows the size of the folder, and stops a worker that passes the limit.

## How the limit is kept

- **Space is taken only by writing.** The launcher inside the container (`sandbox/no_network.py`) adds a second system
  call filter to Docker's own. With it, a request to reserve space gets the answer "not supported" (`EOPNOTSUPP`), as on
  a filesystem that cannot do it. Programs know that answer. `posix_fallocate` of the C library writes instead, which
  takes longer for large files. The filter also refuses `io_uring`, as Docker does since version 25.
- **The folder is measured four times a second,** less often if one measurement takes more than 60 ms.
- **It is measured at once when the disk has lost as much space as the folder had left.** The runner asks for the free
  space every 2 to 50 ms, the more often the less is left. That costs 2 µs. Other programs write too, so this number only
  says when to measure. It never stops a worker because of the limit.
- **The worker is killed directly,** through the list of its processes in its cgroup. Docker is then asked to stop it
  too, and only Docker's answer counts as proof that it ended. If the runner may not signal the processes, as with a
  Docker without root rights, Docker's kill is the only one, and the worker gets on for about a tenth of a second.
- **The folder is measured once more after the end.** A command that passed the limit is never a success.
- **No single file can be larger than the limit.** The kernel sees to that (`--ulimit fsize`).

The receipt says `workspace_quota_exceeded`.

## The rest of the computer

A worker with a writable folder also stops when less than 512 MiB are free on the disk, whoever took the space. The
receipt says `disk_space_low`. A Build does not begin with less than 2 GiB, so normally this is far away.

## What to expect

Measured with a limit of 64 MiB on a fast disk, while other programs were running too:

| A worker that writes as fast as it can | Bytes past the limit, usually | At most |
|---|---|---|
| One process, large files | 1 to 5 MiB | 13 MiB |
| The same through `posix_fallocate` | 1 to 3 MiB | 75 MiB |
| Four processes, 1 GiB of memory for what is not yet on the disk | 9 to 13 MiB | 86 MiB |
| One process, after it made 40,000 files | 80 to 150 MiB | 407 MiB |

The last row is larger because 40,000 files take 80 ms to measure, and the worker goes on meanwhile. The limit of
500,000 files and folders is separate; a worker that passes it is stopped too.
