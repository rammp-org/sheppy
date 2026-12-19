import asyncio
from dataclasses import replace

import pytest

from sheppy.launch import resolve
from sheppy.manifest import load_manifest
from sheppy.tui.app import SheppyApp
from sheppy.tui.daemon_modals import ConvergeModal
from sheppy.tui.widgets import status as st
from tests.tui._fake_daemon import FakeDaemonClient, payload

MANIFEST = "examples/cockpit-demo.yaml"


def make_app(fake):
    return SheppyApp(load_manifest(MANIFEST), path=MANIFEST, client=fake)


def test_drift_returns_none_when_resolve_fails(monkeypatch):
    # A launcher raising in launch() must never crash _drift, which runs
    # on every daemon status event via the per-node refresh loop.
    app = SheppyApp(load_manifest(MANIFEST), path=MANIFEST)
    node = app.manifest.node("camera")
    app.state.select("camera", "realsense")
    monkeypatch.setattr("sheppy.tui.app.resolve",
                        lambda *a, **kw: (None, ["boom"]))
    payload = {"state": "running", "spec": {"alt_id": "realsense"}}
    assert app._drift(node, payload) is None


def _relaunched_differently():
    p = payload("camera", "running", alt="realsense")
    p["spec"]["descriptor"] = {**p["spec"]["descriptor"],
                               "start": ["bash", "-c", "exec old-realsense"]}
    return p


def _params_differ_same_command():
    # e.g. a process-kind node, which ignores params: restarting would run
    # the same command, so it hasn't drifted.
    p = payload("camera", "running", alt="realsense")
    p["spec"]["params"] = {**p["spec"]["params"], "enable_depth": False}
    return p


@pytest.mark.parametrize("selected, running, reason", [
    (None, None, None),
    ("realsense", payload("camera", "running", alt="realsense"), None),
    ("realsense", None, "realsense selected, not running"),
    ("realsense", payload("camera", "crashed", alt="realsense"),
     "realsense selected, not running"),
    (None, payload("camera", "running", alt="mock_camera"),
     "running mock_camera, nothing selected"),
    ("realsense", payload("camera", "running", alt="mock_camera"),
     "running mock_camera, selected realsense"),
    ("realsense", payload("camera", "running", alt="realsense",
                          params={"enable_depth": False}),
     "params changed"),
    ("realsense", _params_differ_same_command(), None),
    ("realsense", _relaunched_differently(),
     "launch command changed"),
    ("realsense", payload("camera", "running", alt="bag_v9"),
     "running bag_v9, not in this manifest"),
])
def test_drift_names_the_reason(selected, running, reason):
    app = SheppyApp(load_manifest(MANIFEST), path=MANIFEST)
    if selected:
        app.state.select("camera", selected)
    assert app._drift(app.manifest.node("camera"), running) == reason


def test_drift_resolves_again_only_when_the_params_change(monkeypatch):
    # _drift runs for every running node on each status refresh (#279).
    real, calls = resolve, []

    def counting(*a, **kw):
        calls.append(a[1])
        return real(*a, **kw)

    monkeypatch.setattr("sheppy.tui.app.resolve", counting)
    app = SheppyApp(load_manifest(MANIFEST), path=MANIFEST)
    app.state.select("camera", "realsense")
    node = app.manifest.node("camera")
    running = payload("camera", "running", alt="realsense")
    assert app._drift(node, running) is None
    assert app._drift(node, running) is None
    assert calls == ["camera"]
    app.state.override("camera", "enable_depth", False)
    assert app._drift(node, running) == "params changed"
    assert calls == ["camera", "camera"]


