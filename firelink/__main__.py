import argparse
import sys
from pathlib import Path

from . import checksum, cli, config, daemon, install, legacy, routing
from .config import CONFIG_FILE
from .rpc import Aria2Error, Aria2Unreachable


def __getattr__(name: str):
    if name == "ytdlp":
        from . import ytdlp as ytdlp_mod

        globals()["ytdlp"] = ytdlp_mod
        return ytdlp_mod
    if name == "spotify":
        from . import spotify as spotify_mod

        globals()["spotify"] = spotify_mod
        return spotify_mod
    if name in ("Request", "run_preview"):
        from .tui.preview import Request, run_preview

        globals()["Request"] = Request
        globals()["run_preview"] = run_preview
        return globals()[name]
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def _lazy(name: str):
    return globals()[name] if name in globals() else __getattr__(name)

USAGE = """\
firelink — download manager

  firelink <url> [url...]        queue downloads
  firelink -f <file|->           queue URLs from a file or stdin
  firelink -d <dir> <url>        override the destination for this download
  firelink -p <url>              download through the sing-box proxy
  firelink -H "Key: Value"       extra request header (repeatable)
  firelink -c sha256=<hex>       verify the download against a checksum
  firelink <spotify url>         a track, album or playlist (audio from YouTube)
  firelink <magnet:…>            magnet link
  firelink file.torrent          torrent file, local or over http
  --no-preview                   queue and exit without attaching the live preview
  firelink                       open the TUI
  firelink --version             print the installed version

  firelink ls [name]             list downloads, optionally matching a name (--json)
  firelink history [n] [name]    list finished downloads (--failed, --json)
  firelink pause <gid|all>       firelink resume <gid|all>   firelink rm <gid>
  firelink watch                 queue URLs as you copy them
  firelink kill                  stop the daemon
  firelink kill --strays         find daemons older versions left behind
  firelink doctor                check the tools, config, proxy and daemon
  firelink limit [2M|off|auto]   show or set the global speed limit
  firelink browser install       connect Chrome, Brave, Firefox and other browsers
  firelink completion <shell>    print a zsh, bash or fish completion script
"""

SUBCOMMANDS = {
    "ls", "history", "pause", "resume", "rm", "watch", "kill", "doctor", "limit", "browser",
    "completion", "help",
}

# Flags each subcommand understands. Anything else is a mistake worth saying so
# about rather than dropping: `firelink ls --failed` used to filter nothing, quietly.
SUBCOMMAND_FLAGS = {
    "kill": {"--strays"},
    "history": {"--failed", "--json"},
    "ls": {"--json"},
}


class ArgError(Exception):
    """A bad command line. Carries the message firelink should print."""


class _Parser(argparse.ArgumentParser):
    """argparse that reports rather than exits.

    The stock parser calls sys.exit(2) from inside error(), which would bypass
    main()'s return codes and print a usage block firelink does not own.
    """

    def error(self, message: str):
        raise ArgError(message)

    def exit(self, status: int = 0, message: str | None = None):
        raise ArgError(message or "")


def _add_parser() -> _Parser:
    parser = _Parser(prog="firelink", add_help=False)
    parser.add_argument("urls", nargs="*")
    parser.add_argument("-d", "--dir", dest="directory")
    parser.add_argument("-f", "--file", dest="url_file")
    parser.add_argument("-p", "--proxy", action="store_true")
    parser.add_argument("-H", dest="headers", action="append", default=[])
    parser.add_argument("-c", "--checksum", dest="digest")
    parser.add_argument("--no-preview", dest="preview", action="store_false", default=True)
    return parser


def _check_flags(command: str, rest: list[str]) -> None:
    allowed = SUBCOMMAND_FLAGS.get(command, set())
    for arg in rest:
        if arg.startswith("-") and arg not in allowed:
            raise ArgError(f"unrecognized argument for {command}: {arg}")


