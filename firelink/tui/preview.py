import time
from dataclasses import dataclass
from pathlib import Path

from .. import duplicates, history, instance, routing
from ..config import STATE_DIR, Category
from ..format import human_bytes, human_duration, human_speed
from ..rpc import Aria2Error, Aria2Unreachable
from ..theme import glyph, select
from .app import FirelinkApp
from .modals import DuplicateModal
from .picker import CancelAll, PickerScreen
from .queueing import in_flight

RUNNING = ("active", "waiting")


@dataclass(frozen=True)
class Request:
    url: str
    filename: str
    default_dir: Path
    category: Category
PREVIEW_HINT = (
    "space pause/resume   l limit   o open   f finder   "
    "d delete   ^C detach"
)
MARKS = {
    True: {"ok": "✅", "fail": "❌", "wait": "⏳"},
    False: {"ok": "[ok]", "fail": "[fail]", "wait": "[...]"},
}


def summarise(results: list[dict], icons: bool = True) -> list[str]:
    """Format finished download results for printing after the preview exits."""
    mark = MARKS[bool(icons)]
    lines: list[str] = []
    running = 0
    for item in results:
        status = item.get("status", "")
        if status in RUNNING:
            running += 1
            continue
        name = item.get("name") or "(unnamed)"
        if status == "complete":
            total = int(item.get("bytes", 0) or 0)
            seconds = int(item.get("seconds", 0) or 0)
            detail = human_bytes(total)
            if seconds > 0:
                detail = (
                    f"{detail} in {human_duration(seconds)}   avg {human_speed(total // seconds)}"
                )
            lines.append(f"  {mark['ok']} {name}   {detail}")
        elif status == "removed":
            lines.append(f"  {mark['fail']} {name}   removed")
        else:
            lines.append(f"  {mark['fail']} {name}   {item.get('error') or 'failed'}")
    if running:
        lines.append(
            f"  {mark['wait']} {running} still downloading — `firelink` to watch, `firelink ls` to list"
        )
    return lines


