from pathlib import Path

from textual.app import App
from textual.screen import ModalScreen
from textual.widgets import Static

from .. import instance, spotflow, theme
from ..config import STATE_DIR, Config
from ..theme import glyph, select
from .chrome import CSS as APP_CSS
from .chrome import css_variables
from .spotadd import SpotifyAdder
from .ytflow import watch


class SpotifySetupApp(App):
    """Asks what a Spotify link holds, then queues it, one link at a time."""

    CSS = APP_CSS + "\n#spot-status { height: auto; padding: 1 2; color: $firelink-text; }\n"
    BINDINGS = [("escape", "cancel", "cancel"), ("q", "cancel", "cancel")]

    def get_css_variables(self) -> dict[str, str]:
        chosen = getattr(self, "theme_data", None) or theme.THEMES[theme.DEFAULT]
        return {**super().get_css_variables(), **css_variables(chosen)}

    def check_action(self, action: str, parameters: tuple) -> bool:
        return not isinstance(self.screen, ModalScreen)

    def action_cancel(self) -> None:
        self.cancelled = True
        self.exit()

    def __init__(self, cfg: Config, urls: list[str], state: Path | None = None):
        super().__init__()
        self.cfg = cfg
        self.urls = list(urls)
        self.state = state or STATE_DIR
        self.theme_data = select(cfg)
        self.lines: list[str] = []
        self.notes: list[str] = []
        self.failed = ""
        self.cancelled = False
        self.reviewed = False
        self.queued: list[dict] = []
        self.skipped: list = []
        self.adder = SpotifyAdder(self, cfg, urls, state=self.state, progress=self._say)

    def compose(self):
        yield Static("  reading Spotify…", id="spot-status")

    def on_mount(self) -> None:
        self.refresh_css()
        self.adder.start(self._finished)

    def _say(self, done: int, total: int) -> None:
        found = self.query("#spot-status")
        if found:
            found.first(Static).update(f"  matched {done} of {total}…")

    def _finished(self, adder: SpotifyAdder) -> None:
        icons = self.theme_data.icons
        self.failed = adder.failed
        self.cancelled = adder.cancelled
        self.reviewed = adder.reviewed
        self.queued = adder.queued
        self.skipped = adder.skipped
        self.notes = [f"  {glyph('⚠', icons)}  {note}" for note in adder.notes]
        self.lines = self.notes + spotflow.skipped_lines(adder.skipped, icons)
        self.exit()


def run_spotify(cfg: Config, urls: list[str], state: Path | None = None):
    """Ask, match, queue. Same contract as ytflow.run_youtube.

    A full screen, so it may not open beside the dashboard — and unlike a
    plain download there is nothing queued yet, so this refuses rather than
    standing down.
    """
    where = state or STATE_DIR
    if instance.holder(where):
        return ["  firelink is already running — press a in that window to add it"], True
    if not instance.acquire(where):
        return ["  firelink is already running"], True
    try:
        app = SpotifySetupApp(cfg, urls, where)
        app.run()
        if app.failed:
            return [f"  {glyph('❌', select(cfg).icons)} {app.failed}"], True
        if app.cancelled:
            return [f"  {glyph('✖', select(cfg).icons)} cancelled — nothing queued"], True
        if not app.queued:
            return app.lines, False
        # Watched here rather than left to a summary line, for the reason the
        # YouTube flow already does it: a failure is seen in the shell that
        # started it instead of discovered later, or never.
        return app.lines + watch(cfg, app.queued, where), False
    finally:
        instance.release(where)
