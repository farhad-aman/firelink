"""The bridge from a browser extension to firelink.

The browser starts `firelink browser-host` for every link it sends, writes one
length-prefixed JSON message to its stdin and reads one reply from its stdout.
Supports Chromium browsers (Brave, Chrome, Edge, Vivaldi, Arc, Chromium) and
Firefox native messaging on macOS and Linux.
"""

import base64
import contextlib
import hashlib
import inspect
import io
import json
import shlex
import shutil
import struct
import sys
import time
import traceback
from collections.abc import Callable
from importlib import resources
from pathlib import Path
from typing import BinaryIO

from . import cli, config, daemon, duplicates, history, routing, spotify, ytdlp

HOST_NAME = "io.firelink.host"
EXTENSION_ID = "jbffnhbmhpcbipkpdfmioelmiondnlgn"
FIREFOX_ID = "firelink@firelink.io"
SUPPORT = Path.home() / "Library" / "Application Support"
LINUX_CONFIG = Path.home() / ".config"
MOZILLA_HOME = Path.home() / ".mozilla"
SHARE = Path.home() / ".local" / "share" / "firelink"
BROWSERS = {
    "Arc": "Arc/User Data",
    "Brave": "BraveSoftware/Brave-Browser",
    "Chrome": "Google/Chrome",
    "Chromium": "Chromium",
    "Edge": "Microsoft Edge",
    "Vivaldi": "Vivaldi",
}
LINUX_BROWSERS = {
    "Brave": "BraveSoftware/Brave-Browser",
    "Chrome": "google-chrome",
    "Chromium": "chromium",
    "Edge": "microsoft-edge",
    "Vivaldi": "vivaldi",
}
# Chrome refuses a message to a host larger than 4 GB and a reply over 1 MB;
# a link is a few kilobytes even with every cookie a site sets.
MESSAGE_LIMIT = 1024 * 1024
NETWORK_SCHEMES = cli.SCHEMES

Direct = Callable[..., tuple[int, list[str]]]
YouTube = Callable[..., bool]


def read_message(stream: BinaryIO) -> dict | None:
    head = stream.read(4)
    if len(head) < 4:
        return None
    size = struct.unpack("<I", head)[0]
    if size > MESSAGE_LIMIT:
        raise ValueError(f"message of {size} bytes is too large")
    raw = stream.read(size)
    if len(raw) < size:
        return None
    parsed = json.loads(raw.decode("utf-8"))
    return parsed if isinstance(parsed, dict) else None


