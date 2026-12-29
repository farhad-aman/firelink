from collections import deque
from dataclasses import asdict

import pytest

from firelink import ytrun
from firelink.youtube import DEFAULTS

DEFAULTS_DICT = asdict(DEFAULTS)


def test_rate_needs_two_samples_before_it_claims_anything():
    samples = deque()
    assert ytrun.rate(samples, 0, now=0.0) == 0


def test_rate_measures_across_the_window_not_one_poll():
    """One poll against the last reads zero whenever a poll lands between
    aria2's flushes, which is most of them."""
    samples = deque()
    ytrun.rate(samples, 0, now=0.0)
    ytrun.rate(samples, 0, now=0.5)          # flush has not landed yet
    got = ytrun.rate(samples, 3_000_000, now=1.0)
    assert got == 3_000_000


def test_rate_forgets_samples_older_than_the_window():
    samples = deque()
    ytrun.rate(samples, 0, now=0.0)
    ytrun.rate(samples, 1_000_000, now=10.0)
    ytrun.rate(samples, 2_000_000, now=11.0)
    assert samples[0][0] >= 10.0 - ytrun.WINDOW


def test_rate_of_a_stalled_download_decays_to_zero():
    samples = deque()
    ytrun.rate(samples, 5_000_000, now=0.0)
    for tick in range(1, 12):
        got = ytrun.rate(samples, 5_000_000, now=float(tick))
    assert got == 0


def test_rate_never_goes_negative_if_bytes_vanish():
    samples = deque()
    ytrun.rate(samples, 9_000_000, now=0.0)
    assert ytrun.rate(samples, 1_000, now=1.0) == 0


def test_reported_speed_reads_aria2s_own_rate(tmp_path):
    log = tmp_path / "job.log"
    log.write_text("[#853350 13MiB/14MiB(91%) CN:3 DL:1.4MiB]\n")
    assert ytrun.reported_speed(log) == int(1.4 * 1024 * 1024)


def test_reported_speed_takes_the_most_recent_line(tmp_path):
    log = tmp_path / "job.log"
    log.write_text(
        "[#1 1MiB/14MiB(7%) CN:3 DL:9.0MiB]\n"
        "[#1 8MiB/14MiB(57%) CN:3 DL:2.5MiB]\n"
    )
    assert ytrun.reported_speed(log) == int(2.5 * 1024 * 1024)


def test_reported_speed_handles_kilobytes(tmp_path):
    log = tmp_path / "job.log"
    log.write_text("[#1 1MiB/14MiB(7%) CN:1 DL:512KiB]\n")
    assert ytrun.reported_speed(log) == 512 * 1024


def test_reported_speed_is_minus_one_when_aria2_said_nothing(tmp_path):
    log = tmp_path / "job.log"
    log.write_text("[youtube] Extracting URL\n")
    assert ytrun.reported_speed(log) == -1


def test_reported_speed_of_a_missing_log_is_minus_one(tmp_path):
    assert ytrun.reported_speed(tmp_path / "nope.log") == -1


def test_last_error_prefers_the_error_line(tmp_path):
    log = tmp_path / "job.log"
    log.write_text(
        "[youtube] Extracting URL: https://youtu.be/x\n"
        "[youtube] x: Downloading webpage\n"
        "ERROR: [youtube] x: Sign in to confirm you're not a bot. Use --cookies\n"
    )
    assert "Sign in to confirm" in ytrun.last_error(log)
    assert not ytrun.last_error(log).startswith("ERROR:")


def test_last_error_falls_back_to_the_final_line(tmp_path):
    log = tmp_path / "job.log"
    log.write_text("something went sideways\n")
    assert ytrun.last_error(log) == "something went sideways"


def test_last_error_of_a_missing_log_is_empty(tmp_path):
    assert ytrun.last_error(tmp_path / "nope.log") == ""


def test_last_error_of_an_empty_log_is_empty(tmp_path):
    log = tmp_path / "job.log"
    log.write_text("")
    assert ytrun.last_error(log) == ""


def test_last_error_is_capped(tmp_path):
    log = tmp_path / "job.log"
    log.write_text("ERROR: " + "x" * 5000)
    assert len(ytrun.last_error(log)) <= 300


def test_the_supervisor_stands_down_when_the_job_is_paused():
    """Pausing must not be recorded as a failure — the dashboard resumes from
    the record, and an errored job would offer retry instead."""
    assert ytrun.stand_down("paused") is True


