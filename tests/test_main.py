import pytest

from firelink import __main__ as entry
from firelink.rpc import Aria2Error, Aria2Unreachable


def test_help_exits_clean(capsys):
    assert entry.main(["--help"]) == 0
    assert "download manager" in capsys.readouterr().out


def test_unreachable_daemon_prints_a_message_not_a_traceback(monkeypatch, capsys):
    monkeypatch.setattr(entry, "_run", lambda _a: (_ for _ in ()).throw(Aria2Unreachable("boom")))
    assert entry.main(["ls"]) == 1
    err = capsys.readouterr().err
    assert "firelink: boom" in err
    assert "Traceback" not in err


def test_rpc_fault_prints_a_message_not_a_traceback(monkeypatch, capsys):
    def boom(_a):
        raise Aria2Error(1, "Unauthorized")

    monkeypatch.setattr(entry, "_run", boom)
    assert entry.main(["ls"]) == 1
    err = capsys.readouterr().err
    assert "Unauthorized" in err
    assert "Traceback" not in err


class StubClient:
    def add_uri(self, uris, options):
        return "gidX"


def _wire(monkeypatch, tmp_path, isatty, calls):
    from firelink import cli, config, daemon

    monkeypatch.setattr(entry, "CONFIG_FILE", tmp_path / "config.toml")
    monkeypatch.setattr(config, "STATE_DIR", tmp_path)
    monkeypatch.setattr(daemon, "ensure_running", lambda *a, **k: StubClient())
    monkeypatch.setattr(daemon, "bump_generation", lambda *a, **k: 1)
    monkeypatch.setattr(cli, "cmd_add", lambda *a, **k: (0, ["gidX"]))
    monkeypatch.setattr("sys.stdout.isatty", lambda: isatty)

    def fake_tui(cfg, client, state=None, initial=None):
        calls.append({"cfg": cfg, "client": client, "state": state, "initial": initial})
        return 0

    monkeypatch.setattr(entry, "run_tui", fake_tui)


def test_url_with_a_tty_opens_the_unified_dashboard(monkeypatch, tmp_path):
    calls = []
    _wire(monkeypatch, tmp_path, True, calls)
    assert entry.main(["https://e.com/a.iso"]) == 0
    assert len(calls) == 1
    assert calls[0]["initial"].urls == ("https://e.com/a.iso",)


def test_url_without_a_tty_queues_without_opening_dashboard(monkeypatch, tmp_path):
    calls = []
    _wire(monkeypatch, tmp_path, False, calls)
    assert entry.main(["https://e.com/a.iso"]) == 0
    assert calls == []


@pytest.mark.parametrize("flag", ["-d", "--detach", "--no-preview"])
def test_detach_flag_suppresses_dashboard(monkeypatch, tmp_path, flag):
    calls = []
    _wire(monkeypatch, tmp_path, True, calls)
    assert entry.main([flag, "https://e.com/a.iso"]) == 0
    assert calls == []


def test_detach_flag_is_not_treated_as_a_url(monkeypatch, tmp_path):
    from firelink import cli

    seen = []
    calls = []
    _wire(monkeypatch, tmp_path, True, calls)

    def record(urls, *args, **kwargs):
        seen.append(urls)
        return 0, ["gidX"]

    monkeypatch.setattr(cli, "cmd_add", record)
    entry.main(["-d", "https://e.com/a.iso"])
    assert seen == [["https://e.com/a.iso"]]


def test_bad_url_in_interactive_mode_returns_one_without_opening_dashboard(
    monkeypatch, tmp_path, capsys
):
    calls = []
    _wire(monkeypatch, tmp_path, True, calls)
    assert entry.main(["oops"]) == 1
    assert calls == []
    assert "not a URL" in capsys.readouterr().err


def test_mixed_valid_and_bad_url_rejected_before_opening_dashboard(monkeypatch, tmp_path):
    calls = []
    _wire(monkeypatch, tmp_path, True, calls)
    assert entry.main(["https://e.com/a.iso", "oops"]) == 1
    assert calls == []


def test_ctrl_c_returns_130(monkeypatch):
    def boom(_a):
        raise KeyboardInterrupt

    monkeypatch.setattr(entry, "_run", boom)
    assert entry.main(["ls"]) == 130


