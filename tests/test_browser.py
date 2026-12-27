"""The bridge from a Chromium browser's extension to firelink."""

import io
import json
import struct

import pytest

from firelink import browser, config


def _framed(payload: dict) -> io.BytesIO:
    body = json.dumps(payload).encode()
    return io.BytesIO(struct.pack("<I", len(body)) + body)


def _reply(stream: io.BytesIO) -> dict:
    raw = stream.getvalue()
    size = struct.unpack("<I", raw[:4])[0]
    return json.loads(raw[4 : 4 + size])


def test_a_message_round_trips_through_the_native_framing():
    out = io.BytesIO()
    browser.write_message(out, {"ok": True, "message": "queued"})
    assert browser.read_message(io.BytesIO(out.getvalue())) == {"ok": True, "message": "queued"}


def test_an_empty_stream_is_no_message():
    assert browser.read_message(io.BytesIO(b"")) is None


class Adders:
    def __init__(self, direct=(0, ["g1"]), youtube=True):
        self.direct_calls, self.youtube_calls = [], []
        self._direct, self._youtube = direct, youtube

    def direct(self, url, headers):
        self.direct_calls.append((url, headers))
        print(f"  📦 queued  {url.rsplit('/', 1)[-1]}  →  /Users/me/Downloads")
        return self._direct

    def youtube(self, url):
        self.youtube_calls.append(url)
        print(f"  🎬 caught  A Clip  →  /Users/me/Movies")
        return self._youtube


def test_a_link_is_queued_with_the_sites_cookies_referer_and_agent():
    """A link behind a login only works with the browser's cookies."""
    adders = Adders()
    reply = browser.handle(
        {"url": "https://e.com/f.zip", "referrer": "https://e.com/page", "cookies": "sid=1", "userAgent": "Brave"},
        adders.direct,
        adders.youtube,
    )
    assert reply["ok"] is True
    assert "f.zip" in reply["message"]
    url, headers = adders.direct_calls[0]
    assert url == "https://e.com/f.zip"
    assert headers == ["Cookie: sid=1", "Referer: https://e.com/page", "User-Agent: Brave"]


def test_empty_header_values_are_not_sent():
    adders = Adders()
    browser.handle({"url": "https://e.com/f.zip", "cookies": "", "referrer": ""}, adders.direct, adders.youtube)
    assert adders.direct_calls[0][1] == []


def test_a_youtube_page_goes_to_yt_dlp_not_aria2():
    adders = Adders()
    reply = browser.handle({"url": "https://youtu.be/abc"}, adders.direct, adders.youtube)
    assert adders.youtube_calls == ["https://youtu.be/abc"]
    assert adders.direct_calls == []
    assert reply["ok"] is True and "A Clip" in reply["message"]


def test_a_spotify_link_points_at_the_terminal():
    """A Spotify match has to be confirmed by a person, which a right-click cannot do."""
    adders = Adders()
    reply = browser.handle(
        {"url": "https://open.spotify.com/track/4uLU6hMCjMI75M1A2tKUQC"}, adders.direct, adders.youtube
    )
    assert reply["ok"] is False
    assert "firelink <url>" in reply["message"]
    assert adders.direct_calls == adders.youtube_calls == []


def test_something_that_is_not_a_link_is_refused():
    adders = Adders()
    reply = browser.handle({"url": "javascript:alert(1)"}, adders.direct, adders.youtube)
    assert reply["ok"] is False
    assert adders.direct_calls == []


def test_a_queue_that_fails_says_so():
    adders = Adders(direct=(1, []))
    reply = browser.handle({"url": "https://e.com/f.zip"}, adders.direct, adders.youtube)
    assert reply["ok"] is False


def test_the_host_answers_on_stdout_with_nothing_else_mixed_in(tmp_path, monkeypatch):
    """Anything printed outside the framing corrupts the channel and the
    browser drops the reply."""
    adders = Adders()
    monkeypatch.setattr(browser, "_adders", lambda cfg: (adders.direct, adders.youtube))
    out = io.BytesIO()
    assert browser.host_main(_framed({"url": "https://e.com/f.zip"}), out, tmp_path / "config.toml", tmp_path) == 0
    assert _reply(out)["ok"] is True


def test_a_host_that_crashes_still_answers_and_logs_why(tmp_path, monkeypatch):
    def broken(cfg):
        raise RuntimeError("daemon on fire")

    monkeypatch.setattr(browser, "_adders", broken)
    out = io.BytesIO()
    browser.host_main(_framed({"url": "https://e.com/f.zip"}), out, tmp_path / "config.toml", tmp_path)
    assert _reply(out) == {"ok": False, "message": "daemon on fire"}
    assert "RuntimeError" in (tmp_path / "browser.log").read_text()


