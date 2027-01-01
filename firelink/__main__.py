import argparse
import sys
from pathlib import Path

from . import checksum, cli, config, daemon, install, legacy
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
    if name in ("InitialAdd", "run_tui"):
        from .tui.app import InitialAdd, run_tui

        globals()["InitialAdd"] = InitialAdd
        globals()["run_tui"] = run_tui
        return globals()[name]
    if name == "watch":
        from . import watch as watch_mod

        globals()["watch"] = watch_mod
        return watch_mod
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def _lazy(name: str):
    return globals()[name] if name in globals() else __getattr__(name)

USAGE = """\
firelink — download manager

  firelink <url> [url...]        queue downloads and open the dashboard
  firelink -d <url> [url...]     queue downloads in the background (no TUI)
  firelink -f <file|->           queue URLs from a file or stdin
  firelink -o <dir> <url>        override the destination for this download
  firelink -p <url>              download through the sing-box proxy
  firelink -H "Key: Value"       extra request header (repeatable)
  firelink -c sha256=<hex>       verify the download against a checksum
  firelink <spotify url>         a track, album or playlist (audio from YouTube)
  firelink <magnet:…>            magnet link
  firelink file.torrent          torrent file, local or over http
  firelink                       open the dashboard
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
    parser.add_argument("-o", "--dir", dest="directory")
    parser.add_argument("-f", "--file", dest="url_file")
    parser.add_argument("-p", "--proxy", action="store_true")
    parser.add_argument("-H", dest="headers", action="append", default=[])
    parser.add_argument("-c", "--checksum", dest="digest")
    parser.add_argument(
        "-d", "--detach", "--no-preview", dest="detach", action="store_true", default=False
    )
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


def _run_yt_command(command: str, job_id: str, state: Path, cap: int = 0) -> int:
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
        ytqueue.resume(job, state, cap=cap)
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
    detach, proxy, headers = False, False, []
    explicit_dir: Path | None = None
    urls: list[str] = []
    digest = ""

    if command is not None:
        _check_flags(command, args[1:])
    else:
        opts = _add_parser().parse_args(args)
        detach, proxy, headers = opts.detach, opts.proxy, opts.headers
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
        if detach and not urls:
            raise ArgError("-d/--detach requires at least one URL")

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
            return _run_yt_command(command, args[1], config.STATE_DIR, cap=cfg.general.max_concurrent)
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
        spotify_mod = _lazy("spotify")
        ytdlp_mod = _lazy("ytdlp")
        songs = [u for u in urls if spotify_mod.is_spotify(u)]
        remaining = [u for u in urls if u not in songs]
        tube = [u for u in remaining if ytdlp_mod.handles(u)]
        direct = [u for u in remaining if u not in tube]
        headless = detach or not sys.stdout.isatty()
        if headless:
            if (songs or tube) and not ytdlp_mod.available():
                print(
                    f"firelink: yt-dlp not found — run `{install.update_command()}`",
                    file=sys.stderr,
                )
                return 1
            if songs:
                print(
                    "firelink: Spotify downloads need a terminal to confirm matches",
                    file=sys.stderr,
                )
                return 1
            rc = 0
            if tube:
                watch_mod = _lazy("watch")
                for url in tube:
                    ok = watch_mod.catch_youtube(
                        url,
                        cfg,
                        headers=headers,
                        state=config.STATE_DIR,
                        explicit_dir=explicit_dir,
                        proxy=proxy,
                    )
                    if not ok:
                        rc = 1
            if direct:
                daemon.bump_generation(config.STATE_DIR)
                add_rc, _gids = cli.cmd_add(
                    direct, cfg, client, explicit_dir, proxy=proxy, headers=headers, digest=digest
                )
                rc = rc or add_rc
            return rc

        bad = [u for u in urls if not cli.looks_like_url(u)]
        if bad:
            for value in bad:
                print(f"firelink: not a URL: {value!r}", file=sys.stderr)
            print("firelink: run `firelink --help` for usage", file=sys.stderr)
            return 1
        if (songs or tube) and not ytdlp_mod.available():
            print(
                f"firelink: yt-dlp not found — run `{install.update_command()}`",
                file=sys.stderr,
            )
            return 1
        if direct:
            daemon.bump_generation(config.STATE_DIR)
        from . import instance

        holder = instance.holder(config.STATE_DIR)
        if holder:
            if songs or tube:
                print(
                    f"firelink is already running (pid {holder}) — "
                    f"press a in that window to add it",
                    file=sys.stderr,
                )
                return 1
            rc, gids = cli.cmd_add(
                direct, cfg, client, explicit_dir, proxy=proxy, headers=headers, digest=digest
            )
            if gids:
                print("  watch it in the open firelink window")
            return rc
        return _lazy("run_tui")(
            cfg,
            client,
            initial=_lazy("InitialAdd")(tuple(urls), explicit_dir, proxy, tuple(headers), digest),
        )

    if not sys.stdout.isatty():
        print("firelink: not a terminal — try `firelink ls`", file=sys.stderr)
        return 1

    return _lazy("run_tui")(cfg, client)


if __name__ == "__main__":
    raise SystemExit(main())
