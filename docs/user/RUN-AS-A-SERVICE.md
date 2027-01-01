# Run Panestria in the background

As a service, Panestria starts by itself and comes back after a crash. You need Linux with systemd. You do not need
to be an administrator.

## Install

First set up Panestria, so that `panestria serve` works. Stop it there with Ctrl+C. Then:

```sh
panestria service install
```

Panestria runs now, and starts again every time you log in. If you use Build, name its configuration once:

```sh
panestria service install --build-config /absolute/build.json
```

A later `install` without this option keeps Build. To run without Build again, run `panestria service uninstall`
and then `panestria service install`.

`install` waits up to 20 seconds until the server answers. `RUNNING` and exit code 0 mean that it does. With any
other state the exit code is 1: the service is installed, but look at `panestria service logs`.

**To start it with the computer, before you log in,** and to keep it when you log out, run this once:

```sh
loginctl enable-linger
```

This lets all services of your user run without a login. Panestria does not do it for you, because it changes more
than Panestria. `loginctl disable-linger` takes it back.

**The database** runs in Docker and is not part of the service. It has to start with the computer, too:

- Docker has to. It does on Debian and Ubuntu. Elsewhere, run `sudo systemctl enable docker` once.
- The container of the database has to. The one that `panestria setup` has made does. For another one, run
  `docker update --restart unless-stopped NAME` once. `docker ps` shows its name.

## Look after it

| Command | What it does |
|---|---|
| `panestria service status` | Whether it runs, for which installation, and whether it starts by itself |
| `panestria service logs` | What the server printed. `--follow` goes on until Ctrl+C. Your questions and answers are not in it |
| `systemctl --user stop panestria` | Stops it until the next login |
| `systemctl --user restart panestria` | Starts it again |
| `panestria service uninstall` | Stops and removes the service. Your data stays |

`RUNNING` in `status` means that the program runs. `panestria health` tells you whether the database answers.
If `restarts` grows, read the logs. `last_exit_code` is empty while the server runs, and if a signal ended it.

