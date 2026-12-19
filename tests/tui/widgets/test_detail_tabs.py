from textual import events
from textual.app import ComposeResult
from tests.tui.widgets._themed import ThemedApp, plain
from sheppy.manifest import Node, Alternative
from textual.color import Color
from textual.widgets import Input, Static
from sheppy.tui.widgets.detail_tabs import (DetailTabs, ParamFields,
                                            ParamRow, _param_keys,
                                            format_detail)
from sheppy.tui.widgets.status_footer import StatusFooter


def _node():
    return Node(name="camera", alternatives=[
        Alternative(id="realsense", kind="launch_file",
                    package="realsense2_camera", launch_file="rs_launch.py",
                    publishes=["/camera/img"], subscribes=["/tf"])])


class _Harness(ThemedApp):
    def compose(self) -> ComposeResult:
        yield DetailTabs()


def test_format_detail_covers_kinds():
    alt = Alternative(id="u", kind="process", command="/opt/sim/Unreal -game")
    assert "/opt/sim/Unreal -game" in format_detail(alt)


async def test_show_populates_detail_topics_yaml():
    app = _Harness()
    async with app.run_test() as pilot:
        dt = app.query_one(DetailTabs)
        node = _node()
        dt.show(node, node.alternatives[0])
        assert "realsense" in str(app.query_one("#detail").content)
        topics = str(app.query_one("#detail-topics").content)
        assert "/camera/img" in topics and "phase 4" in topics
        assert str(app.query_one("#detail-yaml").content) == ""  # not shown
        dt.activate("tab-yaml")
        await pilot.pause()
        assert "realsense2_camera" in str(app.query_one("#detail-yaml").content)


async def test_show_none_is_defensive():
    app = _Harness()
    async with app.run_test():
        dt = app.query_one(DetailTabs)
        dt.show(_node(), None)  # must not raise
        assert str(app.query_one("#detail").content) == ""


async def test_selected_params_are_fields_yellow_when_edited():
    app = _Harness()
    async with app.run_test() as pilot:
        dt = app.query_one(DetailTabs)
        alt = Alternative(id="sim", kind="process", command="true",
                          params={"rate": 10, "frame": "base"})
        dt.show(Node(name="camera", alternatives=[alt]), alt,
                params={"rate": 30, "frame": "base"})
        await pilot.pause()
        fields, row = app.query_one(ParamFields), app.query_one(ParamRow)
        theme = app.theme_variables
        # the field holds the first param; one column of values, under a
        # params label, with no inline hint
        assert row.param == "rate" and row.query_one(Input).value == "30"
        assert plain(row.query_one(".param-key")) == "  rate   "
        assert plain(row.query_one(".param-note")) == "← 10"
        assert row.query_one(Input).styles.color == Color.parse(
            theme["warning"])                       # the palette's yellow
        assert row.query_one(".param-key").styles.color == Color.parse(
            theme["warning"])
        assert plain(fields.query_one("#params-above")) == "params"
        assert plain(fields.query_one("#params-below")) == '  frame  "base"'

        fields.edit(1)
        await pilot.pause()
        assert row.param == "frame" and row.query_one(Input).value == '"base"'
        assert plain(row.query_one(".param-note")) == ""
        assert row.query_one(Input).styles.color == Color.parse(
            theme["foreground"])
        assert row.query_one(".param-key").styles.color == Color.parse(
            theme["muted"])                         # as the grid's labels
        assert row.query_one(Input).styles.text_style.underline
        # the param the field left, drawn as the field draws it
        assert plain(fields.query_one("#params-above")) == (
            "params\n  rate   30  ← 10")
        assert not fields.query_one("#params-below").display


async def test_a_node_with_hundreds_of_params_mounts_one_field():
    # A field per param cost ~5 ms each to mount, seconds for an engine
    # with hundreds (#271): the rest are text.
    app = _Harness()
    async with app.run_test() as pilot:
        params = {f"p{i}": i for i in range(300)}
        alt = Alternative(id="sim", kind="process", command="true",
                          params=params)
        app.query_one(DetailTabs).show(Node(name="n", alternatives=[alt]),
                                       alt, params=params)
        await pilot.pause()
        assert len(app.query(ParamRow)) == 1
        assert plain(app.query_one("#params-below")).count("\n") == 298


