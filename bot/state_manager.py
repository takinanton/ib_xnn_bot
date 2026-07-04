""
from __future__ import annotations

import json
import sqlite3
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator, Optional

from bot import config

_LOCK = threading.RLock()

def _db_path() -> Path:
    ""
    return config.DB_PATH

@contextmanager
def _conn(db_path: Path | None = None) -> Iterator[sqlite3.Connection]:
    p = db_path if db_path is not None else _db_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(p)
    con.row_factory = sqlite3.Row
    try:
        yield con
        con.commit()
    finally:
        con.close()

def init_state_table(db_path: Path | None = None) -> None:
    with _conn(db_path) as con:
        con.executescript(
            "..."
        )

def get_state(coin: str, tf: str) -> Optional[dict[str, Any]]:
    with _LOCK, _conn() as con:
        row = con.execute(
            "SELECT state_json FROM position_state WHERE coin=? AND tf=?",
            (coin, tf),
        ).fetchone()
        if row is None:
            return None
        return json.loads(row["state_json"])

def set_state(coin: str, tf: str, state: dict[str, Any]) -> None:
    ""
    with _LOCK, _conn() as con:
        con.execute(
            """INSERT INTO position_state(coin, tf, state_json, updated_at)
               VALUES(?, ?, ?, datetime('now'))
               ON CONFLICT(coin, tf) DO UPDATE SET
                   state_json=excluded.state_json, updated_at=excluded.updated_at""",
            (coin, tf, json.dumps(state)),
        )

def update_state(coin: str, tf: str, patch: dict[str, Any]) -> None:
    ""
    with _LOCK, _conn() as con:
        row = con.execute(
            "SELECT state_json FROM position_state WHERE coin=? AND tf=?",
            (coin, tf),
        ).fetchone()
        cur = json.loads(row["state_json"]) if row else {}
        cur.update(patch)
        con.execute(
            """INSERT INTO position_state(coin, tf, state_json, updated_at)
               VALUES(?, ?, ?, datetime('now'))
               ON CONFLICT(coin, tf) DO UPDATE SET
                   state_json=excluded.state_json, updated_at=excluded.updated_at""",
            (coin, tf, json.dumps(cur)),
        )

def delete_state(coin: str, tf: str) -> None:
    with _LOCK, _conn() as con:
        con.execute("DELETE FROM position_state WHERE coin=? AND tf=?", (coin, tf))

def list_states() -> list[tuple[str, str, dict[str, Any]]]:
    ""
    with _LOCK, _conn() as con:
        rows = con.execute("SELECT coin, tf, state_json FROM position_state").fetchall()
        return [(r["coin"], r["tf"], json.loads(r["state_json"])) for r in rows]

def mark_signal_processed(
    coin: str, tf: str, signal_bar_ts_ms: int, outcome: str
) -> None:
    ""
    with _LOCK, _conn() as con:
        con.execute(
            """INSERT INTO processed_signals(coin, tf, signal_bar_ts_ms, processed_at, outcome)
               VALUES(?, ?, ?, datetime('now'), ?)
               ON CONFLICT(coin, tf, signal_bar_ts_ms) DO NOTHING""",
            (coin, tf, signal_bar_ts_ms, outcome),
        )

def is_signal_processed(coin: str, tf: str, signal_bar_ts_ms: int) -> bool:
    with _LOCK, _conn() as con:
        row = con.execute(
            "SELECT 1 FROM processed_signals WHERE coin=? AND tf=? AND signal_bar_ts_ms=? LIMIT 1",
            (coin, tf, signal_bar_ts_ms),
        ).fetchone()
        return row is not None

def prune_processed_signals(older_than_sec: int = 86400 * 14) -> int:
    ""
    with _LOCK, _conn() as con:
        cur = con.execute(
            "DELETE FROM processed_signals WHERE processed_at < datetime('now', ?)",
            (f"-{older_than_sec} seconds",),
        )
        return cur.rowcount
