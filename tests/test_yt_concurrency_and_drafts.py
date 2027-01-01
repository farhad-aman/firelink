import os
import threading

import pytest

from firelink import config, playlist, spotify, watch, ytjob, ytqueue, ytrun
from firelink import __main__ as entry
from firelink.spotmatch import Candidate, Scored
from firelink.spotresolve import Match
from firelink.tui import app as app_module
from firelink.tui import spotadd, ytadd
from firelink.tui.app import FirelinkApp
from firelink.tui.status import stats_from
from firelink.tui.table import DownloadTable, render_row, row_from_job
from firelink.youtube import DEFAULTS
from tests.test_app import FakeClient


def _capped_cfg(sandbox_cfg, cap: int = 1):
    return config.replace(
        sandbox_cfg,
        general=config.replace(sandbox_cfg.general, max_concurrent=cap),
    )


def _make_job(tmp_path, url="https://youtu.be/abc", **over):
    job = ytjob.new_job(url, tmp_path / "out", DEFAULTS)
    job.update(over)
    return job


async def test_single_youtube_videos_respect_max_concurrent(sandbox_cfg, tmp_path, monkeypatch):
    cfg = _capped_cfg(sandbox_cfg, cap=1)
    spawned: list[str] = []
    monkeypatch.setattr(ytqueue, "spawn", lambda job, state: spawned.append(job["id"]))

    app = FirelinkApp(cfg, FakeClient())
    adder = ytadd.YouTubeAdder(
        app,
        cfg,
        ["https://youtu.be/one", "https://youtu.be/two", "https://youtu.be/three"],
        state=tmp_path,
        spawn=ytqueue.start,
    )
    adder._queue(0, _make_job(tmp_path, "https://youtu.be/one"))
    adder._queue(1, _make_job(tmp_path, "https://youtu.be/two"))
    adder._queue(2, _make_job(tmp_path, "https://youtu.be/three"))

    records = ytjob.list_jobs(tmp_path / "yt")
    assert len(records) == 3
    assert len(spawned) == 1
    assert ytqueue.running(tmp_path / "yt") == 1


async def test_resume_and_retry_youtube_respect_max_concurrent(sandbox_cfg, tmp_path, monkeypatch):
    cfg = _capped_cfg(sandbox_cfg, cap=1)
    monkeypatch.setattr(app_module, "STATE_DIR", tmp_path)
    spawned: list[str] = []
    monkeypatch.setattr(ytqueue, "spawn", lambda job, state: spawned.append(job["id"]))

    yard = tmp_path / "yt"
    busy = _make_job(tmp_path, "https://youtu.be/busy", status="active")
    ytjob.save(yard, busy)
    ytqueue.hold_slot(yard, busy["id"])

    paused = _make_job(tmp_path, "https://youtu.be/paused", status="paused")
    errored = _make_job(tmp_path, "https://youtu.be/err", status="error", error="boom")
    ytjob.save(yard, paused)
    ytjob.save(yard, errored)

    client = FakeClient()
    client.active = []
    app = FirelinkApp(cfg, client)
    async with app.run_test() as pilot:
        await pilot.pause()
        await app.refresh_data()
        await pilot.press("u")
        await pilot.pause()
        await pilot.press("E")
        await pilot.pause()

    assert spawned == []
    assert ytqueue.running(yard) == 1


async def test_deleting_active_youtube_job_triggers_queue_fill(sandbox_cfg, tmp_path, monkeypatch):
    cfg = _capped_cfg(sandbox_cfg, cap=1)
    monkeypatch.setattr(app_module, "STATE_DIR", tmp_path)
    spawned: list[str] = []
    monkeypatch.setattr(ytqueue, "spawn", lambda job, state: spawned.append(job["id"]))

    yard = tmp_path / "yt"
    active = _make_job(tmp_path, "https://youtu.be/a", id="yt-000000000001", status="active")
    queued = _make_job(
        tmp_path,
        "https://youtu.be/b",
        id="yt-000000000002",
        status="queued",
        started=active["started"] + 1,
    )
    ytjob.save(yard, active)
    ytjob.save(yard, queued)
    ytqueue.hold_slot(yard, active["id"])

    client = FakeClient()
    client.active = []
    app = FirelinkApp(cfg, client)
    async with app.run_test() as pilot:
        await pilot.pause()
        await app.refresh_data()
        await pilot.press("d")
        await pilot.pause()
        await pilot.press("l")
        for _ in range(10):
            await pilot.pause()
            if spawned:
                break

    assert spawned == [queued["id"]]


