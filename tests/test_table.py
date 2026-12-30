import pytest

from firelink import config, theme
from firelink.tui.table import Row, bar_width_for, columns_for_width, render_row, row_from_status


@pytest.fixture
def cfg():
    return config.defaults()


@pytest.fixture
def th():
    return theme.THEMES["aurora"]


def status(**over):
    base = {
        "gid": "g1",
        "status": "active",
        "totalLength": "6127219712",
        "completedLength": "4294967296",
        "downloadSpeed": "8493465",
        "connections": "16",
        "files": [{"path": "/tmp/ubuntu.iso", "uris": [{"uri": "https://e.com/ubuntu.iso"}]}],
        "errorMessage": "",
    }
    base.update(over)
    return base


def test_row_from_status_converts_every_numeric_string(cfg):
    row = row_from_status(status(), cfg)
    assert row.total == 6127219712
    assert row.done == 4294967296
    assert row.speed == 8493465
    assert row.conns == 16
    assert all(isinstance(v, int) for v in (row.total, row.done, row.speed, row.conns))


def test_row_from_status_picks_name_and_category(cfg):
    row = row_from_status(status(), cfg)
    assert row.name == "ubuntu.iso"
    assert row.category.name == "apps"


def test_row_from_status_eta_from_speed(cfg):
    row = row_from_status(status(), cfg)
    assert row.eta == (6127219712 - 4294967296) // 8493465


def test_row_from_status_eta_is_negative_when_stalled(cfg):
    row = row_from_status(status(downloadSpeed="0"), cfg)
    assert row.eta < 0


def test_row_from_status_handles_unknown_total(cfg):
    row = row_from_status(status(totalLength="0"), cfg)
    assert row.total == 0
    assert row.eta < 0


def test_row_from_status_missing_files_is_safe(cfg):
    row = row_from_status(status(files=[]), cfg)
    assert row.name == ""
    assert row.category.name == "other"


def test_row_from_status_carries_error_message(cfg):
    row = row_from_status(status(status="error", errorMessage="HTTP 403"), cfg)
    assert row.error == "HTTP 403"


def test_row_pct(cfg):
    assert row_from_status(status(), cfg).pct == pytest.approx(70.09, abs=0.1)


def test_row_pct_is_zero_when_total_unknown(cfg):
    assert row_from_status(status(totalLength="0"), cfg).pct == 0


def test_columns_drop_in_order_as_width_shrinks():
    assert columns_for_width(100) == {"added", "folder", "eta", "spark"}
    assert "added" not in columns_for_width(94)
    assert "folder" not in columns_for_width(78)
    assert "eta" not in columns_for_width(64)
    assert columns_for_width(52) == set()


def test_bar_width_shrinks_but_never_below_four():
    assert bar_width_for(100) >= bar_width_for(60)
    assert bar_width_for(50) >= 4
    assert bar_width_for(20) >= 4


def test_render_row_produces_two_lines_when_unselected(cfg, th):
    lines = render_row(row_from_status(status(), cfg), th, 100, selected=False, frame=0)
    assert len(lines) == 2


def test_render_row_selected_but_collapsed_is_still_two_lines(cfg, th):
    lines = render_row(row_from_status(status(), cfg), th, 100, selected=True, frame=0)
    assert len(lines) == 2


def test_render_row_selected_and_expanded_adds_detail_line(cfg, th):
    lines = render_row(
        row_from_status(status(), cfg), th, 100, selected=True, frame=0, expanded=True
    )
    assert len(lines) == 3
    assert "/tmp/ubuntu.iso" in lines[2]
    assert "16 conns" in lines[2]


def test_render_row_expanded_but_unselected_adds_nothing(cfg, th):
    lines = render_row(
        row_from_status(status(), cfg), th, 100, selected=False, frame=0, expanded=True
    )
    assert len(lines) == 2


def test_row_is_not_proxied_by_default(cfg):
    assert row_from_status(status(), cfg).proxied is False


