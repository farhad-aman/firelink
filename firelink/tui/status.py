from dataclasses import dataclass

from textual.widgets import Static

from ..format import cells, human_duration, human_speed, pad, rpad, sparkline
from ..theme import Theme, glyph, ramp_color


@dataclass(frozen=True)
class Stats:
    speed: int
    active: int
    waiting: int
    done: int
    elapsed: int
    paused: int = 0


def stats_from(
    global_stat: dict,
    elapsed: int,
    yt_jobs: list[dict] | tuple = (),
    items: list[dict] | tuple = (),
    drafts: int = 0,
) -> Stats:
    yt_active = [j for j in yt_jobs if j.get("status") in ("active", "burning")]
    yt_waiting = sum(1 for j in yt_jobs if j.get("status") in ("queued", "resolving"))
    yt_paused = sum(1 for j in yt_jobs if j.get("status") == "paused")
    yt_speed = sum(int(j.get("speed", 0) or 0) for j in yt_active)
    paused_aria2 = sum(1 for item in items if item.get("status") == "paused")
    waiting_aria2 = max(0, int(global_stat.get("numWaiting", 0) or 0) - paused_aria2)
    active = int(global_stat.get("numActive", 0) or 0) + len(yt_active)
    speed = 0 if active == 0 else (int(global_stat.get("downloadSpeed", 0) or 0) + yt_speed)
    return Stats(
        speed=speed,
        active=active,
        waiting=waiting_aria2 + yt_waiting + drafts,
        done=int(global_stat.get("numStopped", 0) or 0),
        elapsed=elapsed,
        paused=paused_aria2 + yt_paused,
    )


def _graph(history: list[int], theme: Theme, width: int) -> str:
    line = sparkline(history, width)
    if theme.mono:
        return line
    peak = max(history) if history else 0
    window = ([0] * width + list(history))[-width:]
    return "".join(
        f"[{ramp_color(theme, (value / peak) if peak else 0.0)}]{ch}[/]"
        for value, ch in zip(window, line)
    )


def _marks(stats: Stats, theme: Theme):
    queued_glyph = "◷" if theme.icons else "[..]"
    done_glyph = "✓" if theme.icons else "[ok]"
    queued_color = "#d7dae0" if stats.waiting else theme.dim
    return (
        (
            f"{glyph('⬇', theme.icons)} {stats.active} active",
            f"{glyph('⬇', theme.icons)} {stats.active}",
            theme.accent if stats.active else theme.dim,
            10,
        ),
        (
            f"{queued_glyph} {stats.waiting} queued",
            f"{queued_glyph} {stats.waiting}",
            queued_color,
            10,
        ),
        (
            f"{glyph('⏸', theme.icons)} {stats.paused} paused",
            f"{glyph('⏸', theme.icons)} {stats.paused}",
            theme.warn if stats.paused else theme.dim,
            10,
        ),
        (
            f"{done_glyph} {stats.done} done",
            f"{done_glyph} {stats.done}",
            theme.ok if stats.done else theme.dim,
            8,
        ),
    )


def _counters(stats: Stats, theme: Theme) -> tuple[str, int]:
    """Each counter keeps its own fixed cell so pausing, resuming, or a number
    ticking over never shifts anything beside it."""
    parts = []
    width = 0
    entries = _marks(stats, theme)
    for index, (full_text, _short_text, color, cell_w) in enumerate(entries):
        if index:
            width += 2
        text = pad(full_text, max(cell_w, cells(full_text)))
        width += cells(text)
        parts.append(text if theme.mono else f"[{color}]{text}[/]")
    return "  ".join(parts), width


def _short_counters(stats: Stats, theme: Theme) -> tuple[str, int]:
    """The same numbers without their words, for a bar with no room for prose."""
    parts = []
    width = 0
    entries = _marks(stats, theme)
    for index, (_full_text, short_text, color, _cell_w) in enumerate(entries):
        if index:
            width += 2
        width += cells(short_text)
        parts.append(short_text if theme.mono else f"[{color}]{short_text}[/]")
    return "  ".join(parts), width


