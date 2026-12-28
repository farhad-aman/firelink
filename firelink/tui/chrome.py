"""The dashboard's furniture: its stylesheet, its key legend and its splash.

Kept apart from the app because none of it touches application state — it
turns a theme and a width into text, which is also what makes it testable
without starting a screen.
"""

from ..format import cells
from ..theme import glyph

EMPTY_KEYS = (("a", "add a download"), ("s", "settings"), ("q", "quit"))


def splash(theme_data) -> str:
    mark = glyph("⬇", theme_data.icons)
    lines = [
        "",
        f"  [{theme_data.accent}]{mark}  firelink[/]  [{theme_data.dim}]· download manager[/]",
        "",
        f"  [{theme_data.dim}]Nothing downloading yet.[/]",
        "",
    ]
    lines += [
        f"  [{theme_data.accent}]{key}[/]  [{theme_data.dim}]{label}[/]"
        for key, label in EMPTY_KEYS
    ]
    return "\n".join(lines)


def hint_pairs_for(pairs, width: int):
    """Drop from the right until it fits. The order the keys are declared in is
    the order worth keeping, so a narrow terminal loses `quit` before `add`."""
    kept = list(pairs)
    while kept and cells("   ".join(f"{k} {v}" for k, v in kept)) > width:
        kept.pop()
    return kept


def render_hint(pairs, theme_data, width: int = 200) -> str:
    """Keys carry the accent, labels stay quiet — the bar is a legend, not a
    sentence, and every pair keeps the same gap."""
    kept = hint_pairs_for(pairs, width)
    if theme_data.mono:
        return "   ".join(f"{key} {label}" for key, label in kept)
    return "   ".join(
        f"[{theme_data.accent}]{key}[/] [{theme_data.dim}]{label}[/]" for key, label in kept
    )


def css_variables(chosen) -> dict[str, str]:
    return {
        "firelink-accent": chosen.accent,
        "firelink-danger": chosen.danger,
        "firelink-ok": chosen.ok,
        "firelink-warn": chosen.warn,
        "firelink-dim": chosen.dim,
        "firelink-text": "#d7dae0" if not chosen.mono else "#ffffff",
        "firelink-surface": "#15171c" if not chosen.mono else "#000000",
        "firelink-quiet": "#232833" if not chosen.mono else "#222222",
        "firelink-veil": "rgba(8,10,14,0.65)",
    }


CSS = """
Screen { layout: vertical; }
StatusBar {
    height: 3;
    dock: top;
    padding: 1 2 0 2;
    background: $firelink-surface;
    border-bottom: hkey $firelink-quiet;
    color: $firelink-text;
}
#body { height: 1fr; padding: 1 2 0 2; }
/* One docked block, so a note appearing pushes the legend up rather than off
   the bottom of the screen. */
#footer {
    dock: bottom;
    height: auto;
    background: $firelink-surface;
    border-top: solid $firelink-quiet;
}
#hint { height: 1; padding: 0 2; color: $firelink-dim; }
#search-note { height: 1; padding: 0 2; }
#search-input { dock: bottom; height: 3; margin: 0 2; }

Toast {
    background: $firelink-surface;
    color: $firelink-text;
    border: round $firelink-accent;
    padding: 0 2;
}
Toast.-warning { border: round $firelink-warn; }
Toast.-error { border: round $firelink-danger; }

AddUrlModal, SpeedLimitModal, ConfirmModal, DeleteModal, PickerScreen, DuplicateModal,
SettingsMenuScreen, FormScreen, ProxyScreen, HeadersScreen, ScheduleScreen, CategoriesScreen,
DomainsScreen, PlaylistScreen, MatchScreen, YouTubeOptionsScreen, HelpModal, DetailModal {
    align: center middle;
    background: $firelink-veil;
}

#add-box, #limit-box, #confirm-box, #delete-box, #picker-box, #duplicate-box,
#settings-box, #playlist-box, #match-box, #yt-box, #help-box, #detail-box {
    width: 72;
    height: auto;
    max-height: 80%;
    padding: 1 2;
    border: round $firelink-accent;
    background: $firelink-surface;
}

#add-box Label, #limit-box Label, #confirm-box Label, #delete-box Label,
#duplicate-head, #picker-head, #settings-head, #playlist-head, #match-head, #yt-head,
#help-head, #detail-head {
    text-style: bold; color: $firelink-accent;
}

#add-hint, #limit-hint, #delete-hint, #duplicate-hint, #confirm-hint, #match-hint, #yt-hint,
#help-hint, #detail-hint {
    height: 1; padding-top: 1; text-style: dim;
}

#duplicate-detail, #picker-list, #picker-error, #settings-list, #settings-error,
#playlist-detail, #match-list, #yt-list, #yt-probe, #help-body, #detail-body {
    height: auto;
    color: $firelink-text;
}

#help-scroll, #detail-scroll, #match-scroll {
    height: auto;
    max-height: 24;
}

Button {
    width: 100%;
    height: 1;
    margin-top: 1;
    border: none;
    background: $firelink-quiet;
    color: $firelink-text;
    text-style: none;
}
Button:hover { background: $firelink-accent; color: $firelink-surface; }
Button:focus { background: $firelink-accent; color: $firelink-surface; text-style: bold; }
Button.-error, Button#disk, Button#overwrite {
    background: $firelink-quiet;
    color: $firelink-danger;
}
Button.-error:focus, Button#disk:focus, Button#overwrite:focus {
    background: $firelink-danger;
    color: $firelink-surface;
}

Input, TextArea {
    border: round $firelink-quiet;
    background: $firelink-surface;
    color: $firelink-text;
}
Input:focus, TextArea:focus { border: round $firelink-accent; }

#urls { height: 6; }
#settings-input { margin-top: 1; }
"""

HINT_KEYS = (
    ("a", "add"),
    ("space", "pause"),
    ("d", "delete"),
    ("tab", "done"),
    ("/", "search"),
    ("s", "settings"),
    ("?", "help"),
    ("o", "open"),
    ("f", "finder"),
    ("J K", "move"),
    ("l", "limit"),
    ("y", "copy"),
    ("S R", "sort"),
    ("q", "quit"),
)
DONE_KEYS = (
    ("enter", "details"),
    ("o", "open"),
    ("f", "finder"),
    ("r", "again"),
    ("d", "delete"),
    ("tab", "active"),
    ("/", "search"),
    ("?", "help"),
    ("y", "copy"),
    ("S R", "sort"),
    ("q", "quit"),
)
HINT = "  ".join(f"{k} {v}" for k, v in HINT_KEYS)
HINT_DONE = "  ".join(f"{k} {v}" for k, v in DONE_KEYS)
