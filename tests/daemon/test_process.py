import asyncio
import os
import sys

import pytest

from sheppy.daemon.config import Config
from sheppy.daemon.logs import NodeLog
from sheppy.daemon import process as pr


def make_cfg(tmp_path, **kw):
    kw.setdefault("launch_grace", 0.2)
    kw.setdefault("stop_grace", 0.3)
    kw.setdefault("kill_grace", 0.3)
    return Config(home=str(tmp_path), log_dir=str(tmp_path / "logs"), **kw)


def make_mp(tmp_path, code, **cfg_kw):
    cfg = make_cfg(tmp_path, **cfg_kw)
    log = NodeLog(cfg.log_dir, "n", cfg.ring_lines, cfg.keep_runs)
    states = []
    mp = pr.ManagedProcess(
        {"node": "n", "alt_id": "a", "params": {},
         "descriptor": {"supervise": "inherit",
                        "start": [sys.executable, "-c", code]}},
        cfg, log, on_state=lambda m: states.append(m.state))
    return mp, states, log


async def wait_for(cond, timeout=5.0):
    async def poll():
        while not cond():
            await asyncio.sleep(0.01)
    await asyncio.wait_for(poll(), timeout)


async def test_survives_grace_becomes_running_then_stops_clean(tmp_path):
    mp, states, _ = make_mp(tmp_path, "import time; time.sleep(30)")
    await mp.start()
    assert mp.state == pr.LAUNCHING and mp.pid
    await wait_for(lambda: mp.state == pr.RUNNING)
    await mp.stop()
    assert mp.state == pr.STOPPED          # stop requested ⇒ not a crash
    assert states == [pr.LAUNCHING, pr.RUNNING, pr.STOPPING, pr.STOPPED]


async def test_instant_failure_is_crashed_with_exit_code(tmp_path):
    mp, _, _ = make_mp(tmp_path, "raise SystemExit(3)")
    await mp.start()
    await mp.wait()
    assert mp.state == pr.CRASHED and mp.exit_code == 3


async def test_spawn_failure_is_crashed_with_the_reason_in_the_log(tmp_path):
    # A command that cannot even be exec'd used to raise out of start(),
    # leaving the node at stopped/pid=None with no state event and an
    # empty run file (#93).
    cfg = make_cfg(tmp_path)
    log = NodeLog(cfg.log_dir, "n", cfg.ring_lines, cfg.keep_runs)
    states = []
    argv = ["/nonexistent/sheppy-test-binary"]
    mp = pr.ManagedProcess(                # the shape ProcessTable passes
        {"node": "n", "alt_id": "a", "params": {}, "argv": argv,
         "descriptor": {"supervise": "inherit", "start": argv}},
        cfg, log, on_state=lambda m: states.append(m.state))
    await mp.start()
    assert mp.state == pr.CRASHED and mp.pid is None and mp.exit_code is None
    assert mp._exited.is_set() and states == [pr.CRASHED]
    assert any("No such file" in line for line in log.tail())


async def test_non_string_argv_element_is_crashed_too(tmp_path):
    # create_subprocess_exec raises TypeError for this, not ValueError.
    cfg = make_cfg(tmp_path)
    log = NodeLog(cfg.log_dir, "n", cfg.ring_lines, cfg.keep_runs)
    argv = [sys.executable, 42]
    mp = pr.ManagedProcess(
        {"node": "n", "alt_id": "a", "params": {}, "argv": argv,
         "descriptor": {"supervise": "inherit", "start": argv}},
        cfg, log, on_state=lambda m: None)
    await mp.start()
    assert mp.state == pr.CRASHED and mp.pid is None
    assert any("cannot start" in line for line in log.tail())


async def test_late_crash_after_running(tmp_path):
    mp, states, _ = make_mp(
        tmp_path, "import time; time.sleep(0.5); raise SystemExit(2)",
        launch_grace=0.1)
    await mp.start()
    await mp.wait()
    assert states == [pr.LAUNCHING, pr.RUNNING, pr.CRASHED]
    assert mp.exit_code == 2


async def test_sigint_ignorer_is_escalated(tmp_path):
    code = ("import signal, time\n"
            "signal.signal(signal.SIGINT, signal.SIG_IGN)\n"
            "time.sleep(30)\n")
    mp, _, _ = make_mp(tmp_path, code)
    await mp.start()
    await wait_for(lambda: mp.state == pr.RUNNING)
    await mp.stop()                        # SIGINT ignored → SIGTERM lands
    assert mp.state == pr.STOPPED


