# Changes

Versions follow [semantic versioning](https://semver.org/). Before 1.0.0, a minor version can change commands,
settings and HTTP answers. Each entry says what you have to do. Migrations of the database only go forward, so
make a [backup](docs/user/BACKUP-AND-RESTORE.md) before you upgrade.

## Not released yet

This will be the first release. It has:

- **Ask**, offline, with a model on your own computer and the memories that you saved. You see the answer while
  it is written.
- **Memory** that you save, correct, forget and delete for good, on the command line and in the dashboard.
- **Build** (experimental, for public code only): the commands of Claude Code run in a closed container, checks run
  in a second one, and you approve the exact difference.
- **Mission Control**, a dashboard on `127.0.0.1`, a terminal application, and commands.
- **Setup and care:** `panestria setup`, `doctor`, `explain`, `service`, `backup`, `restore` and `uninstall`.
  `panestria setup --restore` begins with the data of a backup on a new computer.

If you used Panestria from a checkout of the repository before:

- Only if you use Build: qualify the runtime and confirm the policy again, as
  [the Build guide](docs/testing/OWNER_BUILD_CLI.md) shows. This uses one call of your Claude subscription.
- Only if you exported a model manifest: export it again, because the limits of the local model have changed.
- `panestria db upgrade` is needed once.
- Panestria now deletes the working copies of finished Builds. Copies that older versions left are not touched.
  [This page](docs/design/124-BUILD-FILES.md) names the folders and says when you can delete them.
- The Python package no longer brings the OpenAI SDK.
