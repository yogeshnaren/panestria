# When something does not work

Two commands answer most questions. Neither changes anything on your computer.

- `panestria doctor` looks at everything that Panestria needs, names what is wrong, and says how to repair it.
- `panestria explain CODE` says what a code means. Each refusal has one, for example `foreground_ram_pressure`. Without a
  code, the command lists all of them.

## The server does not start

1. Run `panestria doctor` and do what it says.
2. Start again with `panestria serve`.
3. If Panestria runs as a service, look at `panestria service status` and `panestria service logs`.

If the terminal says `primary_in_use`, Panestria is already running: in another terminal, or as a service.

## Ask does not answer

| What you see | What to do |
|---|---|
| Too little memory is free | Ask needs about 4.5 GB of free memory for a moment. Close a program or some browser tabs. |
| The computer runs on battery | Connect the charger. To allow Ask on battery, set `"allow_battery": true` in `local.json` and restart the server. |
| The first answer takes longer than the others | This is normal. The model leaves the memory after five minutes without a question, and has to come back. |
| The answer stops in the middle | It reached its maximum length, and the page says so. Ask for a shorter answer, or ask for the rest. |
| The answer is wrong | The local model is small. It can be wrong and sound certain. Check what matters. |
| It does not know something that you told it | Look at `panestria memory list`. Ask knows only what is stored there and accepted. |

`local.json` is in the folder that `panestria doctor` names.

## The browser

| What you see | What to do |
|---|---|
| "This session has ended" | Run `panestria pair-code` and enter the new code. A code is valid for two minutes and works once. |
| The page does not open | Is the server running? The address is the one that `panestria serve` prints, on this computer only. |
| The old version of the page after an update | Reload the page. |

## After a crash or a power failure

Start Panestria again. It ends what was open: a question that had no answer is marked as failed, and you can ask it
again. For about a minute it can still be shown as running. Nothing that was saved is lost.

If the database itself is damaged, bring back your last backup: [Backup and restore](BACKUP-AND-RESTORE.md).

## Report a problem

1. Look whether it is [known already](https://github.com/yogeshnaren/panestria/issues).
2. If not, open an issue with the code, what you did, the output of `panestria --version`, and the output of
   `panestria doctor`. The output contains the names of folders, and so perhaps your user name. Remove what you do not
   want to show, because everybody can read an issue.
3. Never attach `local.json`, a token, a backup, or the address of the database.

If you believe that you have found a weakness in the security, do not open an issue. Follow
[the security policy](../../SECURITY.md).
