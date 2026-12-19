# sheppy/tui/app.py
import asyncio
import os
from functools import partial

from textual.app import App, ComposeResult
from textual.containers import Horizontal, Vertical
from textual.css.query import NoMatches
from textual.reactive import reactive
from textual.widgets import Static, TabbedContent

from sheppy.launch import diff, resolve
from sheppy.launch.resolve import changes, fmt, same
from sheppy.manifest import LoadResult, Node
from sheppy.profiles import ProfileState, ProfileStore, reconcile
from sheppy.tui.daemon_modals import ConvergeModal
from sheppy.tui.profile_modals import SaveNameModal, LoadModal, ConfirmModal
from sheppy.tui.widgets.theme import SHEPPY_DARK, c
from sheppy.tui.widgets.header_bar import HeaderBar
from sheppy.tui.widgets.machines_strip import MachinesStrip
from sheppy.tui.widgets.status_footer import StatusFooter
from sheppy.tui.widgets.node_list import NodeList, NodeListHeader, RuntimeCell
from sheppy.tui.widgets.alternatives_panel import AlternativesPanel
from sheppy.tui.widgets.detail_tabs import (  # format_detail: re-export
    DetailTabs, ParamFields, ParamRow, format_detail)
from sheppy.tui.widgets import status as st

__all__ = ["SheppyApp", "format_detail"]

MAX_RUNTIME_WARNINGS = 20
# PROCESS output lines (#196): sheppyd's default ring_lines, all it keeps
# in memory per node; asking for more returns no more.
LOG_TAIL = 300
_RECONNECT_HINT = "space/L reconnects (and restarts sheppyd if it died)"