def main(argv: list[str] | None = None) -> int:
    try:
        return _run(list(argv if argv is not None else sys.argv[1:]))
    except ArgError as exc:
        print(f"firelink: {exc}\n\n{USAGE}", file=sys.stderr)
        return 1
    except (Aria2Error, Aria2Unreachable, legacy.LegacyInUse) as exc:
        print(f"firelink: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130


def _run_youtube(cfg, urls: list[str], proxy: bool, interactive: bool) -> int:
    """YouTube needs yt-dlp: aria2 cannot resolve a watch page into streams."""
    if not _lazy("ytdlp").available():
        print(f"firelink: yt-dlp not found — run `{install.update_command()}`", file=sys.stderr)
        return 1
    if not interactive:
        print("firelink: YouTube downloads need a terminal to choose quality", file=sys.stderr)
        return 1

    from .tui.ytflow import run_youtube

    lines, cancelled = run_youtube(cfg, urls, proxy)
    for line in lines:
        print(line)
    return 130 if cancelled else 0


def _run_spotify(cfg, urls: list[str], interactive: bool) -> int:
    """Spotify needs yt-dlp: the audio is fetched from YouTube, not Spotify."""
    if not _lazy("ytdlp").available():
        print(f"firelink: yt-dlp not found — run `{install.update_command()}`", file=sys.stderr)
        return 1
    if not interactive:
        print("firelink: Spotify downloads need a terminal to confirm matches", file=sys.stderr)
        return 1

    from .tui.spotapp import run_spotify

    lines, cancelled = run_spotify(cfg, urls)
    for line in lines:
        print(line)
    return 130 if cancelled else 0


def _run_yt_command(command: str, job_id: str, state: Path) -> int:
    from . import ytjob, ytqueue

    if not ytjob.valid_id(job_id):
        print(f"firelink: invalid YouTube job id: {job_id}", file=sys.stderr)
        return 1
    yard = state / "yt"
    job_file = yard / f"{job_id}.json"
    if not job_file.exists():
        print(f"firelink: no such YouTube job: {job_id}", file=sys.stderr)
        return 1
    if command == "rm":
        ytjob.delete(yard, job_id)
        return 0
    try:
        job = ytjob.read(job_file)
    except (OSError, ValueError) as exc:
        print(f"firelink: {exc}", file=sys.stderr)
        return 1
    if command == "pause":
        ytjob.pause(yard, job)
        return 0
    if command == "resume":
        ytqueue.resume(job, state)
        return 0
    print(f"firelink: unknown command for media job: {command}", file=sys.stderr)
    return 1


def _run_limit(cfg, rest: list[str]) -> int:
    """No daemon is started for this: a limit set while nothing runs is kept
    and applied when one starts."""
    from . import schedule
    from .rpc import Aria2

    state = config.STATE_DIR
    secret = daemon.read_secret(state)
    client = (
        Aria2("127.0.0.1", daemon.PORT, secret)
        if daemon.port_status(daemon.PORT, secret) == "ours"
        else None
    )
    return cli.cmd_limit(
        rest, cfg, state, client, keep=lambda: schedule.spawn_keeper(state, CONFIG_FILE)
    )


def _run(args: list[str]) -> int:
    if args and args[0] in ("-h", "--help", "help"):
        print(USAGE)
        return 0

    if args and args[0] == "browser-host":
        # Started by the browser, which reads its stdout as the reply channel.
        from . import browser

        return browser.host_main(sys.stdin.buffer, sys.stdout.buffer, CONFIG_FILE, config.STATE_DIR)

    if args and args[0] == "completion":
        # Before the config and the folders: Homebrew runs this at build time.
        from . import completion

        shell = args[1] if len(args) > 1 else ""
        if shell not in completion.SHELLS:
            print("firelink: completion takes zsh, bash or fish", file=sys.stderr)
            return 1
        print(completion.script(shell), end="")
        return 0

    if args and args[0] == "--version":
        print(f"firelink {install.version()}")
        return 0

    command = args[0] if args and args[0] in SUBCOMMANDS else None
    preview, proxy, headers = True, False, []
    explicit_dir: Path | None = None
    urls: list[str] = []
    digest = ""

    if command is not None:
        _check_flags(command, args[1:])
    else:
        opts = _add_parser().parse_args(args)
        preview, proxy, headers = opts.preview, opts.proxy, opts.headers
        if any(any(ch in h for ch in ("\r", "\n", "\x00")) for h in headers):
            raise ArgError("header cannot contain newlines")
        if opts.digest:
            # Checked here, because aria2 refuses a bad one with "we
            # encountered a problem" and no word on which part was wrong.
            try:
                digest = checksum.normalise(opts.digest)
            except checksum.Invalid as exc:
                raise ArgError(f"--checksum: {exc}") from None
        explicit_dir = Path(opts.directory).expanduser() if opts.directory else None
        if opts.url_file:
            try:
                urls = cli.read_url_file(opts.url_file)
            except OSError as exc:
                raise ArgError(str(exc)) from None
        urls += list(opts.urls)

    legacy.adopt(
        legacy.LEGACY_CONFIG_DIR, legacy.LEGACY_STATE_DIR, config.CONFIG_DIR, config.STATE_DIR
    )
    if not CONFIG_FILE.exists():
        config.write_default(CONFIG_FILE)
    cfg = config.load(CONFIG_FILE)

    if command == "kill" and "--strays" in args:
        # Starting a daemon in order to list the ones that should not exist
        # would be a poor answer to the question.
        return cli.cmd_strays(config.STATE_DIR)

    if command == "doctor":
        from . import doctor

        return doctor.cmd_doctor(cfg, config.STATE_DIR, CONFIG_FILE)

    if command == "limit":
        return _run_limit(cfg, args[1:])

    if command == "browser":
        from . import browser

        return browser.cmd_browser(args[1:])

    if command == "history":
        # Reading a file needs no daemon, and starting one to print it would be
        # a slow surprise for a command that only looks at the past.
        return cli.cmd_history(cfg, config.STATE_DIR / "history.jsonl", args[1:])

    if command in ("ls", "pause", "resume", "rm", "kill"):
        if command == "rm" and len(args) < 2:
            print("firelink: rm needs a gid", file=sys.stderr)
            return 1
        if command in ("pause", "resume", "rm") and len(args) > 1 and args[1].startswith("yt-"):
            return _run_yt_command(command, args[1], config.STATE_DIR)
        client = daemon.connect_if_running(config.STATE_DIR)
        if command == "ls":
            query = " ".join(a for a in args[1:] if not a.startswith("-"))
            return cli.cmd_ls(
                cfg,
                client,
                use_color=sys.stdout.isatty(),
                query=query,
                as_json="--json" in args,
                state=config.STATE_DIR,
            )
        if command == "kill":
            if client is None:
                daemon.clear_pid(config.STATE_DIR)
                print("  daemon is not running")
                return 0
            return cli.cmd_kill(client, config.STATE_DIR)
        if client is None:
            print("firelink: daemon is not running", file=sys.stderr)
            return 1
        if command == "pause":
            return cli.cmd_pause(args[1] if len(args) > 1 else "all", client)
        if command == "resume":
            return cli.cmd_resume(args[1] if len(args) > 1 else "all", client)
        return cli.cmd_rm(args[1], client)

    try:
        client = daemon.ensure_running(cfg)
    except daemon.Aria2Missing as exc:
        print(f"firelink: {exc}", file=sys.stderr)
        return 1
    except daemon.DaemonStartFailed as exc:
        print(f"firelink: {exc}", file=sys.stderr)
        return 1

    if command == "watch":
        from . import watch

        return watch.run(cfg, client)

    if urls:
        # Split before ytdlp is asked: the audio comes from YouTube, but the
        # address that names the track is Spotify's and only this path reads it.
        spotify_mod = _lazy("spotify")
        songs = [u for u in urls if spotify_mod.is_spotify(u)]
        urls = [u for u in urls if u not in songs]
        if songs:
            rc = _run_spotify(cfg, songs, preview and sys.stdout.isatty())
            if rc or not urls:
                return rc
        ytdlp_mod = _lazy("ytdlp")
        tube = [u for u in urls if ytdlp_mod.handles(u)]
        urls = [u for u in urls if u not in tube]
        if tube:
            rc = _run_youtube(cfg, tube, proxy, preview and sys.stdout.isatty())
            if rc or not urls:
                return rc

    if urls:
        daemon.bump_generation(config.STATE_DIR)
        interactive = preview and sys.stdout.isatty()
        if not interactive:
            rc, _gids = cli.cmd_add(
                urls, cfg, client, explicit_dir, proxy=proxy, headers=headers, digest=digest
            )
            return rc

        if not all(cli.looks_like_url(u) for u in urls):
            rc, gids = cli.cmd_add(
                urls, cfg, client, explicit_dir, proxy=proxy, headers=headers, digest=digest
            )
            if gids:
                lines, _cancelled = _lazy("run_preview")(cfg, client, gids=gids)
                for line in lines:
                    print(line)
            return rc

        request_cls = _lazy("Request")
        pending = []
        for url in urls:
            name = routing.filename_from_url(url)
            resolved = routing.resolve(url, name, cfg)
            where = explicit_dir if explicit_dir is not None else resolved.path
            pending.append(request_cls(url, name or url, where, resolved.category))

        outcome = {"rc": 0}

        def queue(chosen, decisions=None):
            rc, gids = cli.cmd_add(
                urls, cfg, client, explicit_dir, chosen or None, proxy,
                decisions or None, headers, digest,
            )
            outcome["rc"] = rc
            return gids

        lines, cancelled = _lazy("run_preview")(
            cfg, client, pending=pending, queue=queue, pick_paths=explicit_dir is None
        )
        for line in lines:
            print(line)
        return 130 if cancelled else outcome["rc"]

    if not sys.stdout.isatty():
        print("firelink: not a terminal — try `firelink ls`", file=sys.stderr)
        return 1

    from .tui.app import run_tui

    return run_tui(cfg, client)


if __name__ == "__main__":
    raise SystemExit(main())
