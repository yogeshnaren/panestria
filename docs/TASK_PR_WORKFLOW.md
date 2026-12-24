# Task branches and pull requests

The owner requested task-based branches and PRs on 2026-10-14. Each PR should
cover one concrete outcome, include its relevant tests, and explain pending
validation. The R0 aggregate PR is already merged; use the task workflow for
current R1 work and subsequent implementation.

For an independent task:

```bash
git fetch origin
git switch -c task/<short-name> origin/main
```

For work that needs an unmerged prerequisite:

```bash
git switch -c task/<short-name> task/<prerequisite>
```

Open its PR against the prerequisite branch. State that dependency and the
merge order in the description. Review and merge the stack from the bottom up;
after merging a prerequisite, retarget the next PR to `main` and check its diff
and CI again. Preserve its ancestry so prerequisite changes disappear from the
next diff. Do not squash a stack: its downstream branches need the original
ancestry. Do not automatically merge or rewrite branches.

Task branches run CI on `pull_request` events. Other branches retain push CI.
This avoids duplicate push and PR runs for each task. CI checks the full
candidate tree, including prerequisites: one quality job (including dependency
audits), five isolated behavioral lanes, two hermeticity lanes (kernel and
platform under umask 0002 and the oldest supported Node), two wheel-install lanes
(a hash-pinned fresh install that migrates and serves, under umask 0022 and 0002)
and a coverage-floor job run
[required coverage plus relevant regressions](testing/CI_REQUIRED_COVERAGE.md).
CI-policy/migration/common changes use full coverage; local/full/manual release
regressions remain available. The aggregate `test` check requires every PR job;
JUnit and selection artifacts show the actual scope. A proven identical main
merge may reuse that passing PR result only when no lane deferred a regression;
otherwise, and for direct/unverified pushes, main runs the full profile. A
nightly scheduled run repeats the full profile on main with deeper property tests
and opens or updates a tracking issue when it fails.
See the [test audit and lane commands](testing/CI_TEST_AUDIT.md). New pushes cancel
obsolete runs for the same PR. Required live/GPU/provider cases remain separate
and must be reported explicitly; default CI is not a release gate substitute.

Preserve the original commits when organizing existing work into task PRs. A
merge from the original development history into a task branch can retain the
source hashes cited by historical evidence while producing a focused diff
against its prerequisite. Do not open another aggregate PR for the reference
development branch. Keep a task-to-PR index for the complete review sequence.

## Evidence in Git

Every checkout and every clone carries `evidence/`, almost 30 MB of it raw test reports. What is there stays there,
unchanged. New evidence is small:

- **Commit** a short `README.md` with the source commit, the commands, the environment, the counts and what was not
  checked, and results that somebody compares later, such as measurements in JSON.
- **Do not commit** raw reports: JUnit XML, logs, coverage and mutation output. CI keeps its own for seven days as
  artifacts of the run. Give the run's address and the SHA-256 of the report in the `README.md`, so that a kept copy can
  be recognized. For a run on your own computer, give the command and the SHA-256.
- **Keep** the raw report of a live run or of a run for a release gate outside Git until the gate is decided. The
  [gate evaluator](testing/TEST_EXECUTION.md) reads the actual reports.
- One file may have at most 256 KiB.

`tests/contract/test_evidence_size.py` checks the size and the endings `.xml` and `.log` of what is committed there, and
that the old reports are the same.
