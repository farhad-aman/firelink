import asyncio
import subprocess
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass, replace as dataclass_replace
from pathlib import Path

from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Vertical, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import Static

from .. import (
    cli,
    clock,
    config,
    instance,
    platform,
    routing,
    schedule,
    search,
    sort,
    spotify,
    started,
    theme,
    ytdlp,
    ytjob,
    ytqueue,
)
from ..config import CONFIG_FILE, STATE_DIR, Config
from ..format import human_bytes, human_duration, human_speed
from ..rpc import Aria2Error, Aria2Unreachable
from . import spotadd, ytadd, ytflow
from .chrome import (
    CSS,
    DONE_KEYS,
    HINT,
    HINT_DONE,
    HINT_KEYS,
    css_variables,
    render_hint,
    splash,
)
from .completed import CompletedTable, record_path
from .deleting import Deleting
from .modals import (
    AddUrlModal,
    DeleteModal,
    DetailModal,
    HelpModal,
    SpeedLimitModal,
    write_clipboard,
)
from .queueing import Queueing
from .searchbar import (
    INPUT_ID,
    NOTE_ID,
    SearchCancelled,
    SearchInput,
    SearchNote,
    empty_note,
)
from .status import StatusBar, stats_from
from .table import DownloadTable, Row, is_draft_row, is_youtube_row, row_from_job, row_from_status

SETTLED = ("removed", "error", "complete")
SETTLE_TIMEOUT = 5.0
QUEUE_SWEEP = 5.0
JOB_SWEEP = 60.0


@dataclass(frozen=True)
class InitialAdd:
    urls: tuple[str, ...]
    explicit_dir: Path | None = None
    proxy: bool = False
    headers: tuple[str, ...] = ()
    digest: str = ""


def _benign_toggle_error(exc: Aria2Error) -> bool:
    low = (exc.message or "").lower()
    return "cannot be paused" in low or "cannot be unpaused" in low


def _friendly_rpc_error(exc: Exception) -> str:
    if isinstance(exc, Aria2Unreachable):
        return "daemon is not reachable"
    if isinstance(exc, Aria2Error):
        msg = (exc.message or "").strip()
        low = msg.lower()
        if "waiting queue" in low:
            return "only queued or paused downloads can move"
        if "cannot be paused" in low:
            return "cannot pause right now"
        if "cannot be unpaused" in low:
            return "cannot resume right now"
        if "not found" in low and "gid" in low:
            return "download is no longer in the queue"
        return msg or "request rejected by daemon"
    return str(exc)


