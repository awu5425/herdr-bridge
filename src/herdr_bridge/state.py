"""Indexed, ACID SQLite WAL state store for 1:1 pane <-> hc terminal bindings."""

from __future__ import annotations

from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from pathlib import Path
import sqlite3
import threading
import time
from typing import NamedTuple

_SCHEMA = (
    "PRAGMA journal_mode=WAL;PRAGMA synchronous=NORMAL;PRAGMA busy_timeout=5000;"
    "CREATE TABLE IF NOT EXISTS bindings ("
    "pane_id TEXT PRIMARY KEY, hc_address TEXT NOT NULL UNIQUE, "
    "workspace_id TEXT NOT NULL DEFAULT '', tab_id TEXT NOT NULL DEFAULT '');"
    "CREATE INDEX IF NOT EXISTS idx_ws ON bindings(workspace_id);"
    "CREATE INDEX IF NOT EXISTS idx_tab ON bindings(tab_id);"
)


class StateCorruptionError(RuntimeError):
    """Raised when the binding store file is corrupt instead of silently wiping state."""


class Binding(NamedTuple):
    """Persistent 1:1 mapping between a Herdr pane and an hc terminal."""

    pane_id: str
    hc_address: str
    workspace_id: str = ""
    tab_id: str = ""


def _req(name: str, val: str) -> str:
    if not isinstance(val, str) or not val.strip():
        raise ValueError(f"{name} must be a non-empty string, got {val!r}")
    return val


class BindingStore:
    """SQLite WAL B-tree persistence enforcing 1:1 pane <-> hc bindings across processes."""

    def __init__(self, path: Path) -> None:
        self.path, self._lock, self._seq_floor = Path(path), threading.RLock(), 0
        self.path.parent.mkdir(parents=True, exist_ok=True)
        try:
            self._conn = sqlite3.connect(self.path, timeout=5.0, isolation_level=None, check_same_thread=False)
            self._conn.executescript(_SCHEMA)
        except sqlite3.DatabaseError as exc:
            raise StateCorruptionError(
                f"Corrupt binding store {self.path}: {exc}. Delete it and run 'hb doctor' (daemon auto-relinks live panes)."
            ) from exc

    @contextmanager
    def _tx(self) -> Iterator[None]:
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                yield
                self._conn.execute("COMMIT")
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def count(self) -> int:
        with self._lock:
            return int(self._conn.execute("SELECT COUNT(*) FROM bindings").fetchone()[0])

    def _q(self, sql: str, params: tuple = ()) -> list[Binding]:
        with self._lock:
            return [Binding(*r) for r in self._conn.execute(sql, params).fetchall()]

    def all_bindings(self) -> list[Binding]:
        return self._q("SELECT * FROM bindings ORDER BY pane_id")

    def by_workspace(self, workspace_id: str) -> list[Binding]:
        return self._q("SELECT * FROM bindings WHERE workspace_id = ?", (workspace_id,))

    def by_tab(self, tab_id: str) -> list[Binding]:
        return self._q("SELECT * FROM bindings WHERE tab_id = ?", (tab_id,))

    def get_by_pane(self, pane_id: str) -> Binding | None:
        rows = self._q("SELECT * FROM bindings WHERE pane_id = ?", (_req("pane_id", pane_id),))
        return rows[0] if rows else None

    def get_by_hc(self, hc_address: str) -> Binding | None:
        rows = self._q("SELECT * FROM bindings WHERE hc_address = ?", (_req("hc_address", hc_address),))
        return rows[0] if rows else None

    def bind(self, pane_id: str, hc_address: str, workspace_id: str = "", tab_id: str = "") -> Binding:
        row = (_req("pane_id", pane_id), _req("hc_address", hc_address), workspace_id, tab_id)
        return self._q("INSERT OR REPLACE INTO bindings VALUES (?,?,?,?) RETURNING *", row)[0]

    def bind_many(self, rows: Iterable[tuple[str, str, str, str]]) -> int:
        items = [(_req("pane_id", p), _req("hc_address", a), w, t) for p, a, w, t in rows]
        if not items:
            return 0
        with self._tx():
            before = self._conn.total_changes
            self._conn.executemany("INSERT OR IGNORE INTO bindings VALUES (?,?,?,?)", items)
            return self._conn.total_changes - before

    def migrate_pane(self, old_pane_id: str, new_pane_id: str, workspace_id: str = "", tab_id: str = "") -> Binding | None:
        _req("old_pane_id", old_pane_id)
        _req("new_pane_id", new_pane_id)
        with self._tx():
            if not (old := self._conn.execute("SELECT * FROM bindings WHERE pane_id = ?", (old_pane_id,)).fetchone()):
                return None
            if old_pane_id != new_pane_id:
                self._conn.execute("DELETE FROM bindings WHERE pane_id = ?", (new_pane_id,))
            r = self._conn.execute(
                "UPDATE bindings SET pane_id=?, workspace_id=?, tab_id=? WHERE pane_id=? RETURNING *",
                (new_pane_id, workspace_id or old[2], tab_id or old[3], old_pane_id),
            ).fetchone()
            return Binding(*r) if r else None

    def unbind_pane(self, pane_id: str) -> Binding | None:
        rows = self._q("DELETE FROM bindings WHERE pane_id = ? RETURNING *", (_req("pane_id", pane_id),))
        return rows[0] if rows else None

    def unbind_panes(self, pane_ids: Iterable[str]) -> list[Binding]:
        ids = [pid for pid in pane_ids if pid]
        if not ids:
            return []
        removed: list[Binding] = []
        with self._tx():
            for i in range(0, len(ids), 500):
                chunk = ids[i : i + 500]
                removed.extend(Binding(*r) for r in self._conn.execute(
                    f"DELETE FROM bindings WHERE pane_id IN ({','.join('?' * len(chunk))}) RETURNING *", chunk
                ).fetchall())
        return removed

    def unbind_hc(self, hc_address: str) -> list[Binding]:
        return self._q("DELETE FROM bindings WHERE hc_address = ? RETURNING *", (_req("hc_address", hc_address),))

    def next_seq(self, pane_id: str, count: int = 1) -> int:
        """Hybrid logical clock (time_ns + monotonic floor) fitting uint64 with zero disk I/O."""
        _req("pane_id", pane_id)
        if count < 1:
            raise ValueError(f"count must be >= 1, got {count!r}")
        with self._lock:
            first = max(self._seq_floor + 1, time.time_ns())
            self._seq_floor = first + count - 1
            return first
