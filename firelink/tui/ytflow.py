from pathlib import Path

from textual.app import App
from textual.containers import VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import Static

from .. import instance, ytjob, ytqueue
from ..config import STATE_DIR, Config
from ..format import human_bytes
from ..theme import glyph, select
from .chrome import CSS as APP_CSS
from .chrome import css_variables
from .table import DownloadTable, row_from_job
from .ytadd import YouTubeAdder, label_for

JOB_DIR = "yt"


def jobs_dir(state: Path | None = None) -> Path:
    return (state or STATE_DIR) / JOB_DIR


def spawn(job: dict, state: Path | None = None, cap: int = 0) -> bool:
    """Start this job, or leave it queued behind the ones already running.

    Returns whether it started. A cap of 0 means start it regardless, which is
    what a retry or a resume wants: you asked for that one, now.
    """
    return ytqueue.start(job, state=state, cap=cap)


def resume(job: dict, state: Path | None = None) -> None:
    """Pick a paused job back up. Fragments live in the scratch directory, which
    a pause leaves alone, so yt-dlp continues rather than starting over."""
    job.update(status="queued", speed=0, error="")
    spawn(job, state)


class YouTubeSetupApp(App):
    """Asks what to download, then where to put it, one video at a time."""

    CSS = APP_CSS + "\n#yt-status { height: auto; padding: 1 2; color: $firelink-text; }\n"
    BINDINGS = [("escape", "cancel", "cancel"), ("q", "cancel", "cancel")]

    def get_css_variables(self) -> dict[str, str]:
        from .. import theme

        chosen = getattr(self, "theme_data", None) or theme.THEMES[theme.DEFAULT]
        return {**super().get_css_variables(), **css_variables(chosen)}

    def check_action(self, action: str, parameters: tuple) -> bool:
        return not isinstance(self.screen, ModalScreen)

    def action_cancel(self) -> None:
        self.cancelled = True
        self.exit()

    def __init__(self, cfg: Config, urls: list[str], proxy: bool = False):
        super().__init__()
        self.cfg = cfg
        self.urls = urls
        self.proxy = proxy
        self.theme_data = select(cfg)
        self.queued: list[dict] = []
        self.skipped: list[dict] = []
        self.cancelled = False
        self.failed = ""
        self.adder = YouTubeAdder(self, cfg, urls, proxy, spawn=spawn, progress=self._say)

    def compose(self):
        yield Static("  fetching media info…  (esc to cancel)", id="yt-status", markup=False)

    def on_mount(self) -> None:
        self.refresh_css()
        self.adder.start(self._finished)

    def _say(self, message: str) -> None:
        found = self.query("#yt-status")
        if found:
            found.first(Static).update(f"  {message}  (esc to cancel)" if message else "")

    def _finished(self, adder: YouTubeAdder) -> None:
        self.queued = adder.queued
        self.skipped = adder.skipped
        self.cancelled = adder.cancelled
        self.failed = adder.failed
        self.exit()


CHECKING = "  probing media info…"
SETTLED = ("complete", "error", "cancelled")
WATCH_HINT = "^C detach — the download keeps going    d delete in `firelink`"


