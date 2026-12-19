import asyncio
from dataclasses import dataclass

from textual.containers import Horizontal
from textual.content import Content
from textual.message import Message
from textual.widgets import Label, ListItem, ListView

from sheppy.manifest import Node
from sheppy.tui.widgets import status as st
from sheppy.tui.widgets.theme import c


def _selected_alt(node: Node, selected_id):
    for a in node.alternatives:
        if a.id == selected_id:
            return a
    return None


@dataclass
class RuntimeCell:
    status: st.Status
    drift: "str | None" = None    # reason, when running ≠ selected
    usage: str = ""


def _status_markup(cell: RuntimeCell) -> str:
    text = c(st.color_key(cell.status), st.glyph(cell.status))
    if cell.drift:
        text += c("yellow", " Δ")
    return text


# Widths of the fixed columns; NODE takes the rest. Keep in step with
# NodeListHeader's CSS.
_STATUS, _ALT, _HOST, _USAGE = 5, 14, 8, 9


class NodeRow(ListItem):
    """One row of the list, drawn by render(). A Label per column made each
    row seven widgets, the list ~280 of the screen's ~480, and every layout
    pass walks them all (#277)."""

    def __init__(self, name: str, alt: str = "—", host: str = "—",
                 status: str = "", **kwargs) -> None:
        super().__init__(**kwargs)
        self._cells = {"status": status, "name": name, "alt": alt,
                       "host": host, "usage": ""}
        self.alt_set = False        # the alternative is selected: green

    def cell(self, column: str) -> str:
        """The column's text; markup for status."""
        return self._cells[column]

    def set(self, alt_set: "bool | None" = None, **cells) -> None:
        alt_set = self.alt_set if alt_set is None else alt_set
        if alt_set == self.alt_set and cells.items() <= self._cells.items():
            return
        self.alt_set = alt_set
        self._cells.update(cells)
        self.refresh()

    def render(self) -> Content:
        name = max(0, self.content_size.width - _STATUS - _ALT - _HOST - _USAGE)
        cells = self._cells
        return Content("").join([
            Content.from_markup(cells["status"]).truncate(_STATUS, pad=True),
            Content.styled(cells["name"], "$foreground bold" if self.highlighted
                           else "$foreground").truncate(name, pad=True),
            Content.styled(cells["alt"], "$success" if self.alt_set else ""
                           ).truncate(_ALT, pad=True),
            Content(cells["host"]).truncate(_HOST, pad=True),
            Content(cells["usage"]).truncate(_USAGE, pad=True)])


class NodeListHeader(Horizontal):
    """Column-title row above the NodeList.

    Textual scopes DEFAULT_CSS to the declaring widget, so the column widths
    must be repeated here — keep them in step with NodeRow's widths.
    """

    DEFAULT_CSS = """
    NodeListHeader { height: 1; background: $subhead-bg; padding: 0 1 0 2; }
    NodeListHeader Label { color: $text-muted; }
    NodeListHeader .col-status { width: 5; }
    NodeListHeader .col-name { width: 1fr; }
    NodeListHeader .col-alt { width: 14; }
    NodeListHeader .col-host { width: 8; }
    NodeListHeader .col-usage { width: 9; }
    """

    def compose(self):
        yield Label("", classes="col-status")
        yield Label("NODE", classes="col-name")
        yield Label("ALTERNATIVE", classes="col-alt")
        yield Label("HOST", classes="col-host")
        yield Label("USAGE", classes="col-usage")