def test_the_supervisor_stands_down_when_the_job_is_cancelled():
    assert ytrun.stand_down("cancelled") is True


def test_the_supervisor_keeps_going_while_the_job_is_active():
    assert ytrun.stand_down("active") is False


def test_a_probe_that_times_out_is_not_reported_as_a_blank_answer(monkeypatch):
    """Empty strings read as 'nothing to check', which silently skips the
    duplicate prompt and leaves the row with no title, size or progress."""
    import subprocess

    def die(*a, **k):
        raise subprocess.TimeoutExpired("yt-dlp", 60)

    monkeypatch.setattr(ytrun.subprocess, "run", die)
    with pytest.raises(ytrun.ProbeFailed):
        ytrun.probe({"url": "https://youtu.be/x", "choices": DEFAULTS_DICT, "dir": "/tmp"})


def test_a_probe_that_cannot_start_also_raises(monkeypatch):
    def die(*a, **k):
        raise OSError("yt-dlp not runnable")

    monkeypatch.setattr(ytrun.subprocess, "run", die)
    with pytest.raises(ytrun.ProbeFailed):
        ytrun.probe({"url": "https://youtu.be/x", "choices": DEFAULTS_DICT, "dir": "/tmp"})


def test_the_probe_timeout_is_configurable(monkeypatch):
    """Resolving a filtered link through a proxy ranges from 20s to minutes, so
    the cap has to be tunable rather than baked in at 60."""
    seen = {}

    class Done:
        stdout = "clip\n/tmp/clip.mp4\n99\n"

    monkeypatch.setattr(
        ytrun.subprocess, "run", lambda *a, **k: seen.update(k) or Done()
    )
    ytrun.probe(
        {"url": "https://youtu.be/x", "choices": DEFAULTS_DICT, "dir": "/tmp"}, timeout=300
    )
    assert seen["timeout"] == 300


def test_the_default_probe_timeout_survives_a_slow_proxy():
    assert ytrun.PROBE_TIMEOUT >= 180


def test_a_finished_youtube_download_runs_the_completion_hook(tmp_path, monkeypatch):
    """Same contract as an aria2 download: yt-dlp jobs never reached the hook
    because they finish on a completely different code path."""
    from firelink import config, ytjob
    from firelink.youtube import DEFAULTS

    seen = []
    monkeypatch.setattr(ytrun, "after_complete", lambda cfg, record, state: seen.append(record))
    monkeypatch.setattr(ytrun.history, "append", lambda record, log: None)

    state = tmp_path / "yt"
    dest = tmp_path / "out"
    dest.mkdir(parents=True)
    landed = dest / "clip.mp4"
    landed.write_bytes(b"x" * 64)

    job = ytjob.new_job("https://youtu.be/x", dest, DEFAULTS)
    ytjob.save(state, job)
    ytjob.result_marker(state, job).write_text(str(landed))

    base = config.defaults()
    cfg = config.replace(base, general=config.replace(base.general, notify=False))
    ytrun.finalize(state, job, 0, cfg)

    assert seen and seen[0]["path"] == str(landed)
    assert seen[0]["category"] == "video"


def test_a_failed_youtube_download_does_not_run_the_hook(tmp_path, monkeypatch):
    from firelink import config, ytjob
    from firelink.youtube import DEFAULTS

    seen = []
    monkeypatch.setattr(ytrun, "after_complete", lambda cfg, record, state: seen.append(record))

    job = ytjob.new_job("https://youtu.be/x", tmp_path / "out", DEFAULTS)
    ytjob.save(tmp_path / "yt", job)
    ytrun.finalize(tmp_path / "yt", job, 1, config.defaults())
    assert seen == []


def test_a_crashing_supervisor_records_why_and_gives_its_slot_back(tmp_path, monkeypatch):
    """The supervisor's stderr goes nowhere. A crash in finalize left the job
    "active" until it was reaped as "nothing is downloading this", with the
    finished file on disk and no clue anywhere."""
    from firelink import config, youtube, ytjob, ytqueue, ytrun

    yard = tmp_path / "yt"
    job = ytjob.new_job("https://youtu.be/x", tmp_path, youtube.DEFAULTS)
    path = ytjob.save(yard, job)
    ytqueue.hold_slot(yard, job["id"])
    monkeypatch.setattr(ytrun, "load", config.defaults)
    monkeypatch.setattr(ytrun, "hand_over", lambda state, job_id, cap: ytqueue.release(state, job_id))

    def explode(state, job, cfg):
        raise RuntimeError("cover art server hung up")

    monkeypatch.setattr(ytrun, "_run", explode)
    assert ytrun.main([str(path)]) == 1
    saved = ytjob.read(path)
    assert saved["status"] == "error"
    assert "cover art server hung up" in saved["error"]
    assert "RuntimeError" in (yard / f"{job['id']}.log").read_text()
    assert ytqueue.running(yard) == 0


