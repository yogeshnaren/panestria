# One local model for the app, planning and research

Status: design and implementation of item E7 of the [efficiency plan](../project/EFFICIENCY-PLAN.md).

## The problem

A computer runs only one local model, because it needs up to 2.5 GB of memory. The owner app starts it and holds a lock as long as it runs. `panestria plan` and the research commands started a model of their own for every call. So they refused to work while the app was open, and otherwise needed several seconds to check and load the model.

## The private way in

The app that holds the lock also listens on a Unix socket, `~/.local/state/panestria/model-share.sock`, beside that lock. Only its user can open the folder and the socket. Both sides also ask Linux for the user of the other side and stop if it is another one.

A planning or research command looks for this socket first:

- The app answers: the command uses its model.
- Nobody answers: the command starts its own model, as before.
- The app holds the lock but does not listen, for example while it starts: the command stops with `primary_in_use`, as before.

Nothing else can be asked this way. One connection carries one request with the same limits as before, and one answer.

## The queue

A command waits in the queue of the app's questions, for up to a minute. The order is the order of arrival. The app then checks memory, disk space and power supply, as it does for a question.

A long plan can take the model for a minute. A question that arrives then waits for five seconds and is refused with `queued_deadline_exceeded`, like a second question today.

## The last permission check

Research checks right before the model gets its text that nothing was withdrawn. This stays: the app says when it is the command's turn, the command checks, and then it says "go". Until then the app has not sent anything to the model.

## The JSON mode

Planning and research need the model's JSON mode, which has its own pinned profile. The app uses a second provider with this mode for them. If a command pins the exact model, the app reads the engine's files once and compares. If they differ, the command stops with `model_manifest_mismatch`.

## One context size

Planning and research allow 4,096 tokens for a request, a question by default 2,048. Ollama loads the model again when this number changes. So every request now asks Ollama for 4,096, and the smaller limit of a question is still checked before and after it. This needs about 60 MB more memory while the model is loaded.

## When something stops

| What happens | Result |
|---|---|
| The command ends, or its connection breaks | The app stops the model's work and gives the place to the next one. The program beside the model now notices this at once, also for a cancelled question. Before, it noticed it only at the next word of the answer |
| The app stops | The command stops with `model_timeout_or_response_unknown`. It does not try again by itself, because the model may have got its text |
| The app was killed | Its socket and its model container are left, but nobody answers. The command starts no second model beside that container and stops with `existing_model_service_preserved`, as before. The next start of the app removes the container and replaces the socket |

## What the command trusts

Before, a command checked the hash of the model by itself. Now it trusts the app of the same user, which has checked it at its start. This adds no new trust: a program of this user could change the command as well. The answer stays a proposal. Its content is checked as before, and nothing in it can approve anything.
