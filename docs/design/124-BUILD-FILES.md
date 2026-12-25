# 124: The files that Builds leave behind

Plan items E33 and E29 of [the efficiency plan](../project/EFFICIENCY-PLAN.md), and readiness item 2.12.

## Candidates have a name (E33)

A candidate is a commit in the protected Build repository. It is on no branch, because only an exact approval may
change one. Git treats a commit without a name as rubbish: `git gc` deletes it two weeks after it was made, and
`git prune` at once. The evidence, an open review and the merge need it for longer.

So `capture_candidate` gives every candidate a name of its own: `refs/panestria/candidates/<commit>`. This is not a
branch. `git clone` and `git fetch` do not copy it, and nothing reads it to decide anything: what a review or a merge
uses is still the commit in the protected evidence.

**Every candidate keeps its name, also one that was refused or cancelled.** So Git never frees its objects by itself.
Usually that is a few kilobytes for each Build. To release one that nobody needs any more, delete its name with
`git update-ref -d refs/panestria/candidates/<commit>` in the Build repository, and run `git gc`. Its evidence stays, but
its difference can then no longer be shown.

## The repository is packed from time to time (E33)

When a Build has ended without an error, `verification/repository.py` looks how many small objects (at most 256 KiB)
are files of their own. With 500 or more, it

1. finds commits without a name and gives them one, for candidates from before this change. One that misses an object
   gets none, because with a name it would make every `git gc` fail,
2. writes all names into one file,
3. writes up to 4 MiB of the small objects into a pack, and removes the files of those that are in a pack. The next
   Build does the rest. Contents of more than 64 KiB are only compressed: to look for what they have in common can take
   Git minutes, even if they need little space.

**No object is ever deleted**, also none of an interrupted capture. Names are not deleted either. 500 is far below the
6,700 objects at which Git starts to tidy by itself, for example when somebody pushes to the repository; by then every
candidate has its name. Only a lock that a killed Git left (`refs/panestria/candidates/<commit>.lock`) can prevent that,
and only for its own candidate.

- **A repository that a Build refuses is never touched:** a link, a folder behind a link, or one with a working tree.
- **An object of something that has a name is missing:** nothing is changed. The contents are only read when they are
  packed. If one is damaged, packing fails and all files stay.
- **Less than 1 GiB is free:** nothing is packed, because a pack needs space before the files go.
- **Git is stopped halfway,** by its time limit of ten seconds, a full disk or Ctrl-C: the incomplete pack is removed.
  This is why Panestria does not use `git maintenance`. When that is killed, it leaves a lock, and from then on it does
  nothing and reports no error.
- **It failed, or nothing became less:** the next attempt is a day later (`panestria-tidy.unfinished`), so that not
  every Build waits for the same failure.
- **Two Builds end at the same time:** one of them tidies.

A Build that is done does not fail because its repository stays untidy. `git count-objects -v` shows how it is doing.

## Working files are deleted when a Build ends (E29)

A Build used to leave three copies of the project, and a plan with two workers twelve. Now `execution/build_files.py`
decides where the copies are and how long they stay.

| Folder in the Build root | What it holds | How long |
|---|---|---|
| `bases/<commit>` | One copy of a base commit, for the inventory, all workers and the integration | While `main` is at this commit |
| `workspaces/<attempt>` | The folder in which a worker works, the frozen copy for the checks, and the copies of an integration | Until the Build ends |
| `protected`, `reports` | The Build repository with every candidate, and the evidence | Never deleted |

**The shared copy cannot be trusted by its name.** Something could have changed it since the last Build. Each use
compares the names, sizes and contents of all files with Git's own listing of the commit, and a copy that differs is
replaced by a new one. It does not notice an extra empty folder or changed permissions. Nobody uses those: every
reader takes the listed files only, and their modes from Git. After that, the same checks run as with a copy of one's
own: before a worker starts, before its result is taken, and before the integration uses it. No sandbox can see this
folder.

**Every check stays (E16).** `verify_snapshot` compares all names and contents at each step: 6 times in a Build, 17
times in a plan with two workers. Leaving some of these out was planned, because each took 75 ms with 1,900 files. Now
the same comparison takes 14 ms, so nothing had to go. It lists folders with `os.scandir` and opens each file once
(never through a link in its place), instead of asking the disk several times for each file.

**What is deleted.** Every Build holds a shared lock on `files.lock`. When it ends, it asks for this lock alone. If
another Build is running, it gets nothing and deletes nothing; the other one does it later. A Build that starts
while files are deleted waits for that, at most a minute. Otherwise it deletes

- copies of commits other than the one `main` is at, because a Build only starts from `main`,
- the folder of each attempt that has ended (`SUCCEEDED`, `FAILED`, `CANCELLED` or `LOST`) and has no worker whose end
  is unknown.

It keeps anything whose name it did not make, and any folder that is not an attempt of this project in this database.
**Work that never became a candidate exists only in its folder.** So the attempts of the last Build that have no evidence
keep their folders until a Build that began later has ended.

**Some folders stay for good,** because nobody confirmed that their worker has stopped: after a Build that you cancelled,
that reached its time limit, or that lost the connection to its worker. The attempt then stays unfinished, or its worker
`UNKNOWN`. A worker's folder has up to two copies of the project, that of an integration a few more. To free the space, look into `workspaces` for work that you still need, make sure that
no Build and no `panestria-worker-*` container is running, and delete the folder by hand.

A Build that is done does not fail because something could not be deleted. The next one tries again. A worker may have
taken away the permissions of its folders; they are given back, without following links.

**Files of older versions** are not touched: `attempts`, `plan-attempts`, `plan-integration` and `plan-inventory` in
the Build root. Nothing reads them any more. To free the space, first look into them for work that you still need, make
sure that no Build is running, and delete these four folders by hand. Never delete `protected` or `reports`.