def _sep(theme: Theme) -> str:
    return " | " if theme.mono else f" [{theme.dim}]│[/] "


def _tab_strip(tab: str, theme: Theme) -> tuple[str, int]:
    if tab not in ("active", "completed"):
        return "", 0
    sep = _sep(theme)
    if theme.mono:
        plain = "* Active  · Completed" if tab == "active" else "· Active  * Completed"
        return f"{plain}{sep}", cells(plain) + 3
    if tab == "active":
        plain = "● Active  ○ Completed"
        rendered = f"[bold {theme.accent}]● Active[/]  [{theme.dim}]○ Completed[/]"
    else:
        plain = "○ Active  ● Completed"
        rendered = f"[{theme.dim}]○ Active[/]  [bold {theme.accent}]● Completed[/]"
    return f"{rendered}{sep}", cells(plain) + 3


SPEED_CELL = 14
BADGE_MIN_CELL = 9
TAIL_CELL = 9


def render_status(
    stats: Stats,
    history: list[int],
    theme: Theme,
    width: int,
    sort_label: str = "",
    limit_label: str = "",
    tab: str = "",
) -> str:
    """Lay the bar out to a fixed budget so pausing, resuming, or switching
    tabs never shifts columns horizontally."""
    speed_icon = glyph("🚀", theme.icons) if stats.speed > 0 else glyph("⬇", theme.icons)
    speed_plain = f"{pad(speed_icon, 2)} {human_speed(stats.speed)}"
    tail_plain = f"{glyph('⏱', theme.icons)} {human_duration(stats.elapsed)}"
    if sort_label:
        raw_badge = f"{glyph('⇅', theme.icons)} {sort_label}"
        badge_plain = pad(raw_badge, max(BADGE_MIN_CELL, cells(raw_badge))) + "  "
    else:
        badge_plain = ""
    cap_plain = f"{limit_label}  " if limit_label else ""

    tab_seg, tab_w, counts, counts_w, mark_plain, cap_mark, end_plain, roomy = _fit(
        stats, theme, width, badge_plain, cap_plain, tail_plain, speed_plain, tab
    )

    speed_cell = min(SPEED_CELL, max(cells(speed_plain), width))
    tail_cell = TAIL_CELL if end_plain else 0
    sep_after_speed_w = 3 if counts_w else 0
    sep_after_counts_w = 3 if (counts_w and (mark_plain or cap_mark)) else 0
    fixed = (
        tab_w
        + speed_cell
        + sep_after_speed_w
        + counts_w
        + sep_after_counts_w
        + cells(cap_mark)
        + cells(mark_plain)
        + tail_cell
    )
    graph_width = max(0, min(40, width - fixed - 2)) if roomy else 0
    if graph_width < 8:
        graph_width = 0

    pre_graph = "  " if graph_width else ""
    show_bars = graph_width > 0 and stats.speed > 0 and any(history)
    graph = (
        (_graph(history, theme, graph_width) if show_bars else " " * graph_width)
        if graph_width
        else ""
    )
    sep_speed = _sep(theme) if counts_w else ""
    sep_counts = _sep(theme) if (counts_w and (mark_plain or cap_mark)) else ""
    used = fixed + graph_width + cells(pre_graph)
    flex = " " * max(0, width - used)

    speed_padded = pad(speed_plain, speed_cell)
    if theme.mono:
        plain_graph = (
            (sparkline(history, graph_width) if show_bars else " " * graph_width)
            if graph_width
            else ""
        )
        return (
            f"{tab_seg}{speed_padded}{pre_graph}{plain_graph}{sep_speed}"
            f"{counts}{sep_counts}{cap_mark}{mark_plain}{flex}{rpad(end_plain, tail_cell)}"
        )

    speed_style = f"bold {theme.accent}" if stats.speed > 0 else theme.dim
    cap_seg = f"[{theme.warn}]{cap_mark}[/]" if cap_mark else ""
    mark_seg = f"[{theme.accent}]{mark_plain}[/]" if mark_plain else ""
    tail_seg = f"[{theme.dim}]{rpad(end_plain, tail_cell)}[/]" if tail_cell else ""
    return (
        f"{tab_seg}[{speed_style}]{speed_padded}[/]{pre_graph}{graph}{sep_speed}"
        f"{counts}{sep_counts}{cap_seg}{mark_seg}{flex}{tail_seg}"
    )


