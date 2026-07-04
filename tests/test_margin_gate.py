""
import pytest

from bot import margin_gate
from bot.config import Settings

@pytest.fixture
def s(monkeypatch):
    monkeypatch.setenv("MIN_EXCESS_LIQ_PCT", "0.05")
    monkeypatch.setenv("MAX_MM_PCT", "0.95")
    monkeypatch.setenv("MAX_BP_USE_PCT", "0.50")
    return Settings.from_env()

def _summary(net_liq=100_000, excess_liq=50_000, mm=20_000, bp=200_000, acct="DUQ"):
    return {acct: {
        "NetLiquidation": {"value": str(net_liq)},
        "ExcessLiquidity": {"value": str(excess_liq)},
        "MaintMarginReq": {"value": str(mm)},
        "BuyingPower": {"value": str(bp)},
    }}

def test_healthy_account_passes(s):
    out = margin_gate.check_health(_summary(), s, "DUQ")
    assert out.ok, out.reason

def test_excess_liq_zero_blocks(s):
    out = margin_gate.check_health(_summary(excess_liq=0), s, "DUQ")
    assert not out.ok
    assert "LIQUIDATION RISK" in out.reason

def test_excess_liq_below_buffer_blocks(s):

    out = margin_gate.check_health(_summary(net_liq=100_000, excess_liq=3000), s, "DUQ")
    assert not out.ok
    assert "ExcessLiq 3" in out.reason and "min 5" in out.reason

def test_mm_pct_over_max_blocks(s):

    out = margin_gate.check_health(_summary(net_liq=100_000, mm=97_000), s, "DUQ")
    assert not out.ok
    assert "MM% 97" in out.reason

def test_net_liq_zero_refuses(s):
    out = margin_gate.check_health(_summary(net_liq=0, excess_liq=0), s, "DUQ")
    assert not out.ok
    assert "NetLiq" in out.reason

def test_missing_account_refuses(s):
    out = margin_gate.check_health({}, s, "DUQ")
    assert not out.ok

def test_trade_fits_within_bp(s):
    mc = margin_gate.MarginCheck(ok=True, reason="ok", net_liq=100_000, buying_power=200_000)
    ok, _ = margin_gate.check_trade_fits(mc, 80_000, s)
    assert ok

def test_trade_exceeds_bp_cap_blocks(s):
    mc = margin_gate.MarginCheck(ok=True, reason="ok", net_liq=100_000, buying_power=200_000)
    ok, reason = margin_gate.check_trade_fits(mc, 150_000, s)
    assert not ok
    assert "notional" in reason and "BP" in reason

def test_trade_zero_bp_refuses(s):
    mc = margin_gate.MarginCheck(ok=True, reason="ok", net_liq=100_000, buying_power=0)
    ok, _ = margin_gate.check_trade_fits(mc, 1000, s)
    assert not ok

def test_live_account_actual_values_pass(s):
    ""
    summary = {"U16531055": {
        "NetLiquidation":   {"value": "1000.0"},
        "AvailableFunds":   {"value": "1000.0"},
        "BuyingPower":      {"value": "1000.0"},
        "ExcessLiquidity":  {"value": "1000.0"},
        "GrossPositionValue": {"value": "1000.0"},
        "MaintMarginReq":   {"value": "1000.0"},
        "TotalCashValue":   {"value": "-1000.0"},
    }}
    out = margin_gate.check_health(summary, s, "U16531055")
    assert out.ok, out.reason

    assert out.mm_pct < 0.30
    assert out.excess_liq_pct > 0.70