On battery, or with too little free memory, the service runs, but Ask refuses questions until this is over. See
[resource admission](../testing/LOCAL_ASK_SERVER.md#resource-admission).

## After a crash

It starts again after 5 seconds. If it fails again, the pause grows to 10, 20, 40 and then 60 seconds. This also gives
Docker and the database time after the computer has started. The pause is short again only after a start by hand. So
if it has failed a few times, a single crash days later can also mean a pause of 60 seconds.

After ten starts in half an hour it gives up, and `status` says `FAILED`. Starts by hand count, too. Read the logs and
repair the cause:

| Cause | What to do |
|---|---|
| The log says `disk_pressure` | Less than 2 GB are free where Panestria keeps its data or its model. Make room |
| The log says `cpu_headroom_unknown_or_insufficient` | The number of processor cores cannot be read. `panestria doctor` shows it |
| The log says `database_unavailable` | The database did not start, or not in time. See [install](#install) |
| The log says `model_runtime_operation_failed` | Docker does not answer. It did not start, or not in time: see [install](#install). Or `DOCKER_HOST` is set only in your terminal: see below |
| The log says `model_runtime_unavailable` | The program `docker` is not found. It is in a folder such as `~/bin` that only your terminal knows: see below |

Then start it again:

```sh
systemctl --user reset-failed panestria
systemctl --user start panestria
```

**What only your terminal knows** is not known to a service. Run `systemctl --user edit panestria` and add what is
missing. The comments in the file say where. For example:

```ini
[Service]
Environment="DOCKER_HOST=unix:///run/user/1000/docker.sock"
Environment="PATH=/home/you/bin:/usr/local/bin:/usr/bin:/bin"
```

## After an upgrade

First end other programs of Panestria, for example the terminal application or a Build. Then:

```sh
panestria backup
panestria db upgrade
panestria service install
```

[The backup](BACKUP-AND-RESTORE.md) is the only way back, because a database that was upgraded does not work with the old
version. `panestria db upgrade` changes nothing if the new version needs no change of the database. The last command
restarts the server, so that the new version runs. If you go back to the backup, everything that you saved after it is
missing there. If `panestria db upgrade` ends with `migration_lock_timeout`, something else used the database: run it again.

Without the service, stop the server with Ctrl+C first, run the first two commands, and start it again with
`panestria serve`.

If the command that you use is a link to the installed version, as `~/.local/bin/panestria` is, the service follows
the link. Then the new version also runs after the next login.

## Only one server

One installation has one server. A second one is refused with `local_bind_unavailable`, because the port is taken. With
another port it is refused with `primary_in_use`, because the model runs only once for each user. On a
computer that is too small for the model, this is so for each installation.

There is also only one service for each user. If you have two installations, `status` names the one that it runs.

## If it says no

| Code | What to do |
|---|---|
| `systemd_unavailable` | There is no systemd for your user, for example in a container, or in WSL without systemd. Use `panestria serve` |
| `setup_required` | Set up Panestria first |
| `database_address_not_stored` | The service does not see `PANESTRIA_DATABASE_URL` of your terminal. Write the address into `database.url` in the folder of Panestria, and run `chmod 600` on it |
| `build_configuration_unavailable` | The configuration of Build is gone: the one that you named with `--build-config`, or the one of the last `install`. Name the right one. To run without Build, uninstall and install again |
| `server_already_running` | Another program uses the port, for example `panestria serve` in a terminal. Stop it, then install again |
| `service_program_unavailable` | The program `panestria` is missing in its installation, or cannot be run. Install Panestria again |
| `service_file_not_ours` | There is a `panestria.service` that this command did not write, or that somebody changed. It is never overwritten. Run `systemctl --user disable --now panestria` first, and only then move the file away. Without its file, the server would run on |
| `service_file_missing` | Somebody moved the file away while the server was running. Run `systemctl --user stop panestria` |
| `service_file_elsewhere` | systemd has a `panestria.service` in another folder. The usual reason is an `XDG_CONFIG_HOME` that is set only in this terminal: run `unset XDG_CONFIG_HOME` |
| `service_file_appeared` | Somebody wrote the file at the same moment, for example a second `install`. Look at `panestria service status` |
| `service_file_unavailable` | The file cannot be written. Is the disk full, or does the folder belong to somebody else? |
| `service_of_another_installation` | The service runs another `PANESTRIA_HOME`. The message has the command that uninstalls it |
| `service_path_unsupported` | systemd cannot start a program with a quote or a backslash in its path |
| `systemd_refused` | The message is the one of systemd. The file is as it was before, but the server may have been stopped: look at `panestria service status`. If it says that the unit file does not exist, `XDG_CONFIG_HOME` is set only in this terminal: run `unset XDG_CONFIG_HOME` |
| `systemd_no_answer` | systemd did not finish within three minutes. Look at `systemctl --user status panestria`, then try again |

## What the unit does

The unit is `~/.config/systemd/user/panestria.service`. It holds no password. To change it, use
`systemctl --user edit panestria`; an edited unit file is no longer replaced or removed by Panestria.

Your changes from `systemctl --user edit` are in the folder `~/.config/systemd/user/panestria.service.d`. They stay
after `panestria service uninstall`, and count again after the next `install`. If you do not want them, delete the folder.

It stops the server with SIGTERM and waits up to two minutes, because the server stops the model first.

These options take away what Panestria never needs: `NoNewPrivileges`, `UMask=0077`, `RestrictAddressFamilies`,
`RestrictNamespaces`, `RestrictRealtime`, `RestrictSUIDSGID`, `LockPersonality`, `SystemCallArchitectures`.
They are a small help only. Who can use Docker can do almost everything on a computer, and Panestria needs Docker.

These are left out:

| Option | Why |
|---|---|
| `PrivateTmp` | Panestria gives folders in `/tmp` to Docker. Docker would look for them in the real `/tmp` and not find them |
| `ProtectSystem`, `ProtectHome`, `ReadWritePaths`, `PrivateDevices` and other options that change what is mounted | A user's systemd can apply them only in a user namespace, which some distributions forbid. Your repositories can be anywhere in your home folder |
| `PrivateUsers` | The access to Docker depends on your real user and group |
| `PrivateNetwork`, `IPAddressDeny` | Panestria needs the database, your browser and, for Build, the internet |
| `MemoryDenyWriteExecute` | Python libraries and the programs that Panestria starts may make code while they run |
| `SystemCallFilter` | Docker's program and Git need different calls in every version. A forgotten one would stop Panestria after an update |
| `CapabilityBoundingSet` | A program of a normal user has no capabilities to give up |
| `MemoryMax`, `CPUQuota`, `TasksMax` | The model runs in its own container, which has limits already |
| `LimitCORE` | The server itself forbids core files |
