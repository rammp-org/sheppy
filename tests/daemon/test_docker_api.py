import asyncio
import json
import os
import struct

import pytest

from sheppy.daemon import docker_api


@pytest.fixture
def dockerd(tmp_path, monkeypatch):
    """A fake Engine API on a unix socket: routes maps a request line's
    path prefix to (status, content type, list of body parts, hold)."""
    sock = str(tmp_path / "docker.sock")
    monkeypatch.setattr(docker_api, "SOCKET", sock)
    monkeypatch.delenv("DOCKER_HOST", raising=False)
    monkeypatch.delenv("DOCKER_CONTEXT", raising=False)
    monkeypatch.setenv("DOCKER_CONFIG", str(tmp_path / "cfg"))
    routes, seen = {}, []

    async def handle(reader, writer):
        line = (await reader.readuntil(b"\r\n\r\n")).split(b"\r\n")[0].decode()
        seen.append(line)
        status, ctype, parts, hold = next(
            v for k, v in routes.items() if line.startswith(k))
        writer.write(f"HTTP/1.0 {status} X\r\nContent-Type: {ctype}\r\n\r\n"
                     .encode())
        for part in parts:
            writer.write(part)
            await writer.drain()
            await asyncio.sleep(0.01)
        if hold:
            await asyncio.sleep(3600)
        writer.close()

    async def start():
        await asyncio.start_unix_server(handle, path=sock)
    return start, routes, seen


def _frame(stream, data):
    return struct.pack(">BxxxL", stream, len(data)) + data


async def test_wait_gives_the_exit_code_as_the_cli_prints_it(dockerd):
    start, routes, seen = dockerd
    await start()
    routes["POST /containers/sheppy-cam/wait"] = (
        200, "application/json", [json.dumps({"StatusCode": 3}).encode()],
        False)
    proc = await docker_api.wait(["docker", "wait", "sheppy-cam"])
    assert await proc.communicate() == (b"3\n", None)
    assert proc.returncode == 0


async def test_logs_write_both_streams_to_the_fd(dockerd, tmp_path):
    start, routes, seen = dockerd
    await start()
    routes["GET /containers/sheppy-cam/logs"] = (
        200, "application/vnd.docker.multiplexed-stream",
        [_frame(1, b"out 1\n"), _frame(2, b"err 1\n") + _frame(1, b"out 2\n")],
        False)
    log = tmp_path / "run.log"
    fd = os.open(log, os.O_WRONLY | os.O_CREAT)
    proc = await docker_api.logs(
        ["docker", "logs", "-f", "--tail", "300", "sheppy-cam"], fd)
    os.close(fd)                    # as the supervisor does
    await proc.communicate()
    assert log.read_bytes() == b"out 1\nerr 1\nout 2\n"
    assert "tail=300" in seen[0] and "follow=1" in seen[0]


async def test_a_tty_container_logs_raw(dockerd, tmp_path):
    start, routes, _ = dockerd
    await start()
    routes["GET /containers/t/logs"] = (
        200, "application/vnd.docker.raw-stream", [b"plain\r\n"], False)
    fd = os.open(tmp_path / "run.log", os.O_WRONLY | os.O_CREAT)
    proc = await docker_api.logs(["docker", "logs", "-f", "--tail", "1", "t"],
                                 fd)
    os.close(fd)
    await proc.communicate()
    assert (tmp_path / "run.log").read_bytes() == b"plain\r\n"


async def test_kill_ends_a_follower_that_never_ends(dockerd, tmp_path):
    start, routes, _ = dockerd
    await start()
    routes["POST /containers/c/wait"] = (200, "application/json", [], True)
    proc = await docker_api.wait(["docker", "wait", "c"])
    comm = asyncio.ensure_future(proc.communicate())
    await asyncio.sleep(0.05)
    assert proc.returncode is None
    proc.kill()
    assert await comm == (b"", None)
    assert proc.returncode == -9


@pytest.mark.parametrize("status, ctype", [
    (404, "application/json"),                  # no such container
    (200, "text/plain"),                        # an older dockerd
])
async def test_the_cli_follows_what_the_socket_cannot(dockerd, tmp_path,
                                                      status, ctype):
    start, routes, _ = dockerd
    await start()
    routes["GET /containers/c/logs"] = (status, ctype, [], False)
    fd = os.open(tmp_path / "run.log", os.O_WRONLY | os.O_CREAT)
    assert await docker_api.logs(
        ["docker", "logs", "-f", "--tail", "1", "c"], fd) is None
    os.close(fd)


@pytest.mark.parametrize("env, context", [
    ({"DOCKER_HOST": "ssh://robot"}, None),
    ({"DOCKER_CONTEXT": "robot"}, None),
    ({}, "robot"),
])
async def test_only_the_default_local_socket_is_used(dockerd, tmp_path,
                                                     monkeypatch, env, context):
    start, routes, seen = dockerd
    await start()
    routes["POST"] = (200, "application/json", [b'{"StatusCode": 0}'], False)
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    if context:
        (tmp_path / "cfg").mkdir()
        (tmp_path / "cfg" / "config.json").write_text(
            json.dumps({"currentContext": context}))
    assert await docker_api.wait(["docker", "wait", "c"]) is None
    assert seen == []


async def test_other_commands_keep_the_cli(dockerd):
    start, _, seen = dockerd
    await start()
    assert await docker_api.wait(["podman", "wait", "c"]) is None
    assert await docker_api.logs(["docker", "logs", "-f", "c"], 1) is None
    assert seen == []


async def test_no_socket_keeps_the_cli(dockerd):
    assert await docker_api.wait(["docker", "wait", "c"]) is None


async def test_a_follower_killed_before_it_runs_closes_its_fd(dockerd,
                                                              tmp_path):
    start, routes, _ = dockerd
    await start()
    routes["GET /containers/c/logs"] = (
        200, "application/vnd.docker.multiplexed-stream", [], True)
    fd = os.open(tmp_path / "run.log", os.O_WRONLY | os.O_CREAT)
    proc = await docker_api.logs(["docker", "logs", "-f", "--tail", "1", "c"],
                                 fd)
    os.close(fd)
    dup = proc._fd
    proc.kill()                     # same loop turn: the pump never started
    await asyncio.sleep(0.05)
    with pytest.raises(OSError):
        os.fstat(dup)