def test_cli_resume_youtube_passes_max_concurrent(sandbox_cfg, tmp_path, monkeypatch):
    yard = tmp_path / "yt"
    job = _make_job(tmp_path, status="paused")
    ytjob.save(yard, job)

    seen: dict[str, int] = {}

    def fake_resume(j, state, cap=0):
        seen["cap"] = cap
        return True

    monkeypatch.setattr(ytqueue, "resume", fake_resume)
    rc = entry._run_yt_command("resume", job["id"], tmp_path, cap=2)
    assert rc == 0
    assert seen["cap"] == 2


async def test_ytadd_settle_shows_resolving_draft_and_transitions(sandbox_cfg, tmp_path, monkeypatch):
    cfg = _capped_cfg(sandbox_cfg, cap=2)
    monkeypatch.setattr(app_module, "STATE_DIR", tmp_path)
    entered = threading.Event()
    release = threading.Event()
    spawned: list[dict] = []

    def blocking_probe(job, timeout=None):
        entered.set()
        release.wait(timeout=5)
        return "My Video", str(tmp_path / "My Video.mp4"), 12345

    monkeypatch.setattr(ytrun, "probe", blocking_probe)

    app = FirelinkApp(cfg, FakeClient())
    adder = ytadd.YouTubeAdder(
        app,
        cfg,
        ["https://youtu.be/abc"],
        state=tmp_path,
        spawn=lambda job, state=None, cap=0: spawned.append(dict(job)) or True,
    )
    job = _make_job(tmp_path)
    async with app.run_test() as pilot:
        await pilot.pause()
        app.run_worker(adder._settle(0, job), exclusive=False)
        for _ in range(20):
            if entered.is_set():
                break
            await pilot.pause()
        assert entered.is_set()
        on_disk = ytjob.read(tmp_path / "yt" / f"{job['id']}.json")
        assert on_disk["status"] == "resolving"
        await app.refresh_data()
        rows = [r for r in app.table.rows if r.gid == job["id"]]
        assert len(rows) == 1 and rows[0].status == "resolving"
        assert app.status.stats is not None and app.status.stats.waiting == 1

        release.set()
        for _ in range(20):
            await pilot.pause()
            if spawned:
                break
        assert spawned and spawned[0]["id"] == job["id"]
        assert spawned[0]["status"] == "queued"
        assert spawned[0]["title"] == "My Video"
        assert spawned[0]["total"] == 12345


async def test_ytadd_settle_deleted_mid_probe_skips_queuing(sandbox_cfg, tmp_path, monkeypatch):
    monkeypatch.setattr(app_module, "STATE_DIR", tmp_path)
    yard = tmp_path / "yt"
    spawned: list[dict] = []

    def deleting_probe(job, timeout=None):
        (yard / f"{job['id']}.json").unlink(missing_ok=True)
        return "Gone", str(tmp_path / "Gone.mp4"), 100

    monkeypatch.setattr(ytrun, "probe", deleting_probe)
    app = FirelinkApp(sandbox_cfg, FakeClient())
    adder = ytadd.YouTubeAdder(
        app,
        sandbox_cfg,
        ["https://youtu.be/abc"],
        state=tmp_path,
        spawn=lambda job, state=None, cap=0: spawned.append(job) or True,
    )
    job = _make_job(tmp_path)
    async with app.run_test() as pilot:
        await pilot.pause()
        app.run_worker(adder._settle(0, job), exclusive=False)
        for _ in range(20):
            await pilot.pause()
            if adder.skipped:
                break
    assert spawned == []
    assert len(adder.skipped) == 1
    assert not (yard / f"{job['id']}.json").exists()


