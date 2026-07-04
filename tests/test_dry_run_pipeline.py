""
import json
import os
import time
from pathlib import Path

import pytest

from bot import journal, state_manager, trader, universe
from bot.config import Settings
from bot.signal_reader import IbSignal

@pytest.fixture
def tmp_env(tmp_path, monkeypatch):
    db = tmp_path / "trades.db"
    inbox = tmp_path / "inbox"
    processed = tmp_path / "processed"
    inbox.mkdir(); processed.mkdir()
    monkeypatch.setenv("SIGNAL_INBOX_DIR", str(inbox))
    monkeypatch.setenv("SIGNAL_PROCESSED_DIR", str(processed))
    monkeypatch.setenv("DRY_RUN", "1")
    monkeypatch.setenv("RISK_PCT", "0.005")
    monkeypatch.setenv("MAX_PCT_NAV_PER_NAME", "0.25")
    monkeypatch.setenv("TRAIL_SL_MIN_DELTA_PCT", "0.005")
    monkeypatch.setenv("DD_HALT_PCT", "0.40")
    monkeypatch.setattr("bot.config.DB_PATH", db)
    monkeypatch.setattr("bot.kill_switch.KILL_SENTINEL", tmp_path / "KILL")
    monkeypatch.setattr("bot.kill_switch.RECONCILER_HALT_SENTINEL", tmp_path / "RECONCILER_HALT")
    journal.init_db(db)
    state_manager.init_state_table(db)
    universe._universe.clear()
    universe._universe["NVDA"] = universe.UniverseEntry("NVDA", "us", "STK")
    s = Settings.from_env()
    return s

class FakeAsset:
    sec_type = "STK"
    multiplier = 1.0
    min_tick = 0.01
    sz_decimals = 0
    exchange = "SMART"
    name = "NVDA"
    max_leverage = 4

class FakeIBClient:
    def __init__(self, equity=100_000.0):
        self._equity = equity

    def account_value(self):
        return self._equity

    def asset(self, coin):
        return FakeAsset()

    def round_price(self, coin, px):
        return round(px / 0.01) * 0.01

    def _floor_size_for_ib(self, coin, sz):
        return float(int(sz)), None

def _sig(coin="NVDA"):
    return IbSignal(
        coin=coin, side="long", tf="1d", asset_class="us",
        entry_trigger=150.0, entry_limit_cap=150.36,
        sl_initial=143.0, tp1=160.5,
        sl_dist_pct=0.0467, c_low=143.0, b_high=150.0,
        signal_bar_ts_ms=1779000000000,
        signal_ts_ms=int(time.time() * 1000),
        risk_size_hint_pct=0.005,
        max_sl_dist_pct=0.10,
        ttl_sec=86400, source_file="test",
    )

def test_dry_run_executes_signal(tmp_env, monkeypatch):
    s = tmp_env

    monkeypatch.setattr("bot.sessions.is_session_open", lambda *a, **k: (True, "test-RTH"))
    fake_ib = FakeIBClient()
    ok = trader.execute_signal(_sig(), fake_ib, s)
    assert ok

    state = state_manager.get_state("NVDA", "1d")
    assert state is not None
    assert state["tp1_hit"] is False
    assert state["sl_initial"] == 143.0
    assert state["full_size"] > 0
    assert state["dry_run"] is True

def test_kill_switch_blocks_entry(tmp_env, tmp_path):
    s = tmp_env

    from bot import kill_switch
    kill_switch.KILL_SENTINEL.write_text("test")
    fake_ib = FakeIBClient()
    ok = trader.execute_signal(_sig(), fake_ib, s)
    assert not ok
    assert state_manager.get_state("NVDA", "1d") is None

def test_session_closed_does_not_mark_processed(tmp_env, monkeypatch):
    s = tmp_env

    monkeypatch.setattr("bot.sessions.is_session_open", lambda *a, **k: (False, "weekend"))
    fake_ib = FakeIBClient()
    ok = trader.execute_signal(_sig(), fake_ib, s)
    assert not ok
    assert not state_manager.is_signal_processed("NVDA", "1d", 1779000000000)

def test_unknown_universe_skip(tmp_env):
    s = tmp_env
    universe._universe.clear()
    fake_ib = FakeIBClient()
    ok = trader.execute_signal(_sig(coin="UNKNOWN"), fake_ib, s)
    assert not ok

def test_uk_v106_entry_still_uses_half_size_split(tmp_env, monkeypatch):
    ""
    s = tmp_env
    monkeypatch.setattr("bot.sessions.is_session_open", lambda *a, **k: (True, "test-RTH"))
    captured = {}
    real_place = trader.order_router.place_bracket

    def _spy(ib_client, coin, *args, **kw):
        captured["full_size"] = args[4]
        captured["half_size"] = args[5]
        return real_place(ib_client, coin, *args, **kw)

    monkeypatch.setattr(trader.order_router, "place_bracket", _spy)
    fake_ib = FakeIBClient()
    ok = trader.execute_signal(_sig(), fake_ib, s)
    assert ok
    assert captured["half_size"] == captured["full_size"] / 2.0
    state = state_manager.get_state("NVDA", "1d")
    assert state["exit_mode"] == "tp1_then_trail"
