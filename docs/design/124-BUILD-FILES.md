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
- **An object of something that has a name is missing:** nothing is changed. The contents are only read when they are packed. If one is damaged,
  packing fails and all files stay.
- **Less than 1 GiB is free:** nothing is packed, because a pack needs space before the files go.
- **Git is stopped halfway,** by its time limit of ten seconds, a full disk or Ctrl-C: the incomplete pack is removed.
  This is why Panestria does not use `git maintenance`. When that is killed, it leaves a lock, and from then on it does
  nothing and reports no error.
- **It failed, or nothing became less:** the next attempt is a day later (`panestria-tidy.unfinished`), so that not
  every Build waits for the same failure.
- **Two Builds end at the same time:** one of them tidies.

A Build that is done does not fail because its repository stays untidy. `git count-objects -v` shows how it is doing.
