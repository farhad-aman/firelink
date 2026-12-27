import json
import os
from pathlib import Path

from . import search
from .filelock import atomic_write, beside, held

_BLOCK = 8192


def append(record: dict, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(record, ensure_ascii=False) + "\n"
    with held(beside(path)), open(path, "a", encoding="utf-8") as fh:
        fh.write(line)
        fh.flush()
        os.fsync(fh.fileno())


def key(record: dict) -> tuple:
    """What makes two history lines the same download.

    The same file fetched twice is two records, so the name alone will not do.
    """
    return (record.get("ts"), record.get("path"), record.get("name"))


def remove_entry(path: Path, record: dict) -> bool:
    if not path.exists():
        return False
    with held(beside(path)):
        return _remove(path, key(record))


def _remove(path: Path, target: tuple) -> bool:
    kept: list[str] = []
    removed = False
    for raw in path.read_text(encoding="utf-8", errors="replace").splitlines():
        if not removed:
            try:
                if key(json.loads(raw)) == target:
                    removed = True
                    continue
            except json.JSONDecodeError:
                pass
        kept.append(raw)
    if removed:
        atomic_write(path, "".join(line + "\n" for line in kept))
    return removed


def _lines_backwards(path: Path):
    """Lines from the end of the file towards the start.

    A search wants the newest matches, so reading forwards means parsing the
    whole log to throw away all but the last few of it.
    """
    with open(path, "rb") as fh:
        fh.seek(0, os.SEEK_END)
        remaining = fh.tell()
        carry = b""
        while remaining > 0:
            step = min(_BLOCK, remaining)
            remaining -= step
            fh.seek(remaining)
            pieces = (fh.read(step) + carry).split(b"\n")
            # The first piece may be half a line, finished by the block before.
            carry = pieces[0]
            for piece in reversed(pieces[1:]):
                if piece:
                    yield piece
        if carry:
            yield carry


def find(path: Path, query: str, n: int) -> list[dict]:
    """Matching records from the whole log, newest n kept, oldest first.

    tail() reads backwards from the end and stops, so it cannot answer a search
    — a name older than the last n records would never be seen. This reads
    backwards too, but keeps going until it has n matches or runs out of file.
    """
    if n <= 0 or not path.exists():
        return []
    if not search.active(query):
        return tail(path, n)

    found: list[dict] = []
    for raw in _lines_backwards(path):
        try:
            parsed = json.loads(raw.decode("utf-8", errors="replace"))
        except json.JSONDecodeError:
            continue
        if isinstance(parsed, dict) and search.matches(parsed.get("name") or "", query):
            found.append(parsed)
            if len(found) >= n:
                break
    found.reverse()
    return found


def tail(path: Path, n: int) -> list[dict]:
    if n <= 0 or not path.exists():
        return []
    records: list[dict] = []
    for raw in _lines_backwards(path):
        try:
            parsed = json.loads(raw.decode("utf-8", errors="replace"))
        except json.JSONDecodeError:
            continue
        if isinstance(parsed, dict):
            records.append(parsed)
            if len(records) >= n:
                break
    records.reverse()
    return records
