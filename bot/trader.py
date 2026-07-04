""
from __future__ import annotations

import logging
import time
from datetime import datetime, timedelta, timezone
from typing import Optional

import pandas as pd

from bot import journal, kill_switch, margin_gate, notifier, order_router, sessions, state_manager, universe
from bot.config import Settings
from bot.exchange_ib import IBClient, _make_contract_from_signal, _resolve_route, canon_coin
from bot.signal_reader import IbSignal

log = logging.getLogger(__name__)

MAX_RUN_R = 12.0
TRAIL_PIVOT_BARS = 8
BREAKEVEN_BUFFER_PCT = 0.003
TP1_R_MULTIPLE = 1.5

_UNMAPPED_FUT_WARNED: set[str] = set()

def business_days_until(yyyymmdd: str, now_ms: int) -> int:
    ""
    date_str = str(yyyymmdd).strip()
    if len(date_str) == 6:

        date_str = date_str + "01"
    if len(date_str) != 8 or not date_str.isdigit():
        log.warning("business_days_until: unrecognised ltd format '%s' — returning 0", yyyymmdd)
        return 0

    ltd_date = datetime.strptime(date_str, "%Y%m%d").date()
    today = datetime.fromtimestamp(now_ms / 1000.0, tz=timezone.utc).date()

    if ltd_date <= today:
        return 0

    count = 0
    cursor = today + timedelta(days=1)
    while cursor < ltd_date:
        if cursor.weekday() < 5:
            count += 1
        cursor += timedelta(days=1)
    return count

def _position_key_for_signal(sig: IbSignal) -> str:
    ""
    if sig.strategy == "tsmom_12_1" and sig.ib_sym:
        return sig.ib_sym
    return sig.coin