async def test_dying_words_reach_the_ring(tmp_path):
    mp, _, log = make_mp(tmp_path,
                         "print('goodbye cruel world'); raise SystemExit(1)")
    await mp.start()
    await mp.wait()
    assert "goodbye cruel world" in log.tail()


async def test_process_group_kills_grandchildren(tmp_path):
    code = ("import subprocess, sys\n"
            "p = subprocess.Popen(['sleep', '30'])\n"
            "print(p.pid, flush=True)\n"
            "p.wait()\n")
    mp, _, log = make_mp(tmp_path, code)
    await mp.start()
    await wait_for(lambda: log.read_new() is not None and log.tail())
    grandchild = int(log.tail()[0])
    await mp.stop()
    await asyncio.sleep(0.1)               # give the kernel a beat to reap
    with pytest.raises(ProcessLookupError):
        os.kill(grandchild, 0)


async def test_child_is_watched_even_if_first_state_callback_raises(tmp_path):
    # start() has already forked when it reports LAUNCHING; a failure in
    # that report must not leave the child running unwatched (#86).
    cfg = make_cfg(tmp_path)
    log = NodeLog(cfg.log_dir, "n", cfg.ring_lines, cfg.keep_runs)
    states = []

    def flaky(m):
        states.append(m.state)
        if len(states) == 1:
            raise OSError("disk full")

    argv = [sys.executable, "-c", "import time; time.sleep(30)"]
    mp = pr.ManagedProcess(                # the shape ProcessTable passes
        {"node": "n", "alt_id": "a", "params": {}, "argv": argv,
         "descriptor": {"supervise": "inherit", "start": argv}},
        cfg, log, on_state=flaky)
    with pytest.raises(OSError):
        await mp.start()
    assert mp._watch_task is not None
    os.killpg(mp.pid, 9)
    await asyncio.wait_for(mp.wait(), 5)
    assert mp.state == pr.CRASHED


async def test_stop_outlasts_leader_until_group_is_empty(tmp_path):
    # The leader dies on SIGINT at once, but its helper (same process
    # group) ignores SIGINT. stop() must keep escalating against the group
    # rather than declaring victory when the leader alone is gone (#89).
    helper = ("import signal, time\n"
              "signal.signal(signal.SIGINT, signal.SIG_IGN)\n"
              "print('ready', flush=True)\n"
              "time.sleep(30)\n")
    code = ("import subprocess, sys, time\n"
            f"p = subprocess.Popen([sys.executable, '-c', {helper!r}])\n"
            "print(p.pid, flush=True)\n"
            "time.sleep(30)\n")
    mp, _, log = make_mp(tmp_path, code)
    await mp.start()
    await wait_for(lambda: log.read_new() is not None and len(log.tail()) >= 2)
    helper_pid = int(log.tail()[0])
    await mp.stop()
    assert mp.state == pr.STOPPED
    with pytest.raises(ProcessLookupError):
        os.kill(helper_pid, 0)              # SIGTERM reached the survivor


async def test_stop_waits_for_and_kills_a_child_in_its_own_group(tmp_path):
    # Like xinit: the child moves into its own group (setpgid) and the
    # leader, on SIGINT, sends it SIGHUP and exits. The child is slow to
    # honour SIGHUP, so stop must keep waiting on the session, not the
    # leader's emptied group, and finish it off (#265).
    child = ("import os, signal, time\n"
             "os.setpgid(0, 0)\n"
             "signal.signal(signal.SIGHUP, lambda *a: time.sleep(30))\n"
             "print(os.getpid(), flush=True)\n"
             "time.sleep(30)\n")
    code = ("import os, signal, subprocess, sys, time\n"
            f"p = subprocess.Popen([sys.executable, '-c', {child!r}],\n"
            "                     stdout=subprocess.PIPE)\n"
            "try:\n"
            "    print(p.stdout.readline().decode(), end='', flush=True)\n"
            "    time.sleep(30)\n"
            "except KeyboardInterrupt:\n"
            "    os.killpg(p.pid, signal.SIGHUP)\n")
    mp, _, log = make_mp(tmp_path, code)
    await mp.start()
    await wait_for(lambda: log.read_new() is not None and log.tail())
    child_pid = int(log.tail()[0])
    assert os.getpgid(child_pid) == child_pid != mp.pid
    t0 = asyncio.get_running_loop().time()
    await mp.stop()
    assert mp.state == pr.STOPPED
    # Not signalled by sheppy until the leader had stop_grace to stop it.
    assert asyncio.get_running_loop().time() - t0 >= 0.3
    with pytest.raises(ProcessLookupError):
        os.kill(child_pid, 0)              # killed and reaped
