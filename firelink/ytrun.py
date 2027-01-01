import json
import os
import re
import signal
import subprocess
import sys
import time
import traceback
from collections import deque
from pathlib import Path

from . import history, routing, schedule, spotflow, youtube, ytjob, ytqueue
from .config import load
from .hook import after_complete, notify

POLL = 0.5
WINDOW = 3.0
PROBE_TIMEOUT = 180
STAND_DOWN = ("cancelled", "paused")


def stand_down(status: str) -> bool:
    """Statuses meaning let go of yt-dlp without calling the download failed.

    The dashboard sets these and waits; terminating yt-dlp ourselves would race
    the poll loop into finalize(), which would record a pause as an error.
    """
    return status in STAND_DOWN


def rate(samples: deque, done: int, now: float | None = None) -> int:
    """Bytes per second over the last few seconds.

    Measuring one poll against the last reads zero whenever a poll lands
    between aria2's flushes to disk, which is most of them.
    """
    moment = time.monotonic() if now is None else now
    samples.append((moment, done))
    while len(samples) > 1 and moment - samples[0][0] > WINDOW:
        samples.popleft()
    if len(samples) < 2:
        return 0
    span = moment - samples[0][0]
    if span <= 0:
        return 0
    return max(int((done - samples[0][1]) / span), 0)


_UNITS = {"B": 1, "K": 1024, "M": 1024**2, "G": 1024**3, "T": 1024**4}
_DL = re.compile(r"DL:\s*([0-9.]+)\s*([BKMGT])i?B?", re.IGNORECASE)
_ARIA_PROGRESS = re.compile(
    r"\[#[0-9a-f]+\s+([0-9.]+)\s*([BKMGT])i?B?/([0-9.]+)\s*([BKMGT])i?B?",
    re.IGNORECASE,
)
_STREAM_BOUNDARY = re.compile(r"(?m)^\[download\] (?:Destination:|100% of\b)")
_POST_PROCESS = re.compile(
    r"(?m)^\[(?:Merger|ExtractAudio|Fixup\w*|EmbedSubtitle|MoveFiles|VideoConvertor|Metadata)\]"
)


def _read_tail(log: Path, tail: int) -> str | None:
    try:
        with open(log, "rb") as fh:
            fh.seek(0, 2)
            fh.seek(max(fh.tell() - tail, 0))
            return fh.read().decode("utf-8", errors="replace")
    except OSError:
        return None


def _parse_size(amount: str, unit: str) -> int:
    try:
        return int(float(amount) * _UNITS[unit.upper()])
    except (ValueError, KeyError):
        return -1


def _after_last_boundary(text: str) -> str:
    last_end = 0
    for pattern in (_STREAM_BOUNDARY, _POST_PROCESS):
        for match in pattern.finditer(text):
            last_end = max(last_end, match.end())
    return text[last_end:]


def _is_post_processing(text: str) -> bool:
    last_stream = max((m.start() for m in _STREAM_BOUNDARY.finditer(text)), default=-1)
    last_post = max((m.start() for m in _POST_PROCESS.finditer(text)), default=-1)
    return last_post > last_stream


def reported_speed(log: Path, tail: int = 4000) -> int:
    """aria2's own rate, from the summary lines it prints into the log.

    Deriving it from file growth reads as bursts, because aria2 flushes to disk
    in chunks rather than continuously.
    """
    text = _read_tail(log, tail)
    if text is None:
        return -1
    found = _DL.findall(_after_last_boundary(text))
    if not found:
        return -1
    amount, unit = found[-1]
    return _parse_size(amount, unit)


