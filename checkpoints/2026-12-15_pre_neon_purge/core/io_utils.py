"""Atomic file persistence and thread-safe per-path locked JSONL append utilities."""
from __future__ import annotations

import json
import os
from pathlib import Path
import threading
from typing import Any, Dict

_LOCK_REGISTRY_GUARD = threading.Lock()
_PATH_LOCKS: Dict[str, threading.Lock] = {}


def get_path_lock(path: Path) -> threading.Lock:
    """Returns a process-wide per-path threading.Lock keyed by resolved file path."""
    key = str(path.resolve())
    with _LOCK_REGISTRY_GUARD:
        lock = _PATH_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _PATH_LOCKS[key] = lock
        return lock


_get_path_lock = get_path_lock


def atomic_write_text(path: Path, content: str, *, encoding: str = "utf-8") -> Path:
    """Atomically writes text via sibling temp file -> flush -> fsync -> os.replace."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = target.parent / f".{target.name}.{os.getpid()}.{threading.get_ident()}.tmp"
    lock = get_path_lock(target)
    with lock:
        try:
            with tmp_path.open("w", encoding=encoding) as fh:
                fh.write(content)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp_path, target)
        except Exception:
            try:
                if tmp_path.exists():
                    tmp_path.unlink()
            except OSError:
                pass
            raise
    return target


def atomic_write_bytes(path: Path, data: bytes) -> Path:
    """Atomically writes binary bytes via sibling temp file -> flush -> fsync -> os.replace."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = target.parent / f".{target.name}.{os.getpid()}.{threading.get_ident()}.tmp"
    lock = get_path_lock(target)
    with lock:
        try:
            with tmp_path.open("wb") as fh:
                fh.write(data)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp_path, target)
        except Exception:
            try:
                if tmp_path.exists():
                    tmp_path.unlink()
            except OSError:
                pass
            raise
    return target


def atomic_write_json(path: Path, payload: Any, *, indent: int = 2) -> Path:
    """Atomically writes JSON via sibling temp file -> flush -> fsync -> os.replace."""
    text = json.dumps(payload, indent=indent, default=lambda v: v.isoformat() if hasattr(v, "isoformat") else str(v))
    return atomic_write_text(path, text, encoding="utf-8")


def append_jsonl_locked(path: Path, record: Any, *, fsync: bool = False) -> Path:
    """Thread-safely appends a single JSON line under a per-path lock."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(record, default=str) + "\n"
    lock = _get_path_lock(target)
    with lock:
        with target.open("a", encoding="utf-8") as fh:
            fh.write(line)
            fh.flush()
            if fsync:
                os.fsync(fh.fileno())
    return target
