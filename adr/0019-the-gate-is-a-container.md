# 0019: The gate of an agent is a container of its own

Status: proposed (2027-01-01). It is built on a draft pull request. It would change points 1 and 2 of
[ADR 0010](0010-native-cli-os-sandbox-and-sni.md) for the programs of agent threads. The owner has not decided it, and
the independent security review of the container has to include it.

## Context

ADR 0010 gives the container of an agent no network. Its one way out is a socket file of the computer, behind which the
gate runs as a part of Panestria. On a Mac, Docker runs in a virtual machine, and a socket of the Mac cannot be expected
to work in there. [ADR 0018](0018-two-real-threads-first.md) wants Mac and Linux from the start.

## Decision

1. **Each run has a gate in a container of its own**, with the same image, no capabilities, a root that cannot be
   written, and three files of Panestria. It has nothing of the owner: no folder, no key, no setting.
2. **Each run has a network of its own** that only the agent and its gate are in. It is an internal network of Docker in
   the mode `isolated`, in which the computer has no address
   ([Docker's page](https://docs.docker.com/engine/network/port-publishing/)).
3. **The gate is also in Docker's ordinary network.** It listens only in the one of its agent, and passes on no packets.
4. **Everything is compared before it is used**: the network, both containers, and then, from inside, that the agent
   has no other way out.
5. **The gate lives as long as the Panestria that opened it.** Its input is connected to Panestria, and it ends with it.
6. **Agents need Docker 28 or newer**, the first with that mode. The rest of Panestria goes on with Docker 25.

What the gate lets through does not change: it is the same code, with the same servers and limits.

## Consequences

- There is no relay in the agent's container any more, and no socket file with a path that can be too long.
- The gate reads what an untrusted program sends. Until now a mistake in it would have been in Panestria itself, with
  all rights of the owner. Now it would be in a container without any. But that container reaches the internet, and also
  the computer's services on Docker's ordinary network.
- An allowed command still can send data to a server of the vendor, as ADR 0010 says.
- Each run needs one more container and one more network. That took about 45 MB of memory and 0.4 seconds more to
  start, on one computer.
- Docker has room for about 30 networks, unless the owner gives it more. Six agents need six.
- The network `bridge` of Docker must exist. An owner can switch it off, and then no agent starts.
- When the gate ends before its agent, the agent goes on without a way out. Nothing tells the owner why.

## What this does not show

It was tested with Docker 29.1 on Linux. Nobody has tried it on a Mac, with Docker Desktop, or with Docker without root
rights. On a Mac other things are in the way too: see the table in ADR 0018.

## Alternatives

- **Keep the socket file.** It works on Linux only.
- **An ordinary internal network.** The agent would reach services of the computer. This was measured.
- **A rule in the firewall of the computer.** It needs root rights, and is another one on every system.
