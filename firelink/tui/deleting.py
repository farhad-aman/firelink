from pathlib import Path

from .. import cli, history, ytjob
from ..rpc import Aria2Error, Aria2Unreachable
from .completed import record_path
from .modals import DeleteModal
from .queueing import drop_source_torrent, settle_then_unlink, unlink_download
from .table import is_youtube_row

DISK = "disk"


class Deleting:
    """Removes a download, and its file if that is what was asked for.

    Takes what to delete rather than looking at the selection: the App owns
    which row the cursor is on, this owns what removing one means. The host
    supplies push_screen, run_worker and notify.
    """

    def __init__(self, host, client, state: Path, history_log: Path):
        self.host = host
        self.client = client
        self.state = state
        self.history_log = history_log

    @property
    def jobs(self) -> Path:
        return self.state / "yt"

    def delete_row(self, row, on_done=None) -> None:
        if is_youtube_row(row):
            self._delete_youtube(row, on_done=on_done)
        else:
            self._delete_active(row, on_done=on_done)

    def delete_rows(self, rows: list, choice: str) -> None:
        removed = 0
        failed = 0
        for row in rows:
            if is_youtube_row(row):
                self._remove_youtube_now(row, choice)
                removed += 1
            elif self._remove_active_now(row, choice):
                removed += 1
            else:
                failed += 1
        if removed:
            self.host.notify(
                f"removed {removed} download{'' if removed == 1 else 's'}"
                + (" and files" if choice == DISK else "")
            )
        if failed:
            self.host.notify(
                f"could not remove {failed} download{'' if failed == 1 else 's'}",
                severity="warning",
            )

    def _remove_youtube_now(self, row, choice: str) -> None:
        has_file = bool(row.path.name) and row.path.is_file()
        ytjob.delete(self.jobs, row.gid)
        if choice == DISK and has_file:
            unlink_download(row.path)
        if getattr(self.host, "fills_queue", False) and hasattr(self.host, "_schedule_fill"):
            self.host._schedule_fill()

    def _remove_active_now(self, row, choice: str) -> bool:
        try:
            self.client.remove(row.gid)
        except (Aria2Error, Aria2Unreachable):
            try:
                status = self.client.tell_status(row.gid).get("status", "")
            except (Aria2Error, Aria2Unreachable):
                return False
            if status not in ("removed", "error", "complete"):
                return False
        if choice == DISK and row.path.name:
            drop_source_torrent(self.client, row.gid)
            self.host.run_worker(settle_then_unlink(self.client, row.gid, row.path))
        else:
            cli.forget_result(self.client, row.gid)
        return True

    def _delete_youtube(self, row, on_done=None) -> None:
        has_file = bool(row.path.name) and row.path.is_file()

        def chosen(choice: str | None) -> None:
            if choice is None:
                return
            self._remove_youtube_now(row, choice)
            if on_done is not None:
                on_done()
            self.host.notify(f"removed {row.name or row.gid}")

        self.host.push_screen(DeleteModal(row.name or row.gid, has_file), chosen)

    def _delete_active(self, row, on_done=None) -> None:
        has_file = bool(row.path.name) and row.path.exists()

        def chosen(choice: str | None) -> None:
            if choice is None:
                return
            ok = self._remove_active_now(row, choice)
            if on_done is not None:
                on_done()
            if not ok:
                self.host.notify(f"could not remove {row.name or row.gid}", severity="warning")
            elif choice == DISK and row.path.name:
                self.host.notify(f"deleted {row.name}")

        self.host.push_screen(DeleteModal(row.name or row.gid, has_file), chosen)

    def delete_record(self, record: dict, on_removed=None) -> None:
        """A finished download: the history line, and optionally the file."""
        path = record_path(record)
        has_file = bool(path and path.exists())

        def chosen(choice: str | None) -> None:
            if choice is None:
                return
            history.remove_entry(self.history_log, record)
            if choice == DISK and path:
                unlink_download(path)
            if on_removed is not None:
                on_removed()
            self.host.notify(
                f"removed {record.get('name', '')}"
                + (" and its file" if choice == DISK else " from the list")
            )

        self.host.push_screen(
            DeleteModal(record.get("name", "") or "entry", has_file), chosen
        )
