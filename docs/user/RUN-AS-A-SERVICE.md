# Run Panestria in the background

As a service, Panestria starts by itself and comes back after a crash. You need Linux with systemd. You do not need
to be an administrator.

## Install

First set up Panestria, so that `panestria serve` works. Stop it there with Ctrl+C. Then:

```sh
panestria service install
```

Panestria runs now, and starts again every time you log in. If you use Build, name its configuration:

```sh
panestria service install --build-config /absolute/build.json
```

**To start it with the computer, before you log in,** and to keep it when you log out, run this once:

```sh
loginctl enable-linger
```

This lets all services of your user run without a login. Panestria does not do it for you, because it changes more
than Panestria. `loginctl disable-linger` takes it back.

The database runs in Docker and is not part of the service. It has to start with the computer too.

## Look after it

| Command | What it does |
|---|---|
| `panestria service status` | Whether it runs, and whether it starts by itself |
| `panestria service logs` | What the server printed. `--follow` goes on until Ctrl+C. Your questions and answers are not in it |
| `systemctl --user stop panestria` | Stops it until the next login |
| `systemctl --user restart panestria` | Starts it again, for example after an upgrade |
| `panestria service uninstall` | Stops and removes the service. Your data stays |

`RUNNING` means that the program runs. `panestria health` tells you whether the database answers.
If `restarts` grows, read the logs.

## After a crash

It starts again after 5 seconds. If it fails again, the pause grows to 10, 20, 40 and then 60 seconds. This also gives
Docker and the database time after the computer has started. After ten starts in half an hour it gives up, and `status` says `FAILED`.
Read the logs, repair the cause, then:

```sh
systemctl --user reset-failed panestria
systemctl --user start panestria
```

## After an upgrade

If the command that you use is a link to the installed version, as `~/.local/bin/panestria` is, the service follows
the link. Then `systemctl --user restart panestria` is enough. Otherwise run `panestria service install` again.

## Only one server

One installation has one server. A second one is refused with `local_bind_unavailable`, because the port is taken. With
another port it is refused with `primary_in_use`, because the model runs only once for each user.

## If it says no

| Code | What to do |
|---|---|
| `systemd_unavailable` | There is no systemd for your user, for example in a container, or in WSL without systemd. Use `panestria serve` |
| `setup_required` | Set up Panestria first |
| `database_address_not_stored` | The service does not see `PANESTRIA_DATABASE_URL` of your terminal. Write the address into `database.url` in the folder of Panestria, and run `chmod 600` on it |
| `server_already_running` | Panestria runs in a terminal. Stop it there first |
| `service_file_not_ours` | There is a `panestria.service` that this command did not write, or that somebody changed. It is never overwritten. Move it away |
| `service_of_another_installation` | The service runs another `PANESTRIA_HOME`. Uninstall it there first |
| `service_path_unsupported` | systemd cannot start a program with a quote or a backslash in its path |
| `systemd_refused` | The message is the one of systemd. Nothing was changed |

## What the unit does

The unit is `~/.config/systemd/user/panestria.service`. It holds no password. To change it, use
`systemctl --user edit panestria`; an edited unit file is no longer replaced or removed by Panestria.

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