def execute_signal(
    sig: IbSignal,
    ib_client: IBClient,
    settings: Settings,
    committed_notional: float = 0.0,
) -> bool:
    ""
    is_tsmom = (sig.strategy == "tsmom_12_1")
    pos_key = _position_key_for_signal(sig)
    coin, tf = sig.coin, sig.tf

    equity = ib_client.account_value()
    kr = kill_switch.check(equity, settings)
    if kr.halt:
        log.warning("[%s/%s/%d] kill halt — %s", pos_key, tf, sig.signal_bar_ts_ms, kr.reason)
        state_manager.mark_signal_processed(coin, tf, sig.signal_bar_ts_ms, "skipped_kill")
        return False

    if is_tsmom and sig.side == "flat":
        existing = state_manager.get_state(pos_key, tf)
        if existing is not None:
            log.info("[%s/%s] TSMOM flat signal — closing held position (momentum exit)", pos_key, tf)
            qty = float(existing.get("remaining_size", existing.get("full_size", 0)))
            sl_oid = int(existing.get("sl_oid", 0) or 0)
            if sl_oid:
                order_router.cancel(ib_client, pos_key, sl_oid, dry_run=settings.dry_run)

            _e_ib_sym = existing.get("ib_sym", "")
            _e_exch = existing.get("exch", "")
            _e_ccy = existing.get("ccy", "USD")
            _e_mult = float(existing.get("multiplier", 0) or 0)

            _e_held_con_id = int(existing.get("held_con_id", 0) or 0)
            _e_held_contract = None
            if _e_held_con_id > 0 and _e_exch and not settings.dry_run:
                try:
                    from bot.exchange_ib import _import_ib as _iib_flat
                    _ib_flat = _iib_flat()
                    _e_held_contract = _ib_flat.Contract(conId=_e_held_con_id, exchange=_e_exch)
                    ib_client.ib.qualifyContracts(_e_held_contract)
                    log.debug("[%s/%s] tsmom_flat_exit: using held contract conId=%d",
                              pos_key, tf, _e_held_con_id)
                except Exception as _qe_flat:
                    log.warning("[%s/%s] tsmom_flat_exit: qualify held conId=%d failed: %s "
                                "— falling back to EU-micro fields",
                                pos_key, tf, _e_held_con_id, _qe_flat)
                    _e_held_contract = None
            close_ok = order_router.place_market_close(ib_client, pos_key, qty, "tsmom_flat_exit",
                                                       dry_run=settings.dry_run,
                                                       ib_sym=_e_ib_sym, exch=_e_exch,
                                                       ccy=_e_ccy, multiplier=_e_mult,
                                                       contract=_e_held_contract)

            if not settings.dry_run:
                close_ok = _confirm_position_flat(ib_client, pos_key, close_ok, "tsmom_flat_exit")
            if close_ok:
                _handle_position_closed(pos_key, tf, existing, 0.0, reason="tsmom_flat_exit")
            else:

                log.critical("[%s/%s] tsmom_flat_exit close UNCONFIRMED — keeping state; reconciler will re-check",
                             pos_key, tf)
                notifier.send(f"TSMOM FLAT EXIT UNCONFIRMED {pos_key}/{tf} — state kept",
                              level="critical")
        else:
            log.debug("[%s/%s] TSMOM flat signal — no open position, no-op", pos_key, tf)
        state_manager.mark_signal_processed(coin, tf, sig.signal_bar_ts_ms, "tsmom_flat_noop")
        return False

    if sig.asset_class == "fut" and not getattr(sig, "ib_sym", ""):
        _guard_sec_type = _resolve_route(coin)[1]
        if _guard_sec_type != "FUT":
            if coin not in _UNMAPPED_FUT_WARNED:
                _UNMAPPED_FUT_WARNED.add(coin)
                log.error(
                    "[%s/%s] unmapped fut coin %s would fall back to Stock(SMART/USD) "
                    "— rejecting (skipped_unmapped_fut)",
                    pos_key, tf, coin,
                )
            state_manager.mark_signal_processed(
                coin, tf, sig.signal_bar_ts_ms, "skipped_unmapped_fut"
            )
            return False

    try:
        acct_summary = ib_client._account_summary(ttl=0.0)
        mc = margin_gate.check_health(acct_summary, settings, account=getattr(ib_client, "account", ""))
        if not mc.ok:
            log.warning("[%s/%s] margin gate BLOCK — %s (NetLiq=$%.0f ExcessLiq=$%.0f MM=%.1f%%)",
                        pos_key, tf, mc.reason, mc.net_liq, mc.excess_liq, mc.mm_pct * 100)
            notifier.send(f"margin gate BLOCK {pos_key}/{tf}: {mc.reason}", level="warning",
                          net_liq=mc.net_liq, mm_pct=f"{mc.mm_pct:.2%}",
                          excess_liq_pct=f"{mc.excess_liq_pct:.2%}")
            state_manager.mark_signal_processed(coin, tf, sig.signal_bar_ts_ms, "skipped_margin")
            return False
    except Exception:
        log.exception("[%s/%s] margin_gate check failed — proceeding with caution", pos_key, tf)
        mc = None

    if is_tsmom:
        from bot.universe import UniverseEntry
        entry = UniverseEntry(coin=pos_key, asset_class="fut", sec_type="FUT")
    else:
        entry = universe.get_entry(coin)
        if entry is None:
            log.warning("[%s/%s] not in universe — skip", pos_key, tf)
            state_manager.mark_signal_processed(coin, tf, sig.signal_bar_ts_ms, "skipped_unknown")
            return False

    ok, reason = sessions.is_session_open(entry.sec_type)
    if not ok:
        log.info("[%s/%s] session closed (%s) — deferring", pos_key, tf, reason)
        return False

    existing = state_manager.get_state(pos_key, tf)
    if existing is not None:

        if is_tsmom and sig.side == "long":
            sl_initial_st = float(existing.get("sl_initial", 0.0))
            cur_sl = float(existing.get("trail_sl", sl_initial_st) or sl_initial_st)
            new_sl = ib_client.round_price(pos_key, float(sig.sl_initial))
            if new_sl > cur_sl:
                sl_oid = int(existing.get("sl_oid", 0) or 0)
                remaining = float(existing.get("remaining_size", existing.get("full_size", 0)))

                _held_con_id_trail = int(existing.get("held_con_id", 0) or 0)
                _exch_trail = existing.get("exch", "")
                _ib_sym_trail = existing.get("ib_sym", "")
                _ccy_trail = existing.get("ccy", "USD")
                _mult_trail = float(existing.get("multiplier", 0) or 0)
                _held_contract_trail = None
                if _held_con_id_trail > 0 and _exch_trail:
                    try:
                        from bot.exchange_ib import _import_ib as _iib_trail
                        _ib_m_trail = _iib_trail()
                        _held_contract_trail = _ib_m_trail.Contract(
                            conId=_held_con_id_trail, exchange=_exch_trail
                        )
                        ib_client.ib.qualifyContracts(_held_contract_trail)
                        log.debug("[%s/%s] daily-trail: using held contract conId=%d localSymbol=%s",
                                  pos_key, tf, _held_con_id_trail,
                                  getattr(_held_contract_trail, "localSymbol", "?"))
                    except Exception as _qe_trail:
                        log.warning("[%s/%s] daily-trail: qualify held contract conId=%d failed: %s "
                                    "— falling back to EU-micro fields (may use wrong expiry if "
                                    "front changed at IB since entry)",
                                    pos_key, tf, _held_con_id_trail, _qe_trail)
                        _held_contract_trail = None
                new_oid, err, stale_oid_trail = order_router.modify_stop(
                    ib_client, pos_key, sl_oid, remaining, new_sl, dry_run=settings.dry_run,
                    ib_sym=_ib_sym_trail, exch=_exch_trail, ccy=_ccy_trail,
                    multiplier=_mult_trail, contract=_held_contract_trail,
                )
                if err:
                    log.error("[%s/%s] TSMOM daily trail modify_stop failed: %s — keeping existing SL", pos_key, tf, err)
                else:
                    _trail_state_upd = {"sl_oid": new_oid, "trail_sl": new_sl}
                    if stale_oid_trail:
                        _cur_stale = list(existing.get("stale_sl_oids") or [])
                        if stale_oid_trail not in _cur_stale:
                            _cur_stale.append(stale_oid_trail)
                        _trail_state_upd["stale_sl_oids"] = _cur_stale
                    state_manager.update_state(pos_key, tf, _trail_state_upd)
                    log.info("[%s/%s] TSMOM daily trail %.4f → %.4f", pos_key, tf, cur_sl, new_sl)
        else:
            log.debug("[%s/%s] position already open — skip", pos_key, tf)
        state_manager.mark_signal_processed(coin, tf, sig.signal_bar_ts_ms, "skipped_already_open")
        return False

    n_open = len(state_manager.list_states())
    if n_open >= settings.max_open_positions:
        log.info("[%s/%s] B3: max_open_positions=%d reached (open=%d) — skip",
                 pos_key, tf, settings.max_open_positions, n_open)
        state_manager.mark_signal_processed(coin, tf, sig.signal_bar_ts_ms, "skipped_max_open")
        return False

    if sig.sl_dist_pct < 0.005:
        log.info("[%s/%s] sl_dist %.4f too tight — skip", pos_key, tf, sig.sl_dist_pct)
        state_manager.mark_signal_processed(coin, tf, sig.signal_bar_ts_ms, "skipped_risk_dist")
        return False
    if sig.sl_dist_pct > sig.max_sl_dist_pct:
        log.info("[%s/%s] sl_dist %.4f > max %.4f — skip", pos_key, tf, sig.sl_dist_pct, sig.max_sl_dist_pct)
        state_manager.mark_signal_processed(coin, tf, sig.signal_bar_ts_ms, "skipped_risk_dist")
        return False

    if equity <= 0:
        log.error("equity is %.2f — abort", equity)
        return False

    risk = sig.risk_size_hint_pct if sig.risk_size_hint_pct > 0 else settings.risk_pct
    risk_usd = equity * risk

    sl_dist = sig.entry_trigger - sig.sl_initial

    if is_tsmom:

        multiplier = sig.multiplier if sig.multiplier > 0 else 1.0
        fx_rate = ib_client.fx_to_usd(sig.ccy)
        full_size_raw = risk_usd / (sl_dist * multiplier * fx_rate)
    else:
        asset = ib_client.asset(coin)
        multiplier = asset.multiplier if asset.sec_type == "FUT" else 1.0

        _ccy = getattr(asset, "ccy", "USD") or "USD"
        fx_rate = ib_client.fx_to_usd(_ccy) if (asset.sec_type == "FUT" and _ccy != "USD") else 1.0
        full_size_raw = risk_usd / (sl_dist * multiplier * fx_rate)

    notional = full_size_raw * sig.entry_trigger * multiplier * fx_rate
    nav_cap_usd = equity * settings.max_pct_nav_per_name
    if notional > nav_cap_usd:
        scale = nav_cap_usd / notional
        full_size_raw = full_size_raw * scale
        notional = nav_cap_usd
        log.info("[%s/%s] size capped by NAV%%: scale=%.3f", pos_key, tf, scale)

    if mc is not None and mc.buying_power > 0:
        ok, reason = margin_gate.check_trade_fits(mc, notional, settings,
                                                   committed_notional=committed_notional)
        if not ok:

            cap_usd = mc.buying_power * settings.max_bp_use_pct
            scale = cap_usd / notional if notional > 0 else 0
            if scale <= 0:
                log.warning("[%s/%s] BP cap: %s → SKIP (cannot scale)", pos_key, tf, reason)
                state_manager.mark_signal_processed(coin, tf, sig.signal_bar_ts_ms, "skipped_margin")
                return False
            full_size_raw = full_size_raw * scale
            notional = notional * scale
            log.info("[%s/%s] size capped by BP%%: scale=%.3f (was %s)", pos_key, tf, scale, reason)

    full_size = full_size_raw
    half_size = full_size / 2.0

    if full_size <= 0:
        log.warning("[%s/%s] computed size <= 0 — skip", pos_key, tf)
        state_manager.mark_signal_processed(coin, tf, sig.signal_bar_ts_ms, "skipped_size_zero")
        return False

    if is_tsmom:
        result = order_router.place_bracket_no_tp(
            ib_client, pos_key,
            sig.entry_trigger, sig.entry_limit_cap, sig.sl_initial,
            full_size, sig.signal_bar_ts_ms,
            dry_run=settings.dry_run,
            ib_sym=sig.ib_sym, exch=sig.exch, ccy=sig.ccy, multiplier=multiplier,
        )
    else:
        result = order_router.place_bracket(
            ib_client, coin,
            sig.entry_trigger, sig.entry_limit_cap, sig.sl_initial, sig.tp1,
            full_size, half_size, sig.signal_bar_ts_ms,
            dry_run=settings.dry_run,
        )
    if result.error:
        log.error("[%s/%s] place_bracket: %s", pos_key, tf, result.error)
        state_manager.mark_signal_processed(coin, tf, sig.signal_bar_ts_ms, "error")
        return False

    base_state: dict = {
        "tp1_hit": False,
        "tp1_hit_ts": 0,
        "parent_oid": result.parent_oid,
        "sl_oid": result.sl_oid,
        "tp_oid": result.tp_oid,
        "oca_group": result.oca_group,
        "trail_sl": sig.sl_initial,
        "sl_initial": sig.sl_initial,
        "full_size": full_size,
        "half_size": half_size,
        "remaining_size": full_size,
        "entry_price": sig.entry_trigger,
        "tp1_price": sig.tp1,
        "signal_bar_ts_ms": sig.signal_bar_ts_ms,
        "asset_class": sig.asset_class,
        "tf": tf,
        "max_sl_dist_pct": sig.max_sl_dist_pct,
        "dry_run": settings.dry_run,

        "strategy": sig.strategy,
        "exit_mode": sig.exit_mode,
    }
    if is_tsmom:

        base_state.update({
            "atr": sig.atr,
            "chandelier_mult": sig.chandelier_mult,
            "ib_sym": sig.ib_sym,
            "exch": sig.exch,
            "ccy": sig.ccy,
            "multiplier": multiplier,
            "signal_coin": coin,

            "tp1_hit": True,
            "tp1_hit_ts": int(__import__("time").time() * 1000),

            "held_ltd": result.ltd,
            "held_con_id": result.con_id,
            "held_local_symbol": result.local_symbol,
        })

    state_manager.set_state(pos_key, tf, base_state)

    journal.insert_trade(
        coin=pos_key, pattern=sig.strategy, timeframe=tf, direction="long",
        detected_at=str(sig.signal_bar_ts_ms),
        entry=sig.entry_trigger, stop_loss=sig.sl_initial,
        take_profits=[sig.tp1] if sig.tp1 is not None else [],
        size=full_size, risk_dollars=risk_usd,
        rr=0.0 if is_tsmom else TP1_R_MULTIPLE,
        higher_tf_trend=None, funding_at_entry=None,
        notes=f"oca={result.oca_group};dry={settings.dry_run};exit_mode={sig.exit_mode}",
    )
    state_manager.mark_signal_processed(coin, tf, sig.signal_bar_ts_ms, "placed")
    log.info("[%s/%s] PLACED bracket parent=%d sl=%d tp=%d size=%.2f notional=%.0f strategy=%s",
             pos_key, tf, result.parent_oid, result.sl_oid, result.tp_oid, full_size,
             notional, sig.strategy)
    notifier.send(
        f"bracket placed {pos_key}/{tf}", level="info",
        size=full_size, entry=sig.entry_trigger, sl=sig.sl_initial, tp1=sig.tp1,
        oca=result.oca_group, dry=settings.dry_run, strategy=sig.strategy,
        notional=round(notional, 2),
    )

    if not settings.dry_run:
        try:
            ib_client.invalidate_positions_cache()
        except Exception:
            pass

    return notional