class FirelinkApp(App):
    CSS = CSS
    BINDINGS = [
        ("a", "add", "add"),
        ("space", "toggle", "pause/resume"),
        ("d", "delete", "delete"),
        ("J", "move_down", "down"),
        ("K", "move_up", "up"),
        ("l", "limit", "speed limit"),
        ("o", "open", "open"),
        ("f", "reveal", "reveal in finder"),
        ("p", "pause_all", "pause all"),
        ("u", "resume_all", "resume all"),
        ("r", "retry", "retry"),
        ("s", "settings", "settings"),
        ("slash", "search", "search"),
        ("escape", "clear_search", "clear search"),
        ("S", "cycle_sort", "sort"),
        ("R", "flip_sort", "reverse sort"),
        ("y", "copy_url", "copy url"),
        ("Y", "copy_path", "copy path"),
        ("v", "toggle_mark", "select"),
        ("V", "clear_marks", "clear selection"),
        ("X", "clear_failed", "clear failed"),
        ("E", "retry_failed", "retry failed"),
        ("i", "inspect", "details"),
        ("question_mark", "help", "help"),
        ("f1", "help", "help"),
        Binding("tab", "toggle_tab", "completed", priority=True),
        ("enter", "expand", "expand"),
        ("down", "cursor_down", "down"),
        ("up", "cursor_up", "up"),
        ("j", "cursor_down", "down"),
        ("k", "cursor_up", "up"),
        ("g", "cursor_top", "top"),
        ("G", "cursor_bottom", "bottom"),
        ("pageup", "page_up", "page up"),
        ("pagedown", "page_down", "page down"),
        ("q", "quit", "quit"),
    ]

    splash_when_empty = True
    # The preview is scoped to the downloads one command queued, so it has no
    # business starting the rest of the queue behind the user's back.
    fills_queue = True

    def __init__(self, cfg: Config, client, initial: InitialAdd | None = None):
        super().__init__()
        self.cfg = cfg
        self.client = client
        self.initial = initial
        self.theme_data = theme.select(cfg)
        self.started = time.monotonic()
        self.showing_completed = False
        self.disconnected = False
        self.proxied: dict[str, bool] = {}
        self.status = StatusBar(self.theme_data)
        self.table = DownloadTable(self.theme_data, id="table")
        self.completed = CompletedTable(self.theme_data, self.cfg, id="completed")
        self.hint_text = HINT
        self.hint = Static(render_hint(HINT_KEYS, self.theme_data), id="hint", markup=True)
        self.search_query = ""
        self.search_total = 0
        # One per tab: speed and progress mean nothing for a finished download,
        # so the two lists do not share a field list.
        self.order = sort.DEFAULT
        self.done_order = sort.DONE_DEFAULT
        self.rows_raw: list = []
        self.youtube_adder: ytadd.YouTubeAdder | None = None
        self.spotify_adder: spotadd.SpotifyAdder | None = None
        self._after_spotify: Callable[[], None] | None = None
        self._can_burn: bool | None = None
        self.search_note = SearchNote(self.theme_data, id=NOTE_ID)
        self.search_input: SearchInput | None = None
        self.queueing = Queueing(self, cfg, client, self.history_log)
        self.deleting = Deleting(self, client, STATE_DIR, self.history_log)
        self._refresh_lock = asyncio.Lock()
        self._started_cache: tuple[tuple[int, int], dict[str, int]] | None = None
        self._yt_cache: dict[str, tuple[int, int, dict]] = {}
        self._drafts: dict[str, Row] = {}

    def get_css_variables(self) -> dict[str, str]:
        """Textual's stock palette is blue and orange, which is why the modals
        looked like a different program. Feeding firelink's own theme in means the
        chrome follows whichever theme is chosen."""
        # Textual asks for these during App.__init__, before our theme exists.
        chosen = getattr(self, "theme_data", None) or theme.THEMES[theme.DEFAULT]
        return {**super().get_css_variables(), **css_variables(chosen)}

    def compose(self) -> ComposeResult:
        yield self.status
        # A focusable scroller claims up and down for panning, and the arrow
        # keys never reach the dashboard's own cursor. The wheel still works.
        with VerticalScroll(id="body", can_focus=False):
            yield self.table
            yield self.completed
        with Vertical(id="footer"):
            yield self.search_note
            yield self.hint

    def _repaint_hint(self) -> None:
        pairs = DONE_KEYS if self.showing_completed else HINT_KEYS
        width = max(10, (self.size.width or 100) - 4)
        self.hint.update(render_hint(pairs, self.theme_data, width))

    def on_resize(self, _event) -> None:
        self._repaint_hint()
        if self.status.stats is not None:
            self.status._paint()
        if self.showing_completed:
            self.completed.refresh_view()
        else:
            self.table.refresh_view()

    def on_mount(self) -> None:
        # Textual reads the CSS variables inside App.__init__, before the line
        # that sets theme_data has run, so the stylesheet starts out holding
        # the fallback theme. Re-resolve now that the real one exists.
        self.refresh_css()
        self._repaint_hint()
        self.sweep_jobs()
        self.completed.display = False
        self.search_note.display = False
        self.set_interval(0.5, self._tick_refresh)
        self.set_interval(0.1, self.table.animate)
        # Every tick reads every job record. A finished album left hundreds of
        # them to parse twice a second for as long as the dashboard stayed open.
        self.set_interval(JOB_SWEEP, self._schedule_sweep)
        if self.fills_queue:
            # Now, for whatever a reboot stranded, and then slowly: a supervisor
            # killed mid-session frees its slot without handing it on.
            self._schedule_fill()
            self.set_interval(QUEUE_SWEEP, self._schedule_fill)
        self.call_after_refresh(self._tick_refresh)
        if self.initial is not None and self.initial.urls:
            self.call_after_refresh(self._accept_initial)

    def _accept_initial(self) -> None:
        pending = self.initial
        self.initial = None
        if pending is not None and pending.urls:
            self._accept(
                list(pending.urls),
                explicit_dir=pending.explicit_dir,
                proxy=pending.proxy,
                headers=list(pending.headers),
                digest=pending.digest,
            )

    def _schedule_sweep(self) -> None:
        self.run_worker(self.sweep_jobs, thread=True, exclusive=True, group="sweep")

    def _schedule_fill(self) -> None:
        self.run_worker(self.fill_youtube_queue, thread=True, exclusive=True, group="fill")

    async def _tick_refresh(self) -> None:
        if self._refresh_lock.locked():
            return
        await self.refresh_data()

    def sweep_jobs(self) -> None:
        try:
            ytjob.sweep(STATE_DIR / "yt", self.history_log)
        except OSError:
            pass

    def fill_youtube_queue(self) -> None:
        """Start queued YouTube jobs that no departing supervisor started."""
        try:
            ytqueue.fill(STATE_DIR, self.cfg.general.max_concurrent)
        except OSError:
            pass

    def check_action(self, action: str, parameters: tuple) -> bool:
        """Priority bindings are resolved app-first, so a dashboard key would beat
        the modal on top of it. Standing down lets the modal's binding run.

        The same applies while the search box is open: `d` there is a letter
        being typed, not the delete key.
        """
        if isinstance(self.screen, ModalScreen):
            return False
        return not self.searching

    def reload_config(self, cfg: Config) -> None:
        """Adopt a freshly read config.

        Only max_concurrent reaches the daemon. The rest of the limits are set
        per-download at queue time, so pushing them globally would change
        behaviour for downloads firelink did not queue.
        """
        was = self.cfg
        self.cfg = cfg
        self.queueing.cfg = cfg
        self.completed.cfg = cfg
        self.theme_data = theme.select(cfg)
        for widget in (self.status, self.table, self.completed, self.search_note):
            widget.theme_data = self.theme_data
        self.table.refresh_view()
        self._repaint_hint()
        self.refresh_css()
        if cfg.general.max_concurrent != was.general.max_concurrent:
            try:
                self.client.change_global_option(
                    {"max-concurrent-downloads": str(cfg.general.max_concurrent)}
                )
            except (Aria2Error, Aria2Unreachable) as exc:
                self.notify(f"saved, but the daemon did not take it: {exc}", severity="warning")
            if self.fills_queue:
                self._schedule_fill()

    def _proxy_flags(self, items: list[dict]) -> None:
        """A download's options never change under us, so each gid is asked
        about once — the table refreshes twice a second."""
        live = {item.get("gid", "") for item in items}
        missing = [gid for gid in live - self.proxied.keys() if gid]
        if missing and hasattr(self.client, "get_options"):
            try:
                options_by_gid = self.client.get_options(missing)
            except (Aria2Error, Aria2Unreachable):
                options_by_gid = {}
            for gid, options in options_by_gid.items():
                self.proxied[gid] = bool(options.get("all-proxy") or options.get("http-proxy"))
        else:
            for gid in missing:
                try:
                    options = self.client.get_option(gid)
                except (Aria2Error, Aria2Unreachable):
                    continue
                self.proxied[gid] = bool(options.get("all-proxy") or options.get("http-proxy"))
        self.proxied = {gid: flag for gid, flag in self.proxied.items() if gid in live}

    @property
    def searching(self) -> bool:
        return self.search_input is not None

    def action_search(self) -> None:
        """Mounted only while it is open.

        A hidden Input that lives in the DOM takes auto-focus and then eats d,
        l and u as typed text. Turning auto-focus off app-wide would reach the
        modals too, whose inputs do need it.
        """
        if self.searching:
            return
        self.search_input = SearchInput(
            value=self.search_query, placeholder="filter by name", id=INPUT_ID
        )
        self.mount(self.search_input)
        self.search_input.focus()
        self._repaint_search()

    def on_input_changed(self, event) -> None:
        if event.input.id != INPUT_ID:
            return
        self.search_query = event.value
        self._reload_completed()
        self._repaint_search()

    def on_input_submitted(self, event) -> None:
        """Enter puts the keyboard back on the list without dropping the filter."""
        if event.input.id != INPUT_ID:
            return
        self._close_search()

    def on_search_cancelled(self, _event: SearchCancelled) -> None:
        self.action_clear_search()
        self._close_search()

    def action_clear_search(self) -> None:
        """Escape has to reach a committed filter too.

        Once enter closes the box its own escape binding goes with it, so
        without this the only way back to the full list is to reopen the box
        and empty it by hand.
        """
        if not search.active(self.search_query) and self.table.selected_gids:
            self.table.clear_marks()
            return
        self.search_query = ""
        self._reload_completed()
        self._repaint_search()

    def _close_search(self) -> None:
        if self.search_input is not None:
            self.search_input.remove()
            self.search_input = None
        self.set_focus(None)
        self._repaint_search()

    def _repaint_search(self) -> None:
        filtering = search.active(self.search_query)
        self.search_note.display = filtering
        if not filtering:
            return
        if self.showing_completed:
            self.search_note.show(self.search_query, len(self.completed.rows), None)
        else:
            self.search_note.show(self.search_query, len(self.table.rows), self.search_total)

    def sort_badge(self) -> str:
        """Always shown, whatever the order.

        A badge that came and went would move the chrome under the reader on a
        keypress that changed nothing but the order.
        """
        return sort.label(self._order(), self.theme_data.icons)

    def _order(self) -> sort.Order:
        return self.done_order if self.showing_completed else self.order

    def action_cycle_sort(self) -> None:
        fields = sort.DONE_FIELDS if self.showing_completed else sort.FIELDS
        self._set_order(sort.next_field(self._order(), fields))

    def action_flip_sort(self) -> None:
        self._set_order(sort.flipped(self._order()))

    def _set_order(self, order: sort.Order) -> None:
        if self.showing_completed:
            self.done_order = order
            self._reload_completed()
        else:
            self.order = order
            # From the unsorted rows, not what is on screen: re-sorting an
            # already-sorted list cannot recover queue order.
            self.table.set_rows(sort.apply_rows(self.rows_raw, order))
        self.status.set_sort(self.sort_badge())
        self.status.set_tab("completed" if self.showing_completed else "active")
        self._repaint_search()
        self._scroll_to_cursor()

    def _reload_completed(self) -> None:
        if self.showing_completed:
            self.completed.load(self.history_log, self.search_query, self.done_order)

    def _filter_items(self, items: list[dict]) -> list[dict]:
        return items

    def _after_refresh(self, items: list[dict]) -> None:
        return None

    def _poll_snapshot(
        self,
    ) -> tuple[list[dict], dict | None, list[dict], dict[str, int], str, str, str]:
        aria2_error = ""
        aria2_kind = ""
        polled: list[dict] = []
        stat: dict | None = None
        try:
            if hasattr(self.client, "multicall"):
                calls = [
                    ("aria2.tellActive",),
                    ("aria2.tellWaiting", 0, 1000),
                    ("aria2.getGlobalStat",),
                ]
                if self.fills_queue:
                    calls.append(("aria2.tellStopped", 0, 1000))
                results = self.client.multicall(calls)
                active = results[0][0] if isinstance(results[0], list) and results[0] else []
                waiting = results[1][0] if isinstance(results[1], list) and results[1] else []
                stat = results[2][0] if isinstance(results[2], list) and results[2] else {}
                raw_stopped = (
                    results[3][0]
                    if self.fills_queue and len(results) > 3 and isinstance(results[3], list) and results[3]
                    else []
                )
                polled = list(active) + list(waiting) + [
                    item for item in raw_stopped if item.get("status") == "error"
                ]
            else:
                polled = list(self.client.tell_active()) + list(self.client.tell_waiting())
                if self.fills_queue and hasattr(self.client, "tell_stopped"):
                    polled += [
                        item for item in self.client.tell_stopped() if item.get("status") == "error"
                    ]
                stat = self.client.get_global_stat()
        except Aria2Unreachable:
            aria2_kind = "lost"
        except Aria2Error as exc:
            aria2_kind = "error"
            aria2_error = str(exc)

        items = self._filter_items(polled) if stat is not None else []
        queued_at: dict[str, int] = {}
        if stat is not None:
            self._proxy_flags(items)
            queued_at = self._queue_times(polled)
        jobs = self._youtube_jobs()
        rate, _why = schedule.effective(STATE_DIR, self.cfg, schedule.now_minute())
        limit_label = f"cap {rate}" if rate not in ("", "0") else ""
        return items, stat, jobs, queued_at, aria2_kind, aria2_error, limit_label

    def add_draft(
        self,
        draft_id: str,
        *,
        name: str,
        url: str,
        category: config.Category,
        proxied: bool = False,
        note: str = "resolving…",
    ) -> None:
        self._drafts[draft_id] = Row(
            gid=draft_id,
            name=name,
            status="resolving",
            total=0,
            done=0,
            speed=0,
            eta=-1,
            category=category,
            path=Path(""),
            conns=0,
            error="",
            url=url,
            proxied=proxied,
            started=int(time.time()),
            note=note,
        )
        self._paint_drafts()

    def update_draft(
        self, draft_id: str, *, name: str | None = None, note: str | None = None
    ) -> None:
        draft = self._drafts.get(draft_id)
        if draft is None:
            return
        if name is not None:
            draft.name = name
        if note is not None:
            draft.note = note
        self._paint_drafts()

    def remove_draft(self, draft_id: str) -> None:
        if self._drafts.pop(draft_id, None) is not None:
            self._paint_drafts()

    def _paint_drafts(self) -> None:
        if not self.is_mounted:
            return
        base = [row for row in self.rows_raw if not is_draft_row(row)]
        drafts = [dataclass_replace(d, history=list(d.history)) for d in self._drafts.values()]
        combined = base + drafts
        self.search_total = len(combined)
        self.rows_raw = search.keep(combined, self.search_query, lambda row: row.name)
        self.table.set_rows(sort.apply_rows(self.rows_raw, self.order))
        self.call_after_refresh(self._tick_refresh)

    async def refresh_data(self) -> None:
        async with self._refresh_lock:
            (
                items,
                stat,
                jobs,
                queued_at,
                aria2_kind,
                aria2_error,
                limit_label,
            ) = await asyncio.to_thread(self._poll_snapshot)
            rows = [
                row_from_status(
                    item,
                    self.cfg,
                    self.proxied.get(item.get("gid", ""), False),
                    queued_at.get(item.get("gid", ""), 0),
                )
                for item in items
            ]
            rows += [row_from_job(job, self.cfg) for job in jobs]
            rows += [dataclass_replace(draft, history=list(draft.history)) for draft in self._drafts.values()]
            self.search_total = len(rows)
            # Before set_rows, which is what draws the placeholder. Setting it after
            # leaves the message a frame behind the query it is describing.
            if search.active(self.search_query):
                self.table.placeholder = empty_note(self.search_query, self.theme_data)
            elif self.splash_when_empty and not self.showing_completed:
                self.table.placeholder = splash(self.theme_data)
            self.rows_raw = search.keep(rows, self.search_query, lambda row: row.name)
            self.table.set_rows(sort.apply_rows(self.rows_raw, self.order))
            if aria2_kind == "lost":
                self.disconnected = True
                self.status.update(f"[{self.theme_data.danger}]⚠ daemon lost — reconnecting[/]")
                self._repaint_search()
                return
            if aria2_kind == "error":
                self.disconnected = True
                self.status.update(
                    f"[{self.theme_data.danger}]⚠ aria2 error: {aria2_error}[/]"
                )
                self._repaint_search()
                return
            self.disconnected = False
            elapsed = int(time.monotonic() - self.started)
            self.status.update_stats(
                stats_from(stat, elapsed, jobs, items, drafts=len(self._drafts)),
                self.sort_badge(),
                limit_label,
                tab="completed" if self.showing_completed else "active",
            )
            self._repaint_search()
            self._after_refresh(items)

    def _queue_times(self, polled: list[dict]) -> dict[str, int]:
        """When each live download was added, forgetting the ones that have left."""
        path = STATE_DIR / started.LOG
        try:
            st = path.stat()
        except OSError:
            self._started_cache = None
            return {}
        sig = (st.st_mtime_ns, st.st_size)
        if self._started_cache is not None and self._started_cache[0] == sig:
            return self._started_cache[1]
        try:
            times = started.load(STATE_DIR)
            if started.overgrown(times):
                started.prune(STATE_DIR, [item.get("gid", "") for item in polled])
                times = started.load(STATE_DIR)
                st = path.stat()
                sig = (st.st_mtime_ns, st.st_size)
        except OSError:
            return {}
        self._started_cache = (sig, times)
        return times

    def _selected(self):
        gid = self.table.selected_gid
        if gid is None:
            return None
        return next((r for r in self.table.rows if r.gid == gid), None)

    @property
    def history_log(self):
        return STATE_DIR / "history.jsonl"

    def _active_widget(self):
        return self.completed if self.showing_completed else self.table

    def _selected_path(self):
        if self.showing_completed:
            record = self.completed.selected
            return record_path(record) if record else None
        row = self._selected()
        return row.path if row and row.path else None

    def action_cursor_down(self) -> None:
        self._active_widget().move(1)
        self._scroll_to_cursor()

    def action_cursor_up(self) -> None:
        self._active_widget().move(-1)
        self._scroll_to_cursor()

    def action_cursor_top(self) -> None:
        self._active_widget().move_to(0)
        self._scroll_to_cursor()

    def action_cursor_bottom(self) -> None:
        widget = self._active_widget()
        widget.move_to(max(len(widget.rows) - 1, 0))
        self._scroll_to_cursor()

    def _page_step(self) -> int:
        height = self.query_one("#body", VerticalScroll).size.height or 12
        return max(1, height - 2 if self.showing_completed else height // 3)

    def action_page_up(self) -> None:
        self._active_widget().move(-self._page_step())
        self._scroll_to_cursor()

    def action_page_down(self) -> None:
        self._active_widget().move(self._page_step())
        self._scroll_to_cursor()

    def action_toggle_mark(self) -> None:
        if self.showing_completed:
            return
        self.table.toggle_mark()
        self.table.move(1)
        self._scroll_to_cursor()

    def action_clear_marks(self) -> None:
        if self.showing_completed:
            return
        self.table.clear_marks()

    def _action_rows(self) -> list:
        if self.table.selected_gids:
            return [row for row in self.table.rows if row.gid in self.table.selected_gids]
        row = self._selected()
        return [row] if row is not None else []

    def action_help(self) -> None:
        self.push_screen(HelpModal())

    def action_inspect(self) -> None:
        if self.showing_completed:
            record = self.completed.selected
            if record is None:
                return
            path = record_path(record)
            path_text = str(path) if path else ""
            if path and not path.exists():
                path_text += "  (file gone)"
            seconds = int(record.get("seconds", 0) or 0)
            size = int(record.get("bytes", 0) or 0)
            took = ""
            if seconds > 0:
                avg = int(record.get("avg_bps", 0) or 0) or size // seconds
                took = f"{human_duration(seconds)} (avg {human_speed(avg)})"
            fields = [
                ("Status", record.get("status", "")),
                ("Size", human_bytes(size)),
                ("Duration", took),
                ("Category", record.get("category", "")),
                ("Finished", clock.stamp(record.get("ts"))),
                ("Proxy", "yes" if record.get("proxy") else "no"),
                ("Path", path_text),
                ("URL", record.get("url", "") or ""),
                ("Error", record.get("error", "") or ""),
            ]
            self.push_screen(
                DetailModal(
                    record.get("name", "") or "(unnamed)",
                    fields,
                    url=record.get("url", "") or "",
                    path=str(path) if path else "",
                )
            )
            return
        row = self._selected()
        if row is None:
            return
        limit_text = ""
        extra_fields: list[tuple[str, str]] = []
        if is_draft_row(row):
            limit_text = ""
        elif is_youtube_row(row):
            job = self._job_for(row)
            if job:
                choices = job.get("choices") or {}
                extra_fields.append(
                    (
                        "Format",
                        (
                            f"video={choices.get('video', 'best')} "
                            f"audio={choices.get('audio', 'best')} "
                            f"subs={choices.get('subs', 'off')} "
                            f"container={choices.get('container', 'mp4')}"
                        ),
                    )
                )
            limit_text = self.cfg.limits.per_download
        else:
            try:
                opts = self.client.get_option(row.gid)
                limit_text = opts.get("max-download-limit", "") or ""
            except (Aria2Error, Aria2Unreachable, AttributeError):
                pass
        limit_shown = "off" if limit_text in ("", "0") else limit_text
        progress = f"{human_bytes(row.done)} / {human_bytes(row.total)} ({row.pct:.1f}%)" if row.total else human_bytes(row.done)
        fields = [
            ("Status", row.status),
            ("GID", row.gid),
            ("Progress", progress),
            ("Speed", human_speed(row.speed) if row.speed else ""),
            ("ETA", human_duration(row.eta) if row.eta >= 0 else ""),
            ("Connections", str(row.conns) if row.conns else ""),
            ("Speed limit", limit_shown),
            ("Category", row.category.name),
            ("Proxy", "yes" if row.proxied else "no"),
            ("Added", clock.stamp(row.started)),
            *extra_fields,
            ("Path", str(row.path) if row.path and row.path.name else ""),
            ("URL", row.url),
            ("Error", row.error),
        ]
        self.push_screen(
            DetailModal(
                row.name or row.gid,
                fields,
                url=row.url,
                path=str(row.path) if row.path and row.path.name else "",
            )
        )

    def _scroll_to_cursor(self) -> None:
        """Keep the selected row on screen.

        The rows are one rendered block inside a scroller, not separate
        widgets, so nothing moves the viewport on its own.
        """
        body = self.query_one("#body", VerticalScroll)
        start, height = self._active_widget().cursor_span()
        top = body.scroll_offset.y
        visible = body.size.height
        if start < top:
            body.scroll_to(y=start, animate=False)
        elif start + height > top + visible:
            body.scroll_to(y=start + height - visible, animate=False)

    def action_expand(self) -> None:
        if self.showing_completed:
            self.action_inspect()
            return
        self.table.expanded = not self.table.expanded
        self.table.refresh_view()

    def rpc(self, what: str, call) -> bool:
        """One aria2 call, with a refusal reported rather than raised.

        A download that finishes between the poll and the keypress is gone by
        the time aria2 is asked about it, and an unhandled rejection takes the
        whole dashboard down.
        """
        try:
            call()
        except (Aria2Error, Aria2Unreachable) as exc:
            self.notify(f"{what}: {_friendly_rpc_error(exc)}", severity="warning")
            return False
        return True

    def action_toggle(self) -> None:
        if self.showing_completed:
            return
        targets = self._action_rows()
        if not targets:
            return
        if len(targets) == 1:
            row = targets[0]
            if is_draft_row(row) or row.status == "resolving":
                self.notify("still resolving…")
                self.table.clear_marks()
                return
            if row.status == "error":
                self.notify("failed download — press r to retry")
                self.table.clear_marks()
                return
            if is_youtube_row(row):
                self._toggle_youtube(row)
            elif row.status == "paused":
                try:
                    self.client.unpause(row.gid)
                except Aria2Error as exc:
                    if not _benign_toggle_error(exc):
                        self.notify(f"could not resume: {_friendly_rpc_error(exc)}", severity="warning")
                except Aria2Unreachable:
                    self.notify("could not resume: daemon is not reachable", severity="warning")
                else:
                    row.status = "waiting"
                    self.table.refresh_view()
            else:
                try:
                    self.client.pause(row.gid)
                except Aria2Error as exc:
                    if not _benign_toggle_error(exc):
                        self.notify(f"could not pause: {_friendly_rpc_error(exc)}", severity="warning")
                except Aria2Unreachable:
                    self.notify("could not pause: daemon is not reachable", severity="warning")
                else:
                    row.status = "paused"
                    row.speed = 0
                    self.table.refresh_view()
            self.table.clear_marks()
            self.call_after_refresh(self._tick_refresh)
            return
        resume = any(row.status == "paused" for row in targets)
        refused = 0
        for row in targets:
            if is_draft_row(row) or row.status == "resolving":
                continue
            if is_youtube_row(row):
                if resume and row.status == "paused":
                    self._resume_youtube(row)
                elif not resume and row.status not in ("paused", "error"):
                    self._pause_youtube(row)
                continue
            if resume and row.status != "paused":
                continue
            if not resume and row.status not in ("active", "waiting"):
                continue
            try:
                if resume:
                    self.client.unpause(row.gid)
                else:
                    self.client.pause(row.gid)
            except Aria2Error as exc:
                if not _benign_toggle_error(exc):
                    refused += 1
            except Aria2Unreachable:
                refused += 1
        self.table.clear_marks()
        self._note_refusals(refused, "resume" if resume else "pause")
        self.call_after_refresh(self._tick_refresh)

    def action_pause_all(self) -> None:
        if self.showing_completed:
            return
        refused = 0
        for row in self.table.rows:
            if is_draft_row(row) or row.status == "resolving" or row.status == "error":
                continue
            if is_youtube_row(row):
                self._pause_youtube(row)
                continue
            try:
                self.client.pause(row.gid)
            except Aria2Error as exc:
                if not _benign_toggle_error(exc):
                    refused += 1
            except Aria2Unreachable:
                refused += 1
        self._note_refusals(refused, "pause")
        self.call_after_refresh(self._tick_refresh)

    def action_resume_all(self) -> None:
        if self.showing_completed:
            return
        refused = 0
        for row in self.table.rows:
            if is_draft_row(row) or row.status == "resolving" or row.status == "error":
                continue
            if is_youtube_row(row):
                if row.status == "paused":
                    self._resume_youtube(row)
                continue
            try:
                self.client.unpause(row.gid)
            except Aria2Error as exc:
                if not _benign_toggle_error(exc):
                    refused += 1
            except Aria2Unreachable:
                refused += 1
        self._note_refusals(refused, "resume")
        self.call_after_refresh(self._tick_refresh)

    def _note_refusals(self, count: int, verb: str) -> None:
        """One message however many rows refused — a queue that lost its daemon
        should not post a warning per row."""
        if count:
            self.notify(
                f"could not {verb} {count} download{'' if count == 1 else 's'}",
                severity="warning",
            )

    def _job_for(self, row) -> dict | None:
        try:
            return ytjob.read(STATE_DIR / "yt" / f"{row.gid}.json")
        except (OSError, ValueError):
            return None

    def _toggle_youtube(self, row) -> None:
        if row.status == "paused":
            self._resume_youtube(row)
        else:
            self._pause_youtube(row)

    def _pause_youtube(self, row) -> None:
        ytjob.update(STATE_DIR / "yt", row.gid, {"status": "paused", "speed": 0})

    def _resume_youtube(self, row) -> None:
        job = self._job_for(row)
        if job is not None:
            ytflow.resume(job, STATE_DIR, cap=self.cfg.general.max_concurrent)

    def action_move_down(self) -> None:
        if self.showing_completed:
            return
        self._reorder(1)

    def action_move_up(self) -> None:
        if self.showing_completed:
            return
        self._reorder(-1)

    def _reorder(self, offset: int) -> None:
        row = self._selected()
        if row is None:
            return
        if is_draft_row(row) or row.status == "resolving":
            self.notify("still resolving…")
            return
        if is_youtube_row(row):
            self.notify("media downloads start at once — there is no queue to move in")
            return
        if sort.sorted_away(self.order):
            # "Down" has no meaning when the list is ordered by size: the row
            # would move in the queue and land somewhere unrelated on screen.
            self.notify(
                f"sorted by {self.order.field} — press S back to queue order to move rows",
                severity="warning",
            )
            return
        if row.status == "active":
            self.notify("already downloading — only queued or paused downloads can move")
            return
        if row.status == "error":
            self.notify("failed downloads aren't in the queue — press r to retry")
            return
        try:
            self.client.change_position(row.gid, offset, "POS_CUR")
        except (Aria2Error, Aria2Unreachable) as exc:
            if isinstance(exc, Aria2Error) and "waiting queue" in (exc.message or "").lower():
                self.notify("already downloading — only queued or paused downloads can move")
            else:
                self.notify(f"could not move: {_friendly_rpc_error(exc)}", severity="warning")

    def action_copy_url(self) -> None:
        self._copy(self._selected_url(), "URL")

    def action_copy_path(self) -> None:
        path = self._selected_path()
        self._copy(str(path) if path else "", "path")

    def _copy(self, value: str, what: str) -> None:
        if not value:
            self.notify(f"no {what} to copy", severity="warning")
            return
        if write_clipboard(value):
            self.notify(f"copied {what}")
        else:
            self.notify("could not reach the clipboard", severity="error")

    def _selected_url(self) -> str:
        if self.showing_completed:
            record = self.completed.selected
            return (record or {}).get("url", "") or ""
        row = self._selected()
        return row.url if row else ""

    def _retry_row(self, row, quiet: bool = False) -> bool:
        if is_youtube_row(row):
            return self._retry_youtube(row, quiet=quiet)
        if not row.url:
            if not quiet:
                self.notify(f"{row.name}: no source URL to retry", severity="warning")
            return False
        resolution = routing.resolve(row.url, row.name, self.cfg)
        options = cli.add_options(
            self.cfg,
            resolution,
            routing.through_proxy(row.url, self.cfg, forced=row.proxied),
            None,
            routing.header_lines(routing.headers_for(row.url, self.cfg)),
        )
        options.update(self._chosen_at_start(row.gid))
        try:
            self.client.add_uri([row.url], options)
        except (Aria2Error, Aria2Unreachable) as exc:
            if not quiet:
                self.notify(f"retry failed: {exc}", severity="error")
            return False
        cli.forget_result(self.client, row.gid)
        if not quiet:
            self.notify(f"retrying {row.name}")
        return True

    def action_retry(self) -> None:
        if self.showing_completed:
            self._download_again()
            return
        targets = [row for row in self._action_rows() if row.status == "error"]
        if not targets:
            return
        if len(targets) == 1:
            self._retry_row(targets[0])
            self.table.clear_marks()
            return
        retried = sum(1 for row in targets if self._retry_row(row, quiet=True))
        failed_count = len(targets) - retried
        self.table.clear_marks()
        if retried:
            self.notify(f"retrying {retried} failed download{'' if retried == 1 else 's'}")
        if failed_count:
            self.notify(
                f"could not retry {failed_count} download{'' if failed_count == 1 else 's'}",
                severity="warning",
            )

    def action_retry_failed(self) -> None:
        if self.showing_completed:
            return
        failed = [row for row in self.table.rows if row.status == "error"]
        if not failed:
            self.notify("no failed downloads to retry")
            return
        retried = sum(1 for row in failed if self._retry_row(row, quiet=True))
        failed_count = len(failed) - retried
        if retried:
            self.notify(f"retrying {retried} failed download{'' if retried == 1 else 's'}")
        if failed_count:
            self.notify(
                f"could not retry {failed_count} download{'' if failed_count == 1 else 's'}",
                severity="warning",
            )

    def action_clear_failed(self) -> None:
        if self.showing_completed:
            return
        failed = [row for row in self.table.rows if row.status == "error"]
        if not failed:
            self.notify("no failed downloads to clear")
            return
        yard = STATE_DIR / "yt"
        cleared = 0
        refused = 0
        for row in failed:
            if is_youtube_row(row):
                ytjob.delete(yard, row.gid)
                cleared += 1
                continue
            try:
                self.client.remove_download_result(row.gid)
                cleared += 1
            except (Aria2Error, Aria2Unreachable):
                refused += 1
        self.table.clear_marks()
        if cleared:
            self.notify(f"cleared {cleared} failed download{'' if cleared == 1 else 's'}")
        if refused:
            self.notify(
                f"could not clear {refused} failed download{'' if refused == 1 else 's'}",
                severity="warning",
            )

    def _chosen_at_start(self, gid: str) -> dict:
        """What `-d`, `-H` and `-c` set on the failed download. Rebuilding the
        request from the URL alone dropped them."""
        try:
            original = self.client.get_option(gid)
        except (Aria2Error, Aria2Unreachable):
            return {}
        return {key: original[key] for key in ("dir", "header", "checksum") if original.get(key)}

    def _retry_youtube(self, row, quiet: bool = False) -> bool:
        job = ytjob.update(
            STATE_DIR / "yt",
            row.gid,
            {"status": "queued", "error": "", "done": 0, "speed": 0, "pid": 0},
        )
        if job is None:
            if not quiet:
                self.notify(f"{row.name}: job record is gone", severity="warning")
            return False
        if not ytjob.running(job.get("supervisor", 0)):
            ytqueue.release(STATE_DIR / "yt", job["id"])
        ytflow.spawn(job, STATE_DIR, self.cfg.general.max_concurrent)
        if not quiet:
            self.notify(f"retrying {Path(job['url']).name or job['url']}")
        return True

    def _launch_path(self, cmd: list[str], verb: str) -> None:
        if sys.platform == "darwin":
            try:
                done = subprocess.run(
                    cmd,
                    check=False,
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    text=True,
                    timeout=5,
                )
            except (OSError, subprocess.SubprocessError):
                self.notify(f"could not {verb} file", severity="warning")
                return
            if done is not None and getattr(done, "returncode", 0):
                err = (getattr(done, "stderr", "") or "").strip().splitlines()
                detail = err[-1] if err else f"exit {done.returncode}"
                self.notify(f"could not {verb} file: {detail}", severity="warning")
            return
        try:
            subprocess.Popen(
                cmd,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
        except OSError:
            self.notify(f"could not {verb} file", severity="warning")

    def action_open(self) -> None:
        path = self._selected_path()
        if path and path.exists():
            self._launch_path(platform.open_command(path), "open")
        elif path:
            self.notify(f"{path.name} is not on disk", severity="warning")

    def action_reveal(self) -> None:
        path = self._selected_path()
        if path and path.exists():
            self._launch_path(platform.reveal_command(path), "reveal")
        elif path:
            self.notify(f"{path.name} is not on disk", severity="warning")

    def action_toggle_tab(self) -> None:
        self.showing_completed = not self.showing_completed
        self.table.display = not self.showing_completed
        self.completed.display = self.showing_completed
        self.hint_text = HINT_DONE if self.showing_completed else HINT
        self._repaint_hint()
        if self.showing_completed:
            self.completed.load(self.history_log, self.search_query, self.done_order)
        else:
            self.table.refresh_view()
        self.status.set_sort(self.sort_badge())
        self.status.set_tab("completed" if self.showing_completed else "active")
        self._repaint_search()
        self.query_one("#body", VerticalScroll).scroll_to(y=0, animate=False)
        self._scroll_to_cursor()

    def action_add(self) -> None:
        def queue(urls: list[str] | None) -> None:
            if urls:
                self._accept(list(urls))

        self.push_screen(AddUrlModal(), queue)

    def _accept(
        self,
        urls: list[str],
        *,
        explicit_dir: Path | None = None,
        proxy: bool = False,
        headers: list[str] | tuple[str, ...] = (),
        digest: str = "",
    ) -> None:
        """Split by what can fetch them.

        aria2 handed a watch page downloads the HTML, so YouTube URLs go to
        yt-dlp through its own questions instead.

        Spotify comes off first. yt-dlp claims those addresses too, with an
        extractor named DRM whose whole job is to report that the audio cannot
        be fetched — so asking it would send every link into that dead end.
        """
        songs = [url for url in urls if spotify.is_spotify(url)]
        if songs:
            rest = [url for url in urls if url not in songs]
            after = (
                (
                    lambda: self._accept(
                        rest,
                        explicit_dir=explicit_dir,
                        proxy=proxy,
                        headers=headers,
                        digest=digest,
                    )
                )
                if rest
                else None
            )
            self._add_spotify(songs, after=after, explicit_dir=explicit_dir)
            return
        watches = [url for url in urls if ytdlp.handles(url)]
        direct = [url for url in urls if not ytdlp.handles(url)]
        if not direct:
            self._add_youtube(
                watches,
                explicit_dir=explicit_dir,
                proxy=proxy,
                headers=headers,
            )
            return
        # After, not alongside: a duplicate question about a direct URL is
        # already on screen, and the quality picker would land on top of it.
        self.queueing.add(
            direct,
            (
                lambda: self._add_youtube(
                    watches,
                    explicit_dir=explicit_dir,
                    proxy=proxy,
                    headers=headers,
                )
            )
            if watches
            else None,
            explicit_dir=explicit_dir,
            proxy=proxy,
            headers=headers,
            digest=digest,
        )

    def _add_youtube(
        self,
        urls: list[str],
        *,
        explicit_dir: Path | None = None,
        proxy: bool = False,
        headers: list[str] | tuple[str, ...] = (),
    ) -> None:
        if self.youtube_adder is not None:
            self.notify("already asking about a media download", severity="warning")
            return
        if self._can_burn is None:
            self._can_burn = ytjob.burn_in_available()
        adder = ytadd.YouTubeAdder(
            self,
            self.cfg,
            urls,
            proxy=proxy,
            state=STATE_DIR,
            spawn=ytflow.spawn,
            can_burn=self._can_burn,
            progress=lambda msg: self.notify(msg, timeout=2) if msg else None,
            explicit_dir=explicit_dir,
            headers=headers,
        )
        self.youtube_adder = adder
        adder.start(self._youtube_added)

    def _add_spotify(
        self,
        urls: list[str],
        after: Callable[[], None] | None = None,
        *,
        explicit_dir: Path | None = None,
    ) -> None:
        if self.spotify_adder is not None:
            self.notify("already asking about a Spotify download", severity="warning")
            return
        self._after_spotify = after
        self.notify("reading Spotify…", timeout=2)
        kwargs: dict = {
            "state": STATE_DIR,
            "spawn": ytflow.spawn,
            "progress": lambda done, total: self.notify(
                f"matched {done} of {total}…", timeout=2
            )
            if done in (1, total)
            else None,
        }
        if explicit_dir is not None:
            kwargs["explicit_dir"] = explicit_dir
        adder = spotadd.SpotifyAdder(self, self.cfg, urls, **kwargs)
        self.spotify_adder = adder
        adder.start(self._spotify_added)

    def _spotify_added(self, adder) -> None:
        self.spotify_adder = None
        for note in adder.notes:
            self.notify(note, severity="warning")
        if adder.failed:
            self.notify(adder.failed, severity="error")
        elif adder.cancelled:
            self.notify("cancelled — nothing queued")
        elif adder.queued:
            self.notify(f"queued {len(adder.queued)} from Spotify")
        if adder.skipped:
            self.notify(f"skipped {len(adder.skipped)} — no match found")
        follow = self._after_spotify
        self._after_spotify = None
        if follow is not None and not adder.cancelled:
            follow()

    def _youtube_added(self, adder) -> None:
        self.youtube_adder = None
        if adder.failed:
            self.notify(adder.failed, severity="error")
        elif adder.cancelled:
            self.notify("cancelled — nothing queued")
        elif adder.queued:
            self.notify(f"queued {len(adder.queued)} to yt-dlp")
        elif adder.skipped:
            self.notify("skipped — already there")

    def _download_again(self) -> None:
        record = self.completed.selected
        if record is None:
            return
        url = record.get("url", "") or ""
        if not url:
            self.notify("this entry has no source URL", severity="warning")
            return
        self._accept([url])

    def action_settings(self) -> None:
        from .settings import SettingsMenuScreen

        self.push_screen(SettingsMenuScreen(self.cfg, CONFIG_FILE))

    def _youtube_jobs(self) -> list[dict]:
        """yt-dlp downloads, which the aria2 daemon knows nothing about.

        Failures stay on the list until they are deleted: a job that vanished
        on error would look exactly like one that never started.
        """
        directory = STATE_DIR / "yt"
        # Read once for the whole list rather than per job.
        held = set(ytqueue.claims(directory))
        raw_jobs: list[dict] = []
        if directory.is_dir():
            seen: set[str] = set()
            for path in sorted(directory.glob("yt-*.json")):
                key = str(path)
                seen.add(key)
                try:
                    st = path.stat()
                except OSError:
                    continue
                cached = self._yt_cache.get(key)
                if cached is not None and cached[0] == st.st_mtime_ns and cached[1] == st.st_size:
                    raw_jobs.append(dict(cached[2]))
                    continue
                try:
                    job = ytjob.read(path)
                except (OSError, ValueError):
                    continue
                self._yt_cache[key] = (st.st_mtime_ns, st.st_size, job)
                raw_jobs.append(dict(job))
            for stale in set(self._yt_cache) - seen:
                del self._yt_cache[stale]
        else:
            self._yt_cache.clear()
        jobs = [ytjob.reap(directory, job, held) for job in raw_jobs]
        return self._filter_jobs(
            [
                job
                for job in jobs
                if job.get("status")
                in ("resolving", "queued", "active", "burning", "paused", "error")
            ]
        )

    def _filter_jobs(self, jobs: list[dict]) -> list[dict]:
        return jobs

    def action_limit(self) -> None:
        if self.showing_completed:
            return
        row = self._selected()
        if row is None:
            return
        if is_draft_row(row):
            self.notify("speed limits reach aria2 only")
            return
        if is_youtube_row(row):
            self.notify("speed limits reach aria2 only — a yt-dlp job has none to change")
            return

        current = self.cfg.limits.per_download
        try:
            current = self.client.get_option(row.gid).get("max-download-limit") or current
        except (Aria2Error, Aria2Unreachable, AttributeError):
            pass

        def apply(rate: str | None) -> None:
            if rate is None:
                return
            try:
                value = config.valid_rate(rate)
            except ValueError as exc:
                self.notify(str(exc), severity="warning")
                return
            changed = self.rpc(
                f"could not set a limit on {row.name}",
                lambda: self.client.change_option(row.gid, {"max-download-limit": value}),
            )
            if changed:
                self.notify(f"{row.name}: limit {'off' if value == '0' else value}")

        self.push_screen(SpeedLimitModal(current), apply)

    def action_delete(self) -> None:
        if self.showing_completed:
            record = self.completed.selected
            if record is not None:
                self.deleting.delete_record(record, self._reload_completed)
            return
        if self.table.selected_gids:
            rows = [r for r in self._action_rows() if not is_draft_row(r)]
            if not rows:
                self.notify("still fetching — wait a moment")
                self.table.clear_marks()
                return
            has_file = any(bool(r.path.name) and r.path.exists() for r in rows)
            label = (
                rows[0].name or rows[0].gid
                if len(rows) == 1
                else f"{len(rows)} downloads"
            )

            def chosen(choice: str | None) -> None:
                if choice is None:
                    return
                self.deleting.delete_rows(rows, choice)
                self.table.clear_marks()

            self.push_screen(DeleteModal(label, has_file), chosen)
            return
        row = self._selected()
        if row is not None:
            if is_draft_row(row):
                self.notify("still fetching — wait a moment")
                return
            self.deleting.delete_row(row)


def run_tui(
    cfg: Config, client, state: Path | None = None, initial: InitialAdd | None = None
) -> int:
    """One dashboard at a time.

    Two would each act on the same queue from their own idea of what is in it,
    and the second to refresh would undo what the first had just done.
    """
    where = state or STATE_DIR
    if not instance.acquire(where):
        print(
            f"firelink is already running (pid {instance.holder(where)}) — "
            f"switch to that window, or `firelink kill` to stop everything",
            file=sys.stderr,
        )
        return 1
    try:
        app = (
            FirelinkApp(cfg, client)
            if initial is None
            else FirelinkApp(cfg, client, initial=initial)
        )
        app.run()
    finally:
        instance.release(where)
    return 0
