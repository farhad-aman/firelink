import json
import os
import secrets
import shlex
import shutil
import signal
import stat
import subprocess
import tempfile
import time
from dataclasses import asdict
from pathlib import Path

from . import routing, ytdlp
from .config import Config
from .filelock import held
from .youtube import Choices, build_args, burns_in

SUBTITLE_SUFFIXES = (".vtt", ".srt", ".ass")
_SKIP_SUFFIXES = (".aria2", ".ytdl", ".json", ".tmp")
OUTPUT_TEMPLATE = "%(title)s.%(ext)s"


def new_job(
    url: str,
    directory: Path,
    choices: Choices,
    proxy: str = "",
    cookies_from: str = "",
    headers: list[str] | tuple[str, ...] = (),
) -> dict:
    cleaned_headers = [
        line.replace("\r", "").replace("\n", "").replace("\x00", "")
        for line in headers
    ]
    cleaned_headers = [line for line in cleaned_headers if line.strip()]
    return {
        "id": f"yt-{secrets.token_hex(6)}",
        "url": url,
        "dir": str(directory),
        "choices": asdict(choices),
        "proxy": proxy,
        "cookies_from": cookies_from,
        "headers": cleaned_headers,
        "outname": "",
        "force": False,
        "status": "queued",
        "title": "",
        "pid": 0,
        "supervisor": 0,
        "done": 0,
        "total": 0,
        "speed": 0,
        "file": "",
        "error": "",
        "started": int(time.time()),
    }


def choices_of(job: dict) -> Choices:
    return Choices(**job["choices"])


RECORDS_LOCK = "records.lock"


def save(directory: Path, job: dict) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    target = directory / f"{job['id']}.json"
    with held(directory / RECORDS_LOCK):
        _write(target, job)
    return target


def update(
    directory: Path, job_id: str, fields: dict, keep_status: tuple[str, ...] = ()
) -> dict | None:
    """Merge fields into the record as it is now, or None if it is gone.

    The supervisor and the dashboard both write the record. Saving a copy read
    earlier overwrote what the other wrote in between, a pause among it; and
    saving a record the dashboard had deleted brought the row back.
    """
    target = directory / f"{job_id}.json"
    with held(directory / RECORDS_LOCK):
        try:
            current = read(target)
        except (OSError, json.JSONDecodeError):
            return None
        if current.get("status") in keep_status:
            fields = {k: v for k, v in fields.items() if k != "status"}
        current.update(fields)
        _write(target, current)
    return current


def _write(target: Path, job: dict) -> None:
    # A staging name of its own per write: a shared one let one writer's
    # rename carry off another's half-written file.
    handle, staging = tempfile.mkstemp(dir=target.parent, prefix=f".{target.name}.")
    with os.fdopen(handle, "w", encoding="utf-8") as fh:
        fh.write(json.dumps(job, ensure_ascii=False))
    os.replace(staging, target)


