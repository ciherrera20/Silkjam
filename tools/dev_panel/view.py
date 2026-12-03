"""Utilitarian per-browser NiceGUI controls for exercising the management API."""

import asyncio
from functools import partial
from urllib.parse import quote

from backend.models.configuration_views import ConfigurationPreview, ConfigurationStatus
from backend.models.management import BackendCommand, LogEvent, ProxyRestart, ResourceCommand
from nicegui import Client, ui
from nicegui.events import ValueChangeEventArguments

from .client import ApiError, PanelClient
from .state import ConfigDraft, follow_logs, follow_status


class PanelView:
    """Own one browser's widgets, draft, and reconnecting API session; never share editor state."""

    def __init__(self, api_url: str) -> None:
        """Build widgets before the browser connects, then attach scoped connection handlers."""
        self.api_url = api_url
        self.client: Client = ui.context.client
        self.api: PanelClient | None = None
        self.status: ConfigurationStatus | None = None
        self.draft = ConfigDraft()
        self.runner: asyncio.Task[None] | None = None
        self.log_runner: asyncio.Task[None] | None = None
        self.load_runner: asyncio.Task[None] | None = None
        self.saving = False
        self.console_lock = asyncio.Lock()
        self.log_target: tuple[str, str] | None = None
        self.console: ui.log
        self.console_expanded = False
        with ui.header().classes("items-center justify-between"):
            ui.label("Silkjam · development panel").classes("text-xl font-semibold")
            self.connection = ui.label("Connecting…")
        ui.label(f"API: {api_url} · local development only").classes("text-grey-6")
        with ui.tabs().classes("w-full") as self.tabs:
            overview = ui.tab("Overview")
            console = ui.tab("Console & backups")
            configuration = ui.tab("Configuration")
        with ui.tab_panels(self.tabs, value=overview).classes("w-full"):
            with ui.tab_panel(overview):
                self.resources = ui.column().classes("w-full")
                self.operations = ui.column().classes("w-full")
            with ui.tab_panel(console):
                with ui.row().classes("w-full items-center"):
                    self.backend = ui.select([], label="Backend", on_change=self.switch_console)
                    self.query = ui.input("Literal log filter", on_change=self.switch_console)
                    self.query.props("maxlength=256 debounce=400")
                    ui.button("Clear display", on_click=lambda: self.console.clear())
                    ui.checkbox("Follow scrolling", value=True, on_change=self.follow_scrolling)
                    self.expand_button = ui.button(
                        "Expand logs",
                        icon="open_in_full",
                        on_click=self.toggle_console_size,
                    )
                self.console_notice = ui.label("Select a backend")
                # Keep browser-owned resize height off the frequently updated log component.
                self.console_frame = ui.element("div").classes("w-full dev-panel-console-frame")
                with self.console_frame:
                    self.console = (
                        ui.log(max_lines=1000)
                        .classes(
                            "w-full font-mono dev-panel-console",
                        )
                        .style("height: 100%")
                    )
                # Native log scroll snapping can pull wheel scrolling back to the last line.
                ui.add_css(
                    ".dev-panel-console-frame { height: 24rem; min-height: 12rem; "
                    "resize: vertical; overflow: hidden; padding-bottom: 8px; } "
                    ".dev-panel-console-expanded { height: 75vh; } "
                    ".dev-panel-console .q-scrollarea__container "
                    "{ scroll-snap-type: none !important; }",
                )
                self.console.on(
                    "wheel",
                    js_handler=f"""(event) => {{
                    const log = getElement({self.console.id});
                    const target = log.$refs.qRef.getScrollTarget();
                    const scale = event.deltaMode === 1 ? 16
                        : event.deltaMode === 2 ? target.clientHeight : 1;
                    if (event.shiftKey && !event.deltaX) {{
                        target.scrollLeft += event.deltaY * scale;
                    }} else {{
                        target.scrollTop += event.deltaY * scale;
                        target.scrollLeft += event.deltaX * scale;
                    }}
                    log.shouldScroll = target.scrollTop + target.clientHeight
                        >= target.scrollHeight - 2;
                    event.preventDefault();
                }}""",
                )
                ui.label("Raw Java output. Scroll up to pause; drag the bottom edge to resize.")
                with ui.row().classes("w-full items-center"):
                    self.command_input = ui.input("RCON command").classes("grow")
                    self.command_input.props("maxlength=2048")
                    self.command_button = ui.button("Run command", on_click=self.execute_command)
                ui.label(
                    "Commands run as the server console. Avoid save/stop commands during backups."
                )
                self.command_output = ui.label().classes("whitespace-pre-wrap font-mono")
                ui.button("Refresh backups", on_click=self.load_backups)
                self.archive_list = ui.column().classes("w-full")
            with ui.tab_panel(configuration):
                self.config_notice = ui.label("Loading accepted configuration…")
                self.editor = ui.textarea(
                    "Configuration JSON", value="", on_change=self.edit_draft
                ).classes("w-full")
                self.editor.props("input-class=font-mono autogrow")
                with ui.row():
                    ui.button("Load accepted (replace draft)", on_click=self.confirm_load)
                    ui.button("Preview draft", on_click=self.preview_draft)
                    self.save_button = ui.button("Save reviewed draft", on_click=self.save_draft)
                    self.save_button.disable()
                    ui.button("Preview disk", on_click=self.preview_disk)
                    ui.button("Reload disk", on_click=self.confirm_reload)
                self.preview = ui.column().classes("w-full")
        self.tabs.on_value_change(self.switch_console)
        self.client.on_connect(self.connect)
        self.client.on_disconnect(self.disconnect)

    def require_api(self) -> PanelClient:
        """Reject UI operations during disconnection instead of silently queuing stale commands."""
        if self.api is None:
            raise ApiError(503, "API connection is not ready")
        return self.api

    def connect(self) -> None:
        """Create at most one session task for this page, including browser reconnections."""
        if self.runner is None or self.runner.done():
            self.runner = asyncio.create_task(self.run())

    async def disconnect(self) -> None:
        """Cancel and drain all per-page API work when the browser leaves."""
        if self.runner is not None:
            self.runner.cancel()
            await asyncio.gather(self.runner, return_exceptions=True)
            self.runner = None

    async def run(self) -> None:
        """Keep status/log subscriptions within one HTTP pool and page lifespan."""
        async with PanelClient(self.api_url) as api:
            self.api = api
            try:
                await self.switch_console()
                await follow_status(api, self.receive_status, self.set_connection)
            finally:
                self.api = None
                if self.load_runner is not None:
                    self.load_runner.cancel()
                    await asyncio.gather(self.load_runner, return_exceptions=True)
                    self.load_runner = None
                async with self.console_lock:
                    if self.log_runner is not None:
                        self.log_runner.cancel()
                        await asyncio.gather(self.log_runner, return_exceptions=True)
                        self.log_runner = None
                    self.log_target = None

    def set_connection(self, message: str) -> None:
        """Mark cached state stale while reconnecting without clearing the editor."""
        with self.client:
            self.connection.set_text(message)

    def receive_status(self, status: ConfigurationStatus) -> None:
        """Render current observations without replacing the draft or its revision."""
        self.status = status
        with self.client:
            self.render_status()
            names = sorted(status.runtime.backends)
            if list(self.backend.options) != names:
                self.backend.set_options(names)
            if self.backend.value is None and names:
                self.backend.value = names[0]
            disk = " · unapplied disk edits" if status.unapplied_file_changes else ""
            if status.file_read_failed:
                disk += " · disk read failed"
            self.config_notice.set_text(f"Accepted revision {status.revision[:12]}{disk}")
            if (
                not self.draft.revision
                and not self.draft.text
                and (self.load_runner is None or self.load_runner.done())
            ):
                self.load_runner = asyncio.create_task(self.load_initial_configuration())

    async def load_initial_configuration(self) -> None:
        """Retry a transient initial read while the empty editor remains untouched."""
        delay = 1
        while self.api is not None and not self.draft.revision and not self.draft.text:
            await self.load_configuration(initial=True)
            if not self.draft.revision and not self.draft.text:
                await asyncio.sleep(delay)
                delay = min(delay * 2, 15)

    def render_status(self) -> None:
        """Show resource readiness separately from accepted one-shot command results."""
        if self.status is None:
            return
        status = self.status
        busy = {operation.resource for operation in status.runtime.active_operations}
        self.resources.clear()
        with self.resources:
            ui.label("Backends").classes("text-xl")
            for name, backend in sorted(status.runtime.backends.items()):
                with ui.card().classes("w-full"):
                    version = backend.version.name if backend.version else "unknown version"
                    ui.label(
                        f"{name} · {backend.state} · {backend.online_players or 0} players"
                        f" · {version}"
                    )
                    if backend.reason:
                        ui.label(backend.reason).classes("text-negative")
                    if backend.pending_restart:
                        ui.label("Settings await next restart").classes("text-warning")
                    with ui.row():
                        for action in ("start", "stop", "restart"):
                            command = BackendCommand(name, action)
                            button = ui.button(
                                action.title(), on_click=partial(self.confirm_action, command)
                            )
                            if (
                                backend.state == "disabled"
                                or backend.retiring
                                or f"backend/{name}" in busy
                            ):
                                button.disable()
            ui.label("Proxies").classes("text-xl")
            for name, proxy in sorted(status.runtime.proxies.items()):
                with ui.row().classes("items-center"):
                    ui.label(
                        f"{name} · {proxy.state}{' · ' + proxy.reason if proxy.reason else ''}"
                    )
                    button = ui.button(
                        "Restart", on_click=partial(self.confirm_action, ProxyRestart(name))
                    )
                    if proxy.state == "disabled" or proxy.retiring or f"proxy/{name}" in busy:
                        button.disable()
        self.operations.clear()
        with self.operations:
            ui.label("Operations").classes("text-xl")
            for operation in [
                *status.runtime.active_operations,
                *reversed(status.runtime.recent_operations[-10:]),
            ]:
                reason = f" · {operation.reason}" if operation.state == "failed" else ""
                ui.label(f"{operation.resource} {operation.action}: {operation.state}{reason}")
            if status.pending_changes:
                ui.label("Pending configuration work").classes("text-lg")
                for change in status.pending_changes:
                    ui.label(f"{change.resource}: {change.action} — {change.details}")

    async def confirm_action(self, command: ResourceCommand) -> None:
        """Require explicit confirmation before a disruptive operational command."""
        with ui.dialog() as dialog, ui.card():
            ui.label(f"{command.action.title()} {command.kind} {command.name}?")
            ui.label("Stop/restart disconnects players. Stop does not disable automatic wakeup.")
            with ui.row():
                ui.button("Cancel", on_click=lambda: dialog.submit(False))
                ui.button("Confirm", on_click=lambda: dialog.submit(True))
        if await dialog:
            try:
                operation = await self.require_api().action(command)
                ui.notify(f"Accepted {operation.action}: {operation.id}")
            except Exception as error:
                self.show_error(error)

    async def switch_console(self) -> None:
        """Cancel old subscriptions before selecting another backend/filter or leaving the tab."""
        async with self.console_lock:
            target = (
                (str(self.backend.value), str(self.query.value or ""))
                if self.tabs.value == "Console & backups" and self.backend.value
                else None
            )
            if (
                target == self.log_target
                and self.log_runner is not None
                and not self.log_runner.done()
            ):
                return
            if self.log_runner is not None:
                self.log_runner.cancel()
                await asyncio.gather(self.log_runner, return_exceptions=True)
                self.log_runner = None
            self.log_target = target
            if target is not None and self.api is not None:
                self.console.clear()
                self.log_runner = asyncio.create_task(
                    follow_logs(
                        self.api,
                        target[0],
                        target[1],
                        self.push_line,
                        self.log_notice,
                    )
                )
                await self.load_backups()

    def push_line(self, event: LogEvent) -> None:
        """Display literal Java text with source styling and a bounded widget history."""
        with self.client:
            self.console.push(
                event.message, classes="text-orange" if event.source == "stderr" else ""
            )

    def log_notice(self, message: str) -> None:
        """Keep connection and gap notices outside the raw Java output."""
        with self.client:
            self.console_notice.set_text(message)

    def follow_scrolling(self, event: ValueChangeEventArguments[bool | None]) -> None:
        """Toggle auto-follow without stopping consumption or allocating a paused backlog."""
        ui.run_javascript(
            f"getElement({self.console.id}).shouldScroll = {str(bool(event.value)).lower()}"
        )

    def toggle_console_size(self) -> None:
        """Expand the existing console without restarting its stream or losing history."""
        self.console_expanded = not self.console_expanded
        if self.console_expanded:
            self.console_frame.classes(add="dev-panel-console-expanded")
        else:
            self.console_frame.classes(remove="dev-panel-console-expanded")
        # A button explicitly replaces any height chosen with the browser's resize grip.
        self.client.run_javascript(
            f"getHtmlElement({self.console_frame.id}).style.removeProperty('height')",
        )
        self.expand_button.set_text("Collapse logs" if self.console_expanded else "Expand logs")

    async def execute_command(self) -> None:
        """Execute against the selected backend and display its reply as literal text."""
        name = self.backend.value
        command = str(self.command_input.value or "").strip()
        if not isinstance(name, str) or not command or not self.command_button.enabled:
            return
        self.command_button.disable()
        self.command_output.set_text(f"{name}: running command…")
        try:
            result = await self.require_api().execute_command(name, command)
            self.command_output.set_text(f"{name}: {result.output or '(no output)'}")
        except Exception as error:
            self.command_output.set_text(f"{name}: command response unavailable")
            self.show_error(error)
        finally:
            self.command_button.enable()

    async def load_backups(self) -> None:
        """Refresh archive metadata and expose fixed-path, streamed download links."""
        name = self.backend.value
        if not isinstance(name, str):
            return
        try:
            archives = await self.require_api().backups(name)
            if name != self.backend.value:
                return
            self.archive_list.clear()
            with self.client, self.archive_list:
                ui.label("Stored backups").classes("text-xl")
                if not archives:
                    ui.label("No recognized backups")
                for archive in archives:
                    path = f"/downloads/{quote(name, safe='')}/{quote(archive.filename, safe='')}"
                    with ui.row().classes("items-center"):
                        ui.link(archive.filename, path, new_tab=True)
                        ui.label(
                            f"{archive.created_at.isoformat()} · "
                            f"{archive.gameplay_seconds / 3600:.1f} gameplay hours · "
                            f"{archive.size_bytes / 1024**2:.1f} MiB"
                        )
        except Exception as error:
            self.show_error(error)

    def edit_draft(self, event: ValueChangeEventArguments[str | None]) -> None:
        """Invalidate approval on edits, including edits made while an API request is pending."""
        self.draft.edit(event.value or "")
        self.save_button.set_enabled(self.draft.can_save)

    async def load_configuration(self, *, initial: bool = False) -> None:
        """Load accepted JSON explicitly without clobbering text typed during the request."""
        try:
            text_before = self.editor.value
            snapshot = await self.require_api().configuration()
            if self.editor.value != text_before or (initial and self.editor.value):
                return
            self.draft.load(snapshot)
            self.editor.value = self.draft.text
            self.save_button.disable()
        except Exception as error:
            self.show_error(error)

    async def confirm_load(self) -> None:
        """Make replacing a potentially dirty draft an explicit user decision."""
        with ui.dialog() as dialog, ui.card():
            ui.label("Replace this draft with the currently accepted configuration?")
            ui.button("Cancel", on_click=lambda: dialog.submit(False))
            ui.button("Replace draft", on_click=lambda: dialog.submit(True))
        if await dialog:
            await self.load_configuration()

    def show_preview(self, result: ConfigurationPreview, title: str) -> None:
        """Render advisory changes as text rather than interpreting server content as markup."""
        self.preview.clear()
        with self.client, self.preview:
            ui.label(title).classes("text-lg")
            for change in result.changes:
                ui.label(f"{change.resource}: {change.action} — {change.details}")
            if not result.changes:
                ui.label("No resource changes currently required")

    async def preview_draft(self) -> None:
        """Approve only the exact draft sent, not later edits made during preview."""
        text = self.draft.text
        self.draft.reviewed_text = None
        self.save_button.disable()
        try:
            result = await self.require_api().preview(text)
            self.show_preview(result, "Draft preview (advisory)")
            if self.draft.text == text:
                self.draft.reviewed_text = text
            self.save_button.set_enabled(self.draft.can_save)
        except Exception as error:
            self.show_error(error)

    async def preview_disk(self) -> None:
        """Preview the disk file without approving or overwriting the editor draft."""
        try:
            self.show_preview(await self.require_api().preview(), "Disk preview (advisory)")
        except Exception as error:
            self.show_error(error)

    async def save_draft(self) -> None:
        """Persist the reviewed text under its captured revision and preserve conflicts/edits."""
        if self.saving or not self.draft.can_save:
            ui.notify("Preview this exact draft before saving", type="warning")
            return
        text, revision = self.draft.text, self.draft.revision
        self.saving = True
        self.save_button.disable()
        try:
            result = await self.require_api().save(text, revision)
            if self.draft.text == text:
                self.draft.revision = result.revision
            self.draft.reviewed_text = None
            self.save_button.disable()
            ui.notify("Configuration accepted; resources reconcile in the background")
        except Exception as error:
            self.show_error(error)
        finally:
            self.saving = False
            self.save_button.set_enabled(self.draft.can_save)

    async def confirm_reload(self) -> None:
        """Reload disk explicitly, leaving any unsaved editor draft untouched."""
        if self.status is None:
            return
        revision = self.status.revision
        with ui.dialog() as dialog, ui.card():
            ui.label("Accept config.json from disk? This may stop servers or change listeners.")
            ui.button("Cancel", on_click=lambda: dialog.submit(False))
            ui.button("Reload disk", on_click=lambda: dialog.submit(True))
        if await dialog:
            try:
                await self.require_api().reload(revision)
                ui.notify("Disk configuration accepted; editor draft unchanged")
            except Exception as error:
                self.show_error(error)

    def show_error(self, error: Exception) -> None:
        """Keep the user's draft while showing bounded API or transport failures."""
        with self.client:
            prefix = f"HTTP {error.status_code}: " if isinstance(error, ApiError) else ""
            ui.notify(prefix + str(error)[:2000], type="negative", timeout=10000)
