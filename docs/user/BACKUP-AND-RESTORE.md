# Back up Panestria and bring it back

A backup is one file. It holds your database and settings. If you use Build or research, name their configuration,
and it holds their files too.

## Make a backup

```sh
panestria backup
```

Panestria may keep running. The file goes to `~/.local/share/panestria/backups/`, with the time in its name.
`--output FILE` chooses another place. A backup never replaces a file that is already there.

**Build and research keep files outside of the database.** Name the configuration of each one that you use:

```sh
panestria backup --build-config /absolute/build.json --research-config /absolute/research.json
```

`--research-config` takes any of the configurations of research: for collecting, for drafts, or for questions from
the dashboard. All of them name the folder of research. Only the file that you name is in the backup. If you have
others for the same folder, copy them yourself.

The folder of research may not be inside the folder of Build, or the other way round (`backup_folders_overlap`). Then
move one of them, and write its new place into its configuration as `root`.

**Of your work with agents, only the history is in it.** The sign-ins and the copies of your projects are not. So after
you have brought a backup back on another computer, you can read what an agent did, but it cannot go on with it.

**Read the `notices` in the answer.** If the database names files that are not in the backup, a notice says so. A notice
also says if this is a bad moment, because workers of a Build plan are running. Then make another backup when the plan
has ended.

Copy the file to another disk. A backup on the same disk does not help when that disk breaks.

**Keep the file private.** It is not encrypted. It holds your memory and corrections, the texts of your Build tasks,
your training examples with question and answer, your questions if you use research, your code if you use Build, and the
token of your server. Only you can read the file that Panestria writes. A
USB stick or a cloud folder may not keep that protection, so think about who can get at it there.

`panestria backup` cannot write to a disk that knows no private files, for example most USB sticks
(`backup_folder_not_private`). Make the backup on your own disk and copy it to the stick.

## Check a backup

```sh
panestria backup verify FILE
```

This compares every part with its checksum and lets PostgreSQL read the whole dump. It changes nothing.
`panestria backup` does the same check before it gives the file its name.

## What is in the file

| In the file | Not in the file |
|---|---|
| The whole database | The model and the Docker images. They can be downloaded again |
| `local.json` and the token | `database.url`, because it has the password of the database |
| With `--build-config`: that configuration, the evidence and the Build repository | Folders in which a Build was still working |
| With `--research-config`: that configuration, and the questions, sources and drafts of research | The key of an encrypted profile. It stays in the keyring of your computer. Without it, a restored profile cannot be opened |
| | Certificates, the login of Claude Code, and other files that you made for Build, research or your phone |

## Bring a backup back

**Use only a backup that you made yourself.** Somebody else's file can do more than put wrong things into your database.
PostgreSQL runs what is in the file. With the database of `compose.yaml` it can start programs on the database server
and read every other database there. Panestria cannot see whether a file does that. The checksums protect you from
damage, not from a person.

### On a new computer

[Install Panestria](GETTING-STARTED.md) in the same version or a newer one. Then, instead of `panestria setup`:

```sh
panestria setup --restore FILE
```

This does everything that `setup` does, and brings your data and your settings back. It asks before it downloads
anything. You can interrupt it at any time and run the same command again; it goes on where it stopped. Then read what it
says about the backup, start Panestria, and pair your browser and your phone again.

It never replaces an installation that is already there. Then, or if the file is damaged or comes from a newer Panestria,
it stops before it makes or downloads anything.

If the backup has files of Build or research, they go into the installation folder: to `build` with `build.json`, and to
`research` with `research.json`. If something else is there, it says so before it makes or downloads anything.
`panestria uninstall --delete-data` leaves these files there, and names them, because your later work can be in them. If you
do not need them, delete them yourself.

If another program uses the port of the old installation, add `--port` with another number.

### Into a database that you name

This is for going back to a backup on the same computer, and for a database that you look after yourself.