def test_drift_follows_a_command_that_changed_since_it_was_resolved(
        monkeypatch):
    # e.g. its compose file was edited, then the node relaunched with it.
    app = SheppyApp(load_manifest(MANIFEST), path=MANIFEST)
    app.state.select("camera", "realsense")
    node = app.manifest.node("camera")
    assert app._drift(node, payload("camera", "running",
                                    alt="realsense")) is None
    relaunched = _relaunched_differently()
    spec, _ = resolve(app.manifest, "camera", node.alternatives[0],
                      app.state.effective_params("camera"))
    monkeypatch.setattr("sheppy.tui.app.resolve", lambda *a, **kw: (
        replace(spec, descriptor=replace(
            spec.descriptor,
            start=relaunched["spec"]["descriptor"]["start"])), []))
    assert app._drift(node, relaunched) is None


async def test_converge_node_survives_launcher_raising(monkeypatch):
    fake = FakeDaemonClient()
    app = make_app(fake)
    monkeypatch.setattr("sheppy.tui.app.resolve",
                        lambda *a, **kw: (None, ["boom"]))
    async with app.run_test() as pilot:
        await pilot.pause()
        await pilot.press("enter", "enter", "escape")   # select camera alt
        await pilot.press("space")                      # converge_node
        await pilot.pause()
        assert not any(op == "launch" for op, _ in fake.requests)
        assert any("boom" in w for w in app._runtime_warnings)


async def test_converge_all_shows_plan_then_executes():
    fake = FakeDaemonClient()
    app = make_app(fake)
    async with app.run_test() as pilot:
        await pilot.pause()
        await pilot.press("enter", "enter", "escape")   # select camera alt
        await pilot.press("L")
        await pilot.pause()
        assert isinstance(app.screen, ConvergeModal)
        text = " ".join(str(s.content) for s in app.screen.query("Static"))
        assert "start camera" in text
        await pilot.press("enter")
        await pilot.pause()
        launches = [kw for op, kw in fake.requests if op == "launch"]
        assert launches and launches[-1]["spec"]["node"] == "camera"


async def test_long_plan_fits_the_screen_with_the_hint_visible():
    # #113: a 30-action plan made a 36-row dialog on a 30-row terminal,
    # with the confirm hint and the last actions off screen.
    app = make_app(FakeDaemonClient())
    results: list = []
    async with app.run_test(size=(100, 30)) as pilot:
        await pilot.pause()
        actions = [("start", f"node_{i}") for i in range(30)]
        app.push_screen(ConvergeModal(actions), results.append)
        await pilot.pause()
        screen = app.screen.region
        assert screen.contains_region(app.screen.query_one("#dialog").region)
        hint = app.screen.query_one(".dialog-hint")
        assert "enter apply" in str(hint.content)
        assert screen.contains_region(hint.region)
        await pilot.press("enter")            # the scrolling body must not eat it
        await pilot.pause()
        assert results == [True]


async def test_converge_all_escape_touches_nothing():
    fake = FakeDaemonClient()
    app = make_app(fake)
    async with app.run_test() as pilot:
        await pilot.pause()
        await pilot.press("enter", "enter", "escape")
        await pilot.press("L")
        await pilot.press("escape")
        await pilot.pause()
        assert not any(op == "launch" for op, _ in fake.requests)


async def test_converge_all_when_converged_warns():
    fake = FakeDaemonClient()
    app = make_app(fake)
    async with app.run_test() as pilot:
        await pilot.pause()
        await pilot.press("L")                # nothing selected, nothing runs
        await pilot.pause()
        assert not isinstance(app.screen, ConvergeModal)
        assert any("already converged" in w for w in app._runtime_warnings)


async def test_converge_all_keeps_an_event_newer_than_its_status_reply():
    # A crash event read with the status reply is newer than the reply;
    # Apply All must not put the older "running" back (#259).
    fake = FakeDaemonClient({"camera": payload("camera", "running",
                                               alt="realsense")})
    request = fake.request

    async def request_then_crash(op, **kw):
        reply = await request(op, **kw)
        if op == "status":
            fake.push(payload("camera", "crashed", alt="realsense"))
        return reply
    app = make_app(fake)
    async with app.run_test() as pilot:
        await pilot.pause()
        fake.request = request_then_crash     # Apply All's request only
        await pilot.press("L")
        await pilot.pause()
        assert app.actual["camera"]["state"] == "crashed"
        assert st.glyph(st.Status.CRASHED) in \
            str(app.query_one("#node-0 .col-status").content)


