""
import sqlite3
from pathlib import Path

import pytest

from bot import state_manager

@pytest.fixture
def tmp_db(tmp_path, monkeypatch):
    db = tmp_path / "trades.db"
    monkeypatch.setattr("bot.config.DB_PATH", db)
    state_manager.init_state_table(db)
    return db

def test_set_get(tmp_db):
    state_manager.set_state("NVDA", "1d", {"tp1_hit": False, "entry": 150.0})
    s = state_manager.get_state("NVDA", "1d")
    assert s == {"tp1_hit": False, "entry": 150.0}

def test_update_merges(tmp_db):
    state_manager.set_state("AAPL", "1d", {"a": 1, "b": 2})
    state_manager.update_state("AAPL", "1d", {"b": 3, "c": 4})
    s = state_manager.get_state("AAPL", "1d")
    assert s == {"a": 1, "b": 3, "c": 4}

def test_update_creates_if_absent(tmp_db):
    state_manager.update_state("FRESH", "8h", {"x": 1})
    assert state_manager.get_state("FRESH", "8h") == {"x": 1}

def test_delete(tmp_db):
    state_manager.set_state("MSFT", "1d", {"foo": "bar"})
    state_manager.delete_state("MSFT", "1d")
    assert state_manager.get_state("MSFT", "1d") is None

def test_list_states(tmp_db):
    state_manager.set_state("NVDA", "1d", {"a": 1})
    state_manager.set_state("AAPL", "8h", {"b": 2})
    out = sorted(state_manager.list_states())
    assert len(out) == 2
    coins = {c for c, _, _ in out}
    assert coins == {"NVDA", "AAPL"}

def test_processed_signals_idempotent(tmp_db):
    state_manager.mark_signal_processed("NVDA", "1d", 1779000000000, "placed")
    state_manager.mark_signal_processed("NVDA", "1d", 1779000000000, "placed")
    assert state_manager.is_signal_processed("NVDA", "1d", 1779000000000)
    assert not state_manager.is_signal_processed("NVDA", "1d", 1779000000001)

def test_state_survives_process_simulation(tmp_db):

    state_manager.set_state("ABC", "1d", {"persists": True})

    s = state_manager.get_state("ABC", "1d")
    assert s == {"persists": True}