def test_proxy_header_checksum_and_dir_reach_initial_add(monkeypatch, tmp_path):
    calls = []
    _wire(monkeypatch, tmp_path, True, calls)
    digest = "sha256=" + "a" * 64
    assert (
        entry.main(
            [
                "-p",
                "-o",
                str(tmp_path / "dest"),
                "-H",
                "Referer: https://x/",
                "-c",
                digest,
                "https://e.com/a.iso",
            ]
        )
        == 0
    )
    init = calls[0]["initial"]
    assert init.urls == ("https://e.com/a.iso",)
    assert init.explicit_dir == tmp_path / "dest"
    assert init.proxy is True
    assert init.headers == ("Referer: https://x/",)
    assert init.digest == f"sha-256={'a' * 64}"


def _record_add(monkeypatch, seen):
    from firelink import cli

    def record(urls, cfg, client, explicit_dir, chosen=None, proxy=False,
               decisions=None, headers=None, digest=""):
        seen["urls"] = urls
        seen["proxy"] = proxy
        seen["headers"] = headers
        seen["dir"] = explicit_dir
        seen["digest"] = digest
        return 0, ["gidX"]

    monkeypatch.setattr(cli, "cmd_add", record)


def test_detached_proxy_flag_reaches_cmd_add(monkeypatch, tmp_path):
    seen = {}
    calls = []
    _wire(monkeypatch, tmp_path, True, calls)
    _record_add(monkeypatch, seen)
    entry.main(["-d", "-p", "https://e.com/a.iso"])
    assert seen["proxy"] is True
    assert seen["urls"] == ["https://e.com/a.iso"]
    assert calls == []


def test_long_proxy_flag_is_accepted(monkeypatch, tmp_path):
    seen = {}
    _wire(monkeypatch, tmp_path, True, [])
    _record_add(monkeypatch, seen)
    entry.main(["-d", "--proxy", "https://e.com/a.iso"])
    assert seen["proxy"] is True


def test_without_the_flag_the_proxy_stays_off(monkeypatch, tmp_path):
    seen = {}
    _wire(monkeypatch, tmp_path, True, [])
    _record_add(monkeypatch, seen)
    entry.main(["-d", "https://e.com/a.iso"])
    assert seen["proxy"] is False


def test_a_youtube_url_opens_the_unified_dashboard(monkeypatch, tmp_path):
    calls = []
    _wire(monkeypatch, tmp_path, True, calls)
    monkeypatch.setattr(entry.ytdlp, "available", lambda: True)
    assert entry.main(["https://youtu.be/abc123"]) == 0
    assert len(calls) == 1
    assert calls[0]["initial"].urls == ("https://youtu.be/abc123",)


def test_a_spotify_url_opens_the_unified_dashboard(monkeypatch, tmp_path):
    calls = []
    _wire(monkeypatch, tmp_path, True, calls)
    monkeypatch.setattr(entry.ytdlp, "available", lambda: True)
    assert entry.main(["https://open.spotify.com/track/xyz"]) == 0
    assert len(calls) == 1
    assert calls[0]["initial"].urls == ("https://open.spotify.com/track/xyz",)


def test_detached_youtube_url_uses_catch_youtube(monkeypatch, tmp_path):
    calls = []
    caught = []
    _wire(monkeypatch, tmp_path, True, calls)
    monkeypatch.setattr(entry.ytdlp, "available", lambda: True)
    monkeypatch.setattr(
        entry.watch,
        "catch_youtube",
        lambda url, cfg, headers=(), state=None, explicit_dir=None, proxy=False: (
            caught.append((url, explicit_dir, proxy, headers)) or True
        ),
    )
    assert (
        entry.main(
            [
                "-d",
                "-p",
                "-o",
                str(tmp_path / "vid"),
                "-H",
                "X-Test: 1",
                "https://youtu.be/abc123",
            ]
        )
        == 0
    )
    assert calls == []
    assert caught == [("https://youtu.be/abc123", tmp_path / "vid", True, ["X-Test: 1"])]


def test_detached_youtube_failure_returns_one(monkeypatch, tmp_path):
    calls = []
    _wire(monkeypatch, tmp_path, True, calls)
    monkeypatch.setattr(entry.ytdlp, "available", lambda: True)
    monkeypatch.setattr(entry.watch, "catch_youtube", lambda *a, **k: False)
    assert entry.main(["-d", "https://youtu.be/abc123"]) == 1
    assert calls == []