@pytest.fixture
def support(tmp_path):
    root = tmp_path / "Application Support"
    (root / "BraveSoftware" / "Brave-Browser").mkdir(parents=True)
    (root / "Google" / "Chrome").mkdir(parents=True)
    return root


def test_install_connects_every_chromium_browser_that_is_there(support, tmp_path):
    share = tmp_path / "share"
    found = browser.install("/opt/homebrew/bin/firelink", support, share)
    assert found == ["Brave", "Chrome"]
    manifest = json.loads(
        (support / "BraveSoftware" / "Brave-Browser" / "NativeMessagingHosts" / f"{browser.HOST_NAME}.json").read_text()
    )
    assert manifest["allowed_origins"] == [f"chrome-extension://{browser.EXTENSION_ID}/"]
    shim = manifest["path"]
    assert "/opt/homebrew/bin/firelink" in open(shim).read()
    assert (share / "browser-extension" / "manifest.json").exists()
    assert not (support / "Microsoft Edge").exists()


def test_the_pinned_key_gives_the_id_the_host_allows():
    """The host only answers the extension whose id it names. Chrome derives
    that id from the key in the manifest, so the two must agree."""
    manifest = json.loads(browser.extension_source().joinpath("manifest.json").read_text())
    assert browser.id_from_key(manifest["key"]) == browser.EXTENSION_ID


def test_uninstall_removes_what_install_wrote(support, tmp_path):
    share = tmp_path / "share"
    browser.install("/usr/local/bin/firelink", support, share)
    browser.uninstall(support, share)
    assert not list(support.rglob(f"{browser.HOST_NAME}.json"))
    assert not (share / "browser-host").exists()


def test_status_names_the_connected_browsers(support, tmp_path):
    share = tmp_path / "share"
    assert browser.connected(support) == []
    browser.install("/usr/local/bin/firelink", support, share)
    assert browser.connected(support) == ["Brave", "Chrome"]


def test_shim_exports_homebrew_path_and_quotes_command():
    shim = browser._shim("/opt/my 'apps'/firelink")
    assert "export PATH=" in shim
    assert "/opt/homebrew/bin" in shim
    assert "/usr/local/bin" in shim
    assert "exec '/opt/my '\"'\"'apps'\"'\"'/firelink' browser-host" in shim


def test_handle_rejects_local_torrent_path(tmp_path):
    local = tmp_path / "x.torrent"
    local.write_bytes(b"d")
    adders = Adders()
    reply = browser.handle({"url": str(local)}, adders.direct, adders.youtube)
    assert reply["ok"] is False
    assert adders.direct_calls == []


def test_headers_strip_crlf_and_ignore_non_strings():
    assert browser._headers({"cookies": "a=1\r\nX-Evil: 2", "referrer": 123, "userAgent": "UA\x00"}) == [
        "Cookie: a=1X-Evil: 2",
        "User-Agent: UA",
    ]


def test_truncated_message_returns_none():
    stream = io.BytesIO(struct.pack("<I", 20) + b"{}")
    assert browser.read_message(stream) is None


def test_write_message_truncates_oversized_reply():
    out = io.BytesIO()
    browser.write_message(out, {"ok": False, "message": "x" * (browser.MESSAGE_LIMIT + 5000)})
    raw = out.getvalue()
    size = struct.unpack("<I", raw[:4])[0]
    assert size <= browser.MESSAGE_LIMIT
    assert json.loads(raw[4 : 4 + size])["ok"] is False


def test_ping_reports_connected():
    adders = Adders()
    assert browser.handle({"action": "ping"}, adders.direct, adders.youtube) == {
        "ok": True,
        "message": "connected",
    }
    assert adders.direct_calls == [] and adders.youtube_calls == []


def test_handle_forwards_sanitized_filename_and_media_headers():
    seen = {}

    def direct(url, headers, filename=""):
        seen["direct"] = (url, headers, filename)
        return 0, ["g1"]

    def youtube(url, headers=()):
        seen["youtube"] = (url, headers)
        return True

    browser.handle(
        {"url": "https://e.com/download?id=1", "filename": "report.pdf", "referrer": "https://e.com"},
        direct,
        youtube,
    )
    assert seen["direct"] == ("https://e.com/download?id=1", ["Referer: https://e.com"], "report.pdf")

    browser.handle(
        {"url": "https://e.com/download?id=2", "filename": "../evil.pdf"},
        direct,
        youtube,
    )
    assert seen["direct"][2] == ""

    browser.handle(
        {"url": "https://youtu.be/abc", "cookies": "sid=9"},
        direct,
        youtube,
    )
    assert seen["youtube"] == ("https://youtu.be/abc", ["Cookie: sid=9"])