1. Stop Panestria. If it runs [as a service](RUN-AS-A-SERVICE.md): `systemctl --user stop panestria`.
2. Name an empty database, or one that does not exist yet: see [below](#get-an-empty-database).
3. Restore:

   ```sh
   panestria restore FILE
   ```

   If the backup has files of Build or research, also say where they go. The answer `restore_places_required` shows
   where they were:

   ```sh
   panestria restore FILE \
     --build-config /absolute/build.json --build-root /absolute/build-folder \
     --research-config /absolute/research.json --research-root /absolute/research-folder
   ```

4. Read the `notices` in the answer. Then start Panestria and pair your browser and your phone again.

Panestria never writes over data or files that are there. It restores into a new database, checks it, puts the files in
their place, and only then gives the new database the name of yours.

If the folder of Build or research is already there, for example because only the database was lost, it is accepted if
every file of the backup is in it unchanged. Other files in it stay, and a notice names one of them.

A backup of an older Panestria is brought up to date. A backup of a newer one is refused: install that version first.

### Get an empty database

The address of the database is in `~/.local/share/panestria/database.url`, or in `PANESTRIA_DATABASE_URL`. The word
after the last `/` is the name of the database. If the PostgreSQL server has no database with this name, the restore
creates it. So you never have to delete your old data first:

- **To go back to a backup**, change that last word to a new name, for example `panestria_2`. The old database stays
  as it is. Delete it when you are sure that you do not need it. The folder of Build has probably changed since the
  backup. So also name a new place for it and for its configuration.
- **On a new computer with a PostgreSQL server of your own**, write its address into `database.url` (only you may read
  this file: `chmod 600`). Then use [`panestria setup --restore`](#on-a-new-computer) all the same; it makes no
  database of its own.

### If you stop it, or the power fails

- **You press Ctrl+C.** Before the last step, nothing has changed. The last step is short, and Ctrl+C does not stop it.
- **The program is killed or the power fails.** Restore again, with the same options. Files that are already in their
  place are accepted. If the answer is now `restore_database_not_empty`, the first restore was already complete.

The next restore into the same places deletes what a killed one has left: an unfinished database, a hidden folder whose
name ends with `.restoring`, and hidden files whose names end with `.panestria-restoring`. `panestria uninstall
--delete-data` deletes them too, as far as they are in the installation folder or belong to the database that
`database.url` names. Otherwise, if you do not restore again, delete them yourself. One of the files can be a copy of the
token. A folder with such a name that no
restore has made stays, and the restore stops. An empty database with `_restore_` in its name may stay. You can delete it.

### What is different after a restore

Everything is as it was when you made the backup. So **what you deleted, withdrew or revoked later is back.**
Delete it again.

Some things must not happen twice. A restore ends them:

- **Changes that were about to be made**, for example a merge. They may have happened after the backup, so Panestria
  does not repeat them. Their work stays "reconciling". Look into the repository yourself. If the merge is
  not there, start the work again as a new Build: **no command can finish the old one yet.**
- **Running tasks and questions.** They do not go on by themselves. Ask the question again, or start a new Build.
- **Open approvals.** Panestria asks you again. The restore tells you if some cannot be ended.
- **Browser and phone sessions, and pairing codes.**

Background work that was waiting stays in its queue, and the restore tells you how much. It may have run after the backup.
Look at `panestria background list` before you run it.

### Plans with several workers

Two workers of Build plans can hold a place at the same time. A place becomes free only when it is certain that its
worker has stopped.

- **The plan was waiting for you**, for example after a conflict. It still waits. Use `panestria plan release-returned`,
  `plan revise` and `plan cancel` as before.
- **Workers were running when the backup was made.** After the restore nobody can confirm that they have stopped. **They
  keep their places, and no command can free them.** You can cancel the plan, but it stays "cancel requested". With one
  place lost, only one worker can run at a time. With two, no plan can start a worker. In both cases no background work
  runs. If Mission Control had started the plan, it starts no other plan of this project. Single Builds, questions,
  memory and research are not affected.

The restore counts these places: `places_held` is all of them, `places_lost` those that nobody can free. If you need plans
or background work, restore a backup from a time when no plan was running.

## Before an upgrade

An upgrade of the database cannot be undone. The way back is a backup that you made **before** it:

```sh
panestria db status    # Is an upgrade waiting? Then it also advises a backup
panestria backup
panestria db upgrade
```

`panestria db upgrade` does not wait or ask. It repeats the advice, but then it is already upgrading.

## If it says no

`panestria setup --restore` says in words what is wrong and what to do. With `--json` it has these codes too, and some
of its own:

| Code | What to do |
|---|---|
| `installation_has_data` | There is an installation already. `panestria setup` goes on with it. To replace it, delete it first with `panestria uninstall --delete-data` |
| `restore_not_finished` | An interrupted `setup --restore` has to end first. The message has the command |
| `project_already_chosen` | Leave out `--project`. The project comes from the backup |
| `backup_file_name_invalid` | Give the file another name, without line breaks and other characters that are not text |
| `database_access_refused` | Your database server runs, but it does not accept the user or the password in `database.url` |

For the other commands:

A refused backup leaves no file. A refused restore has changed nothing, unless the connection broke at the last moment:
then restore again, as after a power cut. `path` in the answer names the file or folder.

| Code | What to do |
|---|---|
| `docker_unavailable` | Start Docker. Panestria uses the PostgreSQL programs of its database image |
| `postgres_image_missing` | The image is not on this computer. Start the database of Panestria once; a backup never downloads anything |
| `database_unavailable` | Start the database. If it runs, the address is wrong: the computer, the port, the user or the password |
| `invalid_database_url` | There is no address of a database, or it is not complete. It needs a user, a password with at least 8 characters, a computer and the name of the database |
| `database_version_not_supported` | The server is newer than PostgreSQL 16 |
| `database_password_not_supported` | Choose a password without a line break |
| `database_has_no_schema` | This is not a database of Panestria, or it is new. Look at the address |
| `setup_required` | This computer has no `local.json`. Name yours with `--config` |
| `invalid_local_configuration`, `invalid_build_configuration`, `invalid_research_configuration`, `local_file_must_be_private`, `local_file_size_limit`, `local_file_unavailable` | A settings file or the token is missing, is not valid, or others can read it (`chmod 600`) |
| `database_of_another_installation`, `database_address_required_for_these_settings`, `build_of_another_installation`, `research_of_another_installation` | The database does not know the owner and project of these settings. Often `PANESTRIA_DATABASE_URL` of the terminal names another database |
| `stored_database_address_differs` | `PANESTRIA_DATABASE_URL` and `database.url` name two databases. Unset the first, or restore into another folder with `PANESTRIA_HOME` |

For a backup:

| Code | What to do |
|---|---|
| `backup_disk_full` | There is no space for the backup. Make space, or use `--output` on another disk. It has to be one with private files, so not a USB stick |
| `backup_folder_not_private` | Others could read the file there. Make the backup on your own disk and copy it |
| `backup_folder_unavailable` | The folder for the backup is not there, or you may not write into it |
| `backup_write_failed` | The disk had an error. Use another one |
| `backup_file_exists` | Choose another name |
| `backup_folders_overlap` | The folders of Build and research are inside each other, or they are the same. Move one of them, and write its new place into its configuration as `root` |
| `backup_too_many_files` | Build and research together have more than 500,000 files. A backup cannot hold them |
| `build_folder_unavailable`, `research_folder_unavailable` | The folder in the configuration is not there |
| `folder_file_unreadable` | You may not read this file, or the disk had an error |
| `folder_has_unexpected_file` | There is a link or something else that does not belong into the folder. Move it away |
| `build_repository_changed` | Git tidied the repository meanwhile. Make the backup again |
| `database_dump_failed` | The database stopped, or something else blocked it for a minute. Make the backup again |

For a check or a restore:

| Code | What to do |
|---|---|
| `backup_file_unavailable` | There is no such file, or you may not read it |
| `backup_damaged`, `backup_dump_unreadable`, `restored_database_differs` | The file is not complete or was changed. Use another backup |
| `backup_unsafe_name`, `backup_unsafe_entry`, `backup_too_large` | Panestria did not make this file. Do not use it |
| `migration_failed`, `migration_statement_timeout` | The older backup could not be brought up to date. See [the codes of an upgrade](../testing/MIGRATION_SAFETY.md) |
| `backup_schema_newer_than_package` | Install the version of Panestria that made the backup |
| `backup_has_no_build`, `backup_has_no_research` | Leave these options out. The backup has no such files |
| `restore_places_required` | Name the places of Build and research. The answer shows where they were |
| `restore_place_not_usable` | Use a full path without links. The folders of Build and research may not be inside each other |
| `restore_database_not_empty` | The database has data. A restore never replaces it. [Name an empty one](#get-an-empty-database) |
| `restore_database_in_use` | Stop Panestria and every other program that uses this database |
| `restore_database_of_another_role` | The empty database belongs to another database user. If the answer has a `database`, it is that one: a killed restore of the other user has left it. Use the address with that user, or name a database that does not exist yet |
| `restore_needs_create_database` | The database user may not create databases. The administrator of the server can allow it: `ALTER ROLE name CREATEDB` |
| `restore_file_exists` | A different file is at this place. Move it away |
| `restore_folder_not_empty` | A file of the backup is missing in this folder, or it is different there. Newer files alone are no problem. If the name of the folder ends with `.restoring`, it is in the way, and no restore has made it. Move the folder away, or name another one |
| `restore_already_running` | Another restore uses this database, or writes into one of the same folders. Wait for it |
| `restore_disk_full` | There is no space for the files or the database |
| `restore_write_failed` | A folder cannot be written, or the disk had an error |
| `database_load_failed`, `restore_failed` | PostgreSQL refused something. Look into its log, then restore again |