class PreviewApp(FirelinkApp):
    """Dashboard scoped to a set of gids, exiting once they all settle.

    Textual merges BINDINGS across the MRO, so keys inherited from FirelinkApp cannot
    be removed by redeclaring a shorter list — they are disabled by overriding
    their action methods instead.
    """

    splash_when_empty = False
    fills_queue = False

    def __init__(self, cfg, client, gids=(), pending=(), queue=None, pick_paths=True):
        super().__init__(cfg, client)
        self.pick_paths = pick_paths
        self.watch = set(gids)
        self.results: list[dict] = []
        self.failed = ""
        self.hint_text = PREVIEW_HINT
        self.pending = list(pending)
        self.queue = queue
        self.picking = bool(self.pending)
        self.cancelled = False
        self.chosen: list[Path | None] = []
        self.decisions: list[str | None] = []
        self.queue_started: float | None = None if self.pending else self.started

    def _repaint_hint(self) -> None:
        self.hint.update(PREVIEW_HINT)

    def on_mount(self) -> None:
        super().on_mount()
        self.hint.update(PREVIEW_HINT)
        if not self.pending:
            return
        if self.pick_paths:
            self._ask(0)
        else:
            self.chosen = [None] * len(self.pending)
            self._ask_duplicate(0)

    def _ask(self, index: int) -> None:
        if index >= len(self.pending):
            self._finish_picking()
            return
        item = self.pending[index]

        def chosen(value):
            if isinstance(value, CancelAll):
                self._cancel_picking()
                return
            self.chosen.append(value)
            self._ask(index + 1)

        self.push_screen(
            PickerScreen(
                filename=item.filename,
                default_dir=item.default_dir,
                category=item.category,
                cfg=self.cfg,
                records=history.tail(self.history_log, 200),
                index=index,
                total=len(self.pending),
                theme=self.theme_data,
            ),
            chosen,
        )

    def _cancel_picking(self) -> None:
        self.cancelled = True
        self.picking = False
        self.exit()

    def _finish_picking(self) -> None:
        self._ask_duplicate(0)

    def _target_for(self, index: int) -> Path | None:
        item = self.pending[index]
        name = routing.filename_from_url(item.url)
        if not name:
            return None
        directory = self.chosen[index] if index < len(self.chosen) else None
        return Path(directory or item.default_dir) / name

    def _ask_duplicate(
        self,
        index: int,
        records: list[dict] | None = None,
        flying: list[dict] | None = None,
    ) -> None:
        """Runs after the picker, because only then is the destination known."""
        if records is None:
            records = history.tail(self.history_log, 200)
        if flying is None:
            flying = in_flight(self.client)
        while index < len(self.pending):
            item = self.pending[index]
            collision = duplicates.detect(
                item.url,
                self._target_for(index),
                records,
                flying,
            )
            if collision is not None:
                def decided(choice: str | None, next_index: int = index + 1) -> None:
                    if choice is None:
                        self._cancel_picking()
                        return
                    self.decisions.append(choice)
                    self._ask_duplicate(next_index, records=records, flying=flying)

                self.push_screen(
                    DuplicateModal(item.filename, collision, human_bytes(collision.size)), decided
                )
                return
            self.decisions.append(None)
            index += 1
        self._start_queue()

    def _start_queue(self) -> None:
        self.picking = False
        self.queue_started = time.monotonic()
        try:
            gids = self.queue(self.chosen, self.decisions) if self.queue else []
        except (Aria2Error, Aria2Unreachable) as exc:
            # Inside the app's own event loop, where an escape is a
            # traceback across the terminal rather than a message.
            self.failed = str(exc)
            self.exit()
            return
        self.watch = set(gids)
        if not self.watch:
            self.exit()

    def action_add(self) -> None:
        return None

    def action_toggle_tab(self) -> None:
        return None

    def action_move_down(self) -> None:
        return None

    def action_move_up(self) -> None:
        return None

    def action_retry(self) -> None:
        return None

    def action_settings(self) -> None:
        return None

    def action_search(self) -> None:
        return None

    def action_cycle_sort(self) -> None:
        return None

    def action_flip_sort(self) -> None:
        return None

    def action_clear_search(self) -> None:
        return None

    def action_help(self) -> None:
        return None

    def action_toggle_mark(self) -> None:
        return None

    def action_clear_marks(self) -> None:
        return None

    def action_clear_failed(self) -> None:
        return None

    def action_retry_failed(self) -> None:
        return None

    def action_inspect(self) -> None:
        return None

    async def action_quit(self) -> None:
        if self.watch and not self.results and not self.cancelled and not self.failed:
            self.results = self._collect_results()
        self.exit()

    def _filter_items(self, items: list[dict]) -> list[dict]:
        return [item for item in items if item.get("gid") in self.watch]

    def _filter_jobs(self, jobs: list[dict]) -> list[dict]:
        """A preview is scoped to what it queued — someone else's YouTube
        download has no business appearing in it."""
        return [job for job in jobs if job.get("id") in self.watch]

    def _after_refresh(self, items: list[dict]) -> None:
        if self.picking or items:
            return
        if self._follow_handoff():
            return
        self.results = self._collect_results()
        self.exit()

    def _follow_handoff(self) -> bool:
        """Take up the download a torrent handed off to.

        A .torrent or a magnet finishes in seconds and aria2 starts a
        different gid for the transfer it describes. Watching only what was
        queued meant the preview closed at the moment the download began,
        and firelink had to be opened again to see it.
        """
        moved = False
        for gid in list(self.watch):
            try:
                children = self.client.tell_status(gid).get("followedBy") or []
            except (Aria2Error, Aria2Unreachable):
                continue
            if not children:
                continue
            # The .torrent is not the download, so it stops being watched
            # and stops being reported as a result.
            self.watch.discard(gid)
            self.watch.update(children)
            moved = True
        return moved

    def _collect_results(self) -> list[dict]:
        collected = []
        origin = self.queue_started if self.queue_started is not None else self.started
        elapsed = max(int(time.monotonic() - origin), 0)
        for gid in self.watch:
            try:
                raw = self.client.tell_status(gid)
            except (Aria2Error, Aria2Unreachable):
                continue
            files = raw.get("files") or [{}]
            collected.append(
                {
                    "name": Path(files[0].get("path", "") or "").name or gid,
                    "status": raw.get("status", ""),
                    "bytes": int(raw.get("completedLength", 0) or 0),
                    "seconds": elapsed,
                    "error": raw.get("errorMessage", "") or "",
                }
            )
        return sorted(collected, key=lambda r: r["name"])


def _stand_down(cfg, queue, said: str) -> list[str]:
    icons = select(cfg).icons
    if queue is not None and not queue([], None):
        return [f"  {MARKS[icons]['fail']} nothing queued"]
    return [f"  {glyph('⬇', icons)} {said}"]


def run_preview(
    cfg, client, gids=(), pending=(), queue=None, pick_paths=True, state=None
) -> tuple[list[str], bool]:
    """Return the lines to print and whether the batch was cancelled.

    The preview is a dashboard scoped to one batch, so it stands down when a
    real one is open — two would fight over the same queue. Standing down is
    not refusing: a batch handed over as `pending` is queued without the
    picker, and the open dashboard is where it will appear.
    """
    where = state or STATE_DIR
    if instance.holder(where):
        return _stand_down(cfg, queue, "queued — watch it in the open firelink window"), False
    if not instance.acquire(where):
        return _stand_down(cfg, queue, "queued"), False
    try:
        app = PreviewApp(cfg, client, gids, pending, queue, pick_paths)
        app.run()
    finally:
        instance.release(where)
    if getattr(app, "watch", None) and not app.results and not app.cancelled and not getattr(app, "failed", ""):
        app.results = app._collect_results()
    icons = select(cfg).icons
    if getattr(app, "failed", ""):
        return [f"  {MARKS[icons]['fail']} {app.failed}"], True
    if app.cancelled:
        return [f"  {MARKS[icons]['fail']} cancelled — nothing queued"], True
    return summarise(app.results, icons=icons), False