def test_install_supports_firefox_manifest(tmp_path):
    support = tmp_path / "Application Support"
    (support / "Mozilla").mkdir(parents=True)
    share = tmp_path / "share"
    found = browser.install("/opt/homebrew/bin/firelink", support, share)
    assert found == ["Firefox"]
    manifest = json.loads(
        (support / "Mozilla" / "NativeMessagingHosts" / f"{browser.HOST_NAME}.json").read_text()
    )
    assert manifest["allowed_extensions"] == [browser.FIREFOX_ID]
    assert "allowed_origins" not in manifest
    assert browser.connected(support) == ["Firefox"]
    browser.uninstall(support, share)
    assert browser.connected(support) == []


def test_browser_direct_skips_duplicate(monkeypatch, tmp_path, capsys):
    from firelink import daemon, history

    existing = tmp_path / "dup.iso"
    existing.write_bytes(b"0123456789")
    history.append(
        {
            "ts": 1,
            "name": "dup.iso",
            "bytes": 10,
            "path": str(existing),
            "url": "https://e.com/dup.iso",
            "status": "ok",
        },
        config.STATE_DIR / "history.jsonl",
    )

    class FakeClient:
        def tell_active(self):
            return []

        def tell_waiting(self):
            return []

    monkeypatch.setattr(daemon, "ensure_running", lambda cfg: FakeClient())
    direct, _youtube = browser._adders(config.defaults())
    rc, gids = direct("https://e.com/dup.iso", [])
    assert (rc, gids) == (1, [])
    assert "already there" in capsys.readouterr().out


def test_handle_marks_skipped_duplicates():
    def direct(url, headers, filename=""):
        print("skipped dup.iso — already there; run `firelink <url>` to choose")
        return 1, []

    reply = browser.handle({"url": "https://e.com/dup.iso"}, direct, lambda u: False)
    assert reply["ok"] is False
    assert reply["skipped"] is True


def test_read_message_rejects_oversized_and_non_dict():
    with pytest.raises(ValueError):
        browser.read_message(io.BytesIO(struct.pack("<I", browser.MESSAGE_LIMIT + 1)))
    assert browser.read_message(_framed(["not", "a", "dict"])) is None


def test_host_main_empty_stdin_writes_nothing(tmp_path):
    out = io.BytesIO()
    assert browser.host_main(io.BytesIO(b""), out, tmp_path / "config.toml", tmp_path) == 0
    assert out.getvalue() == b""


def test_linux_browser_targets_install_and_uninstall(tmp_path, monkeypatch):
    monkeypatch.setattr(browser.sys, "platform", "linux")
    linux_cfg = tmp_path / ".config"
    mozilla = tmp_path / ".mozilla"
    (linux_cfg / "google-chrome").mkdir(parents=True)
    mozilla.mkdir(parents=True)
    share = tmp_path / "share"

    found = browser.install("/usr/bin/firelink", support=linux_cfg, share=share, home=mozilla)
    assert found == ["Chrome", "Firefox"]
    assert browser.connected(support=linux_cfg, home=mozilla) == ["Chrome", "Firefox"]
    ff = json.loads((mozilla / "native-messaging-hosts" / f"{browser.HOST_NAME}.json").read_text())
    assert ff["allowed_extensions"] == [browser.FIREFOX_ID]
    browser.uninstall(support=linux_cfg, share=share, home=mozilla)
    assert browser.connected(support=linux_cfg, home=mozilla) == []


def test_cmd_browser_branches(tmp_path, monkeypatch, capsys):
    support = tmp_path / "support"
    share = tmp_path / "share"
    (support / "Mozilla").mkdir(parents=True)
    monkeypatch.setattr(browser.sys, "platform", "darwin")
    monkeypatch.setattr(browser, "_command", lambda: "")
    assert browser.cmd_browser(["install"], support=support, share=share) == 1
    monkeypatch.setattr(browser, "_command", lambda: "/opt/homebrew/bin/firelink")
    assert browser.cmd_browser(["install"], support=support, share=share) == 0
    assert "about:debugging" in capsys.readouterr().out
    assert browser.cmd_browser(["status"], support=support, share=share) == 0
    assert "Firefox" in capsys.readouterr().out
    assert browser.cmd_browser(["uninstall"], support=support, share=share) == 0
    assert browser.cmd_browser(["bogus"], support=support, share=share) == 1
