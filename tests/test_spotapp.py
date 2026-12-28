from firelink import config, spotflow, spotify
from firelink.spotmatch import Candidate, Scored
from firelink.spotresolve import Match
from firelink.tui import spotadd
from firelink.tui.app import FirelinkApp
from tests.test_app import FakeClient


def a_track(title="T"):
    return spotify.Track(title=title, artists=("X",), duration=200)


def a_match(title="T", confident=True, choices=True):
    picks = []
    if choices:
        picks = [
            Scored(
                candidate=Candidate("https://y.test/1", title, "X - Topic", 200),
                points=90,
                confident=confident,
            )
        ]
    return Match(track=a_track(title), choices=picks)


async def run(monkeypatch, tmp_path, listing, matches, keys=()):
    monkeypatch.setattr(spotadd.spotify, "fetch", lambda url, cfg=None, timeout=0: listing)
    monkeypatch.setattr(spotadd.spotresolve, "resolve", lambda tracks, **kw: matches)
    started = []
    monkeypatch.setattr(
        spotadd, "default_spawn", lambda job, state=None, cap=0: started.append(job)
    )
    app = FirelinkApp(config.defaults(), FakeClient())
    adder = spotadd.SpotifyAdder(
        app, config.defaults(), ["https://open.spotify.com/track/x"], state=tmp_path
    )
    async with app.run_test() as pilot:
        adder.start()
        for _ in range(6):
            await pilot.pause()
        for key in keys:
            await pilot.press(key)
        await pilot.pause()
    return adder, started


async def test_a_confident_batch_never_shows_the_review_screen(monkeypatch, tmp_path):
    """The whole reason a single track stays one keypress."""
    listing = spotify.Listing([a_track()], "track", False)
    adder, started = await run(monkeypatch, tmp_path, listing, [a_match()])
    assert adder.reviewed is False
    assert len(started) == 1


async def test_a_doubtful_match_stops_for_review(monkeypatch, tmp_path):
    listing = spotify.Listing([a_track()], "track", False)
    adder, started = await run(
        monkeypatch, tmp_path, listing, [a_match(confident=False)], keys=["enter"]
    )
    assert adder.reviewed is True
    assert len(started) == 1


async def test_cancelling_the_review_queues_nothing(monkeypatch, tmp_path):
    listing = spotify.Listing([a_track()], "track", False)
    adder, started = await run(
        monkeypatch, tmp_path, listing, [a_match(confident=False)], keys=["escape"]
    )
    assert started == []
    assert adder.cancelled is True


async def test_a_truncated_playlist_is_warned_about(monkeypatch, tmp_path):
    """The warning has to be said. A silent partial download is the failure
    this whole flag exists to prevent."""
    listing = spotify.Listing([a_track("A")], "playlist", True)
    adder, _ = await run(monkeypatch, tmp_path, listing, [a_match("A")])
    assert any(spotify.TRUNCATION_ADVICE in line for line in adder.notes)


async def test_a_listing_that_cannot_be_read_fails_without_a_screen(monkeypatch, tmp_path):
    def boom(url, cfg=None, timeout=0):
        raise spotify.SpotifyUnreadable("page changed")

    monkeypatch.setattr(spotadd.spotify, "fetch", boom)
    app = FirelinkApp(config.defaults(), FakeClient())
    adder = spotadd.SpotifyAdder(
        app, config.defaults(), ["https://open.spotify.com/track/x"], state=tmp_path
    )
    async with app.run_test() as pilot:
        adder.start()
        for _ in range(6):
            await pilot.pause()
    assert "page changed" in adder.failed


async def test_tracks_with_no_match_are_named_in_the_summary(monkeypatch, tmp_path):
    listing = spotify.Listing([a_track("Gone")], "playlist", False)
    adder, started = await run(
        monkeypatch, tmp_path, listing, [a_match("Gone", choices=False)], keys=["s"]
    )
    assert started == []
    assert any("Gone" in line for line in spotflow.skipped_lines(adder.skipped))


async def test_spotify_adder_fetches_multiple_urls(monkeypatch, tmp_path):
    from firelink import spotify, spotresolve
    from firelink.tui.spotadd import SpotifyAdder

    t1 = spotify.Track(title="One", artists=("A",), duration=100)
    t2 = spotify.Track(title="Two", artists=("B",), duration=100)
    by_url = {
        "https://open.spotify.com/track/1": spotify.Listing([t1], "track", False),
        "https://open.spotify.com/track/2": spotify.Listing([t2], "track", False),
    }
    monkeypatch.setattr(spotify, "fetch", lambda url, cfg: by_url[url])
    seen = []
    monkeypatch.setattr(spotresolve, "resolve", lambda tracks, **k: seen.extend(tracks) or [])

    class Host:
        def run_worker(self, coro, exclusive=False):
            pass

    adder = SpotifyAdder(Host(), config.defaults(), list(by_url), state=tmp_path)
    adder._finished = lambda a: None
    await adder._resolve()
    assert [t.title for t in seen] == ["One", "Two"]