def write_message(stream: BinaryIO, payload: dict) -> None:
    body = json.dumps(payload).encode("utf-8")
    if len(body) > MESSAGE_LIMIT:
        trimmed = dict(payload)
        message = str(trimmed.get("message", ""))
        while len(body) > MESSAGE_LIMIT and message:
            message = message[: min(len(message) // 2, max(0, len(message) - 1024))]
            trimmed["message"] = message
            body = json.dumps(trimmed).encode("utf-8")
    stream.write(struct.pack("<I", len(body)) + body)
    stream.flush()


def id_from_key(key: str) -> str:
    """The extension id Chromium derives from the key in its manifest."""
    digest = hashlib.sha256(base64.b64decode(key)).hexdigest()[:32]
    return "".join(chr(ord("a") + int(c, 16)) for c in digest)


def _clean_header(value: object) -> str:
    if not isinstance(value, str):
        return ""
    return value.replace("\r", "").replace("\n", "").replace("\x00", "")


def _headers(message: dict) -> list[str]:
    pairs = (
        ("Cookie", _clean_header(message.get("cookies"))),
        ("Referer", _clean_header(message.get("referrer"))),
        ("User-Agent", _clean_header(message.get("userAgent"))),
    )
    return [f"{name}: {value}" for name, value in pairs if value]


def _said(text: str) -> str:
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    return lines[-1] if lines else ""


def _safe_filename(value: object) -> str:
    if not isinstance(value, str):
        return ""
    cleaned = value.replace("\r", "").replace("\n", "").replace("\x00", "").strip()
    if not cleaned or "/" in cleaned or "\\" in cleaned or cleaned in (".", ".."):
        return ""
    return cleaned


def _accepts_args(fn: Callable, count: int) -> bool:
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return False
    params = list(sig.parameters.values())
    if any(p.kind is inspect.Parameter.VAR_POSITIONAL for p in params):
        return True
    positional = [
        p
        for p in params
        if p.kind
        in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
    ]
    return len(positional) >= count


def handle(message: dict, direct: Direct, youtube: YouTube) -> dict:
    if message.get("action") == "ping":
        return {"ok": True, "message": "connected"}
    url = str(message.get("url", "")).strip()
    if not url.lower().startswith(NETWORK_SCHEMES):
        return {"ok": False, "message": f"not a link firelink can download: {url[:80]}"}
    if spotify.is_spotify(url):
        return {
            "ok": False,
            "message": "Spotify needs a confirmed match — run `firelink <url>` in a terminal",
        }
    headers = _headers(message)
    filename = _safe_filename(message.get("filename"))
    printed = io.StringIO()
    skipped = False
    with contextlib.redirect_stdout(printed), contextlib.redirect_stderr(printed):
        if ytdlp.handles(url):
            ok = youtube(url, headers) if _accepts_args(youtube, 2) else youtube(url)
        else:
            if _accepts_args(direct, 3):
                rc, gids = direct(url, headers, filename)
            else:
                rc, gids = direct(url, headers)
            ok = rc == 0 and bool(gids)
            skipped = not ok and _said(printed.getvalue()).startswith("skipped ")
    reply: dict[str, object] = {"ok": ok, "message": _said(printed.getvalue()) or url}
    if skipped:
        reply["skipped"] = True
    return reply


def _in_flight(client) -> list[dict]:
    from .rpc import Aria2Error, Aria2Unreachable

    try:
        return list(client.tell_active()) + list(client.tell_waiting())
    except (Aria2Error, Aria2Unreachable):
        return []


def _adders(cfg: config.Config, state: Path | None = None) -> tuple[Direct, YouTube]:
    from . import watch

    where = state or config.STATE_DIR

    def direct(url: str, headers: list[str], filename: str = "") -> tuple[int, list[str]]:
        client = (
            daemon.ensure_running(cfg, where)
            if where != config.STATE_DIR and _accepts_args(daemon.ensure_running, 2)
            else daemon.ensure_running(cfg)
        )
        name = filename or routing.filename_from_url(url)
        resolution = routing.resolve(url, name, cfg)
        target = resolution.path / name if name else None
        collision = duplicates.detect(
            url,
            target,
            history.tail(where / "history.jsonl", 200),
            _in_flight(client),
        )
        if collision is not None:
            why = "already downloading" if collision.in_flight else "already there"
            print(f"skipped {name or url} — {why}; run `firelink <url>` to choose")
            return 1, []
        daemon.bump_generation(where)
        return cli.cmd_add([url], cfg, client, None, headers=headers, outname=filename)

    def youtube(url: str, headers: list[str] | tuple[str, ...] = ()) -> bool:
        return watch.catch_youtube(url, cfg, headers=headers, state=where)

    return direct, youtube


def host_main(stdin: BinaryIO, stdout: BinaryIO, config_file: Path, state: Path) -> int:
    """Answer one message. stdout is the channel back to the browser, so
    nothing may be printed to it except the reply."""
    try:
        message = read_message(stdin)
        if message is None:
            return 0
        cfg = config.load(config_file)
        direct, youtube = _adders(cfg, state) if _accepts_args(_adders, 2) else _adders(cfg)
        reply = handle(message, direct, youtube)
    except Exception as exc:  # noqa: BLE001
        state.mkdir(parents=True, exist_ok=True)
        with open(state / "browser.log", "a", encoding="utf-8") as log:
            log.write(f"--- {time.ctime()}\n{traceback.format_exc()}\n")
        reply = {"ok": False, "message": str(exc) or type(exc).__name__}
    write_message(stdout, reply)
    return 0


def extension_source() -> Path:
    return Path(str(resources.files("firelink") / "browser_extension"))


def _shim(command: str) -> str:
    # The browser starts the host with almost no environment, so the command
    # is named by its full path and Homebrew/user bin dirs are put on PATH.
    prefix = shlex.quote(str(Path(command).parent))
    return (
        "#!/bin/sh\n"
        f'export PATH={prefix}:/opt/homebrew/bin:/usr/local/bin:"$HOME/.local/bin":"$PATH"\n'
        f'exec {shlex.quote(command)} browser-host "$@"\n'
    )


def _targets(
    support: Path | None = None,
    platform: str | None = None,
    home: Path | None = None,
    only_existing: bool = True,
) -> list[tuple[str, Path, bool]]:
    plat = platform or sys.platform
    if plat != "darwin":
        base = LINUX_CONFIG if support is None else support
        targets = [
            (name, base / folder / "NativeMessagingHosts", False)
            for name, folder in sorted(LINUX_BROWSERS.items())
            if not only_existing or (base / folder).is_dir()
        ]
        mozilla = MOZILLA_HOME if home is None else home
        if not only_existing or mozilla.is_dir():
            targets.append(("Firefox", mozilla / "native-messaging-hosts", True))
        return targets
    base = SUPPORT if support is None else support
    targets = [
        (name, base / folder / "NativeMessagingHosts", False)
        for name, folder in sorted(BROWSERS.items())
        if not only_existing or (base / folder).is_dir()
    ]
    if not only_existing or (base / "Mozilla").is_dir():
        targets.append(("Firefox", base / "Mozilla" / "NativeMessagingHosts", True))
    return targets


def _all_host_files(
    support: Path | None = None,
    platform: str | None = None,
    home: Path | None = None,
) -> list[Path]:
    return [
        hosts / f"{HOST_NAME}.json"
        for _name, hosts, _is_firefox in _targets(
            support=support, platform=platform, home=home, only_existing=False
        )
    ]


def install(
    command: str,
    support: Path | None = None,
    share: Path | None = None,
    home: Path | None = None,
) -> list[str]:
    """Connect every installed browser, and put the extension
    where it can be loaded from. Returns the browsers connected."""
    dest_share = SHARE if share is None else share
    dest_share.mkdir(parents=True, exist_ok=True)
    shim = dest_share / "browser-host"
    shim.write_text(_shim(command))
    shim.chmod(0o755)
    # A fixed folder, so an upgrade that moves the package does not leave the
    # browser pointing at an extension that is gone.
    target = dest_share / "browser-extension"
    if target.exists():
        shutil.rmtree(target)
    shutil.copytree(extension_source(), target)
    chromium_manifest = {
        "name": HOST_NAME,
        "description": "firelink download manager",
        "path": str(shim),
        "type": "stdio",
        "allowed_origins": [f"chrome-extension://{EXTENSION_ID}/"],
    }
    firefox_manifest = {
        "name": HOST_NAME,
        "description": "firelink download manager",
        "path": str(shim),
        "type": "stdio",
        "allowed_extensions": [FIREFOX_ID],
    }
    found = []
    for name, hosts, is_firefox in _targets(support=support, home=home):
        hosts.mkdir(parents=True, exist_ok=True)
        manifest = firefox_manifest if is_firefox else chromium_manifest
        (hosts / f"{HOST_NAME}.json").write_text(json.dumps(manifest, indent=2) + "\n")
        found.append(name)
    return found


def uninstall(
    support: Path | None = None,
    share: Path | None = None,
    home: Path | None = None,
) -> None:
    dest_share = SHARE if share is None else share
    for path in _all_host_files(support=support, home=home):
        path.unlink(missing_ok=True)
    (dest_share / "browser-host").unlink(missing_ok=True)
    shutil.rmtree(dest_share / "browser-extension", ignore_errors=True)


def connected(support: Path | None = None, home: Path | None = None) -> list[str]:
    return [
        name
        for name, hosts, _is_firefox in _targets(support=support, home=home)
        if (hosts / f"{HOST_NAME}.json").exists()
    ]


def _command() -> str:
    found = shutil.which("firelink")
    return str(Path(found).absolute()) if found else ""


def cmd_browser(
    args: list[str],
    support: Path | None = None,
    share: Path | None = None,
    home: Path | None = None,
) -> int:
    dest_share = SHARE if share is None else share
    action = args[0] if args else "status"
    if action == "install":
        command = _command()
        if not command:
            print("firelink: the firelink command is not on PATH, so a browser could not start it")
            return 1
        found = install(command, support=support, share=dest_share, home=home)
        if not found:
            print("  no supported browser found (Brave, Chrome, Edge, Vivaldi, Arc, Chromium or Firefox)")
            return 1
        print(f"  connected: {', '.join(found)}")
        print("  now load the extension once in each browser:")
        if any(name != "Firefox" for name in found):
            print("    Chromium: brave://extensions (or chrome://extensions) → Developer mode → Load unpacked:")
            print(f"       {dest_share / 'browser-extension'}")
        if "Firefox" in found:
            print("    Firefox: about:debugging#/runtime/this-firefox → Load Temporary Add-on:")
            print(f"       {dest_share / 'browser-extension' / 'manifest.json'}")
        print("  then right-click any link → Download with firelink")
        return 0
    if action == "uninstall":
        uninstall(support=support, share=dest_share, home=home)
        print("  browsers disconnected; remove the extension from the browser's extensions page")
        return 0
    if action == "status":
        found = connected(support=support, home=home)
        print(
            f"  connected: {', '.join(found)}"
            if found
            else "  not connected — run `firelink browser install`"
        )
        return 0
    print("firelink: browser takes install, uninstall or status")
    return 1