class YouTubeWatchApp(App):
    """Live view of the jobs just queued, scoped to them alone.

    Exists so a failure is seen in the shell that started it rather than
    discovered later, or never.
    """

    CSS = """
    Screen { layout: vertical; }
    #yt-watch-body { height: 1fr; padding: 0 1; }
    #yt-watch-hint { dock: bottom; height: 1; padding: 0 1; color: $firelink-dim; }
    """

    BINDINGS = [("q", "quit", "quit")]
    QUEUE_SWEEP = 5.0

    def __init__(self, cfg: Config, ids: list[str], state: Path | None = None):
        super().__init__()
        self.cfg = cfg
        self.ids = set(ids)
        self.jobs = jobs_dir(state)
        self.theme_data = select(cfg)
        self.table = DownloadTable(self.theme_data, id="yt-watch")
        self.finished: list[dict] = []
        self._seen_any = False

    def get_css_variables(self) -> dict[str, str]:
        from .. import theme

        chosen = getattr(self, "theme_data", None) or theme.THEMES[theme.DEFAULT]
        return {**super().get_css_variables(), **css_variables(chosen)}

    def compose(self):
        with VerticalScroll(id="yt-watch-body", can_focus=False):
            yield self.table
        yield Static(WATCH_HINT, id="yt-watch-hint")

    def on_mount(self) -> None:
        self.refresh_css()
        self.set_interval(0.5, self.poll)
        self.set_interval(0.1, self.table.animate)
        self.set_interval(self.QUEUE_SWEEP, self._schedule_fill)
        self.call_after_refresh(self.poll)

    def _schedule_fill(self) -> None:
        self.run_worker(self._fill_queue, thread=True, exclusive=True, group="fill")

    def _fill_queue(self) -> None:
        try:
            ytqueue.fill(self.jobs.parent, self.cfg.general.max_concurrent)
        except OSError:
            pass

    def poll(self) -> None:
        held = set(ytqueue.claims(self.jobs))
        mine = []
        for job_id in sorted(self.ids):
            try:
                job = ytjob.read(self.jobs / f"{job_id}.json")
            except (OSError, ValueError):
                continue
            mine.append(ytjob.reap(self.jobs, job, held))
        if mine:
            self._seen_any = True
        self.table.set_rows([row_from_job(job, self.cfg) for job in mine])
        if (mine and all(job.get("status") in SETTLED for job in mine)) or (
            self._seen_any and not mine
        ):
            self.finished = mine
            self.exit()


def watch(cfg: Config, jobs: list[dict], state: Path | None = None) -> list[str]:
    app = YouTubeWatchApp(cfg, [job["id"] for job in jobs], state)
    app.run()
    return summarise(app.finished or jobs, select(cfg).icons)


def summarise(jobs: list[dict], icons: bool = True) -> list[str]:
    lines = []
    for job in jobs:
        name = Path(job.get("file") or "").name or job.get("url", "")
        if job.get("status") == "complete":
            mark = glyph("✅", icons)
            lines.append(f"  {mark} {name}   {human_bytes(int(job.get('done', 0) or 0))}")
        elif job.get("status") == "error":
            lines.append(f"  {glyph('❌', icons)} {name}   {job.get('error', 'failed')}")
        else:
            lines.append(f"  {glyph('⏳', icons)} {name}   still downloading — `firelink` to watch")
    return lines


_label = label_for


def run_youtube(
    cfg: Config, urls: list[str], proxy: bool = False, state: Path | None = None
) -> tuple[list[str], bool]:
    """Ask what to download, then watch it.

    Both are full screens, so neither may open beside the dashboard. Unlike a
    direct download there is nothing queued yet — the quality question has not
    been answered — so this refuses rather than standing down, and points at
    the window that can do the same job.
    """
    where = state or STATE_DIR
    if instance.holder(where):
        return ["  firelink is already running — press a in that window to add it"], True
    if not instance.acquire(where):
        return ["  firelink is already running"], True
    try:
        return _run_youtube(cfg, urls, proxy, where)
    finally:
        instance.release(where)


def _run_youtube(
    cfg: Config, urls: list[str], proxy: bool, state: Path | None = None
) -> tuple[list[str], bool]:
    app = YouTubeSetupApp(cfg, urls, proxy)
    app.run()
    if app.failed:
        return [f"  {glyph('❌', select(cfg).icons)} {app.failed}"], True
    if app.cancelled:
        return [f"  {glyph('✖', select(cfg).icons)} cancelled — nothing queued"], True
    mark = glyph("⏭", select(cfg).icons)
    skipped = [
        f"  {mark}  skipped  {Path(j['url']).name or j['url']}  — already there"
        for j in app.skipped
    ]
    if not app.queued:
        return skipped, False
    return skipped + watch(cfg, app.queued, state), False
