# 125: Sandboxes talk to Docker directly

Plan item E13 of [the efficiency plan](../project/EFFICIENCY-PLAN.md).

One command in a sandbox needed at least five starts of the `docker` program: to look at the image, to create the
container, to look at it, to start it, and to look at its end. Then it is removed. Each start costs 15 to 25 ms.
`sandbox/docker_socket.py` sends the same requests to Docker's own interface instead, over the local socket that the
program uses too.

## What stays the same

- **The runner describes each step once,** as the arguments of the program. `DockerSocket.run` turns them into a request.
  It knows only the options that the runner uses, and refuses all others, so none can get lost unnoticed.
- **The container is the same.** `tests/integration/test_docker_ways.py` creates it both ways and compares everything
  that Docker says about it. And as before, the runner reads the container back before it starts it, and checks each
  limit, the network, the user, the mounts and the labels.
- **All rules about time, output, cancellation and unclear ends stay in the runner,** which does not know which way is used.
- **No new right.** Whoever may use the `docker` program may use its socket. A sandbox never sees either.
- Panestria adds no library for this. It uses `http.client` and `socket` of Python.

## Which way is used

The socket is used if the `docker` program would use the same one, and Docker knows version 1.44 of the interface (Docker
25, the oldest that Panestria supports). Otherwise the program is used, as before:

- `PANESTRIA_DOCKER_PROGRAM=1` is set,
- `DOCKER_HOST` names something other than a local socket, or `DOCKER_CONTEXT` is set,
- another context was chosen with `docker context use`, for example a Docker without root rights,
- the socket is missing or gives no answer.

This is decided when a sandbox is made, not in the middle of a command. If a step fails, it is never repeated the other way.

## When something fails

| What happens | Result |
|---|---|
| Docker refuses the connection to the output | Nothing is started, and the container is removed |
| The start fails, or its answer is lost | `attachment_failed`, and the worker is stopped if it runs |
| The connection ends in the middle of a piece of output | `attachment_failed` |
| The connection ends between two pieces, and the worker goes on | The worker may have closed its output, so the runner keeps asking Docker until it has ended or has to stop |
| Docker writes something that is not the worker's output | `attachment_failed`, and the text is not kept |
| The worker has to stop, but still writes | Its output is read until it has stopped and thrown away, as with the program. Docker cannot stop a worker while nobody takes its output |
| Docker does not answer | Each step has a time limit, as with the program |
| Cancelled, or out of time, before the worker has started | The runner does not wait for the start; the worker is stopped if it started after all |

For each test that imitates a failure of the `docker` program, `tests/unit/test_docker_socket.py` has a counterpart, with
an imitation of Docker behind a real socket. The tests with real containers run both ways.
