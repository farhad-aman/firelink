import os
import subprocess
import sys
import time
from collections import deque
from pathlib import Path
from urllib.parse import urlparse

from . import (
    cli,
    duplicates,
    history,
    instance,
    platform,
    routing,
    spotify,
    theme,
    youtube,
    ytdlp,
)
from .config import STATE_DIR, Config
from .destinations import ensure_writable
from .rpc import Aria2Error, Aria2Unreachable

SCHEMES = ("http://", "https://", "ftp://", "magnet:")


def is_downloadable(text: str) -> bool:
    value = text.strip()
    if not value or len(value.split()) != 1:
        return False
    return value.startswith(SCHEMES)


def read_clipboard() -> str:
    cmd = platform.clipboard_read_command()
    if cmd is None:
        return ""
    try:
        return subprocess.run(
            cmd, capture_output=True, text=True, check=False, timeout=2
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return ""


def _in_flight(client) -> list[dict]:
    try:
        return list(client.tell_active()) + list(client.tell_waiting())
    except (Aria2Error, Aria2Unreachable):
        return []


def _g(symbol: str, cfg: Config) -> str:
    return theme.glyph(symbol, theme.icons_on(cfg))


def _already(collision: duplicates.Collision) -> str:
    return "already downloading" if collision.in_flight else "already there"


def poll_once(text: str, seen: deque, cfg: Config, client) -> bool:
    value = text.strip()
    if not is_downloadable(value) or value in seen:
        return False
    seen.append(value)
    # Before yt-dlp: its DRM extractor claims Spotify links too.
    if spotify.is_spotify(value):
        print(f"  {_g('⏭', cfg)}  skipped  {value}  — Spotify needs a confirmed match; run `firelink <url>`")
        return False
    if ytdlp.handles(value):
        return catch_youtube(value, cfg)

    name = routing.filename_from_url(value)
    resolution = routing.resolve(value, name, cfg)
    target = resolution.path / name if name else None
    collision = duplicates.detect(
        value, target, history.tail(STATE_DIR / "history.jsonl", 200), _in_flight(client)
    )
    if collision is not None:
        # Nothing here can prompt, so the choice a duplicate deserves has to be
        # deferred rather than guessed at.
        print(
            f"  {_g('⏭', cfg)}  skipped  {name or value}"
            f"  — {_already(collision)}; `firelink <url>` to choose"
        )
        return False

    if not ensure_writable(resolution.path):
        print(f"  {_g('⚠', cfg)}  skipped  {name or value}  — cannot write to {resolution.path}")
        return False
    proxied = routing.through_proxy(value, cfg)
    sent = routing.header_lines(routing.headers_for(value, cfg))
    try:
        client.add_uri([value], cli.add_options(cfg, resolution, proxied, None, sent))
    except (Aria2Error, Aria2Unreachable) as exc:
        # The watcher runs until stopped, so one refusal steps aside rather
        # than ending the session and every link copied after it.
        print(f"  {_g('⚠', cfg)}  skipped  {name or value}  — {exc}")
        return False
    via = f"  {_g('🌐', cfg)} via proxy" if proxied else ""
    icon = theme.category_icon(resolution.category, cfg)
    print(f"  {icon} caught  {name or value}  →  {resolution.path}{via}")
    return True


def catch_youtube(
    url: str,
    cfg: Config,
    headers: list[str] | tuple[str, ...] = (),
    state: Path | None = None,
    explicit_dir: Path | None = None,
    proxy: bool = False,
) -> bool:
    """aria2 cannot resolve a watch page into streams — left to it, a caught
    media link is saved as the HTML of the page."""
    if not ytdlp.available():
        print(f"  {_g('⚠', cfg)}  skipped  {url}  — yt-dlp not found")
        return False

    from . import ytjob, ytqueue, ytrun

    if not ytjob.ffmpeg_available():
        # Otherwise the streams come down and the last step fails, leaving a
        # .webm behind and a caught link that looks like it worked.
        print(f"  {_g('⚠', cfg)}  skipped  {url}  — {ytjob.FFMPEG_ADVICE}")
        return False

    target_dir = explicit_dir if explicit_dir is not None else routing.video_destination(cfg)
    if not ensure_writable(target_dir):
        print(f"  {_g('⚠', cfg)}  skipped  {url}  — cannot write to {target_dir}")
        return False

    category = cfg.categories.get("video") or routing.OTHER
    where = state or STATE_DIR
    yard = where / "yt"
    job = ytjob.new_job(
        url,
        target_dir,
        youtube.DEFAULTS,
        cfg.proxy if routing.through_proxy(url, cfg, forced=proxy) else "",
        youtube.cookies_for(url, cfg.cookies_from),
        headers=headers,
    )
    job["status"] = "resolving"
    job["resolver"] = os.getpid()
    ytjob.save(yard, job)
    site = "YouTube" if youtube.is_youtube(url) else (urlparse(url).hostname or "site")
    print(f"  {_g('⏳', cfg)} asking {site} about  {url}")
    try:
        try:
            title, filename, total = ytrun._call_probe(job, cfg.probe_timeout, cfg)
        except ytrun.ProbeFailed as exc:
            # Queuing blind would let yt-dlp find the file already there and do
            # nothing, which is exactly the silence this check exists to remove.
            ytjob.delete(yard, job["id"])
            print(f"  {_g('⏭', cfg)}  skipped  {url}  — {exc}; `firelink <url>` to choose")
            return False
        if not (yard / f"{job['id']}.json").exists():
            print(f"  {_g('⏭', cfg)}  skipped  {url}  — cancelled")
            return False
        target = Path(filename) if filename else None
        if target is not None and duplicates.detect_target(target) is not None:
            ytjob.delete(yard, job["id"])
            print(
                f"  {_g('⏭', cfg)}  skipped  {target.name}  — already there; `firelink <url>` to choose"
            )
            return False
    except BaseException:
        ytjob.delete(yard, job["id"])
        raise

    job["title"] = title
    job["total"] = total
    job["probed"] = True
    job["status"] = "queued"
    job["resolver"] = 0
    ytjob.save(yard, job)
    # Under the cap, like anything else queued in bulk: copying ten links used
    # to start ten supervisors at once, each pulling a video at full speed.
    started = ytqueue.start(job, state=state, cap=cfg.general.max_concurrent)
    via = f"  {_g('🌐', cfg)} via proxy" if job["proxy"] else ""
    icon = theme.category_icon(category, cfg)
    verb = "caught" if started else "queued"
    print(f"  {icon} {verb}  {title or url}  →  {job['dir']}{via}")
    return True


def run(
    cfg: Config,
    client,
    interval: float = 0.8,
    reader=None,
    iterations: int | None = None,
    state: Path | None = None,
) -> int:
    """Queue whatever URL is copied, until stopped.

    Holds the same lock the dashboard does. It has no window, but it runs
    until told otherwise and queues downloads while it does, which makes it a
    copy of firelink rather than one of its commands.
    """
    where = state or STATE_DIR
    if not instance.acquire(where):
        print(
            f"firelink is already running (pid {instance.holder(where)})",
            file=sys.stderr,
        )
        return 1
    try:
        return _watch(cfg, client, interval, reader, iterations)
    finally:
        instance.release(where)


QUEUE_SWEEP = 5.0


def _watch(cfg, client, interval, reader, iterations) -> int:
    source = reader or read_clipboard
    seen: deque = deque(maxlen=20)
    print("  watching clipboard — Ctrl-C to stop")
    print("  video/media links are taken at best quality; run `firelink <url>` to choose")
    count = 0
    swept = 0.0
    try:
        while iterations is None or count < iterations:
            poll_once(source(), seen, cfg, client)
            # Nothing else is watching the YouTube queue while this runs, and a
            # link held back by the cap needs someone to notice the slot free.
            if time.monotonic() - swept > QUEUE_SWEEP:
                swept = time.monotonic()
                _fill_queue(cfg)
            count += 1
            if interval:
                time.sleep(interval)
    except KeyboardInterrupt:
        print("\n  stopped")
    return 0


def _fill_queue(cfg: Config) -> None:
    from . import ytqueue

    try:
        ytqueue.fill(STATE_DIR, cfg.general.max_concurrent)
    except OSError:
        pass
