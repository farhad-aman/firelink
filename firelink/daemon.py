import hashlib
import json
import os
import re
import secrets
import shlex
import shutil
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from . import config as config_module
from .config import STATE_DIR, Config
from .filelock import atomic_write, beside, held
from .rpc import Aria2, Aria2Error, Aria2Unreachable

# One port, fixed. Roaming to the next free port when this one was busy is how
# a second daemon came to exist beside the first, holding downloads nothing
# could reach and nothing knew about.
PORT = 6810

# A range rather than one port: these are the ports peers reach firelink on, and the
# first is as likely as not to be held by another torrent client.
BT_PORTS = "6881-6889"

# The paths travel as arguments rather than in the environment: nothing in the
# environment can move firelink's state, so there is nothing there for the shim to
# set. A test daemon's hook still writes to the test's own directory because
# that is what the daemon was told to use.
_SHIM = (
    "#!/bin/sh\n"
    'exec {python} -m firelink.hook {mode} --state {state} --config {config} "$@"\n'
)


_PROXY_ENV = ("http_proxy", "https_proxy", "ftp_proxy", "all_proxy", "no_proxy")


def spawn_env() -> dict:
    """aria2 reads http_proxy and friends from the environment. The daemon
    outlives the shell that started it, so inheriting them would let a stale
    `vpn -p` proxy every later download. -p is the only proxy switch."""
    return {k: v for k, v in os.environ.items() if k.lower() not in _PROXY_ENV}


def _config_path() -> Path:
    """Read at call time, not import time, so the shim carries the config the
    parent is actually using."""
    return Path(config_module.CONFIG_FILE)


class Aria2Missing(Exception):
    pass


class DaemonStartFailed(Exception):
    pass


def read_secret(state: Path) -> str:
    state.mkdir(parents=True, mode=0o700, exist_ok=True)
    target = state / "rpc.secret"
    if not target.exists():
        with held(beside(target)):
            if not target.exists():
                atomic_write(target, secrets.token_urlsafe(32), mode=0o600)
    return target.read_text().strip()


def read_port(state: Path) -> int:
    target = state / "port"
    try:
        return int(target.read_text().strip())
    except (OSError, ValueError):
        return PORT


def read_pid(state: Path) -> int:
    try:
        return int((state / "daemon.pid").read_text().strip())
    except (OSError, ValueError):
        return 0


def write_pid(state: Path, pid: int) -> None:
    atomic_write(state / "daemon.pid", str(pid))


def clear_pid(state: Path) -> None:
    (state / "daemon.pid").unlink(missing_ok=True)


def alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _terminate(pid: int, wait: float = 5.0) -> None:
    """Stop a daemon of ours that no longer answers its own secret."""
    # read_pid answers 0 for a missing file, and kill(0) would signal this
    # process's own group.
    if pid <= 0:
        return
    try:
        os.kill(pid, signal.SIGTERM)
    except OSError:
        return
    deadline = time.monotonic() + wait
    while time.monotonic() < deadline:
        if not alive(pid):
            return
        time.sleep(0.05)
    try:
        os.kill(pid, signal.SIGKILL)
    except OSError:
        pass


def write_port(state: Path, port: int) -> None:
    atomic_write(state / "port", str(port))


def _write_atomic(target: Path, content: str, mode: int, prefix: str) -> None:
    try:
        if target.exists() and stat.S_IMODE(target.stat().st_mode) == mode and target.read_text() == content:
            return
    except OSError:
        pass
    fd, raw_staging = tempfile.mkstemp(dir=target.parent, prefix=prefix)
    staging = Path(raw_staging)
    try:
        os.chmod(staging, mode)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(content)
        os.replace(staging, target)
    except Exception:
        staging.unlink(missing_ok=True)
        raise


def write_rpc_conf(state: Path, secret: str) -> Path:
    state.mkdir(parents=True, mode=0o700, exist_ok=True)
    target = state / "rpc.conf"
    _write_atomic(target, f"rpc-secret={secret}\n", 0o600, ".rpc.conf.")
    return target


def write_hook_shims(state: Path, python: str) -> tuple[Path, Path]:
    hooks = state / "hooks"
    hooks.mkdir(parents=True, exist_ok=True)
    written = []
    for mode in ("complete", "error"):
        target = hooks / f"{mode}.sh"
        content = _SHIM.format(
            python=shlex.quote(python),
            mode=mode,
            state=shlex.quote(str(state)),
            config=shlex.quote(str(_config_path())),
        )
        _write_atomic(target, content, 0o755, f".{mode}.sh.")
        written.append(target)
    return written[0], written[1]


def read_generation(state: Path) -> int:
    try:
        return int((state / "generation").read_text().strip())
    except (OSError, ValueError):
        return 0


