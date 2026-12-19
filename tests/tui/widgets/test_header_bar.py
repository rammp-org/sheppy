from textual.app import ComposeResult
from sheppy.tui.widgets.header_bar import HeaderBar
from tests.tui.widgets._themed import ThemedApp


class _Harness(ThemedApp):
    def compose(self) -> ComposeResult:
        yield HeaderBar()


async def test_header_shows_profile_source_and_errors():
    app = _Harness()
    async with app.run_test():
        hb = app.query_one(HeaderBar)
        hb.update_state("integration-test", True, "system.yaml", 12, 3)
        assert "integration-test" in str(app.query_one("#profilebar").content)
        assert "*" in str(app.query_one("#profilebar").content)
        src = str(app.query_one("#hb-source").content)
        assert "system.yaml" in src and "12" in src
        assert "3" in str(app.query_one("#hb-errors").content)


async def test_header_none_profile_and_no_errors():
    app = _Harness()
    async with app.run_test():
        hb = app.query_one(HeaderBar)
        hb.update_state(None, False, "system.yaml", 1, 0)
        bar = str(app.query_one("#profilebar").content)
        assert "none" in bar.lower() and "*" not in bar


async def test_header_shows_running_count_when_given():
    app = _Harness()
    async with app.run_test():
        hb = app.query_one(HeaderBar)
        hb.update_state("p", False, "system.yaml", 12, 0, running=3)
        src = str(app.query_one("#hb-source").content)
        assert "● 3 running" in src


async def test_header_omits_running_count_when_none():
    app = _Harness()
    async with app.run_test():
        hb = app.query_one(HeaderBar)
        hb.update_state("p", False, "system.yaml", 12, 0)
        src = str(app.query_one("#hb-source").content)
        assert "running" not in src


async def test_header_brand_is_the_sheep_and_the_dog():
    app = _Harness()
    async with app.run_test():
        assert "🐑🐕 sheppy" in str(app.query_one("#hb-brand").content)   # #54


async def test_header_updates_only_text_that_changed(monkeypatch):
    # Static.update lays out the whole screen (#281).
    from textual.widgets import Static
    app = _Harness()
    async with app.run_test():
        hb = app.query_one(HeaderBar)
        hb.update_state("p", False, "system.yaml", 12, 0, running=3)
        updated = []
        monkeypatch.setattr(Static, "update", lambda self, *a, **kw:
                            updated.append(self.id))
        hb.update_state("p", False, "system.yaml", 12, 0, running=3)
        assert updated == []
        hb.update_state("p", False, "system.yaml", 12, 0, running=4)
        assert updated == ["hb-source"]


async def test_clock_is_laid_out_at_its_full_width():
    app = _Harness()
    async with app.run_test() as pilot:
        await pilot.pause()
        clock = app.query_one("#hb-clock")
        assert clock.region.width == len("◷ 00:00:00")
