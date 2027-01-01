import re
from dataclasses import dataclass, field
from pathlib import Path

from rich.markup import escape as rich_escape
from textual.widgets import Static

from .. import checksum, clock, routing, torrent
from ..config import Category, Config
from ..format import (
    SPINNER,
    cells,
    ellipsize,
    fit,
    human_bytes,
    human_duration,
    human_speed,
    pad,
    progress_bar,
    rpad,
    sparkline,
)
from ..routing import OTHER, resolve, torrent_destination
from ..theme import Theme, glyph, icon_for, ramp_color

_MARKUP = re.compile(r"\[[^]]*\]")


def escape(text: str) -> str:
    return rich_escape(text)


@dataclass
class Row:
    gid: str
    name: str
    status: str
    total: int
    done: int
    speed: int
    eta: int
    category: Category
    path: Path
    conns: int
    error: str
    url: str = ""
    proxied: bool = False
    started: int = 0
    history: list[int] = field(default_factory=list)
    note: str = ""

    @property
    def pct(self) -> float:
        return (self.done * 100.0 / self.total) if self.total else 0.0


FETCHING = "fetching torrent details…"


def row_from_status(item: dict, cfg: Config, proxied: bool = False, started: int = 0) -> Row:
    files = item.get("files") or [{}]
    first = files[0]
    path = Path(first.get("path", "") or "")
    uris = first.get("uris") or []
    url = uris[0].get("uri", "") if uris else ""
    name = path.name
    if torrent.is_torrent_status(item):
        # A multi-file torrent is a folder of parts, so the first file names a
        # fragment of the thing rather than the thing.
        path = torrent.target(item, Path(item.get("dir", "") or ""))
        name = torrent.name_of(item) or path.name
        if torrent.is_metadata(item):
            # A magnet is a hash until the swarm hands over the torrent.
            name = FETCHING
    total = int(item.get("totalLength", 0) or 0)
    done = int(item.get("completedLength", 0) or 0)
    speed = int(item.get("downloadSpeed", 0) or 0)
    category = (
        torrent_destination(cfg).category
        if torrent.is_torrent_status(item)
        else resolve(url, name, cfg).category
        if name or url
        else OTHER
    )
    eta = (total - done) // speed if speed > 0 and total > done else -1
    return Row(
        gid=item.get("gid", ""),
        name=name,
        status=item.get("status", ""),
        total=total,
        done=done,
        speed=speed,
        eta=eta,
        category=category,
        path=path,
        conns=int(item.get("connections", 0) or 0),
        error=checksum.explain(item),
        url=url,
        proxied=proxied,
        started=started,
    )


YT_PREFIX = "yt-"
DRAFT_PREFIX = "draft-"
YT_STATUS = {
    "resolving": "resolving",
    "queued": "waiting",
    "active": "active",
    "burning": "active",
}


def is_youtube_row(row: Row) -> bool:
    """yt-dlp jobs share the table with aria2 downloads but none of its RPC."""
    return row.gid.startswith(YT_PREFIX)


def is_draft_row(row: Row) -> bool:
    return row.gid.startswith(DRAFT_PREFIX)


def row_from_job(job: dict, cfg: Config) -> Row:
    """A yt-dlp download rendered with the same shape as an aria2 one."""
    landed = Path(job.get("file") or "")
    name = landed.name or job.get("title") or job.get("url", "")
    if not landed.name and job.get("title"):
        name = f"{job['title']}.{job.get('choices', {}).get('container', 'mp4')}"
    done = int(job.get("done", 0) or 0)
    total = int(job.get("total", 0) or 0)
    speed = int(job.get("speed", 0) or 0)
    # By extension, not by "yt-dlp fetched it": an audio-only job writes an
    # m4a to the music folder and reading every job as video badged it wrong.
    container = (job.get("choices") or {}).get("container") or "mp4"
    named = landed.name or job.get("outname") or f"download.{container}"
    category = routing.resolve("", named, cfg).category
    return Row(
        gid=job.get("id", ""),
        name=name,
        status=YT_STATUS.get(job.get("status", ""), job.get("status", "")),
        total=total,
        done=done,
        speed=speed,
        eta=(total - done) // speed if speed > 0 and total > done else -1,
        category=category,
        path=landed if landed.name else Path(job.get("dir", "")),
        conns=0,
        error=job.get("error", "") or "",
        url=job.get("url", ""),
        proxied=bool(job.get("proxy")),
        started=int(job.get("started", 0) or 0),
    )