def test_row_carries_the_proxy_flag(cfg):
    assert row_from_status(status(), cfg, proxied=True).proxied is True


def test_render_row_badges_a_proxied_download(cfg, th):
    proxied = render_row(row_from_status(status(), cfg, proxied=True), th, 100, False, 0)
    assert "🌐" in proxied[0]


def test_render_row_leaves_a_direct_download_unbadged(cfg, th):
    direct = render_row(row_from_status(status(), cfg), th, 100, False, 0)
    assert "🌐" not in direct[0]


def test_render_row_badges_without_emoji_in_a_mono_theme(cfg):
    from firelink import theme

    mono = theme.THEMES["mono"]
    proxied = render_row(row_from_status(status(), cfg, proxied=True), mono, 100, False, 0)
    assert "🌐" not in proxied[0]
    assert theme.GLYPHS["🌐"] in proxied[0]


def test_render_row_keeps_its_two_line_shape_when_proxied(cfg, th):
    assert len(render_row(row_from_status(status(), cfg, proxied=True), th, 100, False, 0)) == 2


def test_render_row_selected_gets_accent_marker(cfg, th):
    selected = render_row(row_from_status(status(), cfg), th, 100, selected=True, frame=0)
    plain = render_row(row_from_status(status(), cfg), th, 100, selected=False, frame=0)
    assert "▌" in selected[0]
    assert "▌" not in plain[0]


def test_render_row_shows_name_and_sizes(cfg, th):
    lines = render_row(row_from_status(status(), cfg), th, 100, selected=False, frame=0)
    joined = " ".join(lines)
    assert "ubuntu.iso" in joined
    assert "5.7 GB" in joined
    assert "70%" in joined


def test_render_row_paused_shows_paused_not_speed(cfg, th):
    row = row_from_status(status(status="paused", downloadSpeed="0"), cfg)
    joined = " ".join(render_row(row, th, 100, selected=False, frame=0))
    assert "paused" in joined


def test_render_row_error_shows_message_and_retry_hint(cfg, th):
    row = row_from_status(status(status="error", errorMessage="HTTP 403"), cfg)
    joined = " ".join(render_row(row, th, 100, selected=False, frame=0))
    assert "HTTP 403" in joined
    assert "retry" in joined


def test_render_row_mono_theme_has_no_color_markup(cfg):
    row = row_from_status(status(), cfg)
    lines = render_row(row, theme.THEMES["mono"], 100, selected=False, frame=0)
    assert "[#" not in " ".join(lines)


def test_render_row_narrow_hides_folder(cfg, th):
    row = row_from_status(status(), cfg)
    joined = " ".join(render_row(row, th, 60, selected=False, frame=0))
    assert "ISO" not in joined


def test_render_row_queued_uses_spinner_frame(cfg, th):
    from firelink.format import SPINNER

    row = row_from_status(status(status="waiting", downloadSpeed="0"), cfg)
    joined = " ".join(render_row(row, th, 100, selected=False, frame=3))
    assert SPINNER[3] in joined


def yt_job(**over):
    base = {
        "id": "yt-1",
        "url": "https://youtu.be/abc",
        "dir": "/tmp",
        "status": "active",
        "title": "clip",
        "choices": {"container": "mp4"},
        "total": 1000,
        "done": 500,
        "speed": 100,
        "proxy": "",
    }
    base.update(over)
    return base


def test_row_from_job_marks_a_proxied_youtube_download(cfg):
    from firelink.tui.table import row_from_job

    assert row_from_job(yt_job(proxy="http://127.0.0.1:2080"), cfg).proxied is True


def test_row_from_job_leaves_a_direct_youtube_download_unbadged(cfg):
    from firelink.tui.table import row_from_job

    assert row_from_job(yt_job(), cfg).proxied is False


def test_render_row_escapes_markup_in_filename(cfg, th):
    row = row_from_status(
        status(files=[{"path": "/tmp/[bold]sneaky.iso", "uris": []}]), cfg
    )
    joined = " ".join(render_row(row, th, 100, selected=False, frame=0))
    assert "\\[bold]" in joined