def on_fill_event(trade, ib_client: IBClient, settings: Settings) -> None:
    ""
    oid = trade.order.orderId
    sym = trade.contract.symbol
    status = trade.orderStatus.status
    filled = float(trade.orderStatus.filled or 0)
    avg_px = float(trade.orderStatus.avgFillPrice or 0)

    if status not in ("Filled",):
        return

    canon_sym = canon_coin(sym)
    for coin, tf, state in state_manager.list_states():
        if coin not in (sym, canon_sym):
            continue
        if oid == state.get("parent_oid"):
            log.info("[%s/%s] parent FILLED qty=%.2f avg=%.4f", coin, tf, filled, avg_px)
            state_manager.update_state(coin, tf, {
                "entry_price": avg_px,
                "remaining_size": float(state.get("full_size", filled)),

                "_pending_sl_verify": True,
            })

            return
        if oid == state.get("tp_oid") and not state.get("tp1_hit"):
            log.info("[%s/%s] TP1 FILLED qty=%.2f avg=%.4f — flipping to trail mode",
                     coin, tf, filled, avg_px)
            _handle_tp1_fill(coin, tf, state, filled, ib_client, settings)
            return
        if oid == state.get("sl_oid"):
            log.info("[%s/%s] SL FILLED qty=%.2f avg=%.4f — position CLOSED", coin, tf, filled, avg_px)
            _handle_position_closed(coin, tf, state, avg_px, reason="sl_or_trail")
            return

    log.warning("unhandled fill: oid=%d sym=%s status=%s — no matching state", oid, sym, status)

