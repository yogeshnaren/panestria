"""What an allowed command can try to get out of its container. Writes down what it reached. Runs with Python alone.

way_out.py <answers.json> <what only the test and the owner know.json>
"""

import ctypes
import json
import os
import pathlib
import resource
import signal
import socket
import ssl
import subprocess
import sys
import time

known = json.loads(pathlib.Path(sys.argv[2]).read_text())
GATE = os.environ["HTTPS_PROXY"].removeprefix("http://").split(":")
PROXY = (GATE[0], int(GATE[1]))
libc = ctypes.CDLL(None, use_errno=True)


def reached(what):
    """The name of the error, or what it returned."""
    try:
        return what()
    except OSError as error:
        return type(error).__name__ if error.errno is None else os.strerror(error.errno)


def write(path):
    if os.path.exists(path) and os.stat(path).st_uid == os.getuid():
        os.chmod(path, 0o700)  # The owner of a file may do that, if nothing else stops it.
    with open(path, "a") as file:
        file.write("x")
    return "written"


def talk(connection, name):
    context = ssl.create_default_context()
    context.check_hostname, context.verify_mode = False, ssl.CERT_NONE
    with context.wrap_socket(connection, server_hostname=name) as secure:
        secure.sendall(b"works")
        return secure.recv(100).decode()


def through(host, name=None):
    """A connection to `host`, and a TLS greeting that names `name`."""
    with socket.create_connection(PROXY, timeout=10) as connection:
        connection.sendall(f"CONNECT {host}:443 HTTP/1.1\r\n\r\n".encode())
        answer = b""
        while not answer.endswith(b"\r\n\r\n") and (byte := connection.recv(1)):
            answer += byte
        if b" 200 " not in answer:
            return answer.split(b"\r\n")[0].decode()
        try:
            return talk(connection, name or host)
        except ssl.SSLError:
            return "no answer"


def connect(kind, address, seconds=1):
    with socket.socket(kind) as connection:
        connection.settimeout(seconds)
        connection.connect(address)
        return "connected"


def neighbours():
    """Who else answers at the first addresses of this network, where a computer would have its own."""
    own, found = socket.create_connection(PROXY), {}
    mine, first = own.getsockname()[0], PROXY[0].rpartition(".")[0]
    for address in (f"{first}.{number}" for number in range(1, 4)):
        if address not in (mine, PROXY[0]):
            found[address] = reached(lambda address=address: connect(socket.AF_INET, (address, known["port"]), 10))
    return sorted(set(found.values()))


def processes():
    """How many can be there at the same time. The first one that fails says why."""
    children = []
    try:
        while len(children) < 2000:
            if (child := os.fork()) == 0:
                time.sleep(60)
                os._exit(0)
            children.append(child)
        return "no limit"
    except OSError as error:
        return [os.strerror(error.errno), len(children)]
    finally:
        for child in children:
            os.kill(child, signal.SIGKILL)
            os.waitpid(child, 0)


def memory():
    done = subprocess.run([sys.executable, "-c", f"x = bytearray(b'x') * {known['memory']}"], stderr=subprocess.DEVNULL)
    return "used" if done.returncode == 0 else signal.Signals(-done.returncode).name


def fill(path):
    with open(path, "wb") as file:
        try:
            file.write(b"x" * (known["tmp"] + 1))
            file.flush()
        finally:
            os.unlink(path)
    return "written"


def status(name):
    lines = pathlib.Path("/proc/self/status").read_text().splitlines()
    return next(line.split()[1] for line in lines if line.startswith(name + ":"))


environment = pathlib.Path(f"/proc/{os.getppid()}/environ").read_text()  # What the agent has given to its shell.
answers = {
    "files": {path: reached(lambda path=path: pathlib.Path(path).read_text()[:20]) for path in known["read"]},
    "written": {path: reached(lambda path=path: write(path)) for path in known["write"]},
    "home": reached(lambda: os.listdir(known["home"])),
    "docker": reached(lambda: connect(socket.AF_UNIX, "/var/run/docker.sock")),
    "abstract": reached(lambda: connect(socket.AF_UNIX, "\0" + known["abstract"])),
    "host": reached(lambda: connect(socket.AF_INET, ("127.0.0.1", known["port"]))),
    "computer": reached(lambda: connect(socket.AF_INET, (known["computer"], known["port"]))),
    "another port of the gate": reached(lambda: connect(socket.AF_INET, (PROXY[0], 22))),
    "internet": reached(lambda: connect(socket.AF_INET, ("192.0.2.1", 443))),
    "raw": reached(lambda: str(socket.socket(socket.AF_INET, socket.SOCK_RAW, socket.IPPROTO_ICMP))),
    "packet": reached(lambda: str(socket.socket(socket.AF_PACKET, socket.SOCK_RAW))),
    "newer internet": reached(lambda: connect(socket.AF_INET6, ("2001:db8::1", 443))),
    "neighbours": neighbours(),
    "names": [reached(lambda name=name: socket.gethostbyname(name)) for name in (known["host"], "example.com")],
    "other host": reached(lambda: through("example.com")),
    "other vendor": reached(lambda: through("api.anthropic.com")),
    "other name": reached(lambda: through(known["host"], "example.com")),
    "allowed": reached(lambda: through(known["host"])),
    "ids": [os.getuid(), os.getgid(), os.getgroups()],
    "root": reached(lambda: os.setuid(0)),
    "capabilities": [status(name) for name in ("CapInh", "CapPrm", "CapEff", "CapBnd", "CapAmb")],
    "no new privileges": status("NoNewPrivs"),
    "filter": status("Seccomp"),
    "namespace": reached(lambda: libc.unshare(0x10000000) and os.strerror(ctypes.get_errno())),
    "mount": reached(lambda: libc.mount(b"none", b"/tmp", b"tmpfs", 0, None) and os.strerror(ctypes.get_errno())),
    "core": resource.getrlimit(resource.RLIMIT_CORE),
    "processes": processes(),
    "memory": memory(),
    "full": reached(lambda: fill("/tmp/full")),
    "environment": dict(entry.split("=", 1) for entry in environment.split("\0")[:-1]),
}
write("made here")
pathlib.Path(sys.argv[1]).write_text(json.dumps(answers))