def test_row_from_status_has_no_start_time_by_default(cfg):
    assert row_from_status(status(), cfg).started == 0


def test_row_from_status_carries_the_recorded_start_time(cfg):
    assert row_from_status(status(), cfg, started=1000).started == 1000


def test_row_from_job_takes_its_start_time_from_the_job(cfg):
    from firelink.tui.table import row_from_job

    assert row_from_job(yt_job(started=1234), cfg).started == 1234


def test_row_from_job_survives_a_job_with_no_start_time(cfg):
    from firelink.tui.table import row_from_job

    job = yt_job()
    job.pop("started", None)
    assert row_from_job(job, cfg).started == 0


def test_a_wide_row_shows_the_added_time(cfg, th):
    import time

    now = int(time.time())
    row = row_from_status(status(), cfg, started=now)
    joined = " ".join(render_row(row, th, 120, selected=False, frame=0))
    assert time.strftime("%H:%M", time.localtime(now)) in joined


def test_a_narrow_row_drops_the_added_time(cfg, th):
    import time

    now = int(time.time())
    row = row_from_status(status(), cfg, started=now)
    joined = " ".join(render_row(row, th, 90, selected=False, frame=0))
    assert time.strftime("%H:%M", time.localtime(now)) not in joined


def test_an_unrecorded_start_time_renders_as_a_dash(cfg, th):
    from firelink.format import DASH

    joined = " ".join(render_row(row_from_status(status(), cfg), th, 120, False, 0))
    assert DASH in joined


def test_the_expanded_line_carries_the_added_time_on_a_narrow_terminal(cfg, th):
    import time

    now = int(time.time())
    row = row_from_status(status(), cfg, started=now)
    lines = render_row(row, th, 70, selected=True, frame=0, expanded=True)
    assert time.strftime("%H:%M", time.localtime(now)) in lines[-1]


def bt(**over):
    base = status(
        files=[{"path": "/tmp/ISO/debian.iso", "uris": []}],
        bittorrent={"mode": "single", "info": {"name": "debian.iso"}},
        dir="/tmp/ISO",
    )
    base.update(over)
    return base


def test_a_torrent_row_takes_its_name_from_the_torrent(cfg):
    row = row_from_status(bt(), cfg)
    assert row.name == "debian.iso"


def test_a_multi_file_torrent_is_named_for_the_torrent_not_its_first_file(cfg):
    row = row_from_status(
        bt(
            files=[{"path": f"/tmp/M/Album/track{i}.flac", "uris": []} for i in range(3)],
            bittorrent={"mode": "multi", "info": {"name": "Album"}},
            dir="/tmp/M",
        ),
        cfg,
    )
    assert row.name == "Album"


def test_a_multi_file_torrent_points_at_its_folder(cfg):
    row = row_from_status(
        bt(
            files=[{"path": "/tmp/M/Album/a.flac", "uris": []}],
            bittorrent={"mode": "multi", "info": {"name": "Album"}},
            dir="/tmp/M",
        ),
        cfg,
    )
    assert str(row.path) == "/tmp/M/Album"


def test_a_magnet_still_fetching_its_details_says_so(cfg):
    row = row_from_status(
        bt(
            files=[{"path": "/tmp/[METADATA]481b6e", "uris": []}],
            bittorrent={"info": {"name": "[METADATA]481b6e"}},
        ),
        cfg,
    )
    assert "[METADATA]" not in row.name
    assert "torrent" in row.name.lower()


def test_a_torrent_row_is_labelled_a_torrent(cfg):
    """Everything from a torrent lives in one folder, so the label follows."""
    assert row_from_status(bt(), cfg).category.name == "torrents"


def test_a_plain_download_is_unaffected(cfg):
    row = row_from_status(status(), cfg)
    assert row.name == "ubuntu.iso"