class NodeList(ListView):
    """Left pane. Columnar node rows (status · node · alt · host · usage). Wraps
    ListView to preserve the proven highlight/select/focus behavior, and
    re-posts semantic messages so the app doesn't depend on ListView internals.
    Presentational: renders from a plain selection dict (node -> alt id)."""

    DEFAULT_CSS = """
    NodeList { width: 1fr; height: 1fr; background: $background; padding: 0; }
    NodeList > ListItem {
        padding: 0 1; background: $background;
        border-left: thick $background;
    }
    NodeList > NodeRow { height: 1; color: $text-muted; }
    NodeList > ListItem.-highlight {
        background: $sel-bg; border-left: thick $accent;
    }
    NodeList > ListItem.orphan-divider { color: $text-muted; padding: 0 1; }
    """

    class NodeHighlighted(Message):
        def __init__(self, index: int) -> None:
            self.index = index
            super().__init__()

    class NodeSelected(Message):
        def __init__(self, index: int) -> None:
            self.index = index
            super().__init__()

    class OrphanHighlighted(Message):
        def __init__(self, name: str) -> None:
            self.name = name
            super().__init__()

    def __init__(self, nodes, selection, **kwargs):
        super().__init__(id="nodes", **kwargs)
        self._manifest_nodes = list(nodes)
        self._selection = dict(selection)
        self._orphan_names: list = []
        self._orphans_built = False

    def compose(self):
        for i, node in enumerate(self._manifest_nodes):
            yield self._row(i, node)

    def _row(self, i, node):
        row = NodeRow(node.name,
                      status=_status_markup(RuntimeCell(st.Status.UNKNOWN)),
                      id=f"node-{i}")
        self._set_alt(row, node)
        return row

    def _set_alt(self, row, node) -> None:
        sel = self._selection.get(node.name)
        alt = _selected_alt(node, sel)
        row.set(alt=sel or "—", host=alt.machine if (alt and alt.machine)
                else "—", alt_set=bool(sel))

    def set_selection(self, selection) -> None:
        self._selection = dict(selection)
        for i, node in enumerate(self._manifest_nodes):
            self._set_alt(self.query_one(f"#node-{i}", NodeRow), node)

    def set_runtime(self, cells: "dict[str, RuntimeCell]") -> None:
        for i, node in enumerate(self._manifest_nodes):
            cell = cells.get(node.name, RuntimeCell(st.Status.UNKNOWN))
            self.query_one(f"#node-{i}", NodeRow).set(
                status=_status_markup(cell), usage=cell.usage)

    async def set_orphans(self, orphans: list) -> None:
        # Same orphans as last time (the usual status event): update the
        # rows in place. Rebuilding them made the divider flash (#46). Only
        # after a rebuild that ran to the end -- one cancelled part-way
        # leaves rows missing, or mounted without their labels.
        if self._orphans_built \
                and [p["node"] for p in orphans] == self._orphan_names:
            for row, p in zip(self.query(".orphan-row"), orphans):
                row.set(status=_status_markup(RuntimeCell(
                    st.runtime(p["state"]))), alt=p["spec"]["alt_id"])
            return
        self._orphans_built = False
        n = len(self._manifest_nodes)
        if self.index is not None and self.index >= n:
            # The cursor sits on a row about to go; an index past the end
            # makes the next Up raise inside ListView (#107). Moving it
            # also re-posts NodeHighlighted, so the app forgets the orphan.
            self.index = n - 1 if n else None
        for item in list(self.query(".orphan-divider, .orphan-row")):
            # Shielded: this runs in an exclusive worker that the next status
            # event cancels. Unshielded, the cancel reaches the row's own
            # task, which the app loop also awaits -- and Textual takes a
            # CancelledError there as a request to exit (#44).
            await asyncio.shield(item.remove()())
        self._orphan_names = [p["node"] for p in orphans]
        if not orphans:
            return
        divider = ListItem(
            Label("─ not in this manifest ─", classes="orphan-label"),
            classes="orphan-divider", disabled=True)
        await self.append(divider)
        for i, p in enumerate(orphans):
            await self.append(NodeRow(
                p["node"], alt=p["spec"]["alt_id"],
                status=_status_markup(RuntimeCell(st.runtime(p["state"]))),
                id=f"orphan-{i}", classes="orphan-row"))
        self._orphans_built = True

    def on_list_view_highlighted(self, event) -> None:
        event.stop()
        if self.index is None:
            return
        n = len(self._manifest_nodes)
        if self.index < n:
            self.post_message(self.NodeHighlighted(self.index))
        elif self.index > n:                       # index n is the divider
            self.post_message(self.OrphanHighlighted(
                self._orphan_names[self.index - n - 1]))

    def on_list_view_selected(self, event) -> None:
        event.stop()
        if self.index is not None and self.index < len(self._manifest_nodes):
            self.post_message(self.NodeSelected(self.index))