class SheppyApp(App):
    CSS = """
    Screen { background: $background; }
    #body { height: 1fr; }
    /* max-width keeps the mockup's proportions on very wide terminals —
       otherwise the 1fr name column pushes ALTERNATIVE/HOST far right.
       min-width leaves the 1fr NODE column 12 cells after the fixed
       columns (36) and the row chrome (4) on 100–150 column terminals (#109). */
    #nodes-pane { width: 34%; min-width: 52; max-width: 66; height: 1fr; border-right: solid $divider; }
    #alts-pane { width: 26%; max-width: 46; height: 1fr; border-right: solid $divider; }
    #alts-head { height: 1; background: $subhead-bg; padding: 0 2; }
    #errors { dock: bottom; height: auto; background: $error; color: $text; padding: 0 1; }
    #dialog { width: 60; height: auto; max-height: 90%; border: thick $accent; background: $surface; padding: 1 2; }
    /* A long plan scrolls inside the dialog; the key hint is docked so
       it stays on screen (#113). */
    #dialog .dialog-hint { dock: bottom; }
    """
    BINDINGS = [
        ("e", "toggle_errors", "Errors"),
        ("escape", "focus_nodes", "Nodes"),
        ("s", "save_profile", "Save"),
        ("l", "load_profile", "Load"),
        ("p", "edit_params", "Params"),
        ("1", "show_tab('tab-detail')", "Detail"),
        ("2", "show_tab('tab-topics')", "Topics"),
        ("3", "show_tab('tab-process')", "Process"),
        ("4", "show_tab('tab-yaml')", "YAML"),
        ("space", "converge_node", "Apply node"),
        ("x", "stop_node", "Stop"),
        ("r", "restart_node", "Restart"),
        ("L", "converge_all", "Apply all"),
        ("X", "stop_all", "Stop all"),
        ("exclamation_mark", "snapshot", "Copy running"),
        ("q", "quit", "Quit"),
    ]
    show_errors = reactive(False)

    def __init__(self, load_result: LoadResult, path: str | None = None,
                 profiles_dir: str | None = None, client=None) -> None:
        super().__init__()
        self.load_result = load_result
        self.path = path
        self.manifest = load_result.manifest
        self.state: "ProfileState | None" = (
            ProfileState(self.manifest) if self.manifest else None)
        self.store: "ProfileStore | None" = (
            ProfileStore(profiles_dir) if profiles_dir else None)
        self._runtime_warnings: list = []
        self._client = client
        self.actual: dict = {}
        self._refresh_queued = False
        # node -> ((alt id, fmt(params)), spec) _spec_drift last resolved.
        # A refresh runs it for every running node, and resolving builds
        # each node's command (for docker, YAML-dumping its params) (#279).
        self._resolved: dict = {}
        self.daemon_connected = False
        self._connect_lock = asyncio.Lock()
        self._current_orphan: "str | None" = None
        # Register/select the theme in __init__ so its custom CSS variables
        # ($sel-bg, $chip-border, $divider, …) are defined before the widget
        # DEFAULT_CSS is parsed at mount time.
        self.register_theme(SHEPPY_DARK)
        self.theme = "sheppy-dark"

    # ---- composition -----------------------------------------------------
    def compose(self) -> ComposeResult:
        yield HeaderBar()
        yield MachinesStrip(self.manifest.machines if self.manifest else [])
        nodes = self.manifest.nodes if self.manifest else []
        yield Horizontal(
            Vertical(
                NodeListHeader(),
                NodeList(nodes, self._current_selection()),
                id="nodes-pane",
            ),
            Vertical(
                Static(c("muted", "ALTERNATIVES"), id="alts-head"),
                AlternativesPanel(),
                id="alts-pane",
            ),
            DetailTabs(),
            id="body",
        )
        yield StatusFooter()
        errors = Static(self._errors_text(), id="errors", markup=False)
        errors.display = False
        yield errors

    def on_mount(self) -> None:
        self._refresh_header()
        # call_after_refresh defers _populate_initial until the currently-queued
        # mount/compose messages have been processed, so TabbedContent's inner
        # panes (and #detail) are guaranteed to exist by the time it runs.
        self.call_after_refresh(self._populate_initial)
        if self._client is None:
            from sheppy.daemon.client import DaemonClient
            self._client = DaemonClient()
        # Once, not per connect: the client keeps its callbacks across
        # reconnects, so each one used to add another (#114).
        self._client.on_event(self._on_daemon_event)
        self.run_worker(self._daemon_connect(spawn=False), exclusive=False)
        # Another terminal may start sheppyd after this one opened (#224).
        self.set_interval(2.0, self._retry_connect)
        self._proc_timer = self.set_interval(
            1.0, self._refresh_process_tab, pause=True)

    # ---- daemon connection -------------------------------------------------
    async def _daemon_connect(self, spawn: bool) -> bool:
        if not await self._client.connect(spawn=spawn):
            self._refresh_runtime()
            return False
        stale = self._client.version_mismatch()
        if stale:
            self._append_warnings([stale])
        from sheppy.daemon.client import DaemonError
        try:
            await self._client.subscribe()
            reply = await self._client.request("status")
        except DaemonError:
            self.daemon_connected = False
            self._refresh_runtime()
            return False
        if not reply.get("ok"):
            self.daemon_connected = False
            self._refresh_runtime()
            return False
        self.actual = reply["nodes"]
        self.daemon_connected = True
        if (self.state and self.state.active_profile_name is None
                and not self.state.is_dirty
                and not self._current_selection()):
            # No profile and nothing chosen: what sheppyd already supervises
            # is the baseline, so it isn't flagged as drift (#16). Crashed
            # nodes count (space relaunches them); stopped ones were stopped
            # on purpose.
            selections, overrides, _ = self._selections_from_actual(
                ("launching", "running", "crashed"))
            self.state.apply(selections, overrides, None)
            self._rebuild_after_apply()
        else:
            self._refresh_runtime()
        return True

    async def _ensure_daemon(self) -> bool:
        if self.daemon_connected:
            return True
        # Node actions run in parallel workers (#111); without the lock two
        # of them would each spawn a sheppyd and open a pump of their own.
        async with self._connect_lock:
            if self.daemon_connected:       # the worker ahead connected
                return True
            if not await self._daemon_connect(spawn=True):
                from sheppy.daemon.config import sheppy_home, socket_path_error
                reason = socket_path_error(sheppy_home())
                self._append_warnings([f"could not start sheppyd: {reason}"
                                       if reason else "could not start sheppyd"])
                return False
        return True

    async def _retry_connect(self) -> None:
        if self.daemon_connected or self._connect_lock.locked():
            return
        async with self._connect_lock:
            await self._daemon_connect(spawn=False)

    def _on_daemon_event(self, event: dict) -> None:
        if event.get("event") == "disconnected":
            self.daemon_connected = False
            # Same text as a request failing at the same moment produces,
            # so the overlay dedupes them.
            self._append_warnings([f"sheppyd connection lost — {_RECONNECT_HINT}"])
            self._refresh_runtime()
            return
        if event.get("event") != "status":
            return
        self.actual[event["node"]] = event
        # sheppyd sends one event per node each usage tick: refresh once
        # for the burst, not once per event (#259).
        if not self._refresh_queued:
            self._refresh_queued = True
            self.call_later(self._refresh_queued_runtime)

    def _refresh_queued_runtime(self) -> None:
        self._refresh_queued = False
        self._refresh_runtime()

    # ---- runtime view -------------------------------------------------------
    def _running_count(self) -> int:
        if not self.manifest:
            return 0
        return sum(1 for n in self.manifest.nodes
                   if self.actual.get(n.name, {}).get("state") == "running")

    def _refresh_runtime(self) -> None:
        if not self.manifest:
            return
        cells = {}
        for node in self.manifest.nodes:
            payload = self.actual.get(node.name)
            if not self.daemon_connected:
                cells[node.name] = RuntimeCell(st.Status.UNKNOWN)
                continue
            state = payload["state"] if payload else None
            cell = RuntimeCell(
                st.runtime(state), drift=self._drift(node, payload),
                usage=_fmt_usage(payload.get("usage") if payload else None))
            if payload and payload["state"] in ("launching", "running") \
                    and not any(a.id == payload["spec"]["alt_id"]
                                for a in node.alternatives):
                cell.usage = "alt?"      # running an alt this manifest lacks
            cells[node.name] = cell
        try:
            self.query_one(NodeList).set_runtime(cells)
            self.query_one(StatusFooter).set_daemon(
                self.daemon_connected, self._running_count(),
                len(self.manifest.nodes))
            # Offline, self.actual is the last status sheppyd sent: hide
            # the orphans rather than show them still running (#233).
            orphans = [p for n, p in sorted(self.actual.items())
                       if self.daemon_connected and self.manifest.node(n) is None]
            # partial (not the already-created coroutine) so a worker
            # cancelled by the exclusive group before it starts never left
            # an un-awaited coroutine behind.
            self.run_worker(
                partial(self.query_one(NodeList).set_orphans, orphans),
                exclusive=True, group="orphans")
        except NoMatches:
            pass
        self._refresh_header()

    def _drift(self, node, payload) -> "str | None":
        """Why the node's running state differs from its selection (shown
        on the PROCESS tab), or None when they agree."""
        alive = payload is not None and payload["state"] in ("launching",
                                                             "running")
        alt = self.state.selected_alt(node.name) if self.state else None
        if not alive:
            return f"{alt.id} selected, not running" if alt else None
        return self._spec_drift(node, payload["spec"])

    def _spec_drift(self, node, recorded: dict) -> "str | None":
        """How a launch spec the daemon recorded differs from the node's
        selection, or None when they agree."""
        alt = self.state.selected_alt(node.name) if self.state else None
        running = recorded["alt_id"]
        if not any(a.id == running for a in node.alternatives):
            return f"running {running}, not in this manifest"
        if alt is None:
            return f"running {running}, nothing selected"
        if alt.id != running:
            return f"running {running}, selected {alt.id}"
        params = self.state.effective_params(node.name)
        key = (alt.id, fmt(params))     # fmt: 1 and True differ to ROS (#230)
        hit = self._resolved.get(node.name)
        spec = hit[1] if hit and hit[0] == key else None
        # Resolve again before reporting drift: what the cached spec came
        # from may have changed (a compose file is read on each resolve).
        if spec is None or recorded.get("descriptor") != spec.descriptor.to_wire():
            spec, _ = resolve(self.manifest, node.name, alt, params,
                              manifest_dir=os.path.dirname(
                                  os.path.abspath(self.path or "system.yaml")))
            if spec is not None:
                self._resolved[node.name] = (key, spec)
        # drift = the selection builds another command (#182)
        if spec is None or recorded.get("descriptor") == spec.descriptor.to_wire():
            return None
        if changes(recorded.get("params") or {}, spec.params):
            return "params changed"
        return "launch command changed"

    # ---- daemon actions -------------------------------------------------------
    def _node_worker(self, name: str, work) -> None:
        # Off the message pump: a stop waits out stop_grace + kill_grace,
        # and awaiting it in the action handler froze every key until it
        # returned (#111). Not exclusive: the daemon runs every request it
        # was sent (its per-node lock, #49, serialises them), so cancelling
        # the earlier worker would only lose its reply -- the error it
        # reports, or the DaemonError that marks the daemon offline. `work`
        # is a partial, not a coroutine, for the reason in _refresh_runtime.
        self.run_worker(work, group=f"node-{name}")

    def action_converge_node(self) -> None:
        if self._current_orphan:
            self._append_warnings(
                [f"'{self._current_orphan}': not in this manifest — "
                 f"stop/logs only"])
            return
        node = self._current_node()
        if node is None or not self.state:
            return
        alt = self.state.selected_alt(node.name)
        payload = self.actual.get(node.name)
        alive = payload and payload["state"] in ("launching", "running")
        if alt is None and not alive:
            self._append_warnings(
                [f"'{node.name}': no alternative selected"])
            return
        if alt is not None and self._invalid_alt(node, alt):
            return
        self._node_worker(node.name, partial(self._converge_node, node, alt))

    async def _converge_node(self, node: Node, alt) -> None:
        if not await self._ensure_daemon():
            return
        if alt is None:                     # converge-to-nothing = stop
            await self._request_safely("stop", node=node.name)
            return
        spec, warns = resolve(self.manifest, node.name, alt,
                              self.state.effective_params(node.name),
                              manifest_dir=os.path.dirname(
                                  os.path.abspath(self.path or "system.yaml")))
        if warns:
            self._append_warnings(warns)
        if spec is None:
            return
        await self._request_safely("launch", spec=spec.to_wire())

    def action_stop_node(self) -> None:
        if not self.daemon_connected:
            self._append_warnings(["sheppyd offline — nothing to stop"])
            return
        if self._current_orphan:
            self._node_worker(self._current_orphan, partial(
                self._request_safely, "stop", node=self._current_orphan))
            return
        node = self._current_node()
        if node:
            self._node_worker(node.name, partial(
                self._request_safely, "stop", node=node.name))

    def action_restart_node(self) -> None:
        if self._current_orphan:
            self._append_warnings(
                [f"'{self._current_orphan}': not in this manifest — "
                 f"stop/logs only"])
            return
        if not self.daemon_connected:
            self._append_warnings(["sheppyd offline — nothing to restart"])
            return
        node = self._current_node()
        if node:
            self._node_worker(node.name, partial(self._restart_node, node))

    async def _restart_node(self, node: Node) -> None:
        # The daemon reruns the spec recorded at launch (#34), so say when
        # that is not what is selected now.
        payload = self.actual.get(node.name)
        drift = self._spec_drift(node, payload["spec"]) if payload else None
        reply = await self._request_safely("restart", node=node.name)
        if reply and reply.get("ok") and drift:
            self._append_warnings(
                [f"'{node.name}': restarted with its running params; "
                 f"selection differs ({drift}) — space applies it"])

    async def action_converge_all(self) -> None:
        if not self.state or not self.manifest:
            return
        if not await self._ensure_daemon():
            return
        reply = await self._request_safely("status")
        if reply is None or not reply.get("ok"):
            return
        desired, unresolved = {}, set()
        for node in self.manifest.nodes:
            alt = self.state.selected_alt(node.name)
            if alt is None:
                continue
            if self._invalid_alt(node, alt):
                unresolved.add(node.name)
                continue
            spec, warns = resolve(self.manifest, node.name, alt,
                                  self.state.effective_params(node.name),
                                  manifest_dir=os.path.dirname(
                                      os.path.abspath(self.path or "system.yaml")))
            if warns:
                self._append_warnings(warns)
            if spec is None:
                # Absent from `desired` would read as "stop it" (#98): keep
                # the node out of the diff entirely so it is left as it is.
                self._append_warnings(
                    [f"'{node.name}': left as is, launcher failed to resolve"])
                unresolved.add(node.name)
                continue
            desired[node.name] = spec
        # Not stored in self.actual: an event read with the reply is newer
        # than it (#259).
        known = {n: p for n, p in reply["nodes"].items()
                 if self.manifest.node(n) is not None     # orphans excluded
                 and n not in unresolved}
        actions = diff(desired, known)
        if not actions:
            self._append_warnings(["already converged"])
            return
        self.push_screen(
            ConvergeModal(actions),
            lambda ok: self.run_worker(self._execute(actions, desired))
            if ok else None)

    def _invalid_alt(self, node, alt) -> bool:
        """Refuse to launch an alternative that failed validation (#61):
        resolve() would build a half-formed command from it. The node is
        left as it is and the load errors go to the overlay."""
        # `alt` comes from the first node of this name, which on a
        # duplicate name (#231) is not necessarily `node`
        errs = self.load_result.errors_for(self.manifest.node(node.name), alt)
        if errs:
            self._append_warnings(
                [f"'{node.name}': not launched, {e.message}" for e in errs])
        return bool(errs)

    async def _execute(self, actions, desired) -> None:
        # One request per node, all in flight at once (#48); diff() never
        # yields two actions for the same node, so they are independent.
        await asyncio.gather(*(
            self._request_safely("stop", node=node) if verb == "stop"
            else self._request_safely("launch", spec=desired[node].to_wire())
            for verb, node in actions))

    async def action_stop_all(self) -> None:
        if not self.daemon_connected:
            self._append_warnings(["sheppyd offline — nothing to stop"])
            return
        alive = [n for n, p in self.actual.items()
                 if p["state"] in ("launching", "running")]
        if not alive:
            self._append_warnings(["nothing running"])
            return
        self.push_screen(
            ConfirmModal(f"Stop all {len(alive)} running node(s), "
                         f"including any not in this manifest?"),
            lambda ok: self.run_worker(self._stop_nodes(alive))
            if ok else None)

    async def _stop_nodes(self, nodes: list) -> None:
        await asyncio.gather(*(self._request_safely("stop", node=node)
                               for node in nodes))

    def action_snapshot(self) -> None:
        if not self.state or not self.manifest:
            return
        if not self.daemon_connected:
            self._append_warnings(["sheppyd offline — nothing running to copy"])
            return
        selections, overrides, skipped = self._selections_from_actual(
            ("launching", "running"))
        self.state.apply(selections, overrides,
                         self.state.active_profile_name,
                         description=self.state.description)   # kept (#115)
        self.state.is_dirty = True
        if skipped:
            self._append_warnings(
                [f"copy running skipped (not in manifest): {', '.join(skipped)}"])
        self._rebuild_after_apply()
        self._refresh_runtime()

    def _selections_from_actual(self, states: tuple) -> tuple:
        """Selections + param overrides reproducing the supervised nodes in
        `states`, plus the names that can't be expressed in this manifest."""
        selections, overrides, skipped = {}, {}, []
        for name, payload in self.actual.items():
            if payload["state"] not in states:
                continue
            node = self.manifest.node(name)
            if node is None:
                skipped.append(name)
                continue
            alt = next((a for a in node.alternatives
                        if a.id == payload["spec"]["alt_id"]), None)
            if alt is None:
                skipped.append(f"{name} (unknown alternative)")
                continue
            selections[name] = alt.id
            over = {k: v for k, v in payload["spec"]["params"].items()
                    if k in alt.params and not same(alt.params[k], v)}
            if over:
                overrides[name] = over
        return selections, overrides, skipped

    async def _request_safely(self, op: str, **kw) -> "dict | None":
        from sheppy.daemon.client import DaemonError
        try:
            reply = await self._client.request(op, **kw)
        except DaemonError as e:
            self.daemon_connected = False
            self._append_warnings([f"{e} — {_RECONNECT_HINT}"])
            self._refresh_runtime()
            return None
        if not reply.get("ok"):
            self._append_warnings([f"{op}: {reply.get('error')}"])
        return reply

    # ---- view-model helpers ---------------------------------------------
    def _current_selection(self) -> dict:
        if not self.state or not self.manifest:
            return {}
        out = {}
        for n in self.manifest.nodes:
            sel = self.state.selected(n.name)
            if sel:
                out[n.name] = sel
        return out

    def _refresh_header(self) -> None:
        try:
            hb = self.query_one(HeaderBar)
        except NoMatches:
            return
        name = self.state.active_profile_name if self.state else None
        dirty = self.state.is_dirty if self.state else False
        node_count = len(self.manifest.nodes) if self.manifest else 0
        running = self._running_count() if self.daemon_connected else None
        hb.update_state(name, dirty, self.path, node_count,
                        len(self.load_result.errors), running=running)

    def _errors_text(self) -> str:
        lines = [f"{e.location}: {e.message}" for e in self.load_result.errors]
        lines.extend(self._runtime_warnings)
        return "\n".join(lines) if lines else "no errors"

    def _current_node(self) -> "Node | None":
        if not self.manifest:
            return None
        idx = self.query_one(NodeList).index
        # The ListView index runs past the manifest rows onto the orphan
        # divider and orphan rows (see NodeList.set_orphans); those are not
        # manifest nodes, so anything at or beyond the node count has no
        # Node — return None rather than indexing out of range.
        if idx is None or idx >= len(self.manifest.nodes):
            return None
        return self.manifest.nodes[idx]

    def _show_detail(self, node: Node) -> None:
        row = self.query_one(AlternativesPanel).highlighted_row()
        alt = row.alt if row and row.node is node else None
        rows = self._summary_rows(alt) if alt else None
        self.query_one(DetailTabs).show(node, alt, summary_rows=rows,
                                        params=self._detail_params(node, alt))

    def _detail_params(self, node: Node, alt) -> "dict | None":
        """Profile overrides apply to the selected alternative only; any
        other alternative shows its manifest params."""
        if alt is None or not self.state \
                or self.state.selected(node.name) != alt.id:
            return None
        return self.state.effective_params(node.name)

    def _summary_rows(self, alt) -> list:
        from sheppy.launch.registry import default_registry, UnknownKind
        try:
            return default_registry().get(alt.kind).summary(alt)
        except UnknownKind:
            return []

    def _update_alts_head(self, node: Node) -> None:
        try:
            # NodeList's initial highlight can fire while sibling panes are
            # still mounting; _populate_initial re-drives this after refresh.
            self.query_one("#alts-head", Static).update(
                f"{c('muted', 'ALTERNATIVES ·')} {c('green', node.name)}"
                f" {c('muted', '· ' + node.select)}")
        except NoMatches:
            pass

    def _populate_initial(self) -> None:
        # After the first refresh the TabbedContent panes exist; show detail
        # and the alternatives subheader for the initially-highlighted node
        # (alternatives were already populated by the startup highlight).
        node = self._current_node()
        if node:
            self._update_alts_head(node)
            self._show_detail(node)

    # ---- navigation wiring ----------------------------------------------
    async def on_node_list_node_highlighted(
            self, event: NodeList.NodeHighlighted) -> None:
        self._current_orphan = None
        if not self.manifest:
            return
        node = self.manifest.nodes[event.index]
        sel = self.state.selected(node.name) if self.state else None
        self._update_alts_head(node)
        await self.query_one(AlternativesPanel).show(node, sel)
        self._show_detail(node)

    async def on_node_list_orphan_highlighted(
            self, event: NodeList.OrphanHighlighted) -> None:
        self._current_orphan = event.name
        try:
            self.query_one("#alts-head", Static).update(
                c("muted", "ALTERNATIVES · not in this manifest"))
        except NoMatches:
            pass
        await self.query_one(AlternativesPanel).show_note(
            "not in this manifest — stop (x) and logs only")
        self.query_one("#detail", Static).update("")     # no stale node
        self.query_one(ParamFields).show(event.name, {}, {})
        if self.query_one("#detailtabs", TabbedContent).active == "tab-process":
            self._refresh_process_tab()

    def on_node_list_node_selected(self, event: NodeList.NodeSelected) -> None:
        # Deliberate descent: move focus into the alternatives pane, and
        # highlight the current selection (or the first alternative). A
        # second Enter then selects it, or de-selects it if it already was.
        panel = self.query_one(AlternativesPanel)
        panel.focus()
        node = self._current_node()
        if node and node.alternatives:
            sel = self.state.selected(node.name) if self.state else None
            panel.index = next(
                (i for i, a in enumerate(node.alternatives) if a.id == sel), 0)

    def on_alternatives_panel_alternative_highlighted(
            self, event: AlternativesPanel.AlternativeHighlighted) -> None:
        # The pane repopulates asynchronously, so it can still hold another
        # node's rows; act only on rows that belong to the highlighted node.
        if event.node is not self._current_node():
            return
        self.query_one(DetailTabs).show(
            event.node, event.alt, summary_rows=self._summary_rows(event.alt),
            params=self._detail_params(event.node, event.alt))
        if self.query_one("#detailtabs", TabbedContent).active == "tab-process":
            self._refresh_process_tab()

    async def on_alternatives_panel_alternative_selected(
            self, event: AlternativesPanel.AlternativeSelected) -> None:
        if not self.state or event.node is not self._current_node():
            return
        if self.state.selected(event.node.name) == event.alt.id:
            self.state.clear(event.node.name)      # Enter again de-selects (#52)
            selected = None
        else:
            self.state.select(event.node.name, event.alt.id)
            selected = event.alt.id
        self.query_one(NodeList).set_selection(self._current_selection())
        self._refresh_header()
        self._refresh_runtime()   # selection changed -> drift may too
        panel = self.query_one(AlternativesPanel)
        await panel.show(event.node, selected)
        # The rebuild drops the cursor; keep it on the row just acted on so
        # another Enter toggles the same alternative.
        panel.index = next((i for i, a in enumerate(event.node.alternatives)
                            if a.id == event.alt.id), None)

    # ---- PROCESS tab -------------------------------------------------------
    def on_tabbed_content_tab_activated(self, event) -> None:
        if getattr(event.pane, "id", None) == "tab-process":
            self._proc_timer.resume()
            self._refresh_process_tab()
        else:
            self._proc_timer.pause()

    def _refresh_process_tab(self) -> None:
        self.run_worker(self._load_process_tab(), exclusive=True,
                        group="proctab")

    async def _load_process_tab(self) -> None:
        try:
            name = self._current_orphan or (
                self._current_node().name if self._current_node() else None)
            tabs = self.query_one(DetailTabs)
            # PROCESS describes the highlighted alternative, as DETAIL does (#191)
            row = self.query_one(AlternativesPanel).highlighted_row()
        except NoMatches:       # the app is shutting down
            return
        if name is None or not self.daemon_connected:
            tabs.show_process(None, [], self.daemon_connected)
            return
        payload = self.actual.get(name)
        node = None if self._current_orphan else self.manifest.node(name)
        alt = row.alt if node and row and row.node is node else None
        ran = payload["spec"]["alt_id"] if payload else None
        if alt and payload and not any(a.id == ran
                                       for a in node.alternatives):
            alt = None              # a run this manifest lacks: node view
        drift = self._drift(node, payload) if node and (
            alt is None or alt.id in (ran, self.state.selected(name))) else None
        # not the run's alternative or, with no run, not the selected one
        other = alt is not None and alt.id != (ran or self.state.selected(name))
        lines: list = []
        if payload is not None and not other:
            reply = await self._request_safely("logs", node=name,
                                               n=LOG_TAIL)
            if reply and reply.get("ok"):
                lines = reply["lines"]
        tabs.show_process(payload, lines, True, drift=drift, other=other,
                          selected=self.state.effective_params(name)
                          if drift == "params changed" else None)

    # ---- actions ---------------------------------------------------------
    def action_toggle_errors(self) -> None:
        if self.show_errors:
            # Dismissing clears runtime warnings; manifest errors stay until
            # the manifest changes.
            self._runtime_warnings.clear()
            self._update_errors()
        self.show_errors = not self.show_errors

    def action_focus_nodes(self) -> None:
        self.query_one(NodeList).focus()

    def action_show_tab(self, tab_id: str) -> None:
        if self.focused is self.query_one("#process-log"):
            self.action_focus_nodes()       # it's about to be hidden
        self.query_one(DetailTabs).activate(tab_id)

    def action_save_profile(self) -> None:
        if not self.state or not self.store:
            return
        if self.state.active_profile_name:
            name = self.state.active_profile_name
            self._save_as(name)
        else:
            self.push_screen(SaveNameModal(), self._on_save_name)

    def _on_save_name(self, name: "str | None") -> None:
        if not name or not self.state or not self.store:
            return
        self._save_as(name)

    def _save_as(self, name: str) -> None:
        try:
            self.store.save(self.state.to_profile(name))
        except (ValueError, OSError) as e:     # OSError: read-only dir (#110)
            self._append_warnings([f"could not save profile '{name}': {e}"])
            return
        self.state.mark_saved(name)
        self._refresh_header()

    def action_load_profile(self) -> None:
        if not self.state or not self.store:
            return
        self.push_screen(LoadModal(self.store.list_profiles()),
                         self._on_load_choice)

    def _on_load_choice(self, choice: "tuple | None") -> None:
        if not choice or not self.state or not self.store:
            return
        action, name = choice
        if action == "delete":
            self.push_screen(
                ConfirmModal(f"Delete profile '{name}'?"),
                lambda ok: self.store.delete(name) if ok else None)
            return
        if self.state.is_dirty:         # don't drop edits silently (#234)
            self.push_screen(
                ConfirmModal(f"Discard unsaved changes and load '{name}'?"),
                lambda ok: self._load_profile(name) if ok else None)
            return
        self._load_profile(name)

    def _load_profile(self, name: str) -> None:
        result = self.store.load(name)
        if result.profile is None:
            self._append_warnings(result.errors)
            return
        if result.errors:               # loaded, but with parts dropped (#102)
            self._append_warnings(result.errors)
        rec = reconcile(result.profile, self.manifest)
        self.state.apply(rec.selections, rec.overrides, name,
                         description=result.profile.description)
        if rec.warnings:
            self._append_warnings(rec.warnings)
        self._rebuild_after_apply()

    def action_edit_params(self) -> None:
        if not self.state:
            return
        if self._current_orphan:
            self._append_warnings(
                [f"'{self._current_orphan}': not in this manifest — "
                 f"stop/logs only"])
            return
        node = self._current_node()
        if node is None:
            return
        alt = self.state.selected_alt(node.name)
        if alt is None:
            self._append_warnings(
                [f"'{node.name}': no alternative selected to edit"])
            return
        if not self.state.effective_params(node.name):
            self._append_warnings(
                [f"'{node.name}': selected alternative declares no params"])
            return
        # Edit in DETAIL (#194): show the selected alternative, whose params
        # are fields, without waiting on the pane (it may be rebuilding).
        self.query_one(AlternativesPanel).index = \
            node.alternatives.index(alt)
        tabs = self.query_one(DetailTabs)
        tabs.show(node, alt, summary_rows=self._summary_rows(alt),
                  params=self._detail_params(node, alt))
        tabs.focus_params()

    def on_param_row_edited(self, event: ParamRow.Edited) -> None:
        self.state.override(event.node, event.param, event.value)
        self._refresh_header()
        self._refresh_runtime()   # params changed -> drift may too
        node = self._current_node()
        if node and node.name == event.node:
            self._show_detail(node)

    # ---- errors / rebuild ------------------------------------------------
    def _append_warnings(self, warnings: list) -> None:
        # A repeated warning moves to the end rather than stacking up, and
        # only the most recent few are kept (#30).
        for w in warnings:
            if w in self._runtime_warnings:
                self._runtime_warnings.remove(w)
            self._runtime_warnings.append(w)
        del self._runtime_warnings[:-MAX_RUNTIME_WARNINGS]
        self._update_errors()
        self.show_errors = True

    def _update_errors(self) -> None:
        try:
            self.query_one("#errors", Static).update(self._errors_text())
        except NoMatches:
            pass

    def _rebuild_after_apply(self) -> None:
        self.query_one(NodeList).set_selection(self._current_selection())
        self._refresh_header()
        self._refresh_runtime()   # selections changed -> drift may too
        node = self._current_node()
        if node:
            # call_next, not run_worker: show() awaits between rows, so a
            # worker would interleave with the node cursor's own show() and
            # leave the pane holding another node's alternatives. On the
            # message pump it runs after — never during — the other handlers.
            self.call_next(self._reshow, node)

    async def _reshow(self, node: Node) -> None:
        if node is not self._current_node():
            return                  # cursor moved on; its handler owns the pane
        sel = self.state.selected(node.name) if self.state else None
        await self.query_one(AlternativesPanel).show(node, sel)
        self._show_detail(node)

    def watch_show_errors(self, value: bool) -> None:
        try:
            self.query_one("#errors").display = value
        except NoMatches:
            pass


def _fmt_usage(usage: "dict | None") -> str:
    if not usage:
        return ""
    return f"{usage['cpu_pct']:.0f}% {usage['rss_mb']:.0f}M"
