"""Pasting a playlist or channel URL, from expansion to spawned jobs."""

import pytest

from firelink import playlist
from firelink.tui import app as app_module
from firelink.tui import ytadd
from firelink.tui.app import FirelinkApp
from firelink.tui.playlistscreen import PlaylistScreen
from tests.test_app import FakeClient

PLAYLIST = "https://www.youtube.com/playlist?list=PLxyz"


@pytest.fixture
def cfg(sandbox_cfg):
    return sandbox_cfg


@pytest.fixture(autouse=True)
def state(monkeypatch, tmp_path):
    monkeypatch.setattr(app_module, "STATE_DIR", tmp_path)
    return tmp_path


@pytest.fixture
def listing(monkeypatch):
    """A playlist of five, without asking YouTube."""
    entries = [
        playlist.Entry(f"https://youtu.be/v{i}", f"Episode {i}") for i in range(1, 6)
    ]
    monkeypatch.setattr(
        ytadd.playlist, "expand", lambda *a, **k: playlist.Listing(entries, 0)
    )
    return entries


@pytest.fixture
def spawned(monkeypatch):
    jobs = []
    monkeypatch.setattr(app_module.ytflow, "spawn", lambda job, state=None, cap=0: jobs.append(job))
    return jobs


async def open_playlist(app, pilot):
    app._accept([PLAYLIST])
    for _ in range(30):
        await pilot.pause()
        if any(type(s).__name__ == "PlaylistScreen" for s in app.screen_stack):
            return
    raise AssertionError("the playlist screen never opened")


async def test_a_playlist_url_asks_how_much_before_anything_else(cfg, listing, spawned):
    app = FirelinkApp(cfg, FakeClient())
    async with app.run_test() as pilot:
        await pilot.pause()
        await open_playlist(app, pilot)
        screen = app.screen
        assert screen.count == 5
        assert spawned == []


async def test_escape_at_the_count_queues_nothing(cfg, listing, spawned):
    app = FirelinkApp(cfg, FakeClient())
    async with app.run_test() as pilot:
        await pilot.pause()
        await open_playlist(app, pilot)
        await pilot.press("escape")
        await pilot.pause()
        assert spawned == []
        assert app.youtube_adder is None


async def test_accepting_asks_quality_once_then_spawns_one_job_per_video(
    cfg, listing, spawned
):
    """Five videos, one question. Asking five times is not a feature."""
    app = FirelinkApp(cfg, FakeClient())
    async with app.run_test() as pilot:
        await pilot.pause()
        await open_playlist(app, pilot)
        await pilot.click("#selected")
        await pilot.pause()
        assert type(app.screen).__name__ == "YouTubeOptionsScreen"
        await pilot.press("enter")
        await pilot.pause()
        assert type(app.screen).__name__ == "PickerScreen"
        await pilot.press("enter")
        for _ in range(30):
            await pilot.pause()
            if len(spawned) == 5:
                break
        assert len(spawned) == 5
        assert not any(
            type(s).__name__ in ("YouTubeOptionsScreen", "PickerScreen")
            for s in app.screen_stack
        )


async def test_every_job_carries_its_title_from_the_listing(cfg, listing, spawned):
    """The reason no probe is needed: the listing already said what these are."""
    app = FirelinkApp(cfg, FakeClient())
    async with app.run_test() as pilot:
        await pilot.pause()
        await open_playlist(app, pilot)
        await pilot.click("#selected")
        await pilot.pause()
        await pilot.press("enter")
        await pilot.pause()
        await pilot.press("enter")
        for _ in range(30):
            await pilot.pause()
            if len(spawned) == 5:
                break
        assert [job["title"] for job in spawned] == [f"Episode {i}" for i in range(1, 6)]