async def test_tab_and_a_click_move_the_field():
    app = _Harness()
    async with app.run_test() as pilot:
        params = {"a": 1, "b": 2, "c": 3}
        alt = Alternative(id="sim", kind="process", command="true",
                          params=params)
        app.query_one(DetailTabs).show(Node(name="n", alternatives=[alt]),
                                       alt, params=params)
        await pilot.pause()
        fields = app.query_one(ParamFields)
        fields.focus_first()
        await pilot.pause()
        row = app.query_one(ParamRow)
        await pilot.press("home", "9", "tab")  # the typed 9 is dropped
        assert row.param == "b" and app.focused is row.query_one(Input)
        assert row.query_one(Input).cursor_position == 1   # at the end
        await pilot.press("shift+tab")
        assert row.param == "a" and row.query_one(Input).value == "1"
        assert plain(fields.query_one("#params-below")) == "  b  2\n  c  3"
        await pilot.click("#params-below", offset=(4, 1))      # c's value
        await pilot.pause()
        assert row.param == "c" and app.focused is row.query_one(Input)
        await pilot.click("#params-above", offset=(4, 1))      # a's value
        await pilot.pause()
        assert row.param == "a"


class _EditsHarness(_Harness):
    def __init__(self) -> None:
        super().__init__()
        self.edits = []

    def on_param_row_edited(self, event) -> None:
        self.edits.append((event.param, event.value))


async def test_enter_applies_to_its_param_with_a_tab_queued_behind_it():
    # Keys queue up on a slow machine: the Tab moved the field to the next
    # param before the Enter's Submitted message was handled (#271).
    app = _EditsHarness()
    async with app.run_test() as pilot:
        params = {"rate": 1, "frame": "base"}
        alt = Alternative(id="sim", kind="process", command="true",
                          params=params)
        app.query_one(DetailTabs).show(Node(name="n", alternatives=[alt]),
                                       alt, params=params)
        await pilot.pause()
        app.query_one(ParamFields).focus_first()
        await pilot.pause()
        app.query_one(ParamRow).query_one(Input).value = "5"
        app.post_message(events.Key("enter", None))
        app.post_message(events.Key("tab", None))
        await pilot.pause()
        assert app.edits == [("rate", 5)]


async def test_another_nodes_params_move_the_field_to_the_first():
    app = _Harness()
    async with app.run_test() as pilot:
        alt = Alternative(id="sim", kind="process", command="true",
                          params={"rate": 1, "frame": "base"})
        dt = app.query_one(DetailTabs)
        dt.show(Node(name="a", alternatives=[alt]), alt, params=alt.params)
        app.query_one(ParamFields).edit(1)
        await pilot.pause()
        dt.show(Node(name="b", alternatives=[alt]), alt, params=alt.params)
        await pilot.pause()
        row = app.query_one(ParamRow)
        assert (row.node, row.param) == ("b", "rate")


def test_a_long_key_pushes_only_its_own_value():
    long = "qos_overrides./tf_static.subscription.durability"
    short, longer = _param_keys({"use_sim_time": True, long: "x"})
    assert short == "  " + "use_sim_time".ljust(24) + "  "    # capped column
    assert longer == f"  {long}  "


class _FooterHarness(ThemedApp):
    def compose(self) -> ComposeResult:
        yield DetailTabs()
        yield StatusFooter()


async def test_footer_shows_param_keys_while_a_field_has_focus():
    app = _FooterHarness()
    async with app.run_test() as pilot:
        alt = Alternative(id="sim", kind="process", command="true",
                          params={"rate": 10, "frame": "base"})
        app.query_one(DetailTabs).show(Node(name="n", alternatives=[alt]),
                                       alt, params=alt.params)
        await pilot.pause()
        footer = app.query_one(StatusFooter)
        def hints():
            return " ".join(" ".join(plain(s).split()) for s in
                            footer.query(".keys, .param-keys") if s.display)
        assert "save" in hints() and "next param" not in hints()
        app.query_one(ParamFields).focus_first()
        await pilot.pause()
        assert hints() == "enter apply esc revert tab next param"
        await pilot.press("tab")                    # the next param
        row = app.query_one(ParamRow)
        assert row.param == "frame" and app.focused is row.query_one(Input)
        assert "next param" in hints()
        app.set_focus(None)
        await pilot.pause()
        assert "save" in hints() and "next param" not in hints()
