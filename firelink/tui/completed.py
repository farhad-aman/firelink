import time
from pathlib import Path

from textual.widgets import Static

from .. import clock
from ..format import ellipsize, human_bytes, pad
from ..theme import Theme, glyph
from .table import escape

MAX_ROWS = 200


def record_path(record: dict) -> Path | None:
    raw = record.get("path") or ""
    return Path(raw) if raw else None


def render_entry(
    record: dict,
    theme: Theme,
    selected: bool,
    now: int,
    exists: bool | None = None,
    width: int = 100,
) -> str:
    row_w = min(width, 140)
    ok = record.get("status") == "ok"
    mark = ("✓" if ok else "✕") if theme.icons else ("[ok]" if ok else "[fail]")
    marker = "▌" if selected else " "
    raw_name = record.get("name", "") or "(unnamed)"
    size = human_bytes(int(record.get("bytes", 0) or 0))
    category = record.get("category", "")
    when = clock.stamp(record.get("ts"), now).ljust(clock.CELL)
    present = _exists(record) if exists is None else exists
    missing = "" if present else "  (file gone)"
    via = f'  {glyph("🌐", theme.icons)}' if record.get("proxy") else ""
    tail_len = 1 + 1 + len(mark) + 2 + 1 + 10 + 2 + 9 + 1 + clock.CELL + len(missing) + (4 if record.get("proxy") else 0)
    name_width = max(16, row_w - tail_len)
    name = escape(pad(ellipsize(raw_name, name_width), name_width))
    if theme.mono:
        return f"{marker} {mark}  {name} {size:>10}  {category:<9} {when}{missing}{via}".rstrip()
    color = theme.ok if ok else theme.danger
    marker_s = f"[{theme.accent}]{marker}[/]" if selected else marker
    mark_s = f"[{color}]{mark}[/]"
    name_s = f"[bold]{name}[/]" if selected else f"[{theme.dim}]{name}[/]"
    meta_s = f"[{theme.dim}]{size:>10}  {category:<9} {when}[/]"
    missing_s = f"[{theme.warn}]{missing}[/]" if missing else ""
    via_s = f"[{theme.dim}]{via}[/]" if via else ""
    return f"{marker_s} {mark_s}  {name_s} {meta_s}{missing_s}{via_s}"


def _exists(record: dict) -> bool:
    path = record_path(record)
    return bool(path and path.exists())


class CompletedTable(Static):
    def __init__(self, theme: Theme, **kwargs):
        super().__init__("", markup=True, **kwargs)
        self.theme_data = theme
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
        return (self.cursor, 1) if self.rows else (0, 0)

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
        width = self.size.width or 100
        self.update(
            "\n".join(
                render_entry(
                    record,
                    self.theme_data,
                    index == self.cursor,
                    now,
                    self._existing.get(history.key(record)),
                    width=width,
                )
                for index, record in enumerate(self.rows)
            )
        )