async def test_every_job_shares_the_one_destination_and_quality(cfg, listing, spawned):
    app = FirelinkApp(cfg, FakeClient())
    async with app.run_test() as pilot:
        await pilot.pause()
        await open_playlist(app, pilot)
        await pilot.click("#selected")
        await pilot.pause()
        await pilot.press("enter")
        await pilot.pause()
        await pilot.press("enter")
        for _ in range(30):
            await pilot.pause()
            if len(spawned) == 5:
                break
        assert len({job["dir"] for job in spawned}) == 1
        assert len({str(job["choices"]) for job in spawned}) == 1


async def test_newest_only_takes_the_front_of_the_list(cfg, monkeypatch, spawned):
    from firelink import config as config_module

    entries = [
        playlist.Entry(f"https://youtu.be/v{i}", f"Episode {i}") for i in range(1, 41)
    ]
    monkeypatch.setattr(
        ytadd.playlist, "expand", lambda *a, **k: playlist.Listing(entries, 0)
    )
    app = FirelinkApp(config_module.replace(cfg, newest=25), FakeClient())
    async with app.run_test() as pilot:
        await pilot.pause()
        await open_playlist(app, pilot)
        assert app.screen.offers_newest is True
        await pilot.press("n")
        await pilot.pause()
        await pilot.press("enter")
        await pilot.pause()
        await pilot.press("enter")
        for _ in range(40):
            await pilot.pause()
            if len(spawned) == 25:
                break
        assert len(spawned) == 25, "the configured limit, not a fixed 25"
        assert spawned[0]["title"] == "Episode 1"


async def test_a_short_playlist_is_not_offered_a_newest_option(cfg, listing, spawned):
    app = FirelinkApp(cfg, FakeClient())
    async with app.run_test() as pilot:
        await pilot.pause()
        await open_playlist(app, pilot)
        assert app.screen.offers_newest is False


async def test_a_listing_that_fails_says_so_and_queues_nothing(cfg, monkeypatch, spawned):
    def refuse(*a, **k):
        raise playlist.ListingFailed("private playlist")

    monkeypatch.setattr(ytadd.playlist, "expand", refuse)
    notes = []
    app = FirelinkApp(cfg, FakeClient())
    async with app.run_test() as pilot:
        await pilot.pause()
        monkeypatch.setattr(app, "notify", lambda msg, **kw: notes.append(msg))
        app._accept([PLAYLIST])
        for _ in range(30):
            await pilot.pause()
            if notes:
                break
        assert spawned == []
        assert any("private playlist" in note for note in notes)


async def test_a_single_video_still_goes_through_the_probe(cfg, spawned, monkeypatch):
    """The collection path skips the probe; the single-video path must not."""
    app = FirelinkApp(cfg, FakeClient())
    async with app.run_test() as pilot:
        await pilot.pause()
        app._accept(["https://youtu.be/abc"])
        await pilot.pause()
        assert type(app.screen).__name__ == "YouTubeOptionsScreen"
        assert app.youtube_adder.shared is False


async def test_a_watch_url_inside_a_playlist_is_not_expanded(cfg, listing, spawned):
    app = FirelinkApp(cfg, FakeClient())
    async with app.run_test() as pilot:
        await pilot.pause()
        app._accept(["https://www.youtube.com/watch?v=abc&list=PLxyz"])
        await pilot.pause()
        assert type(app.screen).__name__ == "YouTubeOptionsScreen"
        assert app.youtube_adder.shared is False