def _fit(
    stats: Stats,
    theme: Theme,
    width: int,
    badge: str,
    cap: str,
    tail: str,
    speed: str,
    tab: str,
):
    """Keep the tab strip visible before dropping optional badges or counter words."""
    full, full_w = _counters(stats, theme)
    short, short_w = _short_counters(stats, theme)
    tab_full, tab_full_w = _tab_strip(tab, theme)
    room = width - min(SPEED_CELL, max(cells(speed), width))
    tiers = []
    if tab_full_w > 0:
        tiers.extend(
            (
                (True, full, full_w, True, True, True),
                (True, full, full_w, True, False, True),
                (True, full, full_w, False, True, True),
                (True, full, full_w, False, False, True),
                (True, short, short_w, True, True, True),
                (True, short, short_w, True, False, True),
                (True, short, short_w, False, False, True),
            )
        )
    tiers.extend(
        (
            (False, full, full_w, True, True, True),
            (False, full, full_w, True, False, True),
            (False, full, full_w, False, True, True),
            (False, full, full_w, False, False, True),
            (False, short, short_w, True, False, True),
            (False, short, short_w, False, False, True),
            (False, short, short_w, False, False, False),
            (False, "", 0, False, False, False),
        )
    )
    for keep_tab, counts, counts_w, keep_cap, keep_badge, keep_tail in tiers:
        tab_seg = tab_full if keep_tab else ""
        tab_w = tab_full_w if keep_tab else 0
        cap_mark = cap if keep_cap else ""
        mark = badge if keep_badge else ""
        end = tail if keep_tail else ""
        sep_speed_w = 3 if counts_w else 0
        sep_counts_w = 3 if (counts_w and (mark or cap_mark)) else 0
        cost = (
            tab_w
            + sep_speed_w
            + counts_w
            + sep_counts_w
            + cells(cap_mark)
            + cells(mark)
            + (TAIL_CELL if end else 0)
        )
        if cost <= room:
            return tab_seg, tab_w, counts, counts_w, mark, cap_mark, end, bool(counts_w)
    return "", 0, "", 0, "", "", "", False


class StatusBar(Static):
    def __init__(self, theme: Theme, **kwargs):
        super().__init__("", markup=True, **kwargs)
        self.theme_data = theme
        self.history: list[int] = []
        self.sort_label = ""
        self.limit_label = ""
        self.tab = "active"
        self.stats: Stats | None = None

    def update_stats(
        self,
        stats: Stats,
        sort_label: str = "",
        limit_label: str = "",
        tab: str | None = None,
    ) -> None:
        self.history = (self.history + [stats.speed])[-40:]
        self.stats = stats
        self.sort_label = sort_label
        self.limit_label = limit_label
        if tab is not None:
            self.tab = tab
        self._paint()

    def set_sort(self, sort_label: str) -> None:
        """The bar redraws twice a second; a keypress should not wait for it."""
        self.sort_label = sort_label
        if self.stats is not None:
            self._paint()

    def set_tab(self, tab: str) -> None:
        self.tab = tab
        if self.stats is not None:
            self._paint()

    def _paint(self) -> None:
        width = max(1, self.size.width - 4) if self.size.width > 4 else (self.size.width or 100)
        self.update(
            render_status(
                self.stats,
                self.history,
                self.theme_data,
                width,
                self.sort_label,
                self.limit_label,
                self.tab,
            )
        )
