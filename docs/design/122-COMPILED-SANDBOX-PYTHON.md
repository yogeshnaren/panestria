# Compiled Python for sandboxes

**Status:** implemented · **Plan item:** E11 in [the efficiency plan](../project/EFFICIENCY-PLAN.md)

## The problem

The pinned worker image holds Python's standard library only as source. A sandbox has a read-only root, so Python cannot save what it compiles. Every Python process in every sandbox therefore compiled each imported module again, with a small share of the CPU. A trivial unit test took over a second, and most of that was compiling. The sandbox's own launcher is a Python program too, so every command paid for it.

## The solution

`sandbox/compiled.py` keeps one copy of the image's `/usr/local/lib/python3.12` that also has the compiled files. The runner mounts it read-only over the original.

1. A container of the pinned image copies its own library and compiles it. The container has no network, no capabilities, the user's own ID and only one writable folder.
2. Panestria computes one hash over every name, kind, permission and content of the result. It has to match `LIBRARY_SHA256`, which is part of the source code.
3. The copy moves to `~/.local/state/panestria/worker-python/` (38 MB).

`panestria sandbox prepare-image` does this after it has pulled the image. If nobody ran it, the first Build of a process does it in the background and does not wait. A lock file lets only one process at a time do it.

Without a usable copy a sandbox runs exactly as before, only slower. That is also the case for any image other than `DEFAULT_IMAGE`.

## Why the copy can be trusted

- **The content is pinned.** The expected hash is in the source code, not next to the copy. A changed, added or missing file, another permission, or a link gives another hash, and the copy is not used. The compiled files are covered as well as the sources, so nobody can place compiled code that differs from its source.
- **The compile is reproducible.** The image's own Python does it in one process with a fixed hash seed. Two computers get the same bytes. A test compiles the library again and compares it with the pinned hash.
- **A process reads the whole copy once** (0.07 s). After that it compares every file's identity, size and times, including the change time, which a program cannot set back. This takes 7 ms. A copy that changed in the last two seconds is always read again, because two changes in one tick of the clock can have the same time.
- **Only the user can write to the folder.** The copy, `worker-python` and the folder above it are checked at every use. A folder that belongs to someone else, that others can change, that is a link, or that is on a disk without permission to run programs is refused. Anyone who can write as this user can also change Panestria itself.
- **A worker cannot change it.** The mount is read-only. The runner compares the container's actual mounts with the expected ones before the container starts. A missing or writable mount stops the launch.
- **The seccomp profile, capabilities, limits and network of the sandbox are unchanged.**

**One limit:** after the first read, a process that runs for a long time relies on the files' times. It does not notice a disk that returns other bytes for an unchanged file. The files of the Docker image have the same limit.

## A copy that a sandbox still uses

A running sandbox reads the copy through its mount. If the files disappeared, its imports would fail, and a check could report something else than it should. Panestria therefore never deletes a damaged copy when it makes a new one. It moves the old one into a folder `.old-…` beside it and deletes that after an hour, at a later preparation. A sandbox runs for at most 15 minutes.

`UNCHECKED_HASH` means that Python does not compare a compiled file with its source at import. The hash above already did, for both.

## What else was considered

| Option | Why not |
|---|---|
| A cache folder with `PYTHONPYCACHEPREFIX` | `py_compile` in a worker would then write to the read-only cache and fail, and `python -I` ignores the variable |
| The library as a ZIP file | `__file__` changes, and programs that read files next to a module break |
| A new image with compiled files | It needs a registry and a build that everyone trusts. The pinned official image stays the only download |
| Writable cache in each sandbox | Every sandbox still compiles once |

## When the image changes

`DEFAULT_IMAGE`, `LIBRARY` and `LIBRARY_SHA256` belong together. After a change of the image or of `_COMPILE`:

1. Run `pytest tests/integration/test_compiled_python.py`. It fails because the hash is an old one.
2. Compile the library twice, on two computers if possible, and compare the results of `library_sha256`.
3. Write the new hash into the source code in the same pull request.

Copies for older images are in folders with other names. You can delete them, and the whole `worker-python` folder, while no Build is running.
