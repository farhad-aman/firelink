import re
import time

import pytest
from textual.containers import VerticalScroll

from firelink import history, theme, youtube
from firelink.format import cells
from firelink.spotmatch import Candidate, Scored
from firelink.spotresolve import Match
from firelink.spotify import Track
from firelink.tui import app as app_module
from firelink.tui.app import FirelinkApp
from firelink.tui.completed import render_entry
from firelink.tui.matchscreen import MatchScreen
from firelink.tui.status import render_status, stats_from
from firelink.tui.table import Row, render_row, row_from_status
from firelink.tui.ytoptions import YouTubeOptionsScreen
from tests.test_app import FakeClient

_MARKUP = re.compile(r"\[[^]]*\]")


def _plain_cells(text: str) -> int:
    return cells(_MARKUP.sub("", text))


def _item(gid: str, name: str, status: str = "active", error: str = "") -> dict:
    return {
        "gid": gid,
        "status": status,
        "totalLength": "1000",
        "completedLength": "500",
        "downloadSpeed": "100" if status == "active" else "0",
        "connections": "4",
        "files": [{"path": f"/tmp/{name}", "uris": [{"uri": f"https://e.com/{name}"}]}],
        "errorMessage": error,
    }


async def test_help_modal_opens_on_question_mark_and_closes_on_escape(sandbox_cfg):
    app = FirelinkApp(sandbox_cfg, FakeClient())
    async with app.run_test() as pilot:
        await pilot.pause()
        await pilot.press("question_mark")
        await pilot.pause()
        assert type(app.screen).__name__ == "HelpModal"
        await pilot.press("escape")
        await pilot.pause()
        assert type(app.screen).__name__ != "HelpModal"


async def test_detail_modal_opens_on_active_i_and_completed_enter(sandbox_cfg, tmp_path, monkeypatch):
    monkeypatch.setattr(app_module, "STATE_DIR", tmp_path)
    copied = []
    from firelink.tui import modals

    monkeypatch.setattr(modals, "write_clipboard", lambda text: copied.append(text) or True)
    history.append(
        {
            "ts": int(time.time()) - 60,
            "name": "done.iso",
            "bytes": 1024,
            "seconds": 2,
            "avg_bps": 512,
            "path": str(tmp_path / "done.iso"),
            "category": "iso",
            "url": "https://e.com/done.iso",
            "status": "ok",
        },
        tmp_path / "history.jsonl",
    )
    app = FirelinkApp(sandbox_cfg, FakeClient())
    async with app.run_test() as pilot:
        await pilot.pause()
        await app.refresh_data()
        await pilot.press("i")
        await pilot.pause()
        assert type(app.screen).__name__ == "DetailModal"
        body = str(app.screen.query_one("#detail-body").render())
        assert "https://e.com/a.iso" in body
        await pilot.press("y")
        await pilot.press("Y")
        assert copied == ["https://e.com/a.iso", "/tmp/a.iso"]
        await pilot.press("escape")
        await pilot.pause()

        await pilot.press("tab")
        await pilot.pause()
        await pilot.press("enter")
        await pilot.pause()
        assert type(app.screen).__name__ == "DetailModal"
        done_body = str(app.screen.query_one("#detail-body").render())
        assert "file gone" in done_body
        assert "2s" in done_body


async def test_vim_navigation_and_tab_scroll_reset(sandbox_cfg, tmp_path, monkeypatch):
    monkeypatch.setattr(app_module, "STATE_DIR", tmp_path)
    for i in range(40):
        history.append(
            {
                "ts": int(time.time()) - i,
                "name": f"done{i}.iso",
                "bytes": 10,
                "path": str(tmp_path / f"done{i}.iso"),
                "category": "iso",
                "status": "ok",
            },
            tmp_path / "history.jsonl",
        )
    client = FakeClient()
    client.active = [_item(f"g{i}", f"file{i}.iso") for i in range(10)]
    app = FirelinkApp(sandbox_cfg, client)
    async with app.run_test() as pilot:
        await pilot.pause()
        await app.refresh_data()
        assert app.table.cursor == 0
        await pilot.press("j")
        assert app.table.cursor == 1
        await pilot.press("k")
        assert app.table.cursor == 0
        await pilot.press("G")
        assert app.table.cursor == 9
        await pilot.press("g")
        assert app.table.cursor == 0
        await pilot.press("pagedown")
        assert app.table.cursor > 0
        await pilot.press("pageup")
        assert app.table.cursor == 0

        body = app.query_one("#body", VerticalScroll)
        body.scroll_to(y=5, animate=False)
        await pilot.pause()
        assert body.scroll_offset.y == 5
        await pilot.press("tab")
        await pilot.pause()
        assert body.scroll_offset.y == 0