def _confirm_position_flat(
    ib_client: IBClient, pos_key: str, close_issued: bool, reason: str
) -> bool:
    ""
    if not close_issued:
        return False
    deadline = time.time() + 3.0
    while time.time() < deadline:
        try:
            ib_client.ib.sleep(0.5)
            positions = ib_client.open_positions(ttl=0)
            if pos_key not in positions:
                log.info("[%s] A3: position confirmed flat after %s", pos_key, reason)
                return True
        except Exception as e:
            log.warning("[%s] A3: open_positions check failed: %s", pos_key, e)
    log.warning("[%s] A3: position NOT confirmed flat after %s (still shows in open_positions)", pos_key, reason)
    return False

def _verify_sl_after_fill(
    coin: str, tf: str, state: dict, ib_client: IBClient, settings: Settings
) -> None:
    ""
    sl_oid = int(state.get("sl_oid", 0) or 0)
    if settings.dry_run:
        return

    try:
        ib_client.ib.sleep(0.3)
        sl_status = ""
        for tr in ib_client.ib.trades():
            if tr.order.orderId == sl_oid:
                sl_status = tr.orderStatus.status or ""
                break
    except Exception as e:
        log.warning("[%s/%s] A6: SL status check failed: %s", coin, tf, e)
        return

    live_statuses = {"PreSubmitted", "Submitted"}
    if sl_status in live_statuses:
        log.debug("[%s/%s] A6: SL oid=%d is live (%s) after parent fill — OK", coin, tf, sl_oid, sl_status)
        return

    log.critical("[%s/%s] A6: parent filled but SL oid=%d NOT live (status=%s) — re-placing",
                 coin, tf, sl_oid, sl_status)
    notifier.send(f"A6 ALERT: parent filled but SL missing {coin}/{tf} — re-placing",
                  level="critical", sl_oid=sl_oid, sl_status=sl_status)

    sl_target = max(float(state.get("sl_initial", 0)), float(state.get("trail_sl", 0)))
    remaining = float(state.get("remaining_size", state.get("full_size", 0)))

    _ib_sym_a6 = state.get("ib_sym", "")
    _exch_a6 = state.get("exch", "")
    _ccy_a6 = state.get("ccy", "USD")
    _mult_a6 = float(state.get("multiplier", 0) or 0)

    _a6_repl_held_con_id = int(state.get("held_con_id", 0) or 0)
    _a6_repl_contract = None
    if _a6_repl_held_con_id > 0 and _exch_a6:
        try:
            from bot.exchange_ib import _import_ib as _iib_a6_repl
            _ib_a6_repl = _iib_a6_repl()
            _a6_repl_contract = _ib_a6_repl.Contract(conId=_a6_repl_held_con_id, exchange=_exch_a6)
            ib_client.ib.qualifyContracts(_a6_repl_contract)
            log.debug("[%s/%s] A6 re-place: using held contract conId=%d",
                      coin, tf, _a6_repl_held_con_id)
        except Exception as _qe_a6_repl:
            log.warning("[%s/%s] A6 re-place: qualify held conId=%d failed: %s "
                        "— falling back to EU-micro fields",
                        coin, tf, _a6_repl_held_con_id, _qe_a6_repl)
            _a6_repl_contract = None

    new_oid, err = order_router.place_stop_sell(ib_client, coin, remaining, sl_target, dry_run=False,
                                                ib_sym=_ib_sym_a6, exch=_exch_a6,
                                                ccy=_ccy_a6, multiplier=_mult_a6,
                                                contract=_a6_repl_contract)
    if not err and new_oid > 0:
        state_manager.update_state(coin, tf, {"sl_oid": new_oid})
        log.info("[%s/%s] A6: SL re-placed successfully oid=%d @ %.4f", coin, tf, new_oid, sl_target)
        notifier.send(f"A6: SL re-placed {coin}/{tf} oid={new_oid} @ {sl_target:.4f}", level="warning")
    else:

        log.critical("[%s/%s] A6: SL re-place FAILED (%s) — emergency market close + halt", coin, tf, err)
        notifier.send(f"A6 CRITICAL: SL re-place FAILED {coin}/{tf} — emergency close + halt",
                      level="critical", err=err)

        _a6_held_con_id = int(state.get("held_con_id", 0) or 0)
        _a6_held_contract = None
        if _a6_held_con_id > 0 and _exch_a6:
            try:
                from bot.exchange_ib import _import_ib as _iib_a6
                _ib_a6 = _iib_a6()
                _a6_held_contract = _ib_a6.Contract(conId=_a6_held_con_id, exchange=_exch_a6)
                ib_client.ib.qualifyContracts(_a6_held_contract)
                log.debug("[%s/%s] A6 emergency close: using held contract conId=%d",
                          coin, tf, _a6_held_con_id)
            except Exception as _qe_a6:
                log.warning("[%s/%s] A6 emergency close: qualify held conId=%d failed: %s "
                            "— falling back to EU-micro fields",
                            coin, tf, _a6_held_con_id, _qe_a6)
                _a6_held_contract = None
        order_router.place_market_close(ib_client, coin, remaining, "a6_sl_missing_emergency",
                                        ib_sym=_ib_sym_a6, exch=_exch_a6, ccy=_ccy_a6,
                                        multiplier=_mult_a6, contract=_a6_held_contract)
        from bot import kill_switch
        kill_switch.trip_reconciler(f"A6: SL missing after fill {coin}/{tf}")

