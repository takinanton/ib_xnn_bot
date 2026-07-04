""
import logging
import sqlite3
import sys
import time
import unittest.mock as mock

import pytest

from bot import config, exchange_ib, journal, state_manager, trader, universe
from bot.config import Settings
from bot.exchange_ib import _resolve_route
from bot.signal_reader import IbSignal

BAR_TS = 1779000000000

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

    monkeypatch.setattr("bot.exchange_ib._TYPE_HINTS", {})

    trader._UNMAPPED_FUT_WARNED.clear()
    journal.init_db(db)
    state_manager.init_state_table(db)
    universe._universe.clear()
    universe._universe["NVDA"] = universe.UniverseEntry("NVDA", "us", "STK")

    universe._universe["OSE_TOPIX"] = universe.UniverseEntry("OSE_TOPIX", "fut", "FUT")
    universe._universe["OSE_TOPIXM"] = universe.UniverseEntry("OSE_TOPIXM", "fut", "FUT")
    universe._universe["EUREX_FSMI"] = universe.UniverseEntry("EUREX_FSMI", "fut", "FUT")
    universe._universe["EUREX_FXXP"] = universe.UniverseEntry("EUREX_FXXP", "fut", "FUT")
    universe._universe["MES"] = universe.UniverseEntry("MES", "fut", "FUT")
    s = Settings.from_env()
    return s

class FakeAssetStk:
    sec_type = "STK"
    multiplier = 1.0
    min_tick = 0.01
    sz_decimals = 0
    exchange = "SMART"
    name = "NVDA"
    max_leverage = 4

class FakeAssetFut:
    sec_type = "FUT"
    multiplier = 5.0
    min_tick = 0.25
    sz_decimals = 0
    exchange = "CME"
    name = "MES"
    max_leverage = 8

class FakeIBClient:
    def __init__(self, equity=100_000.0):
        self._equity = equity

    def account_value(self):
        return self._equity

    def asset(self, coin):
        return FakeAssetFut() if coin in ("MES",) else FakeAssetStk()

    def fx_to_usd(self, ccy):
        return 1.0

    def round_price(self, coin, px):
        return round(px / 0.01) * 0.01

    def _floor_size_for_ib(self, coin, sz):
        return float(int(sz)), None

def _sig(coin="NVDA", asset_class="us", **kw):
    base = dict(
        coin=coin, side="long", tf="1d", asset_class=asset_class,
        entry_trigger=150.0, entry_limit_cap=150.36,
        sl_initial=143.0, tp1=160.5,
        sl_dist_pct=0.0467, c_low=143.0, b_high=150.0,
        signal_bar_ts_ms=BAR_TS,
        signal_ts_ms=int(time.time() * 1000),
        risk_size_hint_pct=0.005,
        max_sl_dist_pct=0.10,
        ttl_sec=86400, source_file="test",
    )
    base.update(kw)
    return IbSignal(**base)

def _tsmom_sig(**kw):
    base = dict(
        coin="CME_MINI_ES", asset_class="fut",
        strategy="tsmom_12_1", ib_sym="MES", exch="CME", ccy="USD",
        multiplier=5.0, exit_mode="chandelier_atr5",
        tp1=None, risk_size_hint_pct=0.01, atr=10.0,
    )
    base.update(kw)
    return _sig(**base)

def _outcome(coin, tf="1d", ts=BAR_TS):
    con = sqlite3.connect(config.DB_PATH)
    row = con.execute(
        "SELECT outcome FROM processed_signals WHERE coin=? AND tf=? AND signal_bar_ts_ms=?",
        (coin, tf, ts),
    ).fetchone()
    con.close()
    return row[0] if row else None

def test_unmapped_fut_coin_rejected(tmp_env, monkeypatch):
    s = tmp_env
    monkeypatch.setattr("bot.sessions.is_session_open", lambda *a, **k: (True, "test-open"))
    fake_ib = FakeIBClient()
    for coin in ("EUREX_FSMI", "EUREX_FXXP"):
        ok = trader.execute_signal(_sig(coin=coin, asset_class="fut"), fake_ib, s)
        assert not ok
        assert _outcome(coin) == "skipped_unmapped_fut"
        assert state_manager.get_state(coin, "1d") is None