async def test_multiselect_batch_pause_and_clear_failed(sandbox_cfg, tmp_path, monkeypatch):
    monkeypatch.setattr(app_module, "STATE_DIR", tmp_path)
    client = FakeClient()
    client.active = [_item("g1", "a.iso"), _item("g2", "b.iso")]
    client.tell_stopped = lambda offset=0, num=1000: [
        _item("g3", "bad.iso", status="error", error="HTTP 404")
    ]
    removed = []
    client.remove_download_result = lambda gid: removed.append(gid)
    app = FirelinkApp(sandbox_cfg, client)
    async with app.run_test() as pilot:
        await pilot.pause()
        await app.refresh_data()
        await pilot.press("v")
        await pilot.press("v")
        assert app.table.selected_gids == {"g1", "g2"}
        await pilot.press("space")
        await pilot.pause()
        assert client.paused == ["g1", "g2"]
        assert app.table.selected_gids == set()

        await pilot.press("X")
        await pilot.pause()
        assert removed == ["g3"]


async def test_multiselect_delete_targets_marked_rows_including_single_mark(sandbox_cfg, tmp_path, monkeypatch):
    monkeypatch.setattr(app_module, "STATE_DIR", tmp_path)
    client = FakeClient()
    client.active = [_item("g1", "a.iso"), _item("g2", "b.iso"), _item("g3", "c.iso")]
    app = FirelinkApp(sandbox_cfg, client)
    async with app.run_test() as pilot:
        await pilot.pause()
        await app.refresh_data()
        await pilot.press("v")
        assert app.table.selected_gids == {"g1"}
        assert app.table.selected_gid == "g2"
        await pilot.press("d")
        await pilot.pause()
        assert type(app.screen).__name__ == "DeleteModal"
        await pilot.press("l")
        await pilot.pause()
        assert client.removed == ["g1"]
        assert app.table.selected_gids == set()


async def test_retry_failed_retries_all_errored_rows(sandbox_cfg, tmp_path, monkeypatch):
    monkeypatch.setattr(app_module, "STATE_DIR", tmp_path)
    client = FakeClient()
    client.active = []
    client.tell_stopped = lambda offset=0, num=1000: [
        _item("e1", "one.iso", status="error", error="boom"),
        _item("e2", "two.iso", status="error", error="boom"),
    ]
    forgotten = []
    client.remove_download_result = lambda gid: forgotten.append(gid)
    app = FirelinkApp(sandbox_cfg, client)
    async with app.run_test() as pilot:
        await pilot.pause()
        await app.refresh_data()
        await pilot.press("E")
        await pilot.pause()
        assert sorted(client.added) == ["https://e.com/one.iso", "https://e.com/two.iso"]
        assert sorted(forgotten) == ["e1", "e2"]


@pytest.mark.parametrize("width", [120, 100, 80, 64, 48, 32, 24])
def test_status_bar_with_limit_badge_never_overflows(width):
    th = theme.THEMES["aurora"]
    stats = stats_from({"downloadSpeed": "1048576", "numActive": "2", "numWaiting": "1", "numStopped": "5"}, 90)
    out = render_status(stats, [1, 2, 3], th, width, "progress ↓", limit_label="cap 2M")
    assert _plain_cells(out) <= width
    mono = render_status(stats, [1, 2, 3], theme.THEMES["mono"], width, "size v", limit_label="cap 2M")
    assert _plain_cells(mono) <= width


def test_status_bar_shows_cap_when_wide():
    th = theme.THEMES["aurora"]
    stats = stats_from({"downloadSpeed": "1048576", "numActive": "1", "numWaiting": "0", "numStopped": "0"}, 10)
    out = render_status(stats, [], th, 120, "queue", limit_label="cap 2M")
    assert "cap 2M" in out


