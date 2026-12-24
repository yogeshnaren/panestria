# Remembered hashes of the model's files

**Status:** implemented · **Plan item:** E6 in [the efficiency plan](../project/EFFICIENCY-PLAN.md)

## The problem

Every start of the local model computed the SHA-256 hash of all 940 MB of its files, which took 0.7 seconds. With a pinned model (`pin_model_manifest`), Panestria also hashed Ollama's program and libraries, 3.4 GB together. That took 2.5 seconds, or 6.4 if they were not in memory. The files hardly ever change.

[Sharing the running model](120-SHARED-LOCAL-MODEL.md) already avoids this for planning and research while the app is open. What was left is the start of the app itself, and commands that run without it.

## The solution

`inference/file_hashes.py` remembers the hash of each file in `~/.local/state/panestria/model-files.json`, together with the file's device, inode, size, modification time and change time (`ctime`). The next start reads a file only if one of these is different.

Everything else stays:

- The model's hash is still compared with the one pinned in the source code. A remembered hash only saves reading.
- A pinned model is still described completely, and a request that pins another one is still refused.
- The hashes that belong to private profiles (`inference/artifacts.py`) are not remembered on disk.

## What this trusts

| What could go wrong | What happens |
|---|---|
| A file was changed, replaced or linked elsewhere | The kernel sets a new change time or the inode differs, so the file is read again. A program can set back the modification time, but not the change time |
| Two changes within one tick of the clock | A file is only remembered if it has not changed for two seconds before it was read |
| A program already has the file open for writing. It could change a page that it has mapped without a new change time | The file is not remembered, and is read at the next start again. Panestria cannot ask this for files that belong to root, such as an installed Ollama. It then relies on their permissions: only root can write to them |
| A file changes while it is read | Its state differs at the end, so nothing is remembered |
| The power fails before Linux has written a new file to the disk. Afterwards it can have the same size and times, with zeros inside | A file is only remembered after `fsync` has confirmed that it is on the disk |
| The files are on a network, in memory or in a container's layers | They are never remembered. This also leaves out btrfs and ZFS: there, every start reads the files as before |
| The files are on a disk without a real change time, such as vfat or NTFS | Not covered. Keep the model on a Linux file system such as ext4 or XFS |
| The disk damages the file without a trace | After a week every file is read again. Before, this was noticed at the next start |
| The clock was wrong | An entry from the future, or older than a week, does not count |
| Somebody edits the record | Only this user can: the folder and the file are private, otherwise the record is ignored. Whoever can write as this user can also change Panestria, so the record is no easier way in |
| The record is damaged or missing | It is ignored, and everything is read again |

Only the holder of the model's lock reads and writes the record, so two programs never use it at once. It is replaced as a whole.

To read everything again at any time, close the app and delete the file. An app that is still open could write it back.