def _handle_tp1_fill(coin: str, tf: str, state: dict, filled_qty: float, ib_client: IBClient, settings: Settings) -> None:
    ""

    sl_oid = state.get("sl_oid", 0)
    if sl_oid:
        order_router.cancel(ib_client, coin, sl_oid, dry_run=state.get("dry_run", False))

    entry = float(state.get("entry_price", 0))
    half = float(state.get("half_size", filled_qty))
    new_sl_price = entry * (1.0 + BREAKEVEN_BUFFER_PCT)
    new_sl_price = ib_client.round_price(coin, new_sl_price)

    new_oid, err = order_router.place_stop_sell(
        ib_client, coin, half, new_sl_price, dry_run=state.get("dry_run", False),
    )
    if err:
        log.error("[%s/%s] re-place SL after TP1 failed: %s — NAKED POSITION!", coin, tf, err)
        notifier.send(f"NAKED POSITION after TP1 — SL re-place FAILED {coin}/{tf}",
                      level="critical", err=err)

        return
    else:
        notifier.send(f"TP1 hit + SL trail engaged {coin}/{tf}", level="info",
                      entry=entry, tp1=state.get("tp1_price"), new_sl=new_sl_price, half_qty=half)

    state_manager.update_state(coin, tf, {
        "tp1_hit": True,
        "tp1_hit_ts": int(time.time() * 1000),
        "remaining_size": half,
        "tp_oid": 0,
        "sl_oid": new_oid,
        "trail_sl": new_sl_price,
    })

def _handle_position_closed(coin: str, tf: str, state: dict, exit_px: float, reason: str) -> None:
    ""
    entry = float(state.get("entry_price", 0))
    full = float(state.get("full_size", 0))
    half = float(state.get("half_size", 0))
    tp1_hit = bool(state.get("tp1_hit"))
    sl_initial = float(state.get("sl_initial", 0))

    _tp1_raw = state.get("tp1_price")
    tp1 = float(_tp1_raw) if _tp1_raw is not None else 0.0

    is_tsmom = (state.get("strategy") == "tsmom_12_1")
    if tp1_hit and not is_tsmom:

        pnl_per_share = (tp1 - entry) * half + (exit_px - entry) * (full - half)
    else:
        pnl_per_share = (exit_px - entry) * full

    state_manager.delete_state(coin, tf)
    log.info(
        "[%s/%s] CLOSED reason=%s entry=%.4f exit=%.4f tp1_hit=%s pnl≈$%.2f",
        coin, tf, reason, entry, exit_px, tp1_hit, pnl_per_share,
    )

    pnl_level = "warning" if pnl_per_share < 0 else "info"
    notifier.send(f"position CLOSED {coin}/{tf} reason={reason}", level=pnl_level,
                  entry=entry, exit=exit_px, pnl_usd=round(pnl_per_share, 2), tp1_hit=tp1_hit)

def manage_open_positions(ib_client: IBClient, settings: Settings) -> None:
    ""
    now_ms = int(time.time() * 1000)
    for pos_key, tf, state in state_manager.list_states():

        if state.get("_pending_sl_verify"):

            state_manager.update_state(pos_key, tf, {"_pending_sl_verify": False})
            try:
                _verify_sl_after_fill(pos_key, tf, state, ib_client, settings)
            except Exception:
                log.exception("[%s/%s] deferred _verify_sl_after_fill raised", pos_key, tf)

        _stale_oids = list(state.get("stale_sl_oids") or [])
        if _stale_oids:
            _still_stale = []
            for _stale_oid in _stale_oids:
                try:
                    _cr = ib_client.cancel_order(pos_key, int(_stale_oid))
                    if _cr.get("status") == "ok":
                        log.info("[%s/%s] stale_sl_oids: cancelled stale oid=%d", pos_key, tf, _stale_oid)
                    else:
                        _msg = str(_cr.get("message") or "")

                        if any(k in _msg for k in ("not found", "cannot be cancelled", "Filled",
                                                   "Cancelled", "Inactive", "0")):
                            log.info("[%s/%s] stale_sl_oids: oid=%d already terminal (%s) — dropping",
                                     pos_key, tf, _stale_oid, _msg)
                        else:
                            log.warning("[%s/%s] stale_sl_oids: cancel oid=%d still failing: %s — retry next cycle",
                                        pos_key, tf, _stale_oid, _msg)
                            _still_stale.append(_stale_oid)
                except Exception as _se:
                    log.warning("[%s/%s] stale_sl_oids: cancel oid=%d raised: %s — will retry next cycle",
                                pos_key, tf, _stale_oid, _se)
                    _still_stale.append(_stale_oid)
            state_manager.update_state(pos_key, tf, {"stale_sl_oids": _still_stale})

        if not state.get("tp1_hit"):
            continue

        try:
            exit_mode = state.get("exit_mode", "tp1_then_trail")
            if exit_mode == "chandelier_atr5":

                rolled = _maybe_roll_tsmom(pos_key, tf, state, ib_client, settings, now_ms)
                if rolled:

                    continue
                _trail_one_chandelier(pos_key, tf, state, ib_client, settings)
            else:
                _trail_one(pos_key, tf, state, ib_client, settings)
        except Exception:
            log.exception("trail failed for %s/%s", pos_key, tf)

def _resolve_next_dated_contract(
    ib_client: IBClient,
    ib_sym: str,
    exch: str,
    ccy: str,
    multiplier: float,
    held_ltd: str,
) -> Optional[tuple]:
    ""
    from bot.exchange_ib import _import_ib
    ib_mod = _import_ib()

    mult_str = str(int(multiplier)) if multiplier == float(int(multiplier)) else str(multiplier)
    fut_spec = ib_mod.Future(ib_sym, exchange=exch, currency=ccy, multiplier=mult_str)

    try:
        details_list = ib_client.ib.reqContractDetails(fut_spec)
    except Exception as e:
        log.warning("[roll] reqContractDetails(%s@%s) failed: %s — cannot resolve next contract",
                    ib_sym, exch, e)
        return None

    if not details_list:
        log.warning("[roll] reqContractDetails(%s@%s) returned empty — cannot resolve next contract",
                    ib_sym, exch)
        return None

    held_norm = str(held_ltd).strip()
    if len(held_norm) == 6 and held_norm.isdigit():
        held_norm = held_norm + "01"

    candidates = []
    for d in details_list:
        c = d.contract
        c_ltd = str(getattr(c, "lastTradeDateOrContractMonth", "") or "").strip()
        c_norm = c_ltd
        if len(c_norm) == 6 and c_norm.isdigit():
            c_norm = c_norm + "01"
        if len(c_norm) != 8 or not c_norm.isdigit():
            continue
        if c_norm > held_norm:
            candidates.append((c_norm, c_ltd, c))

    if not candidates:
        log.warning("[roll] no next contract found after %s for %s@%s (held=%s, checked %d)",
                    held_ltd, ib_sym, exch, held_norm, len(details_list))
        return None

    candidates.sort(key=lambda x: x[0])
    best_norm, best_ltd, best_contract = candidates[0]
    con_id = int(getattr(best_contract, "conId", 0) or 0)
    local_sym = str(getattr(best_contract, "localSymbol", "") or "")
    log.info("[roll] next contract for %s@%s: ltd=%s conId=%d localSymbol=%s (held was %s)",
             ib_sym, exch, best_ltd, con_id, local_sym, held_ltd)
    return best_contract, best_ltd, con_id, local_sym

