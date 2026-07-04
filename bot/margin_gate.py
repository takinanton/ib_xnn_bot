""
from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Optional

from bot.config import Settings

log = logging.getLogger(__name__)

@dataclass
class MarginCheck:
    ok: bool
    reason: str
    net_liq: float = 0.0
    excess_liq: float = 0.0
    mm_req: float = 0.0
    buying_power: float = 0.0
    excess_liq_pct: float = 0.0
    mm_pct: float = 0.0

def _fnum(d: dict, key: str) -> float:
    ""
    raw = d.get(key, {}).get("value")
    try:
        return float(raw) if raw not in (None, "") else 0.0
    except (TypeError, ValueError):
        return 0.0

def check_health(account_summary: dict, settings: Settings, account: str = "") -> MarginCheck:
    ""
    if not account_summary:
        return MarginCheck(ok=False, reason="no account summary available")
    acct_key = account or next(iter(account_summary.keys()))
    a = account_summary.get(acct_key, {})
    if not a:
        return MarginCheck(ok=False, reason=f"account {acct_key} not in summary {list(account_summary.keys())}")

    net_liq = _fnum(a, "NetLiquidation")
    excess_liq = _fnum(a, "ExcessLiquidity")
    mm_req = _fnum(a, "MaintMarginReq")
    buying_power = _fnum(a, "BuyingPower")

    if net_liq <= 0:
        return MarginCheck(
            ok=False, reason=f"NetLiq {net_liq:.2f} ≤ 0 — refuse to size",
            net_liq=net_liq, excess_liq=excess_liq, mm_req=mm_req, buying_power=buying_power,
        )

    excess_liq_pct = excess_liq / net_liq
    mm_pct = mm_req / net_liq

    if excess_liq <= 0:
        return MarginCheck(
            ok=False,
            reason=f"ExcessLiq ${excess_liq:.0f} ≤ 0 — AT LIQUIDATION RISK",
            net_liq=net_liq, excess_liq=excess_liq, mm_req=mm_req, buying_power=buying_power,
            excess_liq_pct=excess_liq_pct, mm_pct=mm_pct,
        )

    if excess_liq_pct < settings.min_excess_liq_pct:
        return MarginCheck(
            ok=False,
            reason=f"ExcessLiq {excess_liq_pct:.2%} < min {settings.min_excess_liq_pct:.2%}",
            net_liq=net_liq, excess_liq=excess_liq, mm_req=mm_req, buying_power=buying_power,
            excess_liq_pct=excess_liq_pct, mm_pct=mm_pct,
        )

    if settings.max_mm_pct > 0 and mm_pct > settings.max_mm_pct:
        return MarginCheck(
            ok=False,
            reason=f"MM% {mm_pct:.2%} > max {settings.max_mm_pct:.2%} — refusing new entries",
            net_liq=net_liq, excess_liq=excess_liq, mm_req=mm_req, buying_power=buying_power,
            excess_liq_pct=excess_liq_pct, mm_pct=mm_pct,
        )

    return MarginCheck(
        ok=True, reason="ok",
        net_liq=net_liq, excess_liq=excess_liq, mm_req=mm_req, buying_power=buying_power,
        excess_liq_pct=excess_liq_pct, mm_pct=mm_pct,
    )

def check_trade_fits(
    check: MarginCheck,
    proposed_notional: float,
    settings: Settings,
    committed_notional: float = 0.0,
) -> tuple[bool, str]:
    ""
    if check.buying_power <= 0:
        return False, f"BuyingPower {check.buying_power:.0f} ≤ 0"

    effective_bp = max(0.0, check.buying_power - committed_notional)
    cap_usd = effective_bp * settings.max_bp_use_pct
    if proposed_notional > cap_usd:
        return False, (
            f"notional ${proposed_notional:.0f} > {settings.max_bp_use_pct:.0%} of "
            f"effective_BP ${effective_bp:.0f} (live_BP=${check.buying_power:.0f} "
            f"committed=${committed_notional:.0f} cap=${cap_usd:.0f})"
        )
    return True, "ok"
