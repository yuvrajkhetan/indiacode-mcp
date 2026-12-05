"""Two-level cache: in memory, then a SQLite file on disk that survives restarts.

The disk cache lives in $INDIACODE_CACHE_DIR (default ~/.cache/indiacode-mcp). Set
INDIACODE_CACHE_DIR=off to keep everything in memory only. INDIACODE_CACHE_MAX_MB caps
its size (default 1000); the least recently used entries are dropped first.
"""

from __future__ import annotations

import json
import logging
import os
import sqlite3
import threading
import time
from collections import OrderedDict
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)


class _Memory:
    def __init__(self, max_items: int) -> None:
        self.max_items = max_items
        self._d: OrderedDict[str, tuple[float, Any]] = OrderedDict()

    def get(self, key: str) -> Any:
        hit = self._d.get(key)
        if hit is None:
            return None
        expires, val = hit
        if time.time() > expires:
            self._d.pop(key, None)
            return None
        self._d.move_to_end(key)
        return val

    def set(self, key: str, val: Any, ttl: float) -> None:
        self._d[key] = (time.time() + ttl, val)
        self._d.move_to_end(key)
        while len(self._d) > self.max_items:
            self._d.popitem(last=False)


class Cache:
    def __init__(self, directory: str | None = None, max_mb: int | None = None, memory_items: int = 512) -> None:
        self._mem = _Memory(memory_items)
        self._lock = threading.Lock()
        self._db: sqlite3.Connection | None = None
        self._writes = 0
        self.max_bytes = (max_mb if max_mb is not None else int(os.environ.get("INDIACODE_CACHE_MAX_MB", "1000"))) * 1_000_000
        directory = directory if directory is not None else os.environ.get(
            "INDIACODE_CACHE_DIR", str(Path.home() / ".cache" / "indiacode-mcp"))
        if directory and directory.lower() not in ("off", "none", "0", "false"):
            try:
                Path(directory).mkdir(parents=True, exist_ok=True)
                self.path = str(Path(directory) / "cache.sqlite3")
                self._db = sqlite3.connect(self.path, check_same_thread=False, isolation_level=None)
                self._db.execute("PRAGMA journal_mode=WAL")
                self._db.execute(
                    "CREATE TABLE IF NOT EXISTS cache (key TEXT PRIMARY KEY, value TEXT NOT NULL, "
                    "expires REAL NOT NULL, used REAL NOT NULL, size INTEGER NOT NULL)")
                self._db.execute("CREATE INDEX IF NOT EXISTS cache_used ON cache(used)")
            except (OSError, sqlite3.Error) as e:
                log.warning("Disk cache disabled (%s); using memory only.", e)
                self._db = None

    @property
    def on_disk(self) -> bool:
        return self._db is not None

    def get(self, key: str) -> Any:
        val = self._mem.get(key)
        if val is not None or self._db is None:
            return val
        now = time.time()
        with self._lock:
            row = self._db.execute("SELECT value, expires FROM cache WHERE key=?", (key,)).fetchone()
            if row is None:
                return None
            if row[1] < now:
                self._db.execute("DELETE FROM cache WHERE key=?", (key,))
                return None
            self._db.execute("UPDATE cache SET used=? WHERE key=?", (now, key))
        val = json.loads(row[0])
        self._mem.set(key, val, max(1.0, row[1] - now))
        return val

    def set(self, key: str, val: Any, ttl: float) -> None:
        self._mem.set(key, val, ttl)
        if self._db is None:
            return
        data = json.dumps(val, ensure_ascii=False)
        now = time.time()
        with self._lock:
            self._db.execute(
                "INSERT OR REPLACE INTO cache (key, value, expires, used, size) VALUES (?,?,?,?,?)",
                (key, data, now + ttl, now, len(data)))
            self._writes += 1
            if self._writes % 100 == 0:
                self._prune()

    def _prune(self) -> None:
        assert self._db is not None
        self._db.execute("DELETE FROM cache WHERE expires < ?", (time.time(),))
        total = self._db.execute("SELECT COALESCE(SUM(size),0) FROM cache").fetchone()[0]
        if total <= self.max_bytes:
            return
        excess = total - int(self.max_bytes * 0.8)
        rows = self._db.execute("SELECT key, size FROM cache ORDER BY used ASC").fetchall()
        drop = []
        for key, size in rows:
            if excess <= 0:
                break
            drop.append((key,))
            excess -= size
        self._db.executemany("DELETE FROM cache WHERE key=?", drop)
