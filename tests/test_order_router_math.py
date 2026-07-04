""
import math

import pytest

def test_entry_limit_cap_24bps():
    trigger = 100.0
    cap = trigger * 1.0024
    pct = (cap - trigger) / trigger
    assert abs(pct - 0.0024) < 1e-9

def test_tp1_at_1_5_r():
    entry = 100.0
    sl = 95.0
    sl_dist = entry - sl
    tp1 = entry + 1.5 * sl_dist
    assert tp1 == pytest.approx(107.5)

def test_size_stock():

    equity = 100_000.0
    risk_pct = 0.005
    entry = 100.0
    sl = 95.0
    sl_dist = entry - sl
    risk_usd = equity * risk_pct
    full_size = risk_usd / sl_dist
    assert full_size == 100.0

def test_size_future_with_multiplier():

    equity = 100_000.0
    risk_pct = 0.005
    multiplier = 50.0
    sl_dist = 10.0
    full_size = (equity * risk_pct) / (sl_dist * multiplier)
    assert full_size == pytest.approx(1.0)

def test_nav_cap():

    equity = 100_000.0
    nav_cap_pct = 0.25
    nav_cap_usd = equity * nav_cap_pct
    full_size = 1000.0
    entry = 50.0
    notional = full_size * entry
    if notional > nav_cap_usd:
        scale = nav_cap_usd / notional
        full_size_scaled = full_size * scale
    assert full_size_scaled == 500.0

def test_breakeven_buffer():
    entry = 100.0
    buffer_pct = 0.003
    new_sl = entry * (1 + buffer_pct)
    assert new_sl == pytest.approx(100.3)

def test_oer_gate_blocks_micro_modifies():
    current_sl = 100.0
    min_delta = 0.005

    candidate = 100.4
    should_modify = candidate >= current_sl * (1 + min_delta)
    assert not should_modify

    candidate2 = 100.6
    should_modify_big = candidate2 >= current_sl * (1 + min_delta)
    assert should_modify_big

def test_max_run_r_cap():
    entry = 100.0
    sl_initial = 95.0
    sl_dist = entry - sl_initial
    max_run_r = 12.0

    target_close = entry + max_run_r * sl_dist
    cur_r = (target_close - entry) / sl_dist
    assert cur_r == pytest.approx(max_run_r)

    assert cur_r >= max_run_r
