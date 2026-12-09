"""Single-writer fsync journal. The snapshot is a rebuildable cache.

Commit order: append checksummed record -> fsync archive -> replace snapshot ->
fsync directory. Recovery tolerates only an unfinished final line, never silent
interior corruption. Every mutation (including inbox delivery) is a commit.
"""
import copy
import fcntl
import hashlib
import json
import os
import re
import tempfile
import time
from pathlib import Path


def encoded(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()


def sync_dir(path):
    fd = os.open(str(path), os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def atomic_json(path, value):
    path = Path(path)
    fd, temp = tempfile.mkstemp(prefix=".checkpoint-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(encoded(value) + b"\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp, path)
        sync_dir(path.parent)
    finally:
        if os.path.exists(temp):
            os.unlink(temp)


def identifier(value):
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}", value):
        raise ValueError("IDs must be 1–64 letters, digits, underscores or hyphens")
    return value


def changes(old, new, path=None):
    """Small structural journal patches; growing histories append only their tail."""
    path = path or []
    if old == new:
        return []
    if isinstance(old, dict) and isinstance(new, dict):
        result = [["delete", path + [k]] for k in old.keys() - new.keys()]
        for key, value in new.items():
            result.extend(changes(old[key], value, path + [key]) if key in old else [["set", path + [key], value]])
        return result
    if isinstance(old, list) and isinstance(new, list) and len(new) >= len(old) and new[:len(old)] == old:
        return [["extend", path, new[len(old):]]]
    return [["set", path, new]]


def apply_changes(state, patch):
    for operation in patch:
        action, path = operation[:2]
        if not path:
            if action != "set":
                raise ValueError("Invalid root patch")
            state = operation[2]
            continue
        parent = state
        for key in path[:-1]:
            parent = parent[key]
        key = path[-1]
        if action == "delete":
            del parent[key]
        elif action == "extend":
            parent[key].extend(operation[2])
        elif action == "set":
            parent[key] = operation[2]
        else:
            raise ValueError("Unknown journal operation")
    return state


KINDS = ("agents", "workflows", "channels", "schedules", "notifications")


class Store:
    def __init__(self, root):
        self.root = Path(root).resolve()
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        sync_dir(self.root.parent)
        self.lock = open(self.root / "daemon.lock", "a+")
        try:
            fcntl.flock(self.lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            self.lock.close()
            raise RuntimeError("Another daemon owns this data directory")
        self.cache = {}
        self.poisoned = False
        try:
            for kind in KINDS:
                folder = self.root / kind
                folder.mkdir(exist_ok=True, mode=0o700)
                sync_dir(self.root)
                for directory in sorted(folder.iterdir()):
                    if directory.is_dir():
                        self._recover(kind, directory.name)
        except BaseException:
            self.close()
            raise

    def directory(self, kind, key):
        if kind not in KINDS:
            raise ValueError("Unknown store kind")
        return self.root / kind / identifier(key)

    def _recover(self, kind, key):
        directory = self.directory(kind, key)
        archive = directory / "archive.jsonl"
        state, seq = None, 0
        if not archive.exists():
            # A crash during initial directory creation leaves an empty entity.
            return
        with archive.open("r+b") as stream:
            while True:
                offset = stream.tell()
                line = stream.readline()
                if not line:
                    break
                if not line.endswith(b"\n"):
                    stream.truncate(offset)
                    stream.flush()
                    os.fsync(stream.fileno())
                    break
                try:
                    record = json.loads(line)
                    checksum = record.pop("checksum")
                    if hashlib.sha256(encoded(record)).hexdigest() != checksum:
                        raise ValueError("Checksum mismatch")
                    if record["seq"] != seq + 1:
                        raise ValueError("Invalid sequence")
                    state = record["state"] if "state" in record else apply_changes(state or {}, record["patch"])
                    seq = record["seq"]
                    if state["revision"] != seq:
                        raise ValueError("Invalid state revision")
                except (ValueError, KeyError, AssertionError, TypeError, IndexError) as exc:
                    raise RuntimeError(f"Corrupt journal {archive} at byte {offset}") from exc
        if state is not None:
            atomic_json(directory / "state.json", state)
            self.cache[(kind, key)] = state

    def get(self, kind, key):
        return copy.deepcopy(self.cache[(kind, identifier(key))])

    def all(self, kind):
        return [copy.deepcopy(s) for (k, _), s in self.cache.items() if k == kind]

    def commit(self, kind, key, state, event, data=None):
        if self.poisoned:
            raise RuntimeError("Storage write failed; restart required to recover the journal")
        directory = self.directory(kind, key)
        directory.mkdir(exist_ok=True, mode=0o700)
        sync_dir(directory.parent)
        state = copy.deepcopy(state)
        state["revision"] = self.cache.get((kind, key), {}).get("revision", 0) + 1
        record = {"version": 1, "seq": state["revision"], "event": event, "data": data, "time": time.time(),
                  "patch": changes(self.cache.get((kind, key), {}), state)}
        record["checksum"] = hashlib.sha256(encoded(record)).hexdigest()
        try:
            with (directory / "archive.jsonl").open("ab") as stream:
                os.chmod(stream.name, 0o600)
                stream.write(encoded(record) + b"\n")
                stream.flush()
                os.fsync(stream.fileno())
            sync_dir(directory)
            atomic_json(directory / "state.json", state)
        except BaseException:
            self.poisoned = True
            raise
        self.cache[(kind, key)] = state
        return copy.deepcopy(state)

    def update(self, kind, key, event, mutate, data=None):
        state = self.get(kind, key)
        mutate(state)
        return self.commit(kind, key, state, event, data)

    def close(self):
        if not self.lock.closed:
            fcntl.flock(self.lock, fcntl.LOCK_UN)
            self.lock.close()