def read(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def list_jobs(directory: Path) -> list[dict]:
    if not directory.is_dir():
        return []
    jobs = []
    for path in sorted(directory.glob("yt-*.json")):
        try:
            jobs.append(read(path))
        except (OSError, json.JSONDecodeError):
            continue
    return jobs


def scratch_dir(state: Path, job: dict) -> Path:
    """Fragments live here, never in the destination: two jobs sharing a folder
    would otherwise be indistinguishable from each other's leftovers."""
    return state / f"{job['id']}.part"


def result_marker(state: Path, job: dict) -> Path:
    return state / f"{job['id']}.final"


def headers_conf(state: Path, job: dict) -> Path:
    return state / f"{job['id']}.headers.conf"


def write_headers_conf(path: Path, headers: list[str]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    content = "".join(f"--add-header {shlex.quote(line)}\n" for line in headers if line.strip())
    fd, staging = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        os.chmod(staging, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(content)
        os.replace(staging, path)
    except Exception:
        Path(staging).unlink(missing_ok=True)
        raise
    return path


def _collect_headers(job: dict, cfg: Config | None) -> list[str]:
    found: list[str] = []
    if cfg is not None:
        found.extend(routing.header_lines(routing.headers_for(job["url"], cfg)))
    for line in job.get("headers") or ():
        cleaned = str(line).replace("\r", "").replace("\n", "").replace("\x00", "")
        if cleaned.strip():
            found.append(cleaned)
    return found


def command(
    job: dict, state: Path, cfg: Config | None = None, rate_limit: str = ""
) -> list[str]:
    """yt-dlp invocation for this job, transfers delegated to aria2c."""
    argv = [ytdlp.binary(), "--newline", "--no-colors", "--ignore-errors"]
    if cfg is None:
        argv += ["--downloader", "aria2c"]
        argv += ["--downloader-args", "aria2c:-x16 -s16 -k1M --summary-interval=1 --human-readable=false"]
    else:
        cap = rate_limit if rate_limit not in ("", "0") else cfg.limits.per_download
        if shutil.which("aria2c") is not None:
            aria_args = (
                f"-x{cfg.limits.connections} -s{cfg.limits.splits} "
                f"-k{cfg.limits.min_split} --summary-interval=1 --human-readable=false"
            )
            if cap not in ("", "0"):
                aria_args += f" --max-download-limit={cap}"
            argv += ["--downloader", "aria2c", "--downloader-args", f"aria2c:{aria_args}"]
        elif cap not in ("", "0"):
            argv += ["--limit-rate", cap]
    headers = _collect_headers(job, cfg)
    if headers:
        conf_path = write_headers_conf(headers_conf(state, job), headers)
        argv += ["--config-locations", str(conf_path)]
    if job.get("proxy"):
        argv += ["--proxy", job["proxy"]]
    if job.get("cookies_from"):
        # YouTube refuses anonymous requests with "confirm you're not a bot".
        argv += ["--cookies-from-browser", job["cookies_from"]]
    argv += build_args(choices_of(job))
    argv += ["-P", f"home:{job['dir']}", "-P", f"temp:{scratch_dir(state, job)}"]
    # yt-dlp knows exactly what it produced; guessing from the folder does not.
    argv += ["--print-to-file", "after_move:filepath", str(result_marker(state, job))]
    if job.get("force"):
        argv.append("--force-overwrites")
    argv += ["-o", job.get("outname") or OUTPUT_TEMPLATE]
    argv.append(job["url"])
    return argv


def probe_command(
    job: dict, cfg: Config | None = None, headers_file: Path | None = None
) -> list[str]:
    """Ask yt-dlp what this will be before fetching it.

    Without a total there is no percentage and no bar, and the row shows a URL
    instead of a title until the moment it finishes.
    """
    argv = [ytdlp.binary(), "--no-warnings", "--simulate", "--no-playlist"]
    if job.get("proxy"):
        argv += ["--proxy", job["proxy"]]
    if job.get("cookies_from"):
        argv += ["--cookies-from-browser", job["cookies_from"]]
    if headers_file is not None:
        argv += ["--config-locations", str(headers_file)]
    elif cfg is not None or job.get("headers"):
        for header in _collect_headers(job, cfg):
            argv += ["--add-header", header]
    argv += build_args(choices_of(job))
    argv += ["-P", f"home:{job['dir']}", "-o", OUTPUT_TEMPLATE]
    # %(filename)s is yt-dlp's own sanitised path — the only reliable way to
    # know what it will write before it writes it.
    argv += [
        "--print",
        "%(title)s",
        "--print",
        "%(filename)s",
        "--print",
        "%(filesize,filesize_approx)s",
    ]
    argv.append(job["url"])
    return argv


def parse_probe(output: str) -> tuple[str, str, int]:
    """Title, destination path and total bytes from probe_command's output."""
    lines = [line.strip() for line in output.splitlines() if line.strip()]
    if not lines:
        return "", "", 0
    title = lines[0]
    filename = lines[1] if len(lines) > 1 and not lines[1].isdigit() else ""
    total = next((int(line) for line in lines[1:] if line.isdigit()), 0)
    return title, filename, total


def produced_file(state: Path, job: dict) -> Path | None:
    marker = result_marker(state, job)
    try:
        line = marker.read_text(encoding="utf-8").strip().splitlines()[-1]
    except (OSError, IndexError):
        return None
    landed = Path(line)
    return landed if landed.is_file() else None


def _size(path: Path) -> int:
    # Fragments are renamed and merged away while this counts them.
    if path.name.endswith(_SKIP_SUFFIXES):
        return 0
    try:
        st = path.stat()
    except OSError:
        return 0
    if not stat.S_ISREG(st.st_mode):
        return 0
    if path.name.endswith(".part") and hasattr(st, "st_blocks"):
        if st.st_blocks > 0:
            return min(st.st_size, st.st_blocks * 512)
        if st.st_size > 4096 and path.with_name(f"{path.name}.aria2").exists():
            return 0
    return st.st_size


def bytes_on_disk(directory: Path) -> int:
    """Progress with an external downloader has to be read off the filesystem —
    yt-dlp stops reporting bytes once aria2c owns the transfer."""
    if not directory.is_dir():
        return 0
    return sum(_size(p) for p in directory.iterdir())


def completed_bytes_on_disk(directory: Path) -> int:
    if not directory.is_dir():
        return 0
    return sum(_size(p) for p in directory.iterdir() if not p.name.endswith(".part"))


def has_active_part(directory: Path) -> bool:
    if not directory.is_dir():
        return False
    return any(p.name.endswith(".part") for p in directory.iterdir())


def clean_scratch(state: Path, job: dict) -> None:
    shutil.rmtree(scratch_dir(state, job), ignore_errors=True)
    result_marker(state, job).unlink(missing_ok=True)
    headers_conf(state, job).unlink(missing_ok=True)


def valid_id(job_id: str) -> bool:
    return (
        bool(job_id)
        and job_id.startswith("yt-")
        and "/" not in job_id
        and "\\" not in job_id
        and ".." not in job_id
    )


def delete(directory: Path, job_id: str) -> bool:
    if not valid_id(job_id):
        return False
    from . import ytqueue

    job_file = directory / f"{job_id}.json"
    existed = job_file.exists()
    job: dict | None = None
    try:
        job = read(job_file)
    except (OSError, json.JSONDecodeError):
        job = None
    if job is not None:
        if running(job.get("pid", 0)):
            stop(job)
        clean_scratch(directory, job)
    else:
        clean_scratch(directory, {"id": job_id})
    job_file.unlink(missing_ok=True)
    job_file.with_suffix(".log").unlink(missing_ok=True)
    ytqueue.release(directory, job_id)
    return existed


def burn_command(video: Path, subtitles: Path) -> tuple[list[str], Path]:
    """Burn subtitles into the picture. ffmpeg cannot write over its own input,
    so this renders beside it and the caller swaps the result in.

    Run with cwd set to the video's folder: bare filenames keep the filtergraph
    free of the ':' and '\\' that a full path would need escaped.
    """
    out = video.with_name(f"{video.stem}.subbed{video.suffix}")
    escaped = subtitles.name.replace("\\", "\\\\").replace("'", "\\'").replace(":", "\\:")
    return (
        ["ffmpeg", "-y", "-i", video.name, "-vf", f"subtitles={escaped}", "-c:a", "copy", out.name],
        out,
    )


FFMPEG_ADVICE = "yt-dlp needs ffmpeg for this — brew install ffmpeg"


def ffmpeg_available() -> bool:
    return shutil.which("ffmpeg") is not None


def needs_ffmpeg(choices: Choices) -> bool:
    """Whether this download has to be put together after it is fetched.

    Which is nearly always: YouTube serves video and audio as separate
    streams above 360p, and combining them is ffmpeg's job. Audio-only and
    subtitles need it too.
    """
    return choices.audio_only or choices.subs != "off" or choices.video != "none"


def burn_in_available() -> bool:
    """The subtitles filter needs an ffmpeg built with libass, which plenty of
    builds are not."""
    if shutil.which("ffmpeg") is None:
        return False
    try:
        listed = subprocess.run(
            ["ffmpeg", "-hide_banner", "-filters"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return False
    return any(line.split()[1:2] == ["subtitles"] for line in listed.splitlines() if line.strip())


def subtitle_for(directory: Path, lang: str, video: Path) -> Path | None:
    """The video's own track. Playlist jobs share a folder, so any other
    subtitle file there belongs to a different download or to the user."""
    if not directory.is_dir():
        return None
    tracks = sorted(
        p
        for p in directory.iterdir()
        if p.name.startswith(f"{video.stem}.") and p.name.endswith(SUBTITLE_SUFFIXES)
    )
    preferred = [p for p in tracks if f".{lang}." in p.name]
    return (preferred or tracks or [None])[0]


def wants_burn_in(job: dict) -> bool:
    return burns_in(choices_of(job))


def pause(directory: Path, job: dict) -> dict:
    """Record the pause and let the supervisor act on it.

    Signalling yt-dlp from here would race the supervisor's poll loop into
    finalize(), which reads a terminated process as a failed download.
    """
    updated = update(directory, job["id"], {"status": "paused", "speed": 0})
    if updated is not None:
        job.update(updated)
        return job
    job.update(status="paused", speed=0)
    save(directory, job)
    return job


def stop(job: dict) -> None:
    """Cancel a running job. The supervisor watches for this status and takes
    yt-dlp down with it, so the process group dies with the record."""
    pid = job.get("pid", 0)
    if not running(pid):
        return
    stop_tree(pid)


def stop_tree(pid: int) -> None:
    """Stop yt-dlp and the aria2c or ffmpeg it started.

    yt-dlp leads its own process group. Signalling only its pid left the
    aria2c child downloading after a pause or a delete.
    """
    if pid <= 0:
        return
    try:
        os.killpg(pid, signal.SIGTERM)
        return
    except OSError:
        pass
    # Started by an older version, before yt-dlp had a group of its own.
    try:
        os.kill(pid, signal.SIGTERM)
    except OSError:
        pass


def running(pid: int) -> bool:
    if not pid:
        return False
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    return True


UNFINISHED = ("resolving", "queued", "active", "burning")
KEEP_FINISHED = 3600


def _recorded_urls(history_log: Path | None) -> set[str]:
    if history_log is None:
        return set()
    from . import history

    return {record.get("url", "") for record in history.tail(history_log, 1000)}


def orphaned(job: dict, held) -> bool:
    """A record still claiming to run with nothing behind it.

    Judged by whether anything is still keeping the job's slot fresh, not by
    whether its pid answers: the dashboard spawns supervisors and never reaps
    them, so a killed one lingers as a zombie and passes kill(pid, 0) exactly
    as a live one does.

    Only a supervisor known to have existed counts. A job waiting its turn has
    no slot and no pid, and is not orphaned — it has simply not started.
    """
    if job.get("status") not in UNFINISHED:
        return False
    return bool(job.get("supervisor", 0)) and job.get("id") not in held


def reap(directory: Path, job: dict, held=None) -> dict:
    if (
        job.get("status") == "resolving"
        and not job.get("supervisor", 0)
        and job.get("resolver", 0)
        and not running(job["resolver"])
    ):
        (directory / f"{job['id']}.json").unlink(missing_ok=True)
        job["status"] = "cancelled"
        return job
    if held is None:
        from . import ytqueue

        held = set(ytqueue.claims(directory))
    if not orphaned(job, held):
        return job
    job.update(status="error", error="stopped — nothing is downloading this", speed=0)
    save(directory, job)
    return job


def sweep(
    directory: Path,
    history_log: Path | None = None,
    keep_finished: int = KEEP_FINISHED,
    now: float | None = None,
) -> None:
    """Bring the job directory back in line with reality.

    Fragments are the reason this exists: they live outside the destination
    folder, so a job that ends any way other than cleanly leaves them where
    nothing will ever look.

    A finished record is only dropped once history.jsonl carries the download,
    never on age alone. These records are the fallback when the handover did
    not happen, and dropping one that history never received would erase the
    only trace of it.
    """
    if not directory.is_dir():
        return
    moment = time.time() if now is None else now
    from . import ytqueue

    recorded = _recorded_urls(history_log)
    held = set(ytqueue.claims(directory))
    live: set[str] = set()
    for job in list_jobs(directory):
        reap(directory, job, held)
        record = directory / f"{job['id']}.json"
        finished = job.get("status") in ("complete", "cancelled")
        try:
            aged = moment - record.stat().st_mtime > keep_finished
        except OSError:
            # Deleted between listing and here; nothing left to tidy.
            continue
        if finished and aged and job.get("url", "") in recorded:
            record.unlink(missing_ok=True)
            record.with_suffix(".log").unlink(missing_ok=True)
            continue
        live.add(job["id"])

    for scratch in directory.glob("yt-*.part"):
        if scratch.name.removesuffix(".part") not in live:
            shutil.rmtree(scratch, ignore_errors=True)
    for marker in directory.glob("yt-*.final"):
        if marker.stem not in live:
            marker.unlink(missing_ok=True)