def test_missing_yt_dlp_is_reported_plainly(monkeypatch, tmp_path, capsys):
    calls = []
    _wire(monkeypatch, tmp_path, True, calls)
    monkeypatch.setattr(entry.ytdlp, "available", lambda: False)
    assert entry.main(["https://youtu.be/abc123"]) == 1
    err = capsys.readouterr().err
    assert "yt-dlp not found" in err
    assert entry.install.update_command() in err


def test_spotify_without_a_terminal_or_detached_explains_itself(monkeypatch, tmp_path, capsys):
    calls = []
    _wire(monkeypatch, tmp_path, False, calls)
    monkeypatch.setattr(entry.ytdlp, "available", lambda: True)
    assert entry.main(["https://open.spotify.com/track/xyz"]) == 1
    assert "need a terminal" in capsys.readouterr().err

    _wire(monkeypatch, tmp_path, True, calls)
    assert entry.main(["-d", "https://open.spotify.com/track/xyz"]) == 1
    assert "need a terminal" in capsys.readouterr().err


def test_direct_url_with_open_dashboard_queues_without_second_window(
    monkeypatch, tmp_path, capsys
):
    from firelink import instance

    calls = []
    seen = {}
    _wire(monkeypatch, tmp_path, True, calls)
    _record_add(monkeypatch, seen)
    monkeypatch.setattr(instance, "holder", lambda state: 4242)
    assert entry.main(["https://e.com/a.iso"]) == 0
    assert calls == []
    assert seen["urls"] == ["https://e.com/a.iso"]
    assert "open firelink window" in capsys.readouterr().out


def test_youtube_url_with_open_dashboard_tells_user_to_press_a(
    monkeypatch, tmp_path, capsys
):
    from firelink import instance

    calls = []
    _wire(monkeypatch, tmp_path, True, calls)
    monkeypatch.setattr(entry.ytdlp, "available", lambda: True)
    monkeypatch.setattr(instance, "holder", lambda state: 4242)
    assert entry.main(["https://youtu.be/abc123"]) == 1
    assert calls == []
    assert "press a in that window" in capsys.readouterr().err


def test_bare_firelink_opens_dashboard(monkeypatch, tmp_path):
    calls = []
    _wire(monkeypatch, tmp_path, True, calls)
    assert entry.main([]) == 0
    assert len(calls) == 1
    assert calls[0]["initial"] is None


def test_history_never_starts_the_daemon(tmp_path, monkeypatch, capsys):
    """Printing the past has nothing to ask aria2, and waiting on a daemon
    start would be a slow surprise for a read-only command."""
    from firelink import config as config_module

    started = []
    monkeypatch.setattr(entry.daemon, "ensure_running", lambda *a, **k: started.append(1))
    monkeypatch.setattr(entry.config, "STATE_DIR", tmp_path, raising=False)
    monkeypatch.setattr(config_module, "STATE_DIR", tmp_path, raising=False)

    assert entry.main(["history"]) == 0
    assert started == []


def test_history_is_a_known_subcommand():
    assert "history" in entry.SUBCOMMANDS


def test_usage_mentions_history():
    assert "firelink history" in entry.USAGE


def test_dash_h_is_collected_and_removed_from_the_urls(monkeypatch):
    seen = {}

    def fake_add(urls, cfg, client, explicit_dir, chosen=None, proxy=False,
                 decisions=None, headers=None, digest=""):
        seen["urls"] = urls
        seen["headers"] = headers
        return 0, []

    monkeypatch.setattr(entry.cli, "cmd_add", fake_add)
    monkeypatch.setattr(entry.daemon, "ensure_running", lambda *a, **k: object())
    monkeypatch.setattr(entry.sys.stdout, "isatty", lambda: False)

    entry.main(["-H", "Referer: https://x/", "-H", "X-A: b", "https://e.com/a.iso"])
    assert seen["urls"] == ["https://e.com/a.iso"]
    assert seen["headers"] == ["Referer: https://x/", "X-A: b"]


def test_dash_h_without_a_value_is_an_error(capsys):
    assert entry.main(["-H"]) == 1
    assert "-H" in capsys.readouterr().err


def test_usage_mentions_the_header_flag():
    assert "-H" in entry.USAGE


