# 124: The files that Builds leave behind

Plan items E33 and E29 of [the efficiency plan](../project/EFFICIENCY-PLAN.md), and readiness item 2.12.

## Candidates have a name (E33)

A candidate is a commit in the protected Build repository. It is on no branch, because only an exact approval may
change one. Git treats a commit without a name as rubbish: `git gc` deletes it two weeks after it was made, and
`git prune` at once. The evidence, an open review and the merge need it for longer.

So `capture_candidate` gives every candidate a name of its own: `refs/panestria/candidates/<commit>`. This is not a
branch. `git clone` and `git fetch` do not copy it, and nothing reads it to decide anything: what a review or a merge
uses is still the commit in the protected evidence.

At the end of a Build, `verification/repository.py` looks how many objects are files of their own. With 500 or more, it

1. finds commits without a name and gives them one, for candidates from before this change,
2. writes the objects into a pack and removes the files of those that are in a pack,
3. writes all names into one file.

**No object is ever deleted**, also none of an interrupted capture. Names are not deleted either. 500 is far below the
6,700 objects at which Git starts to tidy by itself, for example when somebody pushes to the repository; by then every
candidate has its name.

If step 1 finds a damaged repository, nothing is changed. A Build that is done does not fail because the repository
stays untidy. Two Builds that tidy at the same time do no harm: Git's own locks let one of them do each step.