async def test_ytadd_settle_decline_blind_and_duplicate_skip_remove_draft(
    sandbox_cfg, tmp_path, monkeypatch
):
    monkeypatch.setattr(app_module, "STATE_DIR", tmp_path)
    yard = tmp_path / "yt"

    def fail_probe(job, timeout=None):
        raise ytrun.ProbeFailed("timed out")

    monkeypatch.setattr(ytrun, "probe", fail_probe)
    app = FirelinkApp(sandbox_cfg, FakeClient())
    adder = ytadd.YouTubeAdder(
        app,
        sandbox_cfg,
        ["https://youtu.be/a"],
        state=tmp_path,
        spawn=lambda job, state=None, cap=0: True,
    )
    blind_job = _make_job(tmp_path, "https://youtu.be/a")
    async with app.run_test() as pilot:
        await pilot.pause()
        app.run_worker(adder._settle(0, blind_job), exclusive=False)
        for _ in range(20):
            await pilot.pause()
            if len(app.screen_stack) > 1 and hasattr(app.screen, "question"):
                break
        await pilot.click("#no")
        for _ in range(10):
            await pilot.pause()
            if adder.skipped:
                break
    assert not (yard / f"{blind_job['id']}.json").exists()

    existing = tmp_path / "Exists.mp4"
    existing.write_bytes(b"already here")
    monkeypatch.setattr(
        ytrun, "probe", lambda job, timeout=None: ("Exists", str(existing), len(b"already here"))
    )
    app2 = FirelinkApp(sandbox_cfg, FakeClient())
    adder2 = ytadd.YouTubeAdder(
        app2,
        sandbox_cfg,
        ["https://youtu.be/b"],
        state=tmp_path,
        spawn=lambda job, state=None, cap=0: True,
    )
    dup_job = _make_job(tmp_path, "https://youtu.be/b")
    async with app2.run_test() as pilot:
        await pilot.pause()
        app2.run_worker(adder2._settle(0, dup_job), exclusive=False)
        for _ in range(20):
            await pilot.pause()
            if len(app2.screen_stack) > 1:
                break
        await pilot.press("escape")
        for _ in range(10):
            await pilot.pause()
            if adder2.skipped:
                break
    assert not (yard / f"{dup_job['id']}.json").exists()


@pytest.mark.parametrize("fail", [False, True])
async def test_ytadd_open_collection_shows_and_clears_draft(sandbox_cfg, tmp_path, monkeypatch, fail):
    entered = threading.Event()
    release = threading.Event()

    def expand(*args, **kwargs):
        entered.set()
        release.wait(timeout=5)
        if fail:
            raise playlist.ListingFailed("boom")
        return playlist.Listing([playlist.Entry("https://youtu.be/v1", "Ep 1")], 0)

    monkeypatch.setattr(ytadd.playlist, "expand", expand)
    app = FirelinkApp(sandbox_cfg, FakeClient())
    adder = ytadd.YouTubeAdder(
        app,
        sandbox_cfg,
        ["https://www.youtube.com/playlist?list=PL123"],
        state=tmp_path,
        spawn=lambda job, state=None, cap=0: True,
    )
    async with app.run_test() as pilot:
        await pilot.pause()
        app.run_worker(adder._open_collection(adder.urls[0]), exclusive=False)
        for _ in range(20):
            if entered.is_set():
                break
            await pilot.pause()
        assert entered.is_set()
        drafts = [r for r in app.table.rows if r.gid.startswith("draft-")]
        assert len(drafts) == 1
        assert drafts[0].status == "resolving"
        assert drafts[0].note == "fetching…"

        release.set()
        for _ in range(20):
            await pilot.pause()
            if not app._drafts:
                break
        assert not [r for r in app.table.rows if r.gid.startswith("draft-")]
        if fail:
            assert "boom" in adder.failed


