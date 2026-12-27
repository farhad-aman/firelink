import os
import shutil
import sys
from collections.abc import Mapping
from pathlib import Path


def _is_darwin(platform: str | None) -> bool:
    return (platform or sys.platform) == "darwin"


def open_command(path: Path, platform: str | None = None) -> list[str]:
    if _is_darwin(platform):
        return ["open", str(path)]
    return ["xdg-open", str(path)]


def reveal_command(path: Path, platform: str | None = None) -> list[str]:
    if _is_darwin(platform):
        return ["open", "-R", str(path)]
    target = path.parent if path.is_file() else path
    return ["xdg-open", str(target)]


def _linux_clipboard(
    candidates: tuple[tuple[str, list[str], bool], ...],
    which,
    env: Mapping[str, str],
) -> list[str] | None:
    wayland = bool(env.get("WAYLAND_DISPLAY"))
    for binary, argv, needs_wayland in candidates:
        if needs_wayland and not wayland:
            continue
        if which(binary):
            return argv
    return None


def clipboard_read_command(
    platform: str | None = None,
    which=shutil.which,
    env: Mapping[str, str] | None = None,
) -> list[str] | None:
    if _is_darwin(platform):
        return ["pbpaste"]
    return _linux_clipboard(
        (
            ("wl-paste", ["wl-paste", "--no-newline"], True),
            ("xclip", ["xclip", "-selection", "clipboard", "-o"], False),
            ("xsel", ["xsel", "--clipboard", "--output"], False),
        ),
        which,
        os.environ if env is None else env,
    )


def clipboard_write_command(
    platform: str | None = None,
    which=shutil.which,
    env: Mapping[str, str] | None = None,
) -> list[str] | None:
    if _is_darwin(platform):
        return ["pbcopy"]
    return _linux_clipboard(
        (
            ("wl-copy", ["wl-copy"], True),
            ("xclip", ["xclip", "-selection", "clipboard", "-i"], False),
            ("xsel", ["xsel", "--clipboard", "--input"], False),
        ),
        which,
        os.environ if env is None else env,
    )