ICON_CELL = 2
NAME_CELL = 44
SIZE_CELL = 20
FOLDER_CELL = 8
STATE_CELL = 15
SPARK_CELL = 8
ETA_CELL = 11
ADDED_CELL = clock.CELL
MAX_ROW_WIDTH = 140


def columns_for_width(width: int) -> set[str]:
    columns = set()
    if width >= 96:
        columns.add("added")
    if width >= 80:
        columns.add("folder")
    if width >= 66:
        columns.add("eta")
    if width >= 56:
        columns.add("spark")
    return columns


def bar_width_for(width: int) -> int:
    return max(4, min(30, (width - 42) // 2 + 8))


def _paint(text: str, color: str, theme: Theme) -> str:
    return text if theme.mono else f"[{color}]{text}[/]"


def _cell(painted: str, width: int) -> str:
    """Pad a already-marked-up string to a column, measuring only what is drawn."""
    return painted + " " * max(width - cells(_MARKUP.sub("", painted)), 0)


def _gradient_bar(row: Row, theme: Theme, width: int) -> str:
    plain = progress_bar(row.pct, width)
    if theme.mono:
        return plain
    out = []
    for i, ch in enumerate(plain):
        if ch == "─":
            out.append(f"[{theme.dim}]{ch}[/]")
        elif row.status == "error":
            out.append(f"[{theme.danger}]{ch}[/]")
        else:
            out.append(f"[{ramp_color(theme, i / max(width - 1, 1))}]{ch}[/]")
    return "".join(out)


def _state_cell(row: Row, theme: Theme, frame: int, max_width: int = 0) -> str:
    if row.status == "error":
        mark = "✕" if theme.icons else "[fail]"
        full_suffix = " — press r to retry"
        detail = row.error or "failed"
        if max_width > 0:
            suffix = full_suffix if max_width >= cells(full_suffix) + cells(mark) + 6 else " (r)"
            budget = max(4, max_width - cells(suffix) - cells(mark) - 1)
            detail = fit(detail, budget).rstrip()
        else:
            suffix = full_suffix
        return _paint(
            f"{mark} {escape(detail)}{suffix}", theme.danger, theme
        )
    if row.status == "paused":
        return _paint(f'{glyph("⏸", theme.icons)}  paused', theme.warn, theme)
    if row.status == "resolving":
        label = row.note or "resolving…"
        return _paint(f"{SPINNER[frame % len(SPINNER)]}  {escape(label)}", theme.accent, theme)
    if row.status in ("waiting", "queued"):
        return _paint(f"{SPINNER[frame % len(SPINNER)]}  queued", theme.dim, theme)
    if row.status == "complete":
        done_mark = "✓" if theme.icons else "[ok]"
        return _paint(f"{done_mark} done", theme.ok, theme)
    return _paint(f'{glyph("🚀", theme.icons)} {human_speed(row.speed)}', theme.accent, theme)


def render_row(
    row: Row,
    theme: Theme,
    width: int,
    selected: bool,
    frame: int,
    expanded: bool = False,
    marked: bool = False,
) -> list[str]:
    row_w = min(width, MAX_ROW_WIDTH)
    columns = columns_for_width(row_w)
    if selected:
        marker = _paint("▌", row.category.hue, theme)
    elif marked:
        marker = _paint("*" if theme.mono else "●", theme.accent, theme)
    else:
        marker = " "
    icon = pad(icon_for(row.category, theme), ICON_CELL)
    sizes = (
        f"{human_bytes(row.done)} / {human_bytes(row.total)}" if row.total else human_bytes(row.done)
    )
    name = row.name or "(resolving…)"
    if marked and selected:
        name = f"{'*' if theme.mono else '●'} {name}"
    if row.proxied:
        name = f'{name} {glyph("🌐", theme.icons)}'

    show_folder = "folder" in columns
    folder_text = rpad(row.category.name.upper(), FOLDER_CELL) if show_folder else ""
    folder_w = (2 + cells(folder_text)) if show_folder else 0
    sizes_w = max(cells(sizes), SIZE_CELL)
    right_w = sizes_w + folder_w
    name_width = max(16, row_w - 5 - right_w - 2)
    label = escape(pad(ellipsize(name, name_width), name_width))
    label_styled = label if (theme.mono or not selected) else f"[bold]{label}[/]"
    sizes_styled = _paint(rpad(sizes, sizes_w), theme.dim, theme)
    folder_part = f"  {_paint(folder_text, row.category.hue, theme)}" if show_folder else ""
    head = f"{marker} {icon} {label_styled}  {sizes_styled}{folder_part}"

    bar_w = bar_width_for(row_w)
    is_active = row.status == "active"
    show_spark = "spark" in columns and is_active and any(row.history)
    show_eta = "eta" in columns and is_active
    show_added = "added" in columns
    added_plain = clock.stamp(row.started) if show_added else ""
    added_w = cells(added_plain) if show_added else 0

    pct_text = f"{row.pct:>4.0f}%"
    if row.status == "error":
        pct_styled = _paint(pct_text, theme.danger, theme)
    elif row.status == "paused":
        pct_styled = _paint(pct_text, theme.warn, theme)
    elif row.pct >= 100.0 or row.status == "complete":
        pct_styled = _paint(pct_text, theme.ok, theme)
    else:
        pct_styled = pct_text

    trailing = (
        (SPARK_CELL + 2 if show_spark else 0)
        + (ETA_CELL + 2 if show_eta else 0)
        + (added_w + 2 if show_added else 0)
    )
    prefix_w = 5 + bar_w + 2 + 5 + 2
    state_budget = max(STATE_CELL, row_w - prefix_w - trailing) if row.status == "error" else 0
    parts = [
        f"{marker}    {_gradient_bar(row, theme, bar_w)}",
        pct_styled,
        _cell(_state_cell(row, theme, frame, state_budget), STATE_CELL),
    ]
    if show_spark:
        parts.append(_cell(_paint(sparkline(row.history, 8), theme.dim, theme), SPARK_CELL))
    if show_eta:
        eta = _paint(f'{glyph("⏱", theme.icons)} {human_duration(row.eta)}', theme.dim, theme)
        parts.append(_cell(eta, ETA_CELL))
    left_body = "  ".join(parts)
    if show_added:
        left_w = cells(_MARKUP.sub("", left_body))
        flex = " " * max(2, row_w - left_w - added_w)
        body = f"{left_body}{flex}{_paint(added_plain, theme.dim, theme)}"
    else:
        body = left_body

    lines = [head, body]
    if selected and expanded:
        extra = f" · {escape(row.gid)}" if row.gid else ""
        if row.error:
            extra += f" · {escape(fit(row.error, 48).rstrip())}"
        elif row.url:
            extra += f" · {escape(fit(row.url, 48).rstrip())}"
        detail = (
            f'{glyph("📂", theme.icons)} {escape(str(row.path))} · '
            f"{row.conns} conns · added {clock.stamp(row.started)}{extra}"
        )
        lines.append(f"{marker}    {_paint(detail, theme.dim, theme)}")
    return lines


ROW_LINES = 3

# Above this many rows the spinner and comet tail stop animating between data
# refreshes: re-rendering hundreds of rows ten times a second kept a core busy.
ANIMATED_ROWS = 60


class DownloadTable(Static):
    def __init__(self, theme: Theme, **kwargs):
        super().__init__("", markup=True, **kwargs)
        self.theme_data = theme
        self.rows: list[Row] = []
        self.cursor = 0
        self.frame = 0
        self.expanded = False
        self.text = ""
        self.placeholder = ""
        self.selected_gids: set[str] = set()

    @property
    def selected_gid(self) -> str | None:
        if not self.rows:
            return None
        return self.rows[min(self.cursor, len(self.rows) - 1)].gid

    def move(self, delta: int) -> None:
        if not self.rows:
            return
        self.cursor = max(0, min(len(self.rows) - 1, self.cursor + delta))
        self.refresh_view()

    def move_to(self, index: int) -> None:
        if not self.rows:
            return
        self.cursor = max(0, min(len(self.rows) - 1, index))
        self.refresh_view()

    def toggle_mark(self, gid: str | None = None) -> None:
        target = self.selected_gid if gid is None else gid
        if not target:
            return
        if target in self.selected_gids:
            self.selected_gids.discard(target)
        else:
            self.selected_gids.add(target)
        self.refresh_view()

    def clear_marks(self) -> None:
        if not self.selected_gids:
            return
        self.selected_gids.clear()
        self.refresh_view()

    def cursor_span(self) -> tuple[int, int]:
        """Which lines of the rendered block the selected row occupies, so the
        scroller can be told where to look."""
        start = 0
        for index, row in enumerate(self.rows):
            height = ROW_LINES + (1 if index == self.cursor and self.expanded else 0)
            if index == self.cursor:
                return start, height
            start += height
        return 0, 0

    def set_rows(self, rows: list[Row]) -> None:
        previous = {r.gid: r.history for r in self.rows}
        for row in rows:
            row.history = (previous.get(row.gid, []) + [row.speed])[-8:]
        anchor = self.selected_gid
        self.rows = rows
        self.selected_gids &= {r.gid for r in rows}
        self.cursor = self._locate(anchor)
        self.refresh_view()

    def _locate(self, gid: str | None) -> int:
        """Where the selected download sits now the list has been rebuilt.

        The cursor is an index but the rows move under it: J and K reorder the
        queue, sorting rearranges it, and a finished download leaves. Holding
        the index would leave the selection on whatever slid into the slot,
        which is why pressing K twice used to swap one pair back and forth
        instead of walking a download to the top.
        """
        for index, row in enumerate(self.rows):
            if row.gid == gid:
                return index
        return min(self.cursor, max(len(self.rows) - 1, 0))

    def animate(self) -> None:
        if not self.display or not self.rows or len(self.rows) > ANIMATED_ROWS:
            return
        if not any(
            getattr(row, "status", "waiting") in ("waiting", "queued", "resolving")
            for row in self.rows
        ):
            return
        self.refresh_view()

    def _render_width(self) -> int:
        if self.size.width:
            return self.size.width
        parent = getattr(self, "parent", None)
        if parent is not None and parent.content_size.width:
            return parent.content_size.width
        if self.is_attached and self.app.size.width > 4:
            return self.app.size.width - 4
        return 100

    def refresh_view(self) -> None:
        self.frame += 1
        width = self._render_width()
        lines: list[str] = []
        for index, row in enumerate(self.rows):
            selected = index == self.cursor
            lines.extend(
                render_row(
                    row,
                    self.theme_data,
                    width,
                    selected,
                    self.frame,
                    selected and self.expanded,
                    marked=row.gid in self.selected_gids,
                )
            )
            lines.append("")
        self.text = "\n".join(lines) if self.rows else self.placeholder
        self.update(self.text)

    def render_lines_count(self) -> list[str]:
        return self.text.splitlines()