def test_run_skips_probe_when_already_probed(tmp_path, monkeypatch):
    from firelink import config, youtube, ytjob

    yard = tmp_path / "yt"
    job = ytjob.new_job("https://youtu.be/x", tmp_path / "dest", youtube.DEFAULTS)
    job.update(title="", total=0, probed=True)
    ytjob.save(yard, job)

    class DoneProc:
        pid = 1
        returncode = 1

        def poll(self):
            return 1

    monkeypatch.setattr(ytrun, "probe", lambda *a, **k: pytest.fail("probed twice"))
    monkeypatch.setattr(ytrun.subprocess, "Popen", lambda *a, **k: DoneProc())
    monkeypatch.setattr(ytrun, "finalize", lambda *a, **k: job)
    ytrun._run(yard, dict(job), config.defaults())


def test_stop_escalates_to_sigkill_on_timeout(monkeypatch):
    import signal
    import subprocess

    signals = []

    class HungProc:
        pid = 4242

        def __init__(self):
            self.waits = 0

        def terminate(self):
            signals.append("terminate")

        def wait(self, timeout=None):
            self.waits += 1
            if self.waits == 1:
                raise subprocess.TimeoutExpired("yt-dlp", timeout)
            return 0

        def kill(self):
            signals.append("kill")

    monkeypatch.setattr(ytrun.ytjob, "stop_tree", lambda pid: signals.append(("stop_tree", pid)))
    monkeypatch.setattr(ytrun.os, "killpg", lambda pid, sig: signals.append(("killpg", pid, sig)))
    ytrun._stop(HungProc())
    assert ("killpg", 4242, signal.SIGKILL) in signals


def test_effective_limit_picks_tighter_rate(tmp_path, monkeypatch):
    from firelink import config, schedule

    yard = tmp_path / "yt"
    yard.mkdir()
    base = config.defaults()
    cfg = config.replace(base, limits=config.replace(base.limits, per_download="2M"))

    monkeypatch.setattr(schedule, "effective", lambda state, c, m: ("500K", "override"))
    assert ytrun._effective_limit(yard, cfg) == "500K"
    monkeypatch.setattr(schedule, "effective", lambda state, c, m: ("5M", "override"))
    assert ytrun._effective_limit(yard, cfg) == "2M"
    monkeypatch.setattr(schedule, "effective", lambda state, c, m: ("0", "none"))
    assert ytrun._effective_limit(yard, cfg) == "2M"


def test_finalize_clears_stored_headers(tmp_path, monkeypatch):
    from firelink import config, youtube, ytjob

    yard = tmp_path / "yt"
    dest = tmp_path / "dest"
    dest.mkdir()
    landed = dest / "clip.mp4"
    landed.write_bytes(b"video")
    job = ytjob.new_job("https://youtu.be/x", dest, youtube.DEFAULTS, headers=["Cookie: sid=secret"])
    ytjob.save(yard, job)
    ytjob.result_marker(yard, job).write_text(f"{landed}\n")

    monkeypatch.setattr(ytrun, "after_complete", lambda *a, **k: None)
    monkeypatch.setattr(ytrun, "notify", lambda *a, **k: None)
    ytrun.finalize(yard, job, 0, config.defaults())
    saved = ytjob.read(yard / f"{job['id']}.json")
    assert saved["headers"] == []


def test_reported_progress_parses_exact_and_human_readable_lines(tmp_path):
    log = tmp_path / "job.log"
    log.write_text("[#ca34bd 2097152B/4194304B(50%) CN:16 DL:1718977B ETA:1s]\n")
    assert ytrun.reported_progress(log) == (2097152, 4194304, False)
    assert ytrun.reported_speed(log) == 1718977

    log.write_text("[#b82ea9 490MiB/3.1GiB(15%) CN:16 DL:7.7MiB ETA:5m53s]\n")
    assert ytrun.reported_progress(log) == (490 * 1024**2, int(3.1 * 1024**3), False)