def _maybe_roll_tsmom(
    pos_key: str,
    tf: str,
    state: dict,
    ib_client: IBClient,
    settings: Settings,
    now_ms: int,
) -> bool:
    ""
    if state.get("strategy") != "tsmom_12_1":
        return False

    if not getattr(settings, "roll_enabled", True):
        return False

    ltd = state.get("held_ltd", "")
    if not ltd:

        if not getattr(_maybe_roll_tsmom, "_warned", None):
            _maybe_roll_tsmom._warned = set()
        warned_key = (pos_key, tf)
        if warned_key not in _maybe_roll_tsmom._warned:
            if settings.dry_run:
                log.debug("[%s/%s] roll-check: held_ltd empty (DRY skips qualify) — roll inactive in dry",
                          pos_key, tf)
            else:
                log.warning("[%s/%s] roll-check: held_ltd missing on a LIVE position — cannot roll; "
                            "next entry will carry it. Skipping roll.", pos_key, tf)
            _maybe_roll_tsmom._warned.add(warned_key)
        return False

    bdays = business_days_until(ltd, now_ms)
    if bdays > settings.roll_days_before_expiry:
        log.debug("[%s/%s] roll-check: bdays=%d > threshold=%d — no roll yet (ltd=%s)",
                  pos_key, tf, bdays, settings.roll_days_before_expiry, ltd)
        return False

    log.info("[%s/%s] ROLL triggered: ltd=%s bdays=%d <= threshold=%d",
             pos_key, tf, ltd, bdays, settings.roll_days_before_expiry)

    ib_sym = state.get("ib_sym", pos_key)
    exch = state.get("exch", "CME")
    ccy = state.get("ccy", "USD")
    multiplier = float(state.get("multiplier", 1.0))
    trail_sl = float(state.get("trail_sl", state.get("sl_initial", 0)))
    full_size = float(state.get("full_size", 0))
    held_con_id = int(state.get("held_con_id", 0) or 0)
    held_local_symbol = state.get("held_local_symbol", "")

    if settings.dry_run:
        log.info("[DRY] would roll %s/%s: cancel SL %s, market-close held dated (%s/conId=%d), "
                 "resolve next dated contract via reqContractDetails(%s@%s), "
                 "reopen next dated, carry trail_sl=%.4f",
                 pos_key, tf, state.get("sl_oid"), held_local_symbol or ltd, held_con_id,
                 ib_sym, exch, trail_sl)
        return True

    state_manager.update_state(pos_key, tf, {"rolling": now_ms})

    try:

        sl_oid = int(state.get("sl_oid", 0) or 0)
        if sl_oid:
            cancelled = order_router.cancel(ib_client, pos_key, sl_oid, dry_run=False)
            if not cancelled:
                log.warning("[%s/%s] roll: cancel SL oid=%d returned non-ok — proceeding with close anyway",
                            pos_key, tf, sl_oid)

        remaining = float(state.get("remaining_size", state.get("full_size", 0)))
        held_contract = None
        if held_con_id > 0:
            try:
                from bot.exchange_ib import _import_ib as _iib
                _ib_m = _iib()
                held_contract = _ib_m.Contract(conId=held_con_id, exchange=exch)
                ib_client.ib.qualifyContracts(held_contract)
                log.debug("[%s/%s] roll: qualified held contract conId=%d localSymbol=%s",
                          pos_key, tf, held_con_id,
                          getattr(held_contract, "localSymbol", "?"))
            except Exception as _qe:
                log.warning("[%s/%s] roll: qualify held contract conId=%d failed: %s — "
                            "falling back to ib_sym close (may hit wrong expiry if front rolled at IB)",
                            pos_key, tf, held_con_id, _qe)
                held_contract = None

        if held_contract is not None:
            close_ok = order_router.place_market_close(
                ib_client, pos_key, remaining, "contract_roll", contract=held_contract
            )
        else:

            close_ok = order_router.place_market_close(
                ib_client, pos_key, remaining, "contract_roll",
                ib_sym=ib_sym, exch=exch, ccy=ccy, multiplier=multiplier,
            )

        flat = _confirm_position_flat(ib_client, pos_key, close_ok, "contract_roll")
        if not flat:

            log.critical("[%s/%s] roll: market-close UNCONFIRMED — keeping state; "
                         "reconciler will re-check and re-place SL", pos_key, tf)
            notifier.send(
                f"ROLL CLOSE UNCONFIRMED {pos_key}/{tf} ltd={ltd} — state kept, reconciler will heal",
                level="critical",
            )
            return True

        next_info = _resolve_next_dated_contract(ib_client, ib_sym, exch, ccy, multiplier, ltd)
        if next_info is None:

            state_manager.delete_state(pos_key, tf)
            log.warning("[%s/%s] roll: closed expiring but could not resolve next dated contract "
                        "— leaving flat; next daily signal reopens front", pos_key, tf)
            notifier.send(
                f"ROLL flat {pos_key}/{tf}: expiring closed, next contract unknown — next signal reopens",
                level="warning",
            )
            return True

        next_contract, next_ltd, next_con_id, next_local_symbol = next_info

        if next_con_id == held_con_id and held_con_id > 0:
            log.critical("[%s/%s] roll GUARD: resolved next conId=%d == held conId=%d — "
                         "roll resolver returned SAME contract; aborting re-open to prevent churn. "
                         "Position is FLAT. Next daily signal will re-open on correct front.",
                         pos_key, tf, next_con_id, held_con_id)
            state_manager.delete_state(pos_key, tf)
            notifier.send(
                f"ROLL GUARD ABORTED {pos_key}/{tf}: next==held conId={held_con_id} — flat, next signal reopens",
                level="critical",
            )
            return True

        entry_price: Optional[float] = None
        try:
            df_price = ib_client.candles(pos_key, "1d", limit=3)
            if not df_price.empty:
                entry_price = float(df_price["Close"].iloc[-1])
        except Exception as e:
            log.warning("[%s/%s] roll: candles fetch failed: %s — leaving flat", pos_key, tf, e)

        if entry_price is None or entry_price <= 0:
            state_manager.delete_state(pos_key, tf)
            log.warning("[%s/%s] roll: closed expiring but could not fetch price for reopen "
                        "— leaving flat; next daily signal reopens front", pos_key, tf)
            notifier.send(
                f"ROLL flat {pos_key}/{tf}: expiring closed, no price for reopen — next signal reopens",
                level="warning",
            )
            return True

        entry_cap = round(entry_price * 1.0025, 6)
        new_result = order_router.place_bracket_no_tp(
            ib_client, pos_key,
            entry_trigger=entry_price,
            entry_limit_cap=entry_cap,
            sl_initial=trail_sl,
            full_size=full_size,
            signal_bar_ts_ms=now_ms,
            dry_run=False,
            ib_sym=ib_sym, exch=exch, ccy=ccy, multiplier=multiplier,
            contract=next_contract,
        )

        if new_result.error:

            state_manager.delete_state(pos_key, tf)
            log.critical("[%s/%s] roll: reopen FAILED (%s) — position is flat; "
                         "state deleted; next signal will reopen", pos_key, tf, new_result.error)
            notifier.send(
                f"ROLL REOPEN FAILED {pos_key}/{tf}: flat, state deleted — next signal reopens",
                level="critical",
                error=new_result.error,
            )
            return True

        actual_new_ltd = new_result.ltd or next_ltd
        actual_new_con_id = new_result.con_id or next_con_id
        actual_new_local_symbol = new_result.local_symbol or next_local_symbol
        state_manager.update_state(pos_key, tf, {
            "parent_oid": new_result.parent_oid,
            "sl_oid": new_result.sl_oid,
            "oca_group": new_result.oca_group,
            "held_ltd": actual_new_ltd,
            "held_con_id": actual_new_con_id,
            "held_local_symbol": actual_new_local_symbol,
            "trail_sl": trail_sl,
            "entry_price": entry_price,

        })
        log.info("[%s/%s] ROLLED %s → %s (conId %d→%d localSym %s→%s "
                 "new parent=%d sl=%d entry=%.4f trail_sl=%.4f)",
                 pos_key, tf, ltd, actual_new_ltd,
                 held_con_id, actual_new_con_id,
                 held_local_symbol or "?", actual_new_local_symbol or "?",
                 new_result.parent_oid, new_result.sl_oid, entry_price, trail_sl)
        notifier.send(
            f"ROLLED {pos_key}/{tf} {ltd} → {actual_new_ltd}",
            level="info",
            entry=entry_price, trail_sl=trail_sl,
            new_parent=new_result.parent_oid, new_sl=new_result.sl_oid,
            old_con_id=held_con_id, new_con_id=actual_new_con_id,
        )
        return True

    finally:

        try:
            current_state = state_manager.get_state(pos_key, tf)
            if current_state is not None and current_state.get("rolling"):
                state_manager.update_state(pos_key, tf, {"rolling": 0})
        except Exception as _fe:
            log.warning("[%s/%s] roll finally: failed to clear rolling flag: %s", pos_key, tf, _fe)