def reported_progress(log: Path, tail: int = 16384) -> tuple[int, int, bool]:
    text = _read_tail(log, tail)
    if text is None:
        return (-1, 0, False)
    if _is_post_processing(text):
        return (-1, 0, True)
    found = _ARIA_PROGRESS.findall(_after_last_boundary(text))
    if not found:
        return (-1, 0, False)
    done_amt, done_unit, total_amt, total_unit = found[-1]
    done = _parse_size(done_amt, done_unit)
    total = _parse_size(total_amt, total_unit)
    if done < 0 or total < 0 or (done == 0 and total == 0):
        return (-1, 0, False)
    return (done, total, False)


class ProbeFailed(Exception):
    """The probe never answered.

    Distinct from an empty answer: blank strings read as 'nothing to check',
    which skips the duplicate prompt and leaves the row with no title, size or
    progress — all of it looking like a normal download.
    """


def probe(job: dict, timeout: float = PROBE_TIMEOUT, cfg=None) -> tuple[str, str, int]:
    import tempfile

    headers = ytjob._collect_headers(job, cfg)
    conf_path: Path | None = None
    try:
        if headers:
            fd, raw_path = tempfile.mkstemp(prefix=".firelink-probe-", suffix=".conf")
            os.close(fd)
            conf_path = ytjob.write_headers_conf(Path(raw_path), headers)
            argv = ytjob.probe_command(job, headers_file=conf_path)
        else:
            argv = ytjob.probe_command(job)
        done = subprocess.run(
            argv,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired:
        site = "YouTube" if youtube.is_youtube(job.get("url", "")) else "site"
        raise ProbeFailed(f"{site} did not answer within {int(timeout)}s") from None
    except (OSError, subprocess.SubprocessError) as exc:
        raise ProbeFailed(str(exc)) from None
    finally:
        if conf_path is not None:
            conf_path.unlink(missing_ok=True)
    return ytjob.parse_probe(done.stdout)


def _update(state: Path, job: dict, keep_status: tuple[str, ...] = (), **fields) -> dict:
    merged = ytjob.update(state, job["id"], fields, keep_status)
    job.update(merged if merged is not None else fields)
    return job


def _stop(proc: subprocess.Popen) -> None:
    ytjob.stop_tree(proc.pid)
    proc.terminate()
    try:
        proc.wait(timeout=5)
        return
    except subprocess.TimeoutExpired:
        pass
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except OSError:
        try:
            proc.kill()
        except OSError:
            pass
    try:
        proc.wait(timeout=2)
    except (OSError, subprocess.TimeoutExpired):
        pass


def burn_in(state: Path, job: dict) -> str:
    """Render the subtitle track into the picture, replacing the original."""
    directory = Path(job["dir"])
    video = ytjob.produced_file(state, job)
    if video is None:
        return "no subtitle track to burn in"
    subtitles = ytjob.subtitle_for(directory, ytjob.choices_of(job).sub_lang, video)
    if subtitles is None:
        return "no subtitle track to burn in"
    if not ytjob.burn_in_available():
        return (
            "this ffmpeg has no subtitles filter (built without libass) — "
            "brew install homebrew-ffmpeg/ffmpeg/ffmpeg"
        )
    argv, out = ytjob.burn_command(video, subtitles)
    done = subprocess.run(
        argv, capture_output=True, text=True, check=False, cwd=str(directory)
    )
    if done.returncode != 0 or not out.exists():
        return (done.stderr or "ffmpeg failed").strip().splitlines()[-1][:200]
    out.replace(video)
    subtitles.unlink(missing_ok=True)
    return ""


def last_error(log: Path) -> str:
    """yt-dlp explains itself on stderr; without this the row just says
    'exited 1' and the actual cause is lost."""
    try:
        lines = log.read_text(errors="replace").splitlines()
    except OSError:
        return ""
    for line in reversed(lines):
        if line.startswith(("ERROR:", "WARNING:")):
            return line.split(":", 1)[1].strip()[:300]
    return lines[-1][:300] if lines else ""


def finalize(state: Path, job: dict, code: int, cfg) -> dict:
    if code != 0:
        detail = last_error(state / f"{job['id']}.log")
        return _update(
            state, job, status="error", error=detail or f"yt-dlp exited {code}"
        )

    if ytjob.wants_burn_in(job):
        _update(state, job, status="burning")
        problem = burn_in(state, job)
        if problem:
            return _update(state, job, status="error", error=problem)

    landed = ytjob.produced_file(state, job)
    # Spotify jobs fetch their audio from YouTube, so the details that make the
    # file findable in a library are the ones the job brought with it.
    if job.get(spotflow.DETAILS) and not spotflow.apply_tags(landed, job, cfg):
        with open(state / f"{job['id']}.log", "a", encoding="utf-8") as log:
            log.write(f"\ntags not written to {landed}\n")
    job = _update(
        state,
        job,
        status="complete",
        file=str(landed) if landed else "",
        title=landed.stem if landed else job.get("title", ""),
        done=landed.stat().st_size if landed else job["done"],
        headers=[],
    )
    ytjob.clean_scratch(state, job)
    seconds = max(int(time.time()) - job["started"], 0)
    record = {
        "ts": int(time.time()),
        "name": landed.name if landed else job["url"],
        "bytes": job["done"],
        "seconds": seconds,
        "avg_bps": job["done"] // seconds if seconds else 0,
        "path": job["file"],
        "category": routing.resolve("", landed.name, cfg).category.name if landed else "video",
        "url": job["url"],
        "status": "ok",
        "proxy": bool(job.get("proxy")),
    }
    # The job file is <state>/yt/<id>.json, so the supervisor works out where
    # to write from what it was handed rather than from a global.
    root = state.parent
    history.append(record, root / "history.jsonl")
    if cfg.general.notify:
        notify("Download complete", landed.name if landed else job["url"])
    after_complete(cfg, record, root)
    return job


def main(argv: list[str]) -> int:
    if not argv:
        return 2
    state = Path(argv[0]).resolve().parent
    job = ytjob.read(Path(argv[0]))
    cfg = load()
    # The slot was taken by whoever decided to start this, and that process
    # may already be gone. Keeping it fresh from here is what holds it.
    alive = ytqueue.heartbeat(state, job["id"])
    try:
        return _run(state, job, cfg)
    except Exception as exc:  # noqa: BLE001
        # Nothing is attached to this process: its stderr goes nowhere, so the
        # job's own log and record are the only places a crash can be seen.
        with open(state / f"{job['id']}.log", "a", encoding="utf-8") as log:
            log.write(f"\nsupervisor crashed:\n{traceback.format_exc()}")
        _update(state, job, status="error", error=f"supervisor crashed: {exc}")
        return 1
    finally:
        alive.set()
        # However this ended, including a crash: a slot never given back is
        # one fewer download for as long as firelink runs.
        hand_over(state, job["id"], cfg.general.max_concurrent)


def hand_over(state: Path, job_id: str, cap: int) -> None:
    """Give the slot back and start whatever was waiting for it.

    Every free slot, not just this one: other supervisors may have died without
    releasing theirs, and this is the moment someone is looking.
    """
    ytqueue.release(state, job_id)
    try:
        ytqueue.fill(state.parent, cap)
    except OSError:
        pass


_RATE_UNITS = {"": 1, "K": 1024, "M": 1024**2, "G": 1024**3}


def _rate_bps(rate: str) -> int:
    text = (rate or "").strip().upper()
    if not text or text in ("0", "OFF"):
        return 0
    unit = text[-1] if text[-1] in _RATE_UNITS else ""
    digits = text[:-1] if unit else text
    try:
        return int(digits) * _RATE_UNITS[unit]
    except ValueError:
        return 0


def _effective_limit(state: Path, cfg) -> str:
    global_rate, _why = schedule.effective(state.parent, cfg, schedule.now_minute())
    per_dl = cfg.limits.per_download
    candidates = [r for r in (global_rate, per_dl) if _rate_bps(r) > 0]
    if not candidates:
        return ""
    return min(candidates, key=_rate_bps)


def _call_probe(job: dict, timeout: float, cfg):
    import inspect

    try:
        accepts_cfg = "cfg" in inspect.signature(probe).parameters
    except (TypeError, ValueError):
        accepts_cfg = False
    if accepts_cfg:
        return probe(job, timeout, cfg=cfg)
    return probe(job, timeout)


def _run(state: Path, job: dict, cfg) -> int:
    # Before the probe, which can hold this job at "queued" for minutes: until
    # there is a pid to check, a dead job is indistinguishable from a slow one.
    needs_probe = not (job.get("probed") or (job.get("title") and job.get("total")))
    initial: dict[str, object] = {"supervisor": os.getpid()}
    if needs_probe:
        initial["status"] = "resolving"
    _update(state, job, keep_status=STAND_DOWN, **initial)
    directory = Path(job["dir"])
    directory.mkdir(parents=True, exist_ok=True)

    if needs_probe:
        try:
            title, _filename, total = _call_probe(job, cfg.probe_timeout, cfg)
        except ProbeFailed:
            # Only the row's title and size depend on this; the download itself
            # does not, so a slow answer must not cost the user the download.
            title, total = "", 0
        if title or total:
            _update(state, job, title=title or job.get("title", ""), total=total)

    try:
        current = ytjob.read(state / f"{job['id']}.json")
    except (OSError, json.JSONDecodeError):
        return 0
    if stand_down(current.get("status", "")):
        return 0

    log = state / f"{job['id']}.log"
    log.parent.mkdir(parents=True, exist_ok=True)
    try:
        with open(log, "wb") as sink:
            proc = subprocess.Popen(
                ytjob.command(job, state, cfg=cfg, rate_limit=_effective_limit(state, cfg)),
                stdout=sink,
                stderr=subprocess.STDOUT,
                stdin=subprocess.DEVNULL,
                cwd=str(directory),
                start_new_session=True,
            )
    except OSError as exc:
        _update(state, job, status="error", error=f"yt-dlp not runnable: {exc}")
        return 1

    # A pause pressed during the probe is already in the record.
    _update(state, job, keep_status=STAND_DOWN, status="active", pid=proc.pid)
    scratch = ytjob.scratch_dir(state, job)
    samples: deque[tuple[float, int]] = deque()
    while proc.poll() is None:
        time.sleep(POLL)
        # Still here. A slot is held by being kept fresh, not by a pid.
        ytqueue.touch(state, job["id"])
        try:
            current = ytjob.read(state / f"{job['id']}.json")
        except (OSError, json.JSONDecodeError):
            # The record is how the dashboard says "stop", and deleting it is
            # how it says "stop for good". Writing anything back from here
            # would recreate what was just removed, as a row nothing owns.
            _stop(proc)
            return 0
        if stand_down(current.get("status", "")):
            _stop(proc)
            return 0
        job.update(current)
        stream_done, stream_total, merging = reported_progress(log)
        measured = reported_speed(log)
        if merging:
            done = job.get("total") or job.get("done", 0)
            total = job.get("total", 0)
            speed = 0
        elif stream_done >= 0 and ytjob.has_active_part(scratch):
            finished = ytjob.completed_bytes_on_disk(scratch)
            done = finished + stream_done
            observed = finished + stream_total if stream_total > 0 else 0
            total = max(job.get("total", 0), observed, done)
            speed = measured if measured >= 0 else rate(samples, done)
        else:
            done = ytjob.bytes_on_disk(scratch)
            existing_total = job.get("total", 0)
            total = max(existing_total, done) if existing_total else 0
            speed = measured if measured >= 0 else rate(samples, done)
        fields = {"done": done, "speed": speed}
        if total > job.get("total", 0):
            fields["total"] = total
        _update(state, job, **fields)

    finalize(state, job, proc.returncode, cfg)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