async def test_a_big_playlist_starts_only_as_many_as_the_cap_allows(
    cfg, monkeypatch, state
):
    """The point of the cap: accepting a collection used to start every video
    at the same moment, one supervisor process each."""
    from firelink import config as config_module
    from firelink import ytqueue

    entries = [
        playlist.Entry(f"https://youtu.be/v{i}", f"Episode {i}") for i in range(1, 21)
    ]
    monkeypatch.setattr(
        ytadd.playlist, "expand", lambda *a, **k: playlist.Listing(entries, 0)
    )
    spawned = []
    monkeypatch.setattr(ytqueue, "spawn", lambda job, st: spawned.append(job["id"]))

    capped = config_module.replace(
        cfg, general=config_module.replace(cfg.general, max_concurrent=3)
    )
    app = FirelinkApp(capped, FakeClient())
    async with app.run_test() as pilot:
        await pilot.pause()
        await open_playlist(app, pilot)
        await pilot.press("enter")
        await pilot.pause()
        await pilot.press("enter")
        await pilot.pause()
        await pilot.press("enter")
        for _ in range(40):
            await pilot.pause()
            if len(app.table.rows) or spawned:
                break
        await pilot.pause()

    from firelink import ytjob

    records = ytjob.list_jobs(state / "yt")
    assert len(records) == 20, "every video is on disk"
    assert len(spawned) == 3, f"only the cap runs, got {len(spawned)}"
    assert ytqueue.running(state / "yt") == 3


async def test_the_collection_limit_comes_from_the_config(cfg, monkeypatch, spawned):
    """It was a fixed 25 with no way to ask for more."""
    from firelink import config as config_module

    entries = [
        playlist.Entry(f"https://youtu.be/v{i}", f"Episode {i}") for i in range(1, 300)
    ]
    monkeypatch.setattr(
        ytadd.playlist, "expand", lambda *a, **k: playlist.Listing(entries, 0)
    )
    app = FirelinkApp(config_module.replace(cfg, newest=150), FakeClient())
    async with app.run_test() as pilot:
        await pilot.pause()
        await open_playlist(app, pilot)
        assert app.screen.newest == 150
        assert "150" in app.screen.summary() or app.screen.offers_newest


async def test_a_collection_smaller_than_the_limit_offers_no_shortcut(cfg, listing, spawned):
    """Five videos with a limit of a hundred: "newest 100" would mean nothing."""
    app = FirelinkApp(cfg, FakeClient())
    async with app.run_test() as pilot:
        await pilot.pause()
        await open_playlist(app, pilot)
        assert app.screen.count == 5
        assert app.screen.offers_newest is False


async def test_expanding_waits_as_long_as_a_probe_would(cfg, monkeypatch, spawned):
    """A channel of thousands is one request, but a slow one. It used to give
    up after a fixed two minutes with no way to wait longer."""
    from firelink import config as config_module

    seen = {}

    def record(url, proxy, cookies, limit=0, timeout=None):
        seen["timeout"] = timeout
        # Two, because one entry means it was never a collection and the
        # screen this test waits on would rightly be skipped.
        return playlist.Listing(
            [
                playlist.Entry("https://youtu.be/v1", "One"),
                playlist.Entry("https://youtu.be/v2", "Two"),
            ],
            0,
        )

    monkeypatch.setattr(ytadd.playlist, "expand", record)
    app = FirelinkApp(config_module.replace(cfg, probe_timeout=600), FakeClient())
    async with app.run_test() as pilot:
        await pilot.pause()
        await open_playlist(app, pilot)
    assert seen["timeout"] == 600


AMBIGUOUS = "https://either.test/p/abc"


class EitherWay:
    """Stands in for Instagram and Reddit: yt-dlp will not say in advance
    whether one of these addresses holds one item or twenty."""

    IE_NAME = "either"
    _RETURN_TYPE = "any"
    _WORKING = True

    @classmethod
    def suitable(cls, url):
        return url.startswith("https://either.test/")


@pytest.fixture
def ambiguous_site(monkeypatch):
    from firelink import ytdlp

    monkeypatch.setattr(ytdlp, "_classes", None)
    monkeypatch.setattr(ytdlp, "_load", lambda: [EitherWay])
    yield
    ytdlp._classes = None


async def settle(pilot, times=30):
    for _ in range(times):
        await pilot.pause()


