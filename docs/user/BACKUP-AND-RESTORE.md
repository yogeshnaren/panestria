# Back up Panestria and bring it back

A backup is one file. It holds everything that Panestria cannot make again.

## Make a backup

```sh
panestria backup
```

Panestria may keep running. The file goes to `~/.local/share/panestria/backups/`, with the time in its name.
`--output FILE` chooses another place. A backup never replaces a file that is already there.

If you use Build, name its configuration, or the evidence and the repository of Build are not in the file:

```sh
panestria backup --build-config /absolute/build.json
```

Copy the file to another disk. A backup on the same disk does not help when that disk breaks.

**Keep the file private.** It is not encrypted. It holds your questions and answers, your memory, your code
if you use Build, and the token of your server. Only you can read the file that Panestria writes, but a USB stick
or a cloud folder may not keep that protection.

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
| | The key of an encrypted profile. It stays in the keyring of your computer. Without it, a restored profile cannot be opened |
| | Certificates, the login of Claude Code, and other files that you made for Build or your phone |

## Bring a backup back

Use only a backup that you made yourself. Restoring somebody else's file lets that person decide what is in your database.

1. Stop Panestria.
2. Have an empty database. `database.url` names it, or `PANESTRIA_DATABASE_URL`. If the PostgreSQL server
   is there but not the database, the restore creates it.
3. Restore:

   ```sh
   panestria restore FILE
   ```

   If the backup has a Build, also say where its files go. The answer `restore_build_places_required` shows
   where they were:

   ```sh
   panestria restore FILE --build-config /absolute/build.json --build-root /absolute/build-folder
   ```

4. Start Panestria and pair your browser and your phone again.

Panestria restores into a new database first, checks it, and only then gives it the name of yours. If something
goes wrong, or you stop it, nothing has changed and you can start again. It never writes over data or files that are there.

A backup of an older Panestria is brought up to date. A backup of a newer one is refused: install that version first.

### What is different after a restore

Everything is as it was when you made the backup. So **what you deleted, withdrew or revoked later is back.**
Delete it again.

Some things must not happen twice. A restore ends them:

- **Changes that were about to be made**, for example a merge. They may have happened after the backup.
  Panestria does not repeat them. They wait as "reconciling" until it is known what happened.
- **Running tasks and questions.** They do not go on by themselves. Start them again.
- **Open approvals.** Panestria asks you again. The restore tells you if some cannot be ended.
- **Browser and phone sessions, and pairing codes.**

Background work that was waiting stays in its queue, and the restore tells you how much. It may have run after the backup.
Look at `panestria background list` before you run it.

## Before an upgrade

Make a backup first. An upgrade of the database cannot be undone, so the backup is the only way back:

```sh
panestria backup
panestria db upgrade
```

## If it says no

| Code | What to do |
|---|---|
| `docker_unavailable` | Start Docker. Panestria uses the PostgreSQL programs of its database image |
| `postgres_image_missing` | The image is not on this computer. Start the database of Panestria once; a backup never downloads anything |
| `database_unavailable` | Start the database |
| `backup_disk_full` | There is no space for the backup. No file was left. Use `--output` on another disk |
| `backup_file_exists` | Choose another name |
| `database_of_another_installation`, `database_address_required_for_these_settings`, `build_of_another_installation` | The settings, the database and the Build configuration do not belong together. Often `PANESTRIA_DATABASE_URL` of the terminal names another database |
| `stored_database_address_differs` | `PANESTRIA_DATABASE_URL` and `database.url` name two databases. Unset the first, or restore into another folder with `PANESTRIA_HOME` |
| `build_repository_changed` | Git tidied the repository meanwhile. Make the backup again |
| `backup_damaged` | The file is not complete or was changed. Use another backup |
| `backup_schema_newer_than_package` | Install the version of Panestria that made the backup |
| `restore_database_not_empty` | The database has data. A restore never replaces it. Name an empty database |
| `restore_database_in_use` | Stop Panestria and every other program that uses this database |
| `restore_file_exists` | A different file is at this place. Move it away |
| `restore_needs_create_database` | The database user may not create databases |