def test_the_version_flag_prints_the_version(monkeypatch, capsys):
    monkeypatch.setattr(entry.install, "version", lambda: "0.2.0")
    assert entry.main(["--version"]) == 0
    assert capsys.readouterr().out.strip() == "firelink 0.2.0"


def test_the_version_flag_beats_a_url(monkeypatch, capsys):
    """--version is asked in isolation; nothing should queue behind it."""
    monkeypatch.setattr(entry.install, "version", lambda: "0.2.0")
    assert entry.main(["--version", "https://e.com/a.iso"]) == 0
    assert "0.2.0" in capsys.readouterr().out


def test_the_version_flag_is_documented():
    assert "--version" in entry.USAGE


def test_an_open_old_window_is_reported_not_a_traceback(monkeypatch, capsys):
    from firelink import legacy

    def refuse(*_dirs):
        raise legacy.LegacyInUse("an old `dl` window is open (pid 42)")

    monkeypatch.setattr(legacy, "adopt", refuse)
    assert entry.main(["ls"]) == 1
    err = capsys.readouterr().err
    assert "firelink: an old `dl` window is open (pid 42)" in err
    assert "Traceback" not in err


def test_doctor_runs_without_starting_a_daemon(monkeypatch, tmp_path, capsys):
    from firelink import daemon, doctor

    monkeypatch.setattr(entry, "CONFIG_FILE", tmp_path / "config.toml")
    monkeypatch.setattr(daemon, "ensure_running", lambda *a, **k: pytest.fail("started a daemon"))
    monkeypatch.setattr(doctor, "run_checks", lambda cfg, state, path: [doctor.Check("aria2", "ok", "1.37.0")])
    assert entry.main(["doctor"]) == 0
    assert "aria2" in capsys.readouterr().out


def test_ls_and_kill_do_not_start_a_daemon(monkeypatch, tmp_path, capsys):
    from firelink import daemon

    monkeypatch.setattr(entry, "CONFIG_FILE", tmp_path / "config.toml")
    monkeypatch.setattr(entry.config, "STATE_DIR", tmp_path)
    monkeypatch.setattr(daemon, "connect_if_running", lambda *a, **k: None)
    monkeypatch.setattr(daemon, "ensure_running", lambda *a, **k: pytest.fail("started a daemon"))
    assert entry.main(["ls"]) == 0
    assert entry.main(["kill"]) == 0
    assert "not running" in capsys.readouterr().out


def test_header_with_newline_is_rejected(capsys):
    assert entry.main(["-H", "X-Bad: 1\r\nX-Evil: 2", "https://e.com/a.iso"]) == 1
    assert "newlines" in capsys.readouterr().err


def test_importing_main_does_not_load_textual_or_ytdlp():
    import subprocess
    import sys

    code = (
        "import sys, firelink.__main__; "
        "assert 'textual' not in sys.modules; "
        "assert 'yt_dlp' not in sys.modules"
    )
    done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=False)
    assert done.returncode == 0, done.stderr


def test_yt_cli_commands_pause_resume_rm_without_starting_daemon(tmp_path, monkeypatch):
    from firelink import daemon, youtube, ytjob, ytqueue

    monkeypatch.setattr(entry.config, "STATE_DIR", tmp_path)
    monkeypatch.setattr(daemon, "ensure_running", lambda *a, **k: pytest.fail("started a daemon"))
    yard = tmp_path / "yt"
    job = ytjob.new_job("https://youtu.be/abc", tmp_path / "dest", youtube.DEFAULTS)
    job.update(status="active", pid=0)
    ytjob.save(yard, job)
    ytqueue.hold_slot(yard, job["id"])

    assert entry.main(["pause", job["id"]]) == 0
    assert ytjob.read(yard / f"{job['id']}.json")["status"] == "paused"

    started = []
    monkeypatch.setattr(ytqueue, "spawn", lambda j, s: started.append((j["id"], s)))
    assert entry.main(["resume", job["id"]]) == 0
    assert started == [(job["id"], tmp_path)]

    assert entry.main(["rm", job["id"]]) == 0
    assert not (yard / f"{job['id']}.json").exists()
    assert ytqueue.claims(yard) == []

    assert entry.main(["rm", "yt-missing"]) == 1
    assert entry.main(["rm", "yt-../evil"]) == 1