async def test_converge_all_leaves_orphans_alone():
    fake = FakeDaemonClient({"old_recorder": payload("old_recorder",
                                                     "running")})
    app = make_app(fake)
    async with app.run_test() as pilot:
        await pilot.pause()
        await pilot.press("enter", "enter", "escape", "L")
        await pilot.pause()
        await pilot.press("enter")
        await pilot.pause()
        assert not any(op == "stop" for op, _ in fake.requests)


async def test_converge_all_leaves_unresolved_nodes_alone(monkeypatch):
    # camera is selected and running; its launcher now fails to resolve.
    # Apply-all must not stop it (#98): it stays out of the plan, and the
    # unselected lidar is still stopped.
    fake = FakeDaemonClient({
        "camera": payload("camera", "running", alt="realsense"),
        "lidar": payload("lidar", "running"),
    })
    app = make_app(fake)
    monkeypatch.setattr("sheppy.tui.app.resolve",
                        lambda *a, **kw: (None, ["boom"]))
    async with app.run_test() as pilot:
        await pilot.pause()
        app.state.select("camera", "realsense")
        await pilot.press("L")
        await pilot.pause()
        assert isinstance(app.screen, ConvergeModal)
        text = " ".join(str(s.content) for s in app.screen.query("Static"))
        assert "camera" not in text
        await pilot.press("enter")
        await pilot.pause()
        stopped = [kw["node"] for op, kw in fake.requests if op == "stop"]
        assert stopped == ["lidar"]
        assert any("camera" in w and "left as is" in w
                   for w in app._runtime_warnings)


async def test_space_and_apply_all_refuse_an_alternative_with_load_errors(
        tmp_path):
    # An alternative that failed validation is never launched (#61): both
    # `space` and `L` refuse it, and the load error lands in the overlay.
    path = tmp_path / "system.yaml"
    path.write_text(
        "machines: []\n"
        "nodes:\n"
        "  - name: cam\n"
        "    alternatives:\n"
        "      - id: nocmd\n"
        "        kind: process\n")
    fake = FakeDaemonClient()
    app = SheppyApp(load_manifest(str(path)), path=str(path), client=fake)
    async with app.run_test() as pilot:
        await pilot.pause()
        app.state.select("cam", "nocmd")
        await pilot.press("space")
        await pilot.pause()
        assert not any(op == "launch" for op, _ in fake.requests)
        assert any("needs 'command'" in w for w in app._runtime_warnings)
        assert app.show_errors
        await pilot.press("L")
        await pilot.pause()
        assert not isinstance(app.screen, ConvergeModal)
        assert not any(op == "launch" for op, _ in fake.requests)


async def test_space_and_apply_all_refuse_a_duplicate_node_name(tmp_path):
    # Two nodes named cam (#231): neither row launches, and `space` on the
    # second row or `L` warns instead of crashing on the mismatched copy.
    path = tmp_path / "system.yaml"
    path.write_text(
        "machines: []\n"
        "nodes:\n"
        "  - name: cam\n"
        "    alternatives:\n"
        "      - {id: a, kind: process, command: \"true\"}\n"
        "  - name: cam\n"
        "    alternatives:\n"
        "      - {id: b, kind: process, command: \"true\"}\n")
    fake = FakeDaemonClient()
    app = SheppyApp(load_manifest(str(path)), path=str(path), client=fake)
    async with app.run_test() as pilot:
        await pilot.pause()
        app.state.select("cam", "a")
        await pilot.press("down", "space")
        await pilot.pause()
        assert not any(op == "launch" for op, _ in fake.requests)
        dup = "'cam': not launched, duplicate node name 'cam'"
        assert dup in app._runtime_warnings
        app._runtime_warnings.clear()
        await pilot.press("L")
        await pilot.pause()
        assert not isinstance(app.screen, ConvergeModal)
        assert not any(op == "launch" for op, _ in fake.requests)
        assert dup in app._runtime_warnings