async def test_an_ambiguous_url_holding_one_item_skips_the_collection_screen(
    cfg, spawned, ambiguous_site, monkeypatch
):
    """An Instagram post is 'any' until listed. One entry means it was never
    a collection, and a "download all 1?" screen would be noise."""
    one = [playlist.Entry(AMBIGUOUS, "Just One")]
    monkeypatch.setattr(ytadd.playlist, "expand", lambda *a, **k: playlist.Listing(one, 0))

    app = FirelinkApp(cfg, FakeClient())
    async with app.run_test() as pilot:
        await pilot.pause()
        app._accept([AMBIGUOUS])
        await settle(pilot)
        assert not any(
            type(s).__name__ == "PlaylistScreen" for s in app.screen_stack
        )
        assert type(app.screen).__name__ == "YouTubeOptionsScreen"


async def test_an_ambiguous_url_holding_many_shows_the_collection_screen(
    cfg, spawned, ambiguous_site, monkeypatch
):
    many = [
        playlist.Entry("https://either.test/p/a", "One"),
        playlist.Entry("https://either.test/p/b", "Two"),
    ]
    monkeypatch.setattr(ytadd.playlist, "expand", lambda *a, **k: playlist.Listing(many, 0))

    app = FirelinkApp(cfg, FakeClient())
    async with app.run_test() as pilot:
        await pilot.pause()
        app._accept([AMBIGUOUS])
        await settle(pilot)
        assert any(type(s).__name__ == "PlaylistScreen" for s in app.screen_stack)


def make_entries(n):
    return [playlist.Entry(f"https://e.test/{i}", f"Item {i}") for i in range(n)]


def test_a_small_collection_offers_a_checkbox_list():
    screen = PlaylistScreen("Set", make_entries(14), newest=100)
    assert screen.picks_individually is True


def test_a_large_collection_keeps_the_count_chooser():
    """A channel of thousands is not a list anyone scrolls."""
    screen = PlaylistScreen("Channel", make_entries(4812), newest=100)
    assert screen.picks_individually is False


def test_the_threshold_is_the_newest_setting():
    """Exactly at the limit is still small enough to list."""
    assert PlaylistScreen("x", make_entries(100), newest=100).picks_individually is True
    assert PlaylistScreen("x", make_entries(101), newest=100).picks_individually is False


def test_the_count_chooser_returns_every_index():
    screen = PlaylistScreen("Channel", make_entries(300), newest=100)
    assert screen.all_indices() == list(range(300))


def test_the_newest_button_returns_the_first_n_indices():
    screen = PlaylistScreen("Channel", make_entries(300), newest=100)
    assert screen.newest_indices() == list(range(100))


class BrokenSite:
    """yt-dlp marks 137 of its extractors broken, instagram:user among them."""

    IE_NAME = "broken"
    _RETURN_TYPE = "video"
    _WORKING = False

    @classmethod
    def suitable(cls, url):
        return url.startswith("https://broken.test/")


async def test_a_broken_extractor_is_refused_before_anything_is_fetched(
    cfg, spawned, monkeypatch
):
    from firelink import ytdlp

    monkeypatch.setattr(ytdlp, "_classes", None)
    monkeypatch.setattr(ytdlp, "_load", lambda: [BrokenSite])
    notes = []

    app = FirelinkApp(cfg, FakeClient())
    async with app.run_test() as pilot:
        await pilot.pause()
        monkeypatch.setattr(app, "notify", lambda msg, **kw: notes.append(msg))
        app._accept(["https://broken.test/thing"])
        await settle(pilot)
        assert spawned == []
        assert any("broken" in note for note in notes)
    ytdlp._classes = None


async def test_the_options_screen_opens_without_waiting_for_the_probe(
    cfg, spawned, monkeypatch
):
    """Eight to twelve seconds is too long to hold the screen shut."""
    from firelink import formats

    monkeypatch.setattr(formats, "probe", lambda *a, **k: None)
    app = FirelinkApp(cfg, FakeClient())
    async with app.run_test() as pilot:
        await pilot.pause()
        app._accept(["https://youtu.be/abc"])
        await pilot.pause()
        assert type(app.screen).__name__ == "YouTubeOptionsScreen"


