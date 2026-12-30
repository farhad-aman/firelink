import pytest

from firelink import history, instance
from firelink.tui import app as app_module
from firelink.tui.app import FirelinkApp, InitialAdd, run_tui
from tests.test_app import FakeClient


class RecordingClient(FakeClient):
    def __init__(self):
        super().__init__()
        self.active = []
        self.added = []

    def add_uri(self, uris, options):
        self.added.append((list(uris), dict(options)))
        return f"gid-{len(self.added)}"


async def test_initial_direct_url_queues_without_picker_and_stays_open(sandbox_cfg):
    client = RecordingClient()
    app = FirelinkApp(sandbox_cfg, client, initial=InitialAdd(("https://e.com/fresh.iso",)))
    async with app.run_test() as pilot:
        for _ in range(5):
            await pilot.pause()
        assert len(app.screen_stack) == 1
        assert app.is_running
    assert len(client.added) == 1
    assert client.added[0][0] == ["https://e.com/fresh.iso"]
    assert client.added[0][1]["dir"] == str(sandbox_cfg.categories["apps"].dir)


async def test_initial_direct_url_forwards_options(sandbox_cfg, tmp_path):
    dest = tmp_path / "custom"
    dest.mkdir()
    client = RecordingClient()
    digest = f"sha-256={'a' * 64}"
    initial = InitialAdd(
        ("https://e.com/fresh.iso",),
        explicit_dir=dest,
        proxy=True,
        headers=("X-A: 1",),
        digest=digest,
    )
    app = FirelinkApp(sandbox_cfg, client, initial=initial)
    async with app.run_test() as pilot:
        for _ in range(5):
            await pilot.pause()
    assert len(client.added) == 1
    opts = client.added[0][1]
    assert opts["dir"] == str(dest)
    assert opts["all-proxy"] == sandbox_cfg.proxy
    assert "X-A: 1" in opts["header"]
    assert opts["checksum"] == digest


async def test_initial_duplicate_opens_modal_over_dashboard(sandbox_cfg, tmp_path):
    existing = sandbox_cfg.categories["apps"].dir / "dup.iso"
    existing.parent.mkdir(parents=True, exist_ok=True)
    existing.write_bytes(b"data")
    log = tmp_path / "state" / "history.jsonl"
    history.append(
        {"url": "https://e.com/dup.iso", "name": "dup.iso", "path": str(existing), "bytes": 4, "status": "complete", "ts": 1},
        log,
    )

    client = RecordingClient()
    app = FirelinkApp(sandbox_cfg, client, initial=InitialAdd(("https://e.com/dup.iso",)))
    async with app.run_test() as pilot:
        for _ in range(6):
            await pilot.pause()
        assert type(app.screen).__name__ == "DuplicateModal"
        assert app.is_running


async def test_initial_youtube_url_opens_options_over_dashboard(sandbox_cfg):
    client = RecordingClient()
    app = FirelinkApp(sandbox_cfg, client, initial=InitialAdd(("https://youtu.be/abc",)))
    async with app.run_test() as pilot:
        for _ in range(6):
            await pilot.pause()
        assert type(app.screen).__name__ == "YouTubeOptionsScreen"
        assert app.is_running


async def test_initial_youtube_url_with_explicit_dir_skips_picker(sandbox_cfg, tmp_path, monkeypatch):
    from firelink import ytrun

    dest = tmp_path / "vid"
    dest.mkdir()
    spawned = []
    monkeypatch.setattr(app_module.ytflow, "spawn", lambda job, state=None, cap=0: spawned.append(job))
    monkeypatch.setattr(ytrun, "probe", lambda job, timeout=None: ("Clip", str(dest / "Clip.mp4"), 100))

    client = RecordingClient()
    app = FirelinkApp(
        sandbox_cfg,
        client,
        initial=InitialAdd(("https://youtu.be/abc",), explicit_dir=dest),
    )
    async with app.run_test() as pilot:
        for _ in range(6):
            await pilot.pause()
        assert type(app.screen).__name__ == "YouTubeOptionsScreen"
        await pilot.press("enter")
        for _ in range(10):
            await pilot.pause()
            if spawned:
                break
        assert not any(type(s).__name__ == "PickerScreen" for s in app.screen_stack)
    assert len(spawned) == 1
    assert spawned[0]["dir"] == str(dest)


def test_run_tui_refuses_when_locked_and_releases_on_error(
    sandbox_cfg, tmp_path, monkeypatch, capsys, other_pid
):
    seen = {}

    class Boom:
        def __init__(self, cfg, client, initial=None):
            seen["initial"] = initial

        def run(self):
            raise RuntimeError("boom")

    monkeypatch.setattr(app_module, "FirelinkApp", Boom)
    with pytest.raises(RuntimeError, match="boom"):
        run_tui(sandbox_cfg, FakeClient(), state=tmp_path, initial=InitialAdd(("https://e.com/a.iso",)))
    assert seen["initial"].urls == ("https://e.com/a.iso",)
    assert instance.holder(tmp_path) == 0

    assert instance.acquire(tmp_path, pid=other_pid) is True
    try:
        rc = run_tui(sandbox_cfg, FakeClient(), state=tmp_path)
    finally:
        instance.release(tmp_path, pid=other_pid)
    assert rc == 1
    assert "already running" in capsys.readouterr().err
