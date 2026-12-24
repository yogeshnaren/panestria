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
- **All rules about time, output, cancellation and unclear ends stay in the runner,** for both ways.
- **Docker itself has to say that the worker ended,** as with the program. The end of the output is not enough: the worker
  may have closed it, or the connections to Docker may have been lost. So a second request is open while a worker runs. It
  waits for the end of the container, and without its answer the command is no success.
- **No new right.** Whoever may use the `docker` program may use its socket. A sandbox never sees either.
- Panestria adds no library for this. It uses `http.client` and `socket` of Python.

## Which way is used

The socket is used if the `docker` program would use the same one, and Docker knows version 1.44 of the interface (Docker
25, the oldest that Panestria supports). Otherwise the program is used, as before:

- `PANESTRIA_DOCKER_PROGRAM=1` is set,
- `DOCKER_HOST` names something other than a local socket, or `DOCKER_CONTEXT`, `DOCKER_TLS` or `DOCKER_TLS_VERIFY` is set,
- another context was chosen with `docker context use`, for example a Docker without root rights,
- the socket is missing or gives no answer.

This is decided when a sandbox is made, not in the middle of a command. Docker is asked for its version once a minute at most. If a step fails, it is never repeated the other way.

## When something fails

| What happens | Result |
|---|---|
| Docker refuses the connection to the output | Nothing is started, and the container is removed |
| The start fails, or its answer is lost | `attachment_failed`, and the worker is stopped if it runs |
| The connection ends in the middle of a piece of output | `attachment_failed` |
| All connections are lost, as when Docker is restarted while the containers go on | `attachment_failed`, also if the connection ended between two pieces of output and the worker ends well |
| Only the connection to the output ends, between two pieces | The worker may have closed its output, so the runner keeps asking Docker until it has ended or has to stop. The program cannot tell the two apart either |
| Docker's word about the end does not come within five seconds of the end | `attachment_failed` |
| Docker writes something that is not the worker's output | `attachment_failed`, and the text is not kept |
| The worker has to stop, but still writes | Its output is read until it has stopped and thrown away, as with the program. Docker cannot stop a worker while nobody takes its output |
| Docker's word about the end names another exit code than its description of the container | `attachment_failed` |
| Docker does not answer, or byte by byte | Each step has a time limit for the whole answer. The start, and the wait for the end, may take as long as the run itself may take |
| Docker's answer to the creation of a container makes no sense | The container may exist, so it is looked for by its label and removed |
| Cancelled, or out of time, before the worker has started | Nothing is started any more. If the request to start is on its way, the runner does not wait for its answer. The worker is stopped if it started after all |

For each test that imitates a failure of the `docker` program, `tests/unit/test_docker_socket.py` has a counterpart, with
an imitation of Docker behind a real socket. The tests with real containers that CI runs do so both ways. Some of them have a program
between the runner and the real Docker, which refuses or delays a request, or drops all connections.