async def test_converge_all_survives_status_error_reply():
    fake = FakeDaemonClient()
    app = make_app(fake)
    async with app.run_test() as pilot:
        await pilot.pause()
        # Connected at startup; now make the daemon's status handler reply
        # not-ok (no "nodes" key) so converge_all hits the guard, not a crash.
        fake.status_not_ok = True
        await pilot.press("enter", "enter", "escape")   # select an alt
        await pilot.press("L")
        await pilot.pause()
        # no crash, no modal, no launch issued
        assert not isinstance(app.screen, ConvergeModal)
        assert not any(op == "launch" for op, _ in fake.requests)


async def test_stop_all_confirms_and_includes_orphans():
    fake = FakeDaemonClient({
        "camera": payload("camera", "running", alt="realsense"),
        "old_recorder": payload("old_recorder", "running"),
    })
    app = make_app(fake)
    async with app.run_test() as pilot:
        await pilot.pause()
        await pilot.press("X")
        await pilot.pause()
        # ConfirmModal accepts "y" (see profile_modals.py ConfirmModal.on_key)
        await pilot.press("y")
        await pilot.pause()
        stopped = sorted(kw["node"] for op, kw in fake.requests
                         if op == "stop")
        assert stopped == ["camera", "old_recorder"]


async def test_snapshot_copies_running_set_and_skips_orphans():
    fake = FakeDaemonClient({
        "camera": payload("camera", "running", alt="mock_camera"),
        "old_recorder": payload("old_recorder", "running"),
    })
    app = make_app(fake)
    async with app.run_test() as pilot:
        await pilot.pause()
        await pilot.press("!")
        await pilot.pause()
        assert app.state.selected("camera") == "mock_camera"
        assert app.state.is_dirty is True
        assert "mock_camera" in str(app.query_one("#node-0 .col-alt").content)
        assert any("old_recorder" in w for w in app._runtime_warnings)


async def test_snapshot_keeps_the_loaded_profiles_description():
    # #115: `!` kept the active profile name but re-applied with the
    # default description, so the next `s` rewrote the file without it.
    fake = FakeDaemonClient({"camera": payload("camera", "running",
                                               alt="mock_camera")})
    app = make_app(fake)
    async with app.run_test() as pilot:
        await pilot.pause()
        app.state.apply({}, {}, "described", description="keep me")
        await pilot.press("!")
        await pilot.pause()
        assert app.state.active_profile_name == "described"
        assert app.state.description == "keep me"
        assert app.state.to_profile("described").description == "keep me"


async def test_converge_all_runs_actions_in_parallel():
    # lidar is in the manifest but unselected -> "stop"; camera -> "start"
    fake = FakeDaemonClient({"lidar": payload("lidar", "running")})
    fake.delay = 0.05
    app = make_app(fake)
    async with app.run_test() as pilot:
        await pilot.pause()
        await pilot.press("enter", "enter", "escape")   # select camera alt
        await pilot.press("L")
        await pilot.pause()
        assert isinstance(app.screen, ConvergeModal)
        await pilot.press("enter")
        await asyncio.sleep(0.2)
        await pilot.pause()
        ops = [op for op, _ in fake.requests if op in ("launch", "stop")]
        assert len(ops) >= 2
        assert fake.max_inflight == len(ops)


async def test_stop_all_stops_nodes_in_parallel():
    fake = FakeDaemonClient({
        "camera": payload("camera", "running", alt="realsense"),
        "old_recorder": payload("old_recorder", "running"),
    })
    fake.delay = 0.05
    app = make_app(fake)
    async with app.run_test() as pilot:
        await pilot.pause()
        await pilot.press("X")
        await pilot.pause()
        await pilot.press("y")
        await asyncio.sleep(0.2)
        await pilot.pause()
        assert sum(op == "stop" for op, _ in fake.requests) == 2
        assert fake.max_inflight == 2
