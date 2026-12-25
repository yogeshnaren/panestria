# Changes

Versions follow [semantic versioning](https://semver.org/). Before 1.0.0, a minor version can change commands,
settings and HTTP answers. Each entry says what you have to do. Migrations of the database only go forward, so
make a [backup](docs/user/BACKUP-AND-RESTORE.md) before you upgrade.

## Not released yet

This will be the first release. It has:

- **Ask**, offline, with a model on your own computer and the memories that you saved. You see the answer while
  it is written.
- **Memory** that you save, correct and forget, on the command line and in the dashboard. Deleting for good is on
  the command line only.
- **Build** (experimental, for public code only): Claude Code works in a closed container, checks run in a second
  one, and you approve the exact difference.
- **Mission Control**, a dashboard on `127.0.0.1`, a terminal application, and commands.
- **Setup and care:** `panestria setup`, `doctor`, `explain`, `service`, `backup`, `restore` and `uninstall`.

If you used Panestria from a checkout of the repository before:

- Only if you use Build: run `panestria native qualify-build`, then `panestria build prepare-policy` and
  `panestria build confirm-policy`. Panestria does not accept confirmations of older versions.
- Only if you exported a model manifest: export it again, because the limits of the local model have changed.
- `panestria db upgrade` is needed once.
- Panestria now deletes the working copies of finished Builds. Copies that older versions left are not touched.
  [This page](docs/design/124-BUILD-FILES.md) names the folders and says when you can delete them.
- The Python package no longer brings the OpenAI SDK.