async def test_spotify_adder_shows_updates_and_clears_draft(sandbox_cfg, tmp_path, monkeypatch):
    entered_fetch = threading.Event()
    release_fetch = threading.Event()
    track = spotify.Track(title="Song", artists=("Artist",), duration=200)
    listing = spotify.Listing([track], "track", False)
    match = Match(
        track=track,
        choices=[Scored(Candidate("https://y.test/1", "Song", "Artist", 200), 95, True)],
    )

    def fetch(url, cfg=None, timeout=0):
        entered_fetch.set()
        release_fetch.wait(timeout=5)
        return listing

    entered_resolve = threading.Event()
    release_resolve = threading.Event()

    def resolve(tracks, **kw):
        entered_resolve.set()
        if kw.get("progress"):
            kw["progress"](1, len(tracks))
        release_resolve.wait(timeout=5)
        return [match]

    monkeypatch.setattr(spotadd.spotify, "fetch", fetch)
    monkeypatch.setattr(spotadd.spotresolve, "resolve", resolve)
    spawned: list[dict] = []
    monkeypatch.setattr(spotadd, "default_spawn", lambda job, state=None, cap=0: spawned.append(job) or True)

    app = FirelinkApp(sandbox_cfg, FakeClient())
    adder = spotadd.SpotifyAdder(
        app, sandbox_cfg, ["https://open.spotify.com/track/xyz"], state=tmp_path
    )
    async with app.run_test() as pilot:
        await pilot.pause()
        adder.start()
        for _ in range(20):
            if entered_fetch.is_set():
                break
            await pilot.pause()
        drafts = [r for r in app.table.rows if r.gid.startswith("draft-")]
        assert len(drafts) == 1
        assert drafts[0].status == "resolving"

        release_fetch.set()
        for _ in range(20):
            if entered_resolve.is_set():
                break
            await pilot.pause()
        await pilot.pause()
        drafts = [r for r in app.table.rows if r.gid.startswith("draft-")]
        assert len(drafts) == 1
        assert "Artist - Song.m4a" in drafts[0].name
        assert "matching" in drafts[0].note

        release_resolve.set()
        for _ in range(20):
            await pilot.pause()
            if spawned:
                break
        assert not app._drafts
        assert len(spawned) == 1


def test_watch_catch_youtube_persists_resolving_draft_and_cleans_up(sandbox_cfg, tmp_path, monkeypatch):
    yard = tmp_path / "yt"
    seen_during_probe: list[dict] = []
    spawned: list[dict] = []
    monkeypatch.setattr(watch.ytdlp, "available", lambda: True)
    monkeypatch.setattr(ytqueue, "start", lambda job, state=None, cap=0: spawned.append(dict(job)) or True)

    def ok_probe(job, timeout=None):
        seen_during_probe.extend(ytjob.list_jobs(yard))
        return "Clip", str(tmp_path / "Clip.mp4"), 500

    monkeypatch.setattr(ytrun, "probe", ok_probe)
    assert watch.catch_youtube("https://youtu.be/ok", sandbox_cfg, state=tmp_path) is True
    assert len(seen_during_probe) == 1
    assert seen_during_probe[0]["status"] == "resolving"
    assert spawned[0]["status"] == "queued"

    def fail_probe(job, timeout=None):
        raise ytrun.ProbeFailed("nope")

    monkeypatch.setattr(ytrun, "probe", fail_probe)
    assert watch.catch_youtube("https://youtu.be/fail", sandbox_cfg, state=tmp_path) is False
    assert [j for j in ytjob.list_jobs(yard) if j["url"] == "https://youtu.be/fail"] == []

    existing = tmp_path / "Dup.mp4"
    existing.write_bytes(b"x")
    monkeypatch.setattr(ytrun, "probe", lambda job, timeout=None: ("Dup", str(existing), 1))
    assert watch.catch_youtube("https://youtu.be/dup", sandbox_cfg, state=tmp_path) is False
    assert [j for j in ytjob.list_jobs(yard) if j["url"] == "https://youtu.be/dup"] == []

    spawned.clear()

    def deleted_probe(job, timeout=None):
        (yard / f"{job['id']}.json").unlink(missing_ok=True)
        return "Deleted", str(tmp_path / "Deleted.mp4"), 10

    monkeypatch.setattr(ytrun, "probe", deleted_probe)
    assert watch.catch_youtube("https://youtu.be/del", sandbox_cfg, state=tmp_path) is False
    assert spawned == []


