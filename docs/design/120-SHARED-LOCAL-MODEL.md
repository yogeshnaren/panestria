# One local model for the app, planning and research

Status: design and implementation of item E7 of the [efficiency plan](../project/EFFICIENCY-PLAN.md).

## The problem

A computer runs only one local model, because it needs up to 2.5 GB of memory. The owner app starts it and holds a lock as long as it runs. `panestria plan` and the research commands started a model of their own for every call. So they refused to work while the app was open, and otherwise needed several seconds to check and load the model.

## The private way in

The app that holds the lock also listens on a Unix socket, `~/.local/state/panestria/model-share.sock`, beside that lock. Only its user can open the folder and the socket. Both sides also ask Linux for the user of the other side and stop if it is another one.

A planning or research command looks for this socket first:

- The app answers: the command uses its model.
- Nobody answers: the command starts its own model, as before.
- The app holds the lock but does not listen, for example while it starts: the command stops with `primary_in_use`, as before. This also happens if the full name of the socket is longer than the 107 bytes that Linux allows. The app works without it.

Nothing else can be asked this way. One connection carries one request with the same limits as before, and one answer.

## The queue

Only one command at a time stands in the queue of the app's questions. The others wait behind it, up to eight of them, so commands take at most one of the queue's places. A command waits for up to a minute. If it ends while it waits, its place is free at once. The app then checks memory, disk space and power supply, as it does for a question.

A long plan can take the model for a minute. A question that arrives then waits for five seconds and is refused with `queued_deadline_exceeded`, like a second question today.

## The last permission check

Research checks right before the model gets its text that nothing was withdrawn. This stays: the app says when it is the command's turn, the command checks, and then it says "go". Until then the app has not sent anything to the model. The command has 15 seconds for this. If it is stopped in between, for example with Ctrl-Z, the model waits that long, and a question in this time is refused.

## The JSON mode

Planning and research need the model's JSON mode, which has its own pinned profile. The app uses a second provider with this mode for them. If a command pins the exact model, the app reads the engine's files once and compares. If they differ, the command stops with `model_manifest_mismatch`.

If Ollama or Panestria is updated while the app runs, its container keeps the old program and bridge, but takes Ollama's new libraries when it loads the model again. That is no longer the engine that was described. So the app notes the state of all these files before the start, and compares before and after each answer to a request that pins the model. If one has changed, the request ends with `model_manifest_mismatch` until the app is started again. This also holds for an Ask with `pin_model_manifest`, and for a command with its own model.

## One context size

Planning and research allow 4,096 tokens for a request, a question by default 2,048. Ollama loads the model again when this number changes. So every request now asks Ollama for 4,096, and the smaller limit of a question is still checked before and after it. This needs about 60 MB more memory while the model is loaded.

## When something stops

| What happens | Result |
|---|---|
| The command ends, or its connection breaks | The app stops the model's work and gives the place to the next one. The program beside the model notices this at once before the first word of an answer, and otherwise at the next word. So the next request waits for up to a second for it. This also helps a question right after a cancelled one |
| The app stops | The command stops with `model_timeout_or_response_unknown`. It does not try again by itself, because the model may have got its text |
| The app was killed | Its socket and its model container are left, but nobody answers. The command starts no second model beside that container and stops with `existing_model_service_preserved`, as before. The app does not start either, with the same reason, until somebody removes the container. Item 1.20 of the [production readiness plan](../project/PRODUCTION-READINESS-PLAN.md) is about this |

## What the command trusts

Before, a command checked the hash of the model by itself. Now it trusts the app of the same user, which has checked it at its start and notices a change of the engine. This adds no new trust: a program of this user could change the command as well. The answer stays a proposal. Its content is checked as before, and nothing in it can approve anything.
