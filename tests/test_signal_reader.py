""
import json
import os
import time
from pathlib import Path

import pytest

from bot import state_manager
from bot.config import Settings
from bot.signal_reader import IbSignal, SCHEMA_VERSION, scan_inbox

@pytest.fixture
def tmp_settings(tmp_path, monkeypatch):
    inbox = tmp_path / "inbox"
    processed = tmp_path / "processed"
    db = tmp_path / "trades.db"
    inbox.mkdir()
    processed.mkdir()
    monkeypatch.setenv("SIGNAL_INBOX_DIR", str(inbox))
    monkeypatch.setenv("SIGNAL_PROCESSED_DIR", str(processed))
    monkeypatch.setattr("bot.config.DB_PATH", db)
    state_manager.init_state_table(db)
    s = Settings.from_env()
    return s, inbox, processed

def _sig_payload(coin="NVDA", ts_offset=0, bar_ts=1779000000000, **kw):
    base = dict(
        coin=coin, side="long", tf="1d",
        entry_trigger=100.0, entry_limit_cap=100.24,
        sl_initial=95.0, tp1=107.5,
        sl_dist_pct=0.05, c_low=95.0, b_high=100.0,
        signal_bar_ts_ms=bar_ts,
        signal_ts_ms=int(time.time() * 1000) - ts_offset,
        risk_size_hint_pct=0.005,
        max_sl_dist_pct=0.10,
        ttl_sec=86400,
    )
    base.update(kw)
    return base

def _write(inbox, name, payload):
    (inbox / name).write_text(json.dumps(payload))

def test_parses_valid(tmp_settings):
    s, inbox, _ = tmp_settings
    payload = {
        "schema_version": SCHEMA_VERSION, "emit_ts_ms": int(time.time() * 1000),
        "tf": "1d", "asset_class": "us", "strategy": "uk_v106_combo_f",
        "signals": [_sig_payload()],
    }
    _write(inbox, "us_1d_20260525T000000Z.json", payload)
    out = list(scan_inbox(s))
    assert len(out) == 1
    assert out[0].coin == "NVDA"
    assert out[0].asset_class == "us"

def test_schema_mismatch_quarantines(tmp_settings):
    s, inbox, processed = tmp_settings
    payload = {"schema_version": 99, "signals": [_sig_payload()]}
    _write(inbox, "us_1d_x.json", payload)
    out = list(scan_inbox(s))
    assert out == []

    assert any("schema_mismatch" in p.name for p in processed.iterdir())

def test_ignores_dotfiles_and_tmp(tmp_settings):
    s, inbox, _ = tmp_settings
    payload = {"schema_version": SCHEMA_VERSION, "asset_class": "us", "signals": [_sig_payload()]}
    _write(inbox, ".us_1d_pending.json", payload)
    _write(inbox, "us_1d_done.json.tmp", payload)
    _write(inbox, "us_1d_x.json", payload)
    out = list(scan_inbox(s))
    assert len(out) == 1
    assert out[0].coin == "NVDA"

def test_ttl_expiry_skip(tmp_settings):
    s, inbox, _ = tmp_settings

    payload = {
        "schema_version": SCHEMA_VERSION, "asset_class": "us",
        "signals": [_sig_payload(ts_offset=86400 * 3 * 1000)],
    }
    _write(inbox, "us_1d_old.json", payload)
    out = list(scan_inbox(s))
    assert out == []

def test_dedupe_via_state(tmp_settings):
    s, inbox, _ = tmp_settings
    p = _sig_payload(bar_ts=1779000000000)
    payload = {"schema_version": SCHEMA_VERSION, "asset_class": "us", "signals": [p]}
    _write(inbox, "us_1d_first.json", payload)

    state_manager.mark_signal_processed("NVDA", "1d", 1779000000000, "placed")
    _write(inbox, "us_1d_second.json", payload)
    out = list(scan_inbox(s))
    assert out == []

def test_validation_rejects_bad(tmp_settings):
    s, inbox, _ = tmp_settings
    bad = _sig_payload(tp1=90.0)
    payload = {"schema_version": SCHEMA_VERSION, "asset_class": "us", "signals": [bad]}
    _write(inbox, "us_1d_bad.json", payload)
    out = list(scan_inbox(s))
    assert out == []