def test_reported_progress_ignores_initial_zero_line(tmp_path):
    log = tmp_path / "job.log"
    log.write_text("[#b82ea9 0B/0B CN:1 DL:0B]\n")
    assert ytrun.reported_progress(log) == (-1, 0, False)


def test_reported_progress_and_speed_reset_after_stream_boundary(tmp_path):
    log = tmp_path / "job.log"
    log.write_text(
        "[#d60854 29MiB/29MiB(98%) CN:1 DL:2.9MiB]\n"
        "[download] 100% of   29.51MiB in 00:00:12 at 2.45MiB/s\n"
        "[download] Destination: /tmp/clip.f251.webm\n"
    )
    assert ytrun.reported_progress(log) == (-1, 0, False)
    assert ytrun.reported_speed(log) == -1


def test_reported_progress_detects_merger_and_clears_speed(tmp_path):
    log = tmp_path / "job.log"
    log.write_text(
        "[#3bf515 17MiB/17MiB(99%) CN:1 DL:1.2MiB]\n"
        "[download] 100% of   17.95MiB in 00:00:13 at 1.35MiB/s\n"
        '[Merger] Merging formats into "/tmp/clip.mp4"\n'
    )
    assert ytrun.reported_progress(log) == (-1, 0, True)
    assert ytrun.reported_speed(log) == -1


def test_run_combines_completed_stream_with_aria2_log_progress(tmp_path, monkeypatch):
    from firelink import config, youtube, ytjob

    yard = tmp_path / "yt"
    job = ytjob.new_job("https://youtu.be/x", tmp_path / "dest", youtube.DEFAULTS)
    job["probed"] = True
    ytjob.save(yard, job)

    scratch = ytjob.scratch_dir(yard, job)
    scratch.mkdir(parents=True)
    (scratch / "clip.f401.mp4").write_bytes(b"v" * 1000)
    part = scratch / "clip.f328.m4a.part"
    with open(part, "wb") as fh:
        fh.seek(10 * 1024 * 1024)
        fh.write(b"a" * 4096)
    (scratch / "clip.f328.m4a.part.aria2").write_bytes(b"ctrl")

    log = yard / f"{job['id']}.log"
    seen = {}

    class TwoPollProc:
        pid = 1
        returncode = 0

        def __init__(self):
            self.calls = 0

        def poll(self):
            self.calls += 1
            if self.calls == 1:
                return None
            seen["mid"] = ytjob.read(yard / f"{job['id']}.json")
            return 0

    def fake_popen(*a, **k):
        log.write_text("[#abc123 200B/500B(40%) CN:4 DL:100B ETA:3s]\n")
        return TwoPollProc()

    monkeypatch.setattr(ytrun.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(ytrun, "POLL", 0.0)
    monkeypatch.setattr(ytrun, "finalize", lambda *a, **k: job)
    ytrun._run(yard, dict(job), config.defaults())

    assert seen["mid"]["done"] == 1200
    assert seen["mid"]["total"] == 1500
    assert seen["mid"]["speed"] == 100


def test_run_holds_done_at_total_and_zeroes_speed_while_merging(tmp_path, monkeypatch):
    from firelink import config, youtube, ytjob

    yard = tmp_path / "yt"
    job = ytjob.new_job("https://youtu.be/x", tmp_path / "dest", youtube.DEFAULTS)
    job.update(probed=True, total=5000, done=4900, speed=999)
    ytjob.save(yard, job)

    log = yard / f"{job['id']}.log"
    seen = {}

    class TwoPollProc:
        pid = 1
        returncode = 0

        def __init__(self):
            self.calls = 0

        def poll(self):
            self.calls += 1
            if self.calls == 1:
                return None
            seen["mid"] = ytjob.read(yard / f"{job['id']}.json")
            return 0

    def fake_popen(*a, **k):
        log.write_text(
            "[#abc123 4900B/5000B(98%) CN:1 DL:999B]\n"
            "[download] 100% of 5000B in 00:00:05\n"
            '[Merger] Merging formats into "/tmp/clip.mp4"\n'
        )
        return TwoPollProc()

    monkeypatch.setattr(ytrun.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(ytrun, "POLL", 0.0)
    monkeypatch.setattr(ytrun, "finalize", lambda *a, **k: job)
    ytrun._run(yard, dict(job), config.defaults())

    assert seen["mid"]["done"] == 5000
    assert seen["mid"]["total"] == 5000
    assert seen["mid"]["speed"] == 0
