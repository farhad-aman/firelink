import http.client
import urllib.error
import urllib.request
from pathlib import Path

from .net import open_url

COVER_AGENT = "Mozilla/5.0"
MAX_COVER_BYTES = 10 * 1024 * 1024


def fetch_cover(url: str, timeout: float = 20, proxy: str = "") -> bytes:
    """The cover image, or nothing. Never raises: art is not worth a failure."""
    if not url:
        return b""
    request = urllib.request.Request(url, headers={"User-Agent": COVER_AGENT})
    try:
        with open_url(request, timeout, proxy) as response:
            data = response.read(MAX_COVER_BYTES + 1)
            return data if len(data) <= MAX_COVER_BYTES else b""
    except (urllib.error.URLError, http.client.HTTPException, OSError, ValueError):
        return b""


def apply(path: Path, track, cover: bytes = b"") -> bool:
    """Write Spotify's metadata onto a finished file.

    Returns whether it worked rather than raising. This runs after a download
    has already succeeded, and a missing tag is not a reason to present a
    finished file as a failure.
    """
    try:
        from mutagen.mp4 import MP4, MP4Cover
    except ImportError:
        return False
    target = Path(path)
    if not target.exists():
        return False
    try:
        tags = MP4(target)
        tags["\xa9nam"] = [track.title]
        tags["\xa9ART"] = [track.artist]
        if track.album:
            tags["\xa9alb"] = [track.album]
        if track.number:
            tags["trkn"] = [(track.number, 0)]
        if cover:
            if cover[:8] == b"\x89PNG\r\n\x1a\n":
                tags["covr"] = [MP4Cover(cover, imageformat=MP4Cover.FORMAT_PNG)]
            elif cover[:3] == b"\xff\xd8\xff":
                tags["covr"] = [MP4Cover(cover, imageformat=MP4Cover.FORMAT_JPEG)]
        tags.save()
    except Exception:  # noqa: BLE001
        return False
    return True
