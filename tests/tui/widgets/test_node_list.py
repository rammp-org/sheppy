from textual.app import ComposeResult
from sheppy.manifest import Node, Alternative
from sheppy.tui.widgets.node_list import NodeList, NodeRow, RuntimeCell
from sheppy.tui.widgets import status as st
from tests.tui.widgets._themed import ThemedApp


def _nodes():
    return [
        Node(name="camera", alternatives=[
            Alternative(id="realsense", kind="launch_file",
                        package="realsense2_camera", machine="robot")]),
        Node(name="planner", alternatives=[
            Alternative(id="astar", kind="process", command="true")]),
    ]


NODES: dict = {}       # empty selection — _Harness's second (selection) arg


class _Harness(ThemedApp):
    def __init__(self, selection):
        super().__init__()
        self._selection = selection

    def compose(self) -> ComposeResult:
        yield NodeList(_nodes(), self._selection)


async def test_rows_show_name_alt_and_host():
    app = _Harness({"camera": "realsense"})
    async with app.run_test():
        row = app.query_one("#node-0")
        assert "camera" in row.cell("name")
        assert "realsense" in row.cell("alt")
        assert "robot" in row.cell("host")


async def test_unselected_row_shows_dashes():
    app = _Harness({})
    async with app.run_test():
        row = app.query_one("#node-1")
        assert "—" in row.cell("alt")


async def test_set_selection_updates_row():
    app = _Harness({})
    async with app.run_test():
        app.query_one(NodeList).set_selection({"planner": "astar"})
        row = app.query_one("#node-1")
        assert "astar" in row.cell("alt")


async def test_set_runtime_renders_glyph_drift_and_usage():
    app = _Harness({})               # existing two-node harness
    async with app.run_test():
        nl = app.query_one(NodeList)
        nl.set_runtime({
            "camera": RuntimeCell(st.Status.RUNNING, drift=True,
                                  usage="3% 142M"),
            "planner": RuntimeCell(st.Status.CRASHED),
        })
        row0 = app.query_one("#node-0").cell("status")
        assert st.glyph(st.Status.RUNNING) in row0 and "Δ" in row0
        assert "3% 142M" in app.query_one("#node-0").cell("usage")
        row1 = app.query_one("#node-1").cell("status")
        assert st.glyph(st.Status.CRASHED) in row1 and "Δ" not in row1


async def test_rows_start_unknown_until_runtime_arrives():
    app = _Harness({})
    async with app.run_test():
        assert "?" in app.query_one("#node-0").cell("status")


async def test_set_selection_marks_alt_not_status():
    app = _Harness({})
    async with app.run_test():
        nl = app.query_one(NodeList)
        nl.set_selection({"camera": "real"})
        row = app.query_one("#node-0")
        assert row.cell("alt") == "real" and row.cell("alt_set")
        assert "?" in app.query_one("#node-0").cell("status")


async def test_arrow_nav_keeps_focus_and_emits_highlight():
    app = _Harness({})
    async with app.run_test() as pilot:
        nl = app.query_one(NodeList)
        assert nl.has_focus
        await pilot.press("down")
        await pilot.pause()
        assert nl.has_focus and nl.index == 1


async def test_set_orphans_appends_divider_and_rows():
    app = _Harness(NODES)
    async with app.run_test() as pilot:
        nl = app.query_one(NodeList)
        await nl.set_orphans([{"node": "ghost", "state": "running",
                               "spec": {"alt_id": "old"}}])
        await pilot.pause()                    # laid out: NODE has a width
        rows = " ".join(r.render().plain for r in app.query(NodeRow))
        assert "ghost" in rows and "old" in rows
        await nl.set_orphans([])               # idempotent clear
        rows = " ".join(r.render().plain for r in app.query(NodeRow))
        assert "ghost" not in rows


async def test_set_runtime_leaves_unchanged_rows_alone(monkeypatch):
    # Re-rendering a row that shows the same text is wasted work on every
    # usage tick (#259).
    app = _Harness({})
    async with app.run_test():
        nl = app.query_one(NodeList)
        cells = {"camera": RuntimeCell(st.Status.RUNNING, usage="3% 142M")}
        nl.set_runtime(cells)
        refreshed = []
        monkeypatch.setattr(NodeRow, "refresh",
                            lambda self, *a, **k: refreshed.append(self.id))
        nl.set_runtime(cells)
        assert refreshed == []
        nl.set_runtime({"camera": RuntimeCell(st.Status.RUNNING,
                                              usage="4% 142M")})
        assert refreshed == ["node-0"]


async def test_row_is_muted_with_the_cursor_on_it_and_draws_names_literally():
    nodes = [Node(name="cam[bold]era", alternatives=[]), Node(name="b", alternatives=[])]

    class _App(ThemedApp):
        def compose(self) -> ComposeResult:
            yield NodeList(nodes, {})

    app = _App()
    async with app.run_test() as pilot:
        nl = app.query_one(NodeList)
        nl.focus()
        nl.index = 0
        await pilot.pause()
        cursor, other = app.query_one("#node-0"), app.query_one("#node-1")
        assert cursor.highlighted
        assert cursor.styles.color == other.styles.color
        assert "cam[bold]era" in cursor.render().plain
