import asyncio
from dataclasses import dataclass

from textual.containers import Horizontal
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


class NodeListHeader(Horizontal):
    """Column-title row above the NodeList.

    Textual scopes DEFAULT_CSS to the declaring widget, so the column widths
    must be repeated here — keep them in sync with NodeList's col classes.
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
    NodeList > ListItem > Horizontal { height: 1; }
    NodeList > ListItem.-highlight {
        background: $sel-bg; border-left: thick $accent;
    }
    NodeList > ListItem.-highlight .col-name { text-style: bold; }
    /* Keep col widths in sync with NodeListHeader (DEFAULT_CSS is scoped). */
    NodeList .col-status { width: 5; }
    NodeList .col-name { width: 1fr; color: $foreground; }
    NodeList .col-alt { width: 14; color: $text-muted; }
    NodeList .col-host { width: 8; color: $text-muted; }
    NodeList .col-usage { width: 9; color: $text-muted; }
    NodeList .col-alt.-set { color: $success; }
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
        sel = self._selection.get(node.name)
        alt = _selected_alt(node, sel)
        host = alt.machine if (alt and alt.machine) else "—"
        return ListItem(
            Horizontal(
                Label(_status_markup(RuntimeCell(st.Status.UNKNOWN)),
                      classes="col-status"),
                Label(node.name, classes="col-name", markup=False),
                Label(sel or "—", classes="col-alt -set" if sel else "col-alt",
                      markup=False),
                Label(host, classes="col-host", markup=False),
                Label("", classes="col-usage", markup=False),
            ),
            id=f"node-{i}",
        )

    def set_selection(self, selection) -> None:
        self._selection = dict(selection)
        for i, node in enumerate(self._manifest_nodes):
            sel = self._selection.get(node.name)
            alt = _selected_alt(node, sel)
            host = alt.machine if (alt and alt.machine) else "—"
            row = self.query_one(f"#node-{i}")
            alt_label = row.query_one(".col-alt", Label)
            alt_label.update(sel or "—")
            alt_label.set_class(bool(sel), "-set")
            row.query_one(".col-host", Label).update(host)

    def set_runtime(self, cells: "dict[str, RuntimeCell]") -> None:
        for i, node in enumerate(self._manifest_nodes):
            cell = cells.get(node.name, RuntimeCell(st.Status.UNKNOWN))
            row = self.query_one(f"#node-{i}")
            for col, text in ((".col-status", _status_markup(cell)),
                              (".col-usage", cell.usage)):
                label = row.query_one(col, Label)
                if label.content != text:   # update() always re-renders (#259)
                    label.update(text)

    async def set_orphans(self, orphans: list) -> None:
        # Same orphans as last time (the usual status event): update the
        # rows in place. Rebuilding them made the divider flash (#46). Only
        # after a rebuild that ran to the end -- one cancelled part-way
        # leaves rows missing, or mounted without their labels.
        if self._orphans_built \
                and [p["node"] for p in orphans] == self._orphan_names:
            for row, p in zip(self.query(".orphan-row"), orphans):
                cell = RuntimeCell(st.runtime(p["state"]))
                row.query_one(".col-status", Label).update(
                    _status_markup(cell))
                row.query_one(".col-alt", Label).update(p["spec"]["alt_id"])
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
            cell = RuntimeCell(st.runtime(p["state"]))
            await self.append(ListItem(
                Horizontal(
                    Label(_status_markup(cell), classes="col-status"),
                    Label(p["node"], classes="col-name", markup=False),
                    Label(p["spec"]["alt_id"], classes="col-alt",
                          markup=False),
                    Label("—", classes="col-host"),
                    Label("", classes="col-usage"),
                ),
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
