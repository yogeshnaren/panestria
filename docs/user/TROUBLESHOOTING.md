# When something does not work

Two commands answer most questions. Neither changes anything on your computer.

- `panestria doctor` looks at everything that Panestria needs, names what is wrong, and says how to repair it.
- `panestria explain CODE` says what a code means, for example `foreground_ram_pressure`. Without a
  code, the command lists all of them.

## The server does not start

1. Run `panestria doctor` and do what it says.
2. Start again with `panestria serve`.
3. If Panestria runs as a service, look at `panestria service status` and `panestria service logs`.

If the terminal says `local_bind_unavailable` or `primary_in_use`, Panestria is probably running already: in another
terminal, or as a service.

## Ask does not answer

| What you see | What to do |
|---|---|
| Too little memory is free | Ask needs about 4.5 GB of free memory for a moment. Close a program or some browser tabs. |
| The computer is too small for the local model | It has fewer than 4 processor threads or less than 4.5 GB of memory. Ask is off there. The page, your agents and your memories work. Accepted plans and background runs wait for ever, because they keep room for Ask free. |
| The computer runs on battery | Connect the charger. To allow Ask on battery, set `"allow_battery": true` in `local.json` and restart the server. |
| The first answer takes longer than the others | This is normal. The model leaves the memory after five minutes without a question, and has to come back. |
| The graphics card has too little free memory | Close a program that uses the card, such as a game. Or run `panestria model graphics-card off` and restart the server. |
| Answers are slow although you chose the graphics card | Run `panestria doctor`. After an update of its driver, the card works again once you restart the computer. Until then the model runs on the processor. |
| The answer stops in the middle | It reached its maximum length, and the page says so. Ask for a shorter answer, or ask for the rest. |
| The answer is wrong | The local model is small. It can be wrong and sound certain. Check what matters. |
| It does not know something that you told it | Look at `panestria memory list`. Ask knows only what is stored there and accepted. |

`panestria doctor` names a folder. `local.json` is in the folder `local` inside it.

## An agent does not work

| What you see | What to do |
|---|---|
| "No AI can be used now", or "No AI is ready yet" | The page says below it what is missing for each one, and which command helps. Afterwards, wait a moment; the page looks again by itself. |
| `agent_program_not_tested` after `panestria agents add codex` | Yours is a version that is not tested. [Getting started](GETTING-STARTED.md#6-let-codex-work-for-you) has the command that installs a tested one. |
| "This Docker is too old" | Agents need Docker 28 or newer. `docker version` says which one you have. Update it as [Docker says](https://docs.docker.com/engine/install/). |
| "Docker does not answer" | Start Docker. If it runs, `panestria doctor` says whether you may use it. |
| "Codex could not start" | The page says why. For a code in brackets, `panestria explain CODE` says more. |
| "It is not signed in" | Run `panestria agents sign-in codex` again. |

## The browser

| What you see | What to do |
|---|---|
| The session has ended, or the page asks for a code | The page says which command gives a new code, for example `panestria pair-code --scope agents`. A code is valid for two minutes and works once. |
| The page does not open | Is the server running? The address is the one that `panestria serve` prints, on this computer only. |
| The old version of the page after an update | Reload the page. |

## After a crash or a power failure

Start Panestria again. It ends what was open: a question that had no answer is marked as failed, and you can ask it
again. For about a minute it can still be shown as running. Nothing that was saved is lost.

If the database itself is damaged, [bring back your last backup](BACKUP-AND-RESTORE.md#bring-a-backup-back).

## Report a problem

1. Look whether it is [known already](https://github.com/yogeshnaren/panestria/issues).
2. If not, open an issue with the code, what you did, the output of `panestria --version`, and the output of
   `panestria doctor`. The output contains the names of folders, and so perhaps your user name. Remove what you do not
   want to show, because everybody can read an issue.
3. Never attach `local.json`, a token, a backup, or the address of the database.

If you believe that you have found a weakness in the security, do not open an issue. Follow
[the security policy](../../SECURITY.md).