def test_row_from_job_categorises_an_audio_download_as_audio(cfg):
    """Every yt-dlp job read as video, so a Spotify m4a landed in the Music
    folder wearing the video badge."""
    from firelink.tui.table import row_from_job

    job = yt_job(choices={"container": "m4a"}, outname="X - Song.m4a")
    assert row_from_job(job, cfg).category.name == "audio"


def test_row_from_job_still_categorises_a_video_download_as_video(cfg):
    from firelink.tui.table import row_from_job

    assert row_from_job(yt_job(), cfg).category.name == "video"


def test_row_from_job_categorises_by_the_file_once_it_has_landed(cfg):
    from firelink.tui.table import row_from_job

    job = yt_job(choices={"container": "m4a"}, file="/tmp/Music/X - Song.m4a")
    assert row_from_job(job, cfg).category.name == "audio"


def _rows(n):
    return [object()] * n


def test_a_long_list_is_not_redrawn_by_the_animation_tick(monkeypatch):
    """500 rows re-rendered ten times a second kept a core busy and made keys
    lag. Long lists still update with the data, just without the spinner."""
    from firelink.theme import THEMES
    from firelink.tui.table import ANIMATED_ROWS, DownloadTable

    table = DownloadTable(THEMES["aurora"])
    table.rows = _rows(ANIMATED_ROWS + 1)
    drawn = []
    monkeypatch.setattr(table, "refresh_view", lambda: drawn.append(1))
    table.animate()
    assert drawn == []
    table.rows = _rows(3)
    table.animate()
    assert drawn == [1]


def test_animate_skips_when_empty_or_no_waiting_rows(monkeypatch):
    from firelink.theme import THEMES
    from firelink.tui.table import DownloadTable

    table = DownloadTable(THEMES["aurora"])
    drawn = []
    monkeypatch.setattr(table, "refresh_view", lambda: drawn.append(1))
    table.animate()
    assert drawn == []
    table.rows = [type("R", (), {"status": "active"})(), type("R", (), {"status": "paused"})()]
    table.animate()
    assert drawn == []
    table.rows.append(type("R", (), {"status": "waiting"})())
    table.animate()
    assert drawn == [1]


def test_paused_and_queued_rows_hide_sparkline_and_eta(cfg, th):
    for st in ("paused", "waiting"):
        row = row_from_status(status(status=st, downloadSpeed="0"), cfg)
        row.history = [0, 0, 0, 0]
        lines = render_row(row, th, 120, selected=False, frame=0)
        assert "▁" not in lines[1]
        assert "⏱" not in lines[1]


def test_line_two_bar_aligns_under_filename_and_preserves_extension(cfg, th):
    import re
    from firelink.format import cells

    markup = re.compile(r"\[[^]]*\]")
    long_name = "Monster.S01E01.1080p.WEB-DL.x265.10bit.ZarFilm.mkv"
    row = row_from_status(status(files=[{"path": f"/tmp/{long_name}", "uris": []}]), cfg)
    wide = render_row(row, th, 110, selected=True, frame=0)
    plain_head = markup.sub("", wide[0])
    plain_body = markup.sub("", wide[1])
    assert long_name in plain_head
    assert cells(plain_head[: plain_head.index("Monster")]) == cells(plain_body[: plain_body.index("━")])
    assert cells(plain_head) <= 110
    assert cells(plain_body) <= 110

    narrow = render_row(row, th, 60, selected=True, frame=0)
    assert ".mkv" in markup.sub("", narrow[0])
    assert "…" in markup.sub("", narrow[0])
    assert cells(markup.sub("", narrow[0])) <= 60
    assert cells(markup.sub("", narrow[1])) <= 60


@pytest.mark.parametrize("width", [60, 80, 100, 120])
def test_render_row_never_overflows_width(cfg, th, width):
    import re
    from firelink.format import cells

    markup = re.compile(r"\[[^]]*\]")
    row = row_from_status(status(started=1700000000), cfg)
    row.history = [100, 200, 300]
    for line in render_row(row, th, width, selected=True, frame=0):
        assert cells(markup.sub("", line)) <= width
