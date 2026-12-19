"""Follow a container over the Docker Engine API socket, in sheppyd itself,
instead of keeping a `docker wait` and a `docker logs -f` process per
container: each is a Go CLI of ~9 MB (#285).

Only for the exact follower commands the docker launcher emits, and only
when the CLI would use the default local socket. Anything else, or a socket
that refuses the request, keeps the CLI. stdlib only."""
import asyncio
import json
import os
import struct
from urllib.parse import quote

SOCKET = "/var/run/docker.sock"


def _local_socket() -> "str | None":
    """The socket the CLI would talk to, when it is the default one."""
    if os.environ.get("DOCKER_HOST") or os.environ.get("DOCKER_CONTEXT"):
        return None
    config = os.path.join(os.environ.get("DOCKER_CONFIG")
                          or os.path.expanduser("~/.docker"), "config.json")
    try:
        with open(config) as f:
            context = json.load(f).get("currentContext")
    except (OSError, ValueError, AttributeError):
        context = None
    return SOCKET if context in (None, "", "default") else None


async def _open(method: str, path: str):
    """(reader, writer, content type) of a 200 response, else None.
    HTTP/1.0, so the body is not chunked and ends when dockerd closes."""
    sock = _local_socket()
    if sock is None:
        return None
    try:
        reader, writer = await asyncio.open_unix_connection(sock)
    except OSError:
        return None
    try:
        writer.write(f"{method} {path} HTTP/1.0\r\nHost: docker\r\n\r\n"
                     .encode())
        head = (await reader.readuntil(b"\r\n\r\n")).decode("latin-1")
    except (OSError, asyncio.IncompleteReadError, asyncio.LimitOverrunError):
        writer.close()
        return None
    except BaseException:       # cancelled: don't leave the socket to GC
        writer.close()
        raise
    status, *fields = head.split("\r\n")
    if status.split(" ")[1:2] != ["200"]:
        writer.close()
        return None
    headers = dict(f.split(":", 1) for f in fields if ":" in f)
    ctype = {k.lower(): v.strip() for k, v in headers.items()}.get(
        "content-type", "")
    return reader, writer, ctype


class Follower:
    """Stands in for the follower's asyncio Process, as far as the
    supervisor uses one: returncode, kill(), terminate(), communicate()."""

    def __init__(self, writer, pump, fd: "int | None" = None) -> None:
        self.returncode = None
        self._writer, self._fd = writer, fd
        self._task = asyncio.ensure_future(pump)
        self._task.add_done_callback(self._done)

    def _done(self, task) -> None:
        if self.returncode is None:
            self.returncode = -9 if task.cancelled() else 0
        self._writer.close()
        if self._fd is not None:    # here: a pump killed unstarted never
            os.close(self._fd)      # runs its own cleanup

    def kill(self) -> None:
        if self.returncode is None:
            self.returncode = -9
            self._task.cancel()

    terminate = kill

    async def communicate(self):
        try:
            out = await asyncio.shield(self._task)
        except asyncio.CancelledError:
            if not self._task.cancelled():
                raise                       # the caller was cancelled
            out = b""
        return out, None


async def wait(argv: list) -> "Follower | None":
    """`docker wait NAME`: communicate() gives the exit code as the CLI
    prints it."""
    if len(argv) != 3 or list(argv[:2]) != ["docker", "wait"]:
        return None
    opened = await _open("POST", f"/containers/{quote(argv[2])}/wait")
    if opened is None:
        return None
    reader, writer, _ = opened

    async def pump() -> bytes:
        try:
            code = json.loads(await reader.read())["StatusCode"]
        except (OSError, ValueError, KeyError, TypeError):
            return b""          # dockerd went away: no code, like the CLI
        return f"{code}\n".encode()
    return Follower(writer, pump())


async def logs(argv: list, fd: int) -> "Follower | None":
    """`docker logs -f --tail N NAME`: stdout and stderr to fd, until the
    container stops."""
    if len(argv) != 6 or list(argv[:4]) != ["docker", "logs", "-f", "--tail"]:
        return None
    tail, name = argv[4], argv[5]
    opened = await _open("GET", f"/containers/{quote(name)}/logs?follow=1"
                                f"&stdout=1&stderr=1&tail={quote(tail)}")
    if opened is None:
        return None
    reader, writer, ctype = opened
    if ctype not in ("application/vnd.docker.multiplexed-stream",
                     "application/vnd.docker.raw-stream"):
        writer.close()          # an older dockerd: let the CLI decode it
        return None
    out = os.dup(fd)            # the supervisor closes fd once we return

    async def pump() -> bytes:
        try:
            if ctype.endswith("raw-stream"):           # a tty container
                while chunk := await reader.read(65536):
                    _write_all(out, chunk)
            else:      # frames: stream byte, 3 zero bytes, big-endian size
                while True:
                    _, size = struct.unpack(">BxxxL",
                                            await reader.readexactly(8))
                    _write_all(out, await reader.readexactly(size))
        except (OSError, asyncio.IncompleteReadError):
            pass
        return b""
    return Follower(writer, pump(), out)


def _write_all(fd: int, data: bytes) -> None:
    while data:
        data = data[os.write(fd, data):]
