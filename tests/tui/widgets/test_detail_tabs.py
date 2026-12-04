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
    async with app.run_test():
        dt = app.query_one(DetailTabs)
        node = _node()
        dt.show(node, node.alternatives[0])
        assert "realsense" in str(app.query_one("#detail").content)
        topics = str(app.query_one("#detail-topics").content)
        assert "/camera/img" in topics and "phase 4" in topics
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
        await pilot.pause(0.2)     # rows wait for the cursor to rest
        await pilot.pause()
        rate, frame = app.query(ParamRow)
        assert rate.query_one(Input).value == "30"
        assert frame.query_one(Input).value == '"base"'
        assert plain(rate.query_one(".param-note")) == "← 10"
        assert plain(frame.query_one(".param-note")) == ""
        # one column of values, under a params label, with no inline hint
        assert [plain(r.query_one(".param-key")) for r in (rate, frame)] \
            == ["  rate   ", "  frame  "]
        texts = [plain(s) for s in app.query_one(ParamFields).query(Static)]
        assert texts[0] == "params"
        assert not any("Enter applies" in t for t in texts)
        theme = app.theme_variables
        assert rate.query_one(Input).styles.color == Color.parse(
            theme["warning"])                       # the palette's yellow
        assert frame.query_one(Input).styles.color == Color.parse(
            theme["foreground"])
        assert rate.query_one(".param-key").styles.color == Color.parse(
            theme["warning"])
        assert frame.query_one(".param-key").styles.color == Color.parse(
            theme["muted"])                         # as the grid's labels
        assert frame.query_one(Input).styles.text_style.underline
        rate.query_one(Input).focus()
        await pilot.pause()
        assert rate.styles.background == Color.parse(theme["sel-bg"])
        assert rate.query_one(Input).styles.color == Color.parse(
            theme["warning"])                       # still yellow, focused


async def test_param_fields_wait_for_the_cursor_to_rest(monkeypatch):
    # A row is four widgets; building them for every node the cursor
    # passed made moving through the list slow (#261).
    monkeypatch.setattr(ParamFields, "REST", 60)
    app = _Harness()
    async with app.run_test() as pilot:
        fields = app.query_one(ParamFields)
        for node in ("a", "b"):
            fields.show(node, {"rate": 1}, {"rate": 1})
            await pilot.pause()
        assert not app.query(ParamRow) and not fields.display
        fields.focus_first()                    # p edits at once
        await pilot.pause()
        row = app.query_one(ParamRow)
        assert row.node == "b" and app.focused is row.query_one(Input)


async def test_a_left_nodes_fired_build_mounts_nothing(monkeypatch):
    monkeypatch.setattr(ParamFields, "REST", 60)
    app = _Harness()
    async with app.run_test() as pilot:
        fields = app.query_one(ParamFields)
        fields.show("a", {"rate": 1}, {"rate": 1})
        left = fields._pending
        fields.show("b", {"rate": 1}, {"rate": 1})
        await fields._mount_rows(left)  # a's timer fired before b came
        await pilot.pause()
        assert not app.query(ParamRow) and not fields.display


async def test_moving_on_before_the_edit_focus_lands(monkeypatch):
    monkeypatch.setattr(ParamFields, "REST", 60)
    app = _Harness()
    async with app.run_test() as pilot:
        fields = app.query_one(ParamFields)
        fields.show("a", {"rate": 1}, {"rate": 1})
        fields.focus_first()
        fields.show("b", {"rate": 1}, {"rate": 1})   # before the focus runs
        await pilot.pause()                          # used to raise NoMatches
        assert not isinstance(app.focused, Input)


async def test_pane_removed_while_the_edit_focus_waits(monkeypatch):
    monkeypatch.setattr(ParamFields, "REST", 60)
    app = _Harness()
    async with app.run_test() as pilot:
        fields = app.query_one(ParamFields)
        fields.show("a", {"rate": 1}, {"rate": 1})
        recompose = fields.recompose

        async def removed_meanwhile():
            fields.parent.remove_children([fields])  # e.g. the app exits
            await recompose()           # mounts nothing: the pane is going
        fields.recompose = removed_meanwhile
        fields.focus_first()
        await pilot.pause()             # used to raise NoMatches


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
        await pilot.pause(0.2)     # rows wait for the cursor to rest
        await pilot.pause()
        footer = app.query_one(StatusFooter)
        def hints():
            return " ".join(" ".join(plain(s).split()) for s in
                            footer.query(".keys, .param-keys") if s.display)
        assert "save" in hints() and "next param" not in hints()
        rate, frame = app.query(ParamRow)
        rate.query_one(Input).focus()
        await pilot.pause()
        assert hints() == "enter apply esc revert tab next param"
        await pilot.press("tab")                    # the next param
        assert app.focused is frame.query_one(Input)
        assert "next param" in hints()
        app.set_focus(None)
        await pilot.pause()
        assert "save" in hints() and "next param" not in hints()