def bump_generation(state: Path) -> int:
    target = state / "generation"
    with held(beside(target)):
        value = read_generation(state) + 1
        atomic_write(target, str(value))
    return value


def _failures(log: Path) -> tuple[set[str], set[str]]:
    """Gids history records as failed, and, for records written before gids
    were kept, the URLs whose latest record is a failure."""
    gids: set[str] = set()
    urls: set[str] = set()
    try:
        lines = log.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return gids, urls
    for raw in lines:
        try:
            record = json.loads(raw)
        except json.JSONDecodeError:
            continue
        if not isinstance(record, dict):
            continue
        url = str(record.get("url", ""))
        if record.get("status") == "error":
            if record.get("gid"):
                gids.add(str(record["gid"]))
            elif url:
                urls.add(url)
        else:
            urls.discard(url)
    return gids, urls


def _session_blocks(text: str) -> list[list[str]]:
    blocks: list[list[str]] = []
    for line in text.splitlines():
        if line and not line[0].isspace():
            blocks.append([line])
        elif blocks:
            blocks[-1].append(line)
    return blocks


def _already_failed(block: list[str], gids: set[str], urls: set[str]) -> bool:
    if any(uri in urls for uri in block[0].split("\t") if uri):
        return True
    return any(line.strip().startswith("gid=") and line.strip()[4:] in gids for line in block[1:])


def prune_failed(state: Path) -> int:
    """Take downloads history already records as failed out of the session.

    aria2 saves failed downloads with the unfinished ones, so every start
    re-added them, they failed again, and each start raised the same
    "Download failed" banners. A failure stays listed until the daemon stops;
    history keeps it after that.
    """
    session = state / "session"
    if not session.exists():
        return 0
    gids, urls = _failures(state / "history.jsonl")
    blocks = _session_blocks(session.read_text(errors="replace"))
    kept = [block for block in blocks if not _already_failed(block, gids, urls)]
    if len(kept) == len(blocks):
        return 0
    atomic_write(session, "".join("\n".join(block) + "\n" for block in kept))
    return len(blocks) - len(kept)


def quarantine_session(state: Path) -> Path | None:
    """Move a session aria2 could not start with aside, never over an older one:
    the first holds the queue, and a later one may hold nothing."""
    session = state / "session"
    if not session.exists():
        return None
    target = state / f"session.bad.{time.strftime('%Y%m%d-%H%M%S')}"
    n = 1
    while target.exists():
        target = state / f"session.bad.{time.strftime('%Y%m%d-%H%M%S')}.{n}"
        n += 1
    session.replace(target)
    return target


def aria2_args(cfg: Config, state: Path, port: int, secret: str) -> list[str]:
    complete, error = write_hook_shims(state, sys.executable)
    conf = write_rpc_conf(state, secret)
    args = [
        "aria2c",
        "--enable-rpc",
        "--rpc-listen-all=false",
        f"--rpc-listen-port={port}",
        f"--conf-path={conf}",
        "--continue=true",
        "--auto-file-renaming=true",
        "--allow-overwrite=false",
        "--max-tries=5",
        "--retry-wait=3",
        "--daemon=false",
        f"--max-concurrent-downloads={cfg.general.max_concurrent}",
        f"--max-connection-per-server={cfg.limits.connections}",
        f"--split={cfg.limits.splits}",
        f"--min-split-size={cfg.limits.min_split}",
        f"--max-download-limit={cfg.limits.per_download}",
        f"--save-session={state / 'session'}",
        "--save-session-interval=30",
        f"--on-download-complete={complete}",
        f"--on-download-error={error}",
        f"--log={state / 'aria2.log'}",
        "--log-level=error",
        # BitTorrent. Downloading stops the moment the file is whole: seeding
        # is a commitment of upstream bandwidth for an unbounded time, and firelink
        # does not make that on anyone's behalf.
        "--seed-time=0",
        "--follow-torrent=true",
        # Most magnets carry no trackers at all, so without the DHT they never
        # resolve past their metadata.
        "--enable-dht=true",
        "--enable-peer-exchange=true",
        "--bt-enable-lpd=true",
        f"--listen-port={BT_PORTS}",
        f"--dht-listen-port={BT_PORTS}",
        # Kept with the rest of the state so the routing table survives a
        # restart and the next magnet resolves without rediscovering the DHT.
        f"--dht-file-path={state / 'dht.dat'}",
    ]
    session = state / "session"
    if session.exists():
        args.append(f"--input-file={session}")
    return args


def port_status(port: int, secret: str) -> str:
    """"ours", "foreign" (something else answers there) or "free"."""
    return _probe(port, secret)