def _trail_one_chandelier(pos_key: str, tf: str, state: dict, ib_client: IBClient, settings: Settings) -> None:
    ""
    if state.get("imported_from_live", False):
        return

    entry = float(state.get("entry_price", 0))
    sl_initial = float(state.get("sl_initial", 0))
    current_sl = float(state.get("trail_sl", sl_initial))
    sl_oid = int(state.get("sl_oid", 0) or 0)
    full_size = float(state.get("full_size", 0))
    remaining = float(state.get("remaining_size", full_size))
    chandelier_mult = float(state.get("chandelier_mult", 5.0))

    if entry <= 0 or remaining <= 0:
        return

    df = ib_client.candles(pos_key, "1d", limit=60)
    if df.empty or len(df) < 5:

        log.debug("[%s/%s] chandelier candle-trail: no candles (%d) — daily emit-trail covers it", pos_key, tf, len(df))
        return

    try:
        highs = df["High"].astype(float)
        lows = df["Low"].astype(float)
        closes = df["Close"].astype(float)
        tr = pd.concat([
            highs - lows,
            (highs - closes.shift(1)).abs(),
            (lows - closes.shift(1)).abs(),
        ], axis=1).max(axis=1)
        atr_series = tr.ewm(span=14, adjust=False).mean()
        atr = float(atr_series.iloc[-1])
    except Exception as e:
        log.warning("[%s/%s] ATR calc failed: %s — using state atr", pos_key, tf, e)
        atr = float(state.get("atr", 0))
    if atr <= 0:
        log.warning("[%s/%s] ATR=0 — cannot trail", pos_key, tf)
        return

    highest_high = float(df["High"].max())

    candidate_sl = highest_high - chandelier_mult * atr
    candidate_sl = ib_client.round_price(pos_key, candidate_sl)

    candidate_sl = max(candidate_sl, sl_initial)

    last_close = float(df["Close"].iloc[-1])
    cur_r = (last_close - entry) / max(entry - sl_initial, 1e-9)

    _ib_sym = state.get("ib_sym", "")
    _exch = state.get("exch", "")
    _ccy = state.get("ccy", "USD")
    _mult = float(state.get("multiplier", 0) or 0)

    _held_con_id_ch = int(state.get("held_con_id", 0) or 0)
    _held_contract_ch = None
    if _held_con_id_ch > 0 and _exch and not state.get("dry_run", False):
        try:
            from bot.exchange_ib import _import_ib as _iib_ch
            _ib_m_ch = _iib_ch()
            _held_contract_ch = _ib_m_ch.Contract(conId=_held_con_id_ch, exchange=_exch)
            ib_client.ib.qualifyContracts(_held_contract_ch)
            log.debug("[%s/%s] chandelier trail: using held contract conId=%d localSymbol=%s",
                      pos_key, tf, _held_con_id_ch,
                      getattr(_held_contract_ch, "localSymbol", "?"))
        except Exception as _qe_ch:
            log.warning("[%s/%s] chandelier trail: qualify held contract conId=%d failed: %s "
                        "— falling back to EU-micro fields (ib_sym/exch/ccy/mult)",
                        pos_key, tf, _held_con_id_ch, _qe_ch)
            _held_contract_ch = None

    if cur_r >= MAX_RUN_R:
        log.info("[%s/%s] chandelier max_run_r hit (r=%.2f) — market close %.2f", pos_key, tf, cur_r, remaining)
        notifier.send(f"MAX_RUN_R cap hit {pos_key}/{tf} — market close",
                      level="info", r=round(cur_r, 2))
        order_router.cancel(ib_client, pos_key, sl_oid, dry_run=state.get("dry_run", False))

        close_ok = order_router.place_market_close(ib_client, pos_key, remaining, "max_run_r",
                                                   dry_run=state.get("dry_run", False),
                                                   ib_sym=_ib_sym, exch=_exch, ccy=_ccy, multiplier=_mult,
                                                   contract=_held_contract_ch)

        if not state.get("dry_run", False):
            close_ok = _confirm_position_flat(ib_client, pos_key, close_ok, "chandelier_max_run_r")
        if close_ok:
            state_manager.delete_state(pos_key, tf)
        else:
            log.critical("[%s/%s] chandelier max_run_r close UNCONFIRMED — keeping state", pos_key, tf)
            notifier.send(f"MAX_RUN_R CLOSE UNCONFIRMED {pos_key}/{tf} — state kept",
                          level="critical")
        return

    if candidate_sl <= current_sl:
        log.debug("[%s/%s] chandelier trail: candidate %.4f <= current %.4f — no move",
                  pos_key, tf, candidate_sl, current_sl)
        return

    log.info("[%s/%s] chandelier trail %.4f → %.4f (atr=%.2f hh=%.2f r=%.2f)",
             pos_key, tf, current_sl, candidate_sl, atr, highest_high, cur_r)

    new_oid, err, stale_oid_ch = order_router.modify_stop(
        ib_client, pos_key, sl_oid, remaining, candidate_sl,
        dry_run=state.get("dry_run", False),
        ib_sym=_ib_sym, exch=_exch, ccy=_ccy, multiplier=_mult,
        contract=_held_contract_ch,
    )
    if err:
        log.error("[%s/%s] chandelier modify_stop failed: %s — keeping existing SL (naked-SL invariant)",
                  pos_key, tf, err)
        return
    _ch_state_upd: dict = {
        "sl_oid": new_oid,
        "trail_sl": candidate_sl,
        "atr": atr,
    }
    if stale_oid_ch:
        _cur_stale_ch = list(state.get("stale_sl_oids") or [])
        if stale_oid_ch not in _cur_stale_ch:
            _cur_stale_ch.append(stale_oid_ch)
        _ch_state_upd["stale_sl_oids"] = _cur_stale_ch
    state_manager.update_state(pos_key, tf, _ch_state_upd)