def test_unmapped_fut_error_logged_once_per_coin(tmp_env, monkeypatch, caplog):
    s = tmp_env
    monkeypatch.setattr("bot.sessions.is_session_open", lambda *a, **k: (True, "test-open"))
    fake_ib = FakeIBClient()
    with caplog.at_level(logging.ERROR, logger="bot.trader"):

        ok1 = trader.execute_signal(
            _sig(coin="EUREX_FSMI", asset_class="fut"), fake_ib, s)
        ok2 = trader.execute_signal(
            _sig(coin="EUREX_FSMI", asset_class="fut", signal_bar_ts_ms=BAR_TS + 86_400_000),
            fake_ib, s)
    assert not ok1 and not ok2
    assert _outcome("EUREX_FSMI") == "skipped_unmapped_fut"
    assert _outcome("EUREX_FSMI", ts=BAR_TS + 86_400_000) == "skipped_unmapped_fut"
    errs = [r for r in caplog.records
            if r.levelno == logging.ERROR and "unmapped fut coin" in r.getMessage()]
    assert len(errs) == 1

def test_mapped_fut_coin_passes_guard(tmp_env, monkeypatch):
    s = tmp_env
    monkeypatch.setattr("bot.sessions.is_session_open", lambda *a, **k: (True, "test-open"))
    fake_ib = FakeIBClient()
    ok = trader.execute_signal(_sig(coin="MES", asset_class="fut"), fake_ib, s)

    assert _outcome("MES") != "skipped_unmapped_fut"

    assert ok
    assert _outcome("MES") == "placed"
    assert state_manager.get_state("MES", "1d") is not None

def test_tsmom_signal_with_ib_sym_skips_guard(tmp_env, monkeypatch):
    s = tmp_env
    monkeypatch.setattr("bot.sessions.is_session_open", lambda *a, **k: (True, "test-open"))
    fake_ib = FakeIBClient()

    assert _resolve_route("CME_MINI_ES")[1] == "STK"
    ok = trader.execute_signal(_tsmom_sig(), fake_ib, s)
    assert _outcome("CME_MINI_ES") != "skipped_unmapped_fut"
    assert ok
    assert _outcome("CME_MINI_ES") == "placed"

    assert state_manager.get_state("MES", "1d") is not None

def test_us_stock_signal_skips_guard(tmp_env, monkeypatch):
    s = tmp_env
    monkeypatch.setattr("bot.sessions.is_session_open", lambda *a, **k: (True, "test-RTH"))
    fake_ib = FakeIBClient()
    ok = trader.execute_signal(_sig(coin="NVDA", asset_class="us"), fake_ib, s)
    assert _outcome("NVDA") != "skipped_unmapped_fut"
    assert ok
    assert _outcome("NVDA") == "placed"
    assert state_manager.get_state("NVDA", "1d") is not None

def test_resolve_route_parity_with_make_contract(tmp_env, monkeypatch):

    fake_ib_mod = mock.MagicMock()
    monkeypatch.setitem(sys.modules, "ib_async", fake_ib_mod)
    monkeypatch.setattr(exchange_ib, "_ib_mod", None)

    for coin in ("OSE_TOPIX", "OSE_TOPIXM", "MES", "GC", "NVDA", "BTC_FUT", "EUREX_FSMI"):
        _ib_sym, sec_type, exch, mult, _ccy = _resolve_route(coin)
        _contract, mc_sec_type, mc_exch, mc_mult = exchange_ib._make_contract(coin)
        assert mc_sec_type == sec_type, coin
        assert mc_exch == exch, coin
        assert mc_mult == mult, coin

    assert _resolve_route("OSE_TOPIX") == ("TOPX", "FUT", "OSE.JPN", 10000.0, "JPY")
    assert _resolve_route("OSE_TOPIXM") == ("MNTPX", "FUT", "OSE.JPN", 1000.0, "JPY")

    assert _resolve_route("EUREX_FSMI")[1] == "STK"

    assert _resolve_route("MES") == ("MES", "FUT", "CME", exchange_ib._MULTIPLIERS.get("MES", 1.0), "USD")

    monkeypatch.setattr(exchange_ib, "_ib_mod", None)
