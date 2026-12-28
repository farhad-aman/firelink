import time
from pathlib import Path

from textual.widgets import Static

from .. import clock, config, routing
from ..format import (
    cells,
    ellipsize,
    human_bytes,
    human_duration,
    human_speed,
    pad,
    rpad,
)
from ..theme import Theme, glyph, icon_for
from .table import _MARKUP, FOLDER_CELL, ICON_CELL, MAX_ROW_WIDTH, SIZE_CELL, escape

MAX_ROWS = 200
_DEFAULT_CATEGORIES = config.defaults().categories


def record_path(record: dict) -> Path | None:
    raw = record.get("path") or ""
    return Path(raw) if raw else None


def _category_for(
    record: dict, categories: dict[str, config.Category] | None = None
) -> config.Category:
    table = categories if categories is not None else _DEFAULT_CATEGORIES
    name = (record.get("category") or "").strip().lower()
    if name in table:
        return table[name]
    raw_name = record.get("name") or ""
    if raw_name:
        return routing.resolve(record.get("url") or "", raw_name, config.defaults()).category
    return routing.OTHER


def _paint(text: str, color: str, theme: Theme) -> str:
    return text if theme.mono else f"[{color}]{text}[/]"


def render_entry(
    record: dict,
    theme: Theme,
    selected: bool,
    now: int,
    exists: bool | None = None,
    width: int = 100,
    categories: dict[str, config.Category] | None = None,
) -> str:
    row_w = min(width, MAX_ROW_WIDTH)
    ok = record.get("status") == "ok"
    cat = _category_for(record, categories)

    if selected:
        marker = _paint("▌", cat.hue, theme)
    else:
        marker = " "
    icon = pad(icon_for(cat, theme), ICON_CELL)

    raw_name = record.get("name", "") or "(unnamed)"
    if record.get("proxy"):
        raw_name = f'{raw_name} {glyph("🌐", theme.icons)}'

    size = human_bytes(int(record.get("bytes", 0) or 0))
    show_folder = row_w >= 80
    folder_text = rpad(cat.name.upper(), FOLDER_CELL) if show_folder else ""
    folder_w = (2 + cells(folder_text)) if show_folder else 0
    sizes_w = max(cells(size), SIZE_CELL if row_w >= 80 else 10)
    right_w = sizes_w + folder_w
    name_width = max(16, row_w - 5 - right_w - 2)
    label = escape(pad(ellipsize(raw_name, name_width), name_width))
    label_styled = (
        label
        if theme.mono
        else (f"[bold]{label}[/]" if selected else f"[{theme.dim}]{label}[/]")
    )
    sizes_styled = _paint(rpad(size, sizes_w), theme.dim, theme)
    folder_part = f"  {_paint(folder_text, cat.hue, theme)}" if show_folder else ""
    head = f"{marker} {icon} {label_styled}  {sizes_styled}{folder_part}"

    mark = ("✓" if ok else "✕") if theme.icons else ("[ok]" if ok else "[fail]")
    state_label = "done" if ok else "failed"
    state_color = theme.ok if ok else theme.danger
    state_text = _paint(f"{mark} {state_label}", state_color, theme)

    meta_parts = [state_text]
    seconds = int(record.get("seconds", 0) or 0)
    if ok and seconds > 0:
        took = f"{glyph('⏱', theme.icons)} {human_duration(seconds)}"
        if row_w >= 80:
            avg = int(record.get("avg_bps", 0) or 0) or (
                int(record.get("bytes", 0) or 0) // seconds
            )
            if avg > 0:
                took = f"{took}  avg {human_speed(avg)}"
        meta_parts.append(_paint(took, theme.dim, theme))

    present = _exists(record) if exists is None else exists
    if not present:
        meta_parts.append(_paint("(file gone)", theme.warn, theme))

    left_body = f"{marker}    " + "  ".join(meta_parts)
    when = clock.stamp(record.get("ts"), now)
    when_w = cells(when)
    left_w = cells(_MARKUP.sub("", left_body))
    if row_w >= left_w + 2 + when_w:
        flex = " " * (row_w - left_w - when_w)
        body = f"{left_body}{flex}{_paint(when, theme.dim, theme)}"
    elif when_w and row_w >= 5 + when_w:
        body = f"{left_body}  {_paint(when, theme.dim, theme)}"
    else:
        body = left_body
    return f"{head}\n{body}"


def _exists(record: dict) -> bool:
    path = record_path(record)
    return bool(path and path.exists())


class CompletedTable(Static):
    def __init__(self, theme: Theme, cfg: config.Config | None = None, **kwargs):
        super().__init__("", markup=True, **kwargs)
        self.theme_data = theme
        self.cfg = cfg
        self.rows: list[dict] = []
        self.cursor = 0
        self.search_query = ""
        self._existing: dict[tuple, bool] = {}
        self._cache: tuple[tuple[Path, int, int], list[dict]] | None = None

    @property
    def selected(self) -> dict | None:
        if not self.rows:
            return None
        return self.rows[min(self.cursor, len(self.rows) - 1)]

    def _read_recent(self, log: Path, limit: int = MAX_ROWS * 10) -> tuple[list[dict], bool]:
        from .. import history

        try:
            st = log.stat()
        except OSError:
            self._cache = None
            self._existing.clear()
            return [], False
        sig = (log, st.st_mtime_ns, st.st_size)
        if self._cache is not None and self._cache[0] == sig:
            return self._cache[1], True
        records = history.find(log, "", limit)[::-1]
        self._cache = (sig, records)
        self._existing.clear()
        return records, False

    def load(self, log: Path, query: str = "", order=None) -> None:
        from .. import history, search, sort

        self.search_query = query
        anchor = self.selected
        cached, _hit = self._read_recent(log)
        if search.active(query):
            matched = [r for r in cached if search.matches(r.get("name") or "", query)]
            if len(matched) < MAX_ROWS and len(cached) >= MAX_ROWS * 10:
                newest_first = history.find(log, query, MAX_ROWS)[::-1]
            else:
                newest_first = matched[:MAX_ROWS]
        else:
            newest_first = cached[:MAX_ROWS]
        self.rows = sort.apply_records(newest_first, order or sort.DONE_DEFAULT)
        for record in self.rows:
            k = history.key(record)
            if k not in self._existing:
                self._existing[k] = _exists(record)
        self.cursor = self._locate(anchor)
        self.refresh_view()

    def _locate(self, record: dict | None) -> int:
        """Where the selected download sits now the list has been rebuilt.

        Rows arrive newest-first, so every download that finishes pushes the
        rest down one. Holding the index would slide the selection onto a
        different file — on the tab that offers delete and re-download.
        """
        if record is not None:
            from .. import history

            wanted = history.key(record)
            for index, row in enumerate(self.rows):
                if history.key(row) == wanted:
                    return index
        return min(self.cursor, max(len(self.rows) - 1, 0))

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

    def cursor_span(self) -> tuple[int, int]:
        return (self.cursor * 3, 3) if self.rows else (0, 0)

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
        if not self.rows:
            from .searchbar import empty_note

            self.update(
                empty_note(self.search_query, self.theme_data)
                if self.search_query
                else "  (nothing finished yet)"
            )
            return
        from .. import history

        now = int(time.time())
        width = self._render_width()
        categories = self.cfg.categories if self.cfg is not None else None
        self.update(
            "\n\n".join(
                render_entry(
                    record,
                    self.theme_data,
                    index == self.cursor,
                    now,
                    self._existing.get(history.key(record)),
                    width=width,
                    categories=categories,
                )
                for index, record in enumerate(self.rows)
            )
        )