async def test_the_offer_reaches_the_open_screen(cfg, spawned, monkeypatch):
    from firelink import formats
    from firelink.formats import Offer

    monkeypatch.setattr(
        formats,
        "probe",
        lambda *a, **k: Offer(heights=(), bitrates=(128, 96), containers=("mp3",)),
    )
    app = FirelinkApp(cfg, FakeClient())
    async with app.run_test() as pilot:
        await pilot.pause()
        app._accept(["https://youtu.be/abc"])
        for _ in range(40):
            await pilot.pause()
            if getattr(app.screen, "offer", None):
                break
        assert app.screen.offer.audio_only is True
        assert app.screen.options_for("audio") == ("best", "128", "96")


async def test_a_failed_probe_leaves_the_screen_alone(cfg, spawned, monkeypatch):
    from firelink import formats

    monkeypatch.setattr(formats, "probe", lambda *a, **k: None)
    app = FirelinkApp(cfg, FakeClient())
    async with app.run_test() as pilot:
        await pilot.pause()
        app._accept(["https://youtu.be/abc"])
        for _ in range(20):
            await pilot.pause()
        assert app.screen.offer is None
        assert app.screen.options_for("video") == (
            "best", "2160", "1440", "1080", "720", "480", "360", "none",
        )


async def test_closing_before_the_probe_lands_does_not_crash(cfg, spawned, monkeypatch):
    """The worker returns to a screen that is gone."""
    from firelink import formats
    from firelink.formats import Offer

    monkeypatch.setattr(
        formats, "probe", lambda *a, **k: Offer(heights=(720,), bitrates=(128,))
    )
    app = FirelinkApp(cfg, FakeClient())
    async with app.run_test() as pilot:
        await pilot.pause()
        app._accept(["https://youtu.be/abc"])
        await pilot.pause()
        await pilot.press("escape")
        for _ in range(30):
            await pilot.pause()
        assert spawned == []


async def test_enter_on_cancel_button_dismisses_none(cfg, listing):
    from textual.app import App, ComposeResult
    from textual.widgets import Static

    class Host(App):
        def __init__(self, screen):
            super().__init__()
            self._screen = screen
            self.result = "unset"

        def compose(self) -> ComposeResult:
            yield Static("host")

        def on_mount(self):
            self.push_screen(self._screen, lambda v: setattr(self, "result", v))

    screen = PlaylistScreen("List", listing)
    app = Host(screen)
    async with app.run_test() as pilot:
        await pilot.pause()
        screen.query_one("#cancel").focus()
        await pilot.pause()
        await pilot.press("enter")
        await pilot.pause()
    assert app.result is None


async def test_queueing_large_shared_playlist_does_not_hit_recursion_limit(cfg, monkeypatch, state):
    entries = [playlist.Entry(f"https://youtu.be/v{i}", f"Ep {i}") for i in range(400)]
    spawned = []

    class Host:
        theme_data = __import__("firelink.theme", fromlist=["THEMES"]).THEMES["aurora"]

        def push_screen(self, screen, cb):
            pass

        def run_worker(self, coro, exclusive=False):
            pass

    adder = ytadd.YouTubeAdder(
        Host(),
        cfg,
        [e.url for e in entries],
        state=state,
        spawn=lambda job, st, cap: spawned.append(job),
        titles={e.url: e.title for e in entries},
        shared=True,
        can_burn=False,
    )
    from firelink.youtube import DEFAULTS

    adder._choices = DEFAULTS
    adder._where = state
    done = []
    adder._finished = lambda a: done.append(len(a.queued))
    adder._ask_options(0)
    assert len(spawned) == 400
    assert done == [400]