def _probe(port: int, secret: str) -> str:
    client = Aria2("127.0.0.1", port, secret, timeout=1.0)
    try:
        client.get_version()
        return "ours"
    except Aria2Error:
        return "foreign"
    except Aria2Unreachable:
        return "free" if _bindable(port) else "foreign"


def _bindable(port: int) -> bool:
    """A daemon shutting down refuses connections while still holding its
    listening socket, so 'connection refused' does not imply we can bind."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        # A daemon that has only just stopped leaves its socket in
        # TIME_WAIT. aria2 sets this and would bind; without it the probe
        # is stricter than the thing it is answering for.
        probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            probe.bind(("127.0.0.1", port))
            return True
        except OSError:
            return False


def _wait_bindable(port: int, timeout: float) -> bool:
    deadline = time.monotonic() + timeout
    while True:
        if _bindable(port):
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.05)


def args_signature(args: list[str]) -> str:
    filtered = [arg for arg in args if not arg.startswith("--input-file=")]
    return hashlib.sha1("\n".join(filtered).encode(), usedforsecurity=False).hexdigest()


def read_signature(state: Path) -> str:
    try:
        return (state / "args.sha").read_text().strip()
    except OSError:
        return ""


def write_signature(state: Path, value: str) -> None:
    atomic_write(state / "args.sha", value)


def stop_if_stale(cfg: Config, state: Path, secret: str, client) -> bool:
    """Stop a daemon still running on arguments firelink no longer asks for.

    A daemon keeps what it started with, and most of these cannot be changed
    over RPC — the DHT could not be switched on for a daemon that predates it
    however long firelink ran. Adopting one is the normal path, so without this a
    setting added today reaches a machine only when something else stops the
    daemon.

    Only stops it, and only while nothing is in flight. Starting the
    replacement is left to the path that already knows how to wait for the
    port and how to say so when it cannot — killing a daemon and then handing
    back a client pointing at nothing is worse than any staleness.
    """
    if args_signature(aria2_args(cfg, state, PORT, secret)) == read_signature(state):
        return False
    try:
        if client.tell_active() or client.tell_waiting():
            return False
        client.shutdown()
    except (Aria2Error, Aria2Unreachable):
        return False
    clear_pid(state)
    return True


def _spawn(cfg: Config, state: Path, port: int, secret: str) -> subprocess.Popen:
    state.mkdir(parents=True, mode=0o700, exist_ok=True)
    prune_failed(state)
    if not (state / "session").exists():
        from . import started

        started.prune(state, [])
    write_signature(state, args_signature(aria2_args(cfg, state, port, secret)))
    with open(state / "spawn.log", "wb") as log:
        process = subprocess.Popen(
            aria2_args(cfg, state, port, secret),
            stdout=log,
            stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL,
            start_new_session=True,
            cwd=os.path.expanduser("~"),
            env=spawn_env(),
        )
    write_pid(state, process.pid)
    from . import schedule

    schedule.start_if_needed(cfg, state, _config_path())
    return process


_LISTEN_PORT = re.compile(r"--rpc-listen-port=(\d+)")


def aria2_processes() -> list[tuple[int, int]]:
    """Every aria2 on the machine, as (pid, port).

    Found by process rather than by scanning a range of ports: a range only
    finds what happens to be inside it, and the whole problem is daemons that
    ended up somewhere nobody recorded.
    """
    try:
        out = subprocess.run(
            ["ps", "-axww", "-o", "pid=,command="],
            capture_output=True,
            text=True,
            check=False,
            timeout=10,
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return []
    found = []
    for line in out.splitlines():
        if "aria2c" not in line:
            continue
        head, _, rest = line.strip().partition(" ")
        port = _LISTEN_PORT.search(rest)
        if not port:
            continue
        try:
            found.append((int(head), int(port.group(1))))
        except ValueError:
            continue
    return found


def runs_aria2(pid: int) -> bool:
    """Whether pid is still an aria2 daemon. A pid file outlives its process,
    and after a reboot the number can belong to any program."""
    return pid > 0 and any(found == pid for found, _port in aria2_processes())


def strays(state: Path) -> list[tuple[int, int]]:
    """aria2 daemons this firelink cannot talk to, as (pid, port).

    Older versions moved to the next free port when this one was busy, so a
    machine can be carrying daemons no state directory knows about.
    """
    secret = read_secret(state)
    # Anything answering our secret is ours wherever it sits, including a
    # daemon an older version left on a port it wandered to. Those are retired
    # on the next start; a stray is one nothing can talk to.
    return [
        (pid, port)
        for pid, port in aria2_processes()
        if _probe(port, secret) != "ours"
    ]


def stop_strays(found: list[tuple[int, int]]) -> int:
    stopped = 0
    for pid, _port in found:
        _terminate(pid)
        stopped += 1
    return stopped


def _tail_log(state: Path, lines: int = 20) -> str:
    # spawn.log is rewritten by every start and holds why this one failed;
    # aria2.log is appended across every run there has ever been.
    for name in ("spawn.log", "aria2.log"):
        target = state / name
        if target.exists():
            body = target.read_text(errors="replace").splitlines()[-lines:]
            if body:
                return "\n".join(body)
    return "(no log output)"


def _retire_wanderer(state: Path, secret: str) -> None:
    """Bring home a daemon an older version left on some other port.

    It answers our secret, so it is ours and can be asked to stop rather than
    killed: aria2 writes its session on the way down, and the downloads it was
    carrying come back when the daemon restarts on the one port.
    """
    previous = read_port(state)
    if previous == PORT or _probe(previous, secret) != "ours":
        return
    try:
        Aria2("127.0.0.1", previous, secret, timeout=2.0).shutdown()
    except (Aria2Error, Aria2Unreachable):
        return
    # Wait for it to be gone, not merely unresponsive: aria2 writes its
    # session on the way out, and a replacement that starts first reads a
    # session file that does not yet hold the queue.
    deadline = time.monotonic() + 10.0
    while time.monotonic() < deadline and _probe(previous, secret) == "ours":
        time.sleep(0.05)
    _wait_bindable(previous, 5.0)


def connect_if_running(state: Path | None = None) -> Aria2 | None:
    where = STATE_DIR if state is None else state
    secret_file = where / "rpc.secret"
    if not secret_file.exists():
        return None
    try:
        secret = secret_file.read_text().strip()
    except OSError:
        return None
    if not secret or _probe(PORT, secret) != "ours":
        return None
    return Aria2("127.0.0.1", PORT, secret, state=where)


def ensure_running(cfg: Config, state: Path | None = None) -> Aria2:
    client = _ensure_running(cfg, state)

    def revive() -> tuple[int, str]:
        try:
            fresh = _ensure_running(cfg, state)
        except (Aria2Missing, DaemonStartFailed) as exc:
            raise Aria2Unreachable(str(exc)) from exc
        return fresh.port, fresh.secret

    client.revive = revive
    return client


def _ensure_running(cfg: Config, state: Path | None = None) -> Aria2:
    if shutil.which("aria2c") is None:
        raise Aria2Missing("aria2c not found — brew install aria2")

    state = STATE_DIR if state is None else state
    # Two starting together both found the port free and both spawned; the
    # loser's pid then overwrote the winner's.
    with held(state / "daemon.lock"):
        return _adopt_or_spawn(cfg, state)


def _adopt_or_spawn(cfg: Config, state: Path) -> Aria2:
    secret = read_secret(state)

    if _probe(PORT, secret) == "ours":
        client = Aria2("127.0.0.1", PORT, secret, state=state)
        if not stop_if_stale(cfg, state, secret, client):
            write_port(state, PORT)
            return client

    _retire_wanderer(state, secret)

    # Not answering, but our own pid file says it is alive: a daemon of ours
    # holding a secret it no longer shares. Nothing can reach it, so it goes
    # rather than being left to hold the port and its downloads unseen.
    stale = read_pid(state)
    if alive(stale) and runs_aria2(stale):
        _terminate(stale)
    clear_pid(state)

    # A daemon just asked to stop keeps its listening socket for a moment, so
    # "cannot bind" right now does not mean the port belongs to someone else.
    if not _wait_bindable(PORT, 5.0):
        raise DaemonStartFailed(
            f"port {PORT} is held by something that is not firelink — "
            f"stop it, or run `firelink kill --strays` to see what is listening"
        )

    process = _spawn(cfg, state, PORT, secret)
    ready = (
        _await_rpc(PORT, secret, 5.0)
        if process is None
        else _await_rpc(PORT, secret, 5.0, process)
    )
    if ready:
        write_port(state, PORT)
        return Aria2("127.0.0.1", PORT, secret, state=state)

    if process is not None and process.poll() is None:
        _terminate(process.pid)
    clear_pid(state)
    kept = quarantine_session(state)
    moved = f"\nthe queue was moved to {kept} — move it back to session to restore it" if kept else ""
    raise DaemonStartFailed(f"aria2c did not answer within 5s\n{_tail_log(state)}{moved}")


def _await_rpc(
    port: int, secret: str, timeout: float, process: subprocess.Popen | None = None
) -> bool:
    client = Aria2("127.0.0.1", port, secret, timeout=1.0)
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if process is not None and process.poll() is not None:
            return False
        try:
            client.get_version()
            return True
        except (Aria2Unreachable, Aria2Error):
            time.sleep(0.1)
    return False