def test_error_row_truncates_long_message_and_keeps_retry_hint(sandbox_cfg):
    th = theme.THEMES["aurora"]
    long_error = "x" * 120
    row = row_from_status(_item("g1", "a.iso", status="error", error=long_error), sandbox_cfg)
    lines = render_row(row, th, 80, selected=False, frame=0)
    assert "retry" in lines[1]
    assert _plain_cells(lines[1]) <= 80


def test_responsive_widths_for_active_and_completed_rows(sandbox_cfg):
    th = theme.THEMES["aurora"]
    row = row_from_status(_item("g1", "a_very_long_filename_for_narrow_terminals.iso"), sandbox_cfg)
    lines = render_row(row, th, 60, selected=False, frame=0)
    assert _plain_cells(lines[0]) <= 60

    rec = {
        "ts": int(time.time()) - 30,
        "name": "a_very_long_completed_filename_for_narrow_terminals.iso",
        "bytes": 1000,
        "path": "/tmp/a.iso",
        "category": "iso",
        "status": "ok",
    }
    narrow = render_entry(rec, th, False, int(time.time()), exists=True, width=60)
    wide = render_entry(rec, th, False, int(time.time()), exists=True, width=100)
    assert max(_plain_cells(line) for line in narrow.splitlines()) <= 60
    assert _plain_cells(narrow.splitlines()[0]) < _plain_cells(wide.splitlines()[0])


async def test_hidden_tables_use_live_parent_width_on_tab_switch(sandbox_cfg, tmp_path, monkeypatch):
    monkeypatch.setattr(app_module, "STATE_DIR", tmp_path)
    app = FirelinkApp(sandbox_cfg, FakeClient())
    async with app.run_test(size=(130, 30)) as pilot:
        await pilot.pause()
        await app.refresh_data()
        assert app.completed.display is False
        assert app.completed._render_width() >= 120
        await pilot.press("tab")
        assert app.table.display is False
        assert app.table._render_width() >= 120
        await pilot.press("tab")
        assert app.table._render_width() >= 120


def test_marked_row_renders_mark_indicator(sandbox_cfg):
    th = theme.THEMES["aurora"]
    row = row_from_status(_item("g1", "a.iso"), sandbox_cfg)
    unselected_marked = render_row(row, th, 100, selected=False, frame=0, marked=True)
    assert "●" in unselected_marked[0]
    selected_marked = render_row(row, th, 100, selected=True, frame=0, marked=True)
    assert "▌" in selected_marked[0] and "●" in selected_marked[0]


async def test_match_screen_is_scrollable_and_supports_jk():
    from textual.app import App

    matches = [
        Match(
            track=Track(f"Song {i}", ("Artist",), "Album", 180),
            choices=[
                Scored(
                    candidate=Candidate(f"https://youtu.be/{i}", f"Song {i}", "Artist", 180),
                    points=7,
                    confident=False,
                )
            ],
        )
        for i in range(40)
    ]

    class Host(App):
        def on_mount(self):
            self.push_screen(MatchScreen(matches, confident_count=0))

    app = Host()
    async with app.run_test() as pilot:
        await pilot.pause()
        assert app.screen.query("#match-scroll")
        await pilot.press("j")
        assert app.screen.cursor == 1
        await pilot.press("k")
        assert app.screen.cursor == 0


async def test_yt_options_screen_shows_and_hides_probing_indicator():
    from textual.app import App
    from textual.widgets import Static

    class Host(App):
        def on_mount(self):
            self.push_screen(YouTubeOptionsScreen("Clip", probing=True))

    app = Host()
    async with app.run_test() as pilot:
        await pilot.pause()
        probe_widget = app.screen.query_one("#yt-probe", Static)
        assert probe_widget.display is True
        app.screen.mark_probe_done()
        await pilot.pause()
        assert probe_widget.display is False


def test_cookies_for_only_sends_cookies_to_youtube():
    assert youtube.cookies_for("https://www.youtube.com/watch?v=abc", "chrome") == "chrome"
    assert youtube.cookies_for("https://youtu.be/abc", "chrome") == "chrome"
    assert youtube.cookies_for("https://vimeo.com/12345", "chrome") == ""
    assert youtube.cookies_for("https://www.instagram.com/reel/abc/", "chrome") == ""
    assert youtube.cookies_for("https://www.youtube.com/watch?v=abc", "") == ""