def test_reap_handles_dead_live_and_supervisor_resolving_jobs(tmp_path):
    yard = tmp_path / "yt"
    dead_draft = _make_job(tmp_path, "https://youtu.be/dead", status="resolving", resolver=999999, supervisor=0)
    saved_dead = ytjob.save(yard, dead_draft)
    reaped_dead = ytjob.reap(yard, dead_draft, set())
    assert reaped_dead["status"] == "cancelled"
    assert not saved_dead.exists()

    live_draft = _make_job(tmp_path, "https://youtu.be/live", status="resolving", resolver=os.getpid(), supervisor=0)
    saved_live = ytjob.save(yard, live_draft)
    reaped_live = ytjob.reap(yard, live_draft, set())
    assert reaped_live["status"] == "resolving"
    assert saved_live.exists()

    sup_job = _make_job(tmp_path, "https://youtu.be/sup", status="resolving", supervisor=999999)
    ytjob.save(yard, sup_job)
    reaped_sup = ytjob.reap(yard, sup_job, set())
    assert reaped_sup["status"] == "error"


def test_resolving_row_render_animate_and_status(sandbox_cfg):
    from firelink import theme

    job = _make_job(sandbox_cfg.general.default_dir, status="resolving")
    row = row_from_job(job, sandbox_cfg)
    assert row.status == "resolving"
    rendered = "\n".join(render_row(row, theme.THEMES["aurora"], 100, False, 0))
    assert "resolving…" in rendered

    table = DownloadTable(theme.THEMES["aurora"])
    table.rows = [row]
    before = table.frame
    table.animate()
    assert table.frame == before + 1

    st = stats_from({}, 0, [job], [], drafts=2)
    assert st.waiting == 3


async def test_draft_and_resolving_rows_ignore_unsafe_actions(sandbox_cfg, tmp_path, monkeypatch):
    monkeypatch.setattr(app_module, "STATE_DIR", tmp_path)
    client = FakeClient()
    client.active = []
    app = FirelinkApp(sandbox_cfg, client)
    async with app.run_test() as pilot:
        await pilot.pause()
        app.add_draft(
            "draft-1",
            name="Playlist",
            url="https://youtu.be/p",
            category=sandbox_cfg.categories["video"],
            note="fetching…",
        )
        await pilot.pause()
        for key in ("space", "p", "u", "d", "J", "K", "l"):
            await pilot.press(key)
            await pilot.pause()
        await pilot.press("i")
        await pilot.pause()
        assert len(app.screen_stack) == 2
        await pilot.press("escape")
        await pilot.pause()

    assert client.paused == []
    assert client.unpaused == []


def test_resume_releases_stale_claim_but_respects_cap(tmp_path, monkeypatch):
    yard = tmp_path / "yt"
    spawned: list[str] = []
    monkeypatch.setattr(ytqueue, "spawn", lambda job, state: spawned.append(job["id"]))

    paused = _make_job(tmp_path, "https://youtu.be/p1", status="paused", supervisor=0, pid=0)
    ytjob.save(yard, paused)
    ytqueue.hold_slot(yard, paused["id"])

    assert ytqueue.resume(paused, tmp_path, cap=1) is True
    assert spawned == [paused["id"]]

    spawned.clear()
    ytqueue.release(yard, paused["id"])
    busy = _make_job(tmp_path, "https://youtu.be/busy", status="active")
    ytjob.save(yard, busy)
    ytqueue.hold_slot(yard, busy["id"])

    paused2 = _make_job(tmp_path, "https://youtu.be/p2", status="paused", supervisor=0, pid=0)
    ytjob.save(yard, paused2)
    ytqueue.hold_slot(yard, paused2["id"])

    assert ytqueue.resume(paused2, tmp_path, cap=1) is False
    assert spawned == []
    assert ytjob.read(yard / f"{paused2['id']}.json")["status"] == "queued"


def test_resume_keeps_claim_when_supervisor_is_still_alive(tmp_path, other_pid, monkeypatch):
    yard = tmp_path / "yt"
    spawned: list[str] = []
    monkeypatch.setattr(ytqueue, "spawn", lambda job, state: spawned.append(job["id"]))

    paused = _make_job(tmp_path, "https://youtu.be/alive", status="paused", supervisor=other_pid, pid=0)
    ytjob.save(yard, paused)
    ytqueue.hold_slot(yard, paused["id"])

    assert ytqueue.resume(paused, tmp_path, cap=2) is False
    assert spawned == []
    assert paused["id"] in ytqueue.claims(yard)
    assert ytjob.read(yard / f"{paused['id']}.json")["status"] == "queued"