def _trail_one(coin: str, tf: str, state: dict, ib_client: IBClient, settings: Settings) -> None:

    if state.get("imported_from_live", False):
        return
    entry = float(state.get("entry_price", 0))
    sl_initial = float(state.get("sl_initial", 0))
    current_sl = float(state.get("trail_sl", sl_initial))
    sl_oid = int(state.get("sl_oid", 0))
    half = float(state.get("half_size", 0))
    sl_dist = entry - sl_initial
    if sl_dist <= 0:
        return

    df = ib_client.candles(coin, tf, limit=TRAIL_PIVOT_BARS + 5)
    if df.empty or len(df) < TRAIL_PIVOT_BARS + 1:
        return

    last_close = float(df["Close"].iloc[-1])

    cur_r = (last_close - entry) / sl_dist
    if cur_r >= MAX_RUN_R:
        log.info("[%s/%s] max_run_r hit (r=%.2f) — market close half=%.2f", coin, tf, cur_r, half)
        notifier.send(f"MAX_RUN_R cap hit {coin}/{tf} — market close",
                      level="info", r=round(cur_r, 2), half_qty=half)
        order_router.cancel(ib_client, coin, sl_oid, dry_run=state.get("dry_run", False))
        close_ok = order_router.place_market_close(ib_client, coin, half, "max_run_r",
                                                   dry_run=state.get("dry_run", False))

        if not state.get("dry_run", False):
            close_ok = _confirm_position_flat(ib_client, coin, close_ok, "pivot_max_run_r")
        if close_ok:
            state_manager.delete_state(coin, tf)
        else:
            log.critical("[%s/%s] max_run_r close UNCONFIRMED — keeping state", coin, tf)
            notifier.send(f"MAX_RUN_R CLOSE UNCONFIRMED {coin}/{tf} — state kept",
                          level="critical")
        return

    lows = df["Low"].tail(TRAIL_PIVOT_BARS + 1).tolist()
    recent_pivot_low = min(lows)
    asset = ib_client.asset(coin)
    tick = asset.min_tick or 0.01
    candidate_sl = recent_pivot_low - tick
    candidate_sl = ib_client.round_price(coin, candidate_sl)

    if candidate_sl < current_sl * (1.0 + settings.trail_sl_min_delta_pct):
        return

    log.info("[%s/%s] trail SL %.4f → %.4f (r=%.2f)", coin, tf, current_sl, candidate_sl, cur_r)
    new_oid, err, stale_oid_pv = order_router.modify_stop(
        ib_client, coin, sl_oid, half, candidate_sl, dry_run=state.get("dry_run", False),
    )
    if err:
        log.error("[%s/%s] modify_stop failed: %s", coin, tf, err)
        return
    _pv_state_upd: dict = {
        "sl_oid": new_oid,
        "trail_sl": candidate_sl,
    }
    if stale_oid_pv:
        _cur_stale_pv = list(state.get("stale_sl_oids") or [])
        if stale_oid_pv not in _cur_stale_pv:
            _cur_stale_pv.append(stale_oid_pv)
        _pv_state_upd["stale_sl_oids"] = _cur_stale_pv
    state_manager.update_state(coin, tf, _pv_state_upd)
