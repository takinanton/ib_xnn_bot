""
from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from typing import Any, Optional

from bot.exchange_ib import IBClient, _import_ib, _make_contract, _make_contract_from_signal

log = logging.getLogger(__name__)

_BRACKET_CONFIRM_POLL_INTERVAL = 0.3
_BRACKET_CONFIRM_MAX_WAIT = 3.0
_BRACKET_CONFIRMED_PARENT_STATUSES = frozenset({"PreSubmitted", "Submitted", "Filled"})
_BRACKET_CONFIRMED_SL_STATUSES = frozenset({"PreSubmitted", "Submitted"})

@dataclass
class BracketResult:
    ""
    parent_oid: int = 0
    sl_oid: int = 0
    tp_oid: int = 0
    oca_group: str = ""
    error: Optional[str] = None
    dry_run: bool = False

    ltd: str = ""
    con_id: int = 0
    local_symbol: str = ""

def _get_trade_status(ib, oid: int) -> str:
    ""
    for tr in ib.trades():
        if tr.order.orderId == oid:
            return tr.orderStatus.status or ""
    return ""

def place_bracket(
    ib_client: IBClient,
    coin: str,
    entry_trigger: float,
    entry_limit_cap: float,
    sl_initial: float,
    tp1: float,
    full_size: float,
    half_size: float,
    signal_bar_ts_ms: int,
    dry_run: bool = False,
) -> BracketResult:
    ""
    client = ib_client

    entry_trigger = client.round_price(coin, entry_trigger)
    entry_limit_cap = client.round_price(coin, entry_limit_cap)
    sl_initial = client.round_price(coin, sl_initial)
    tp1 = client.round_price(coin, tp1)

    full_size_int, err = client._floor_size_for_ib(coin, full_size)
    if err:
        return BracketResult(error=err)
    half_size_int, err = client._floor_size_for_ib(coin, half_size)
    if err:
        log.warning("%s: half_size %.4f too small → degrading to full-size SL only (no partial TP)",
                    coin, half_size)
        half_size_int = 0

    oca_group = f"v106_{coin}_{signal_bar_ts_ms}"
    log.info(
        "[%s%s] bracket %s qty=%d trigger=%.4f cap=%.4f sl=%.4f tp1=%.4f half=%d oca=%s",
        "DRY-" if dry_run else "", "BRK", coin, full_size_int,
        entry_trigger, entry_limit_cap, sl_initial, tp1, half_size_int, oca_group,
    )

    if dry_run:
        return BracketResult(dry_run=True, oca_group=oca_group)

    ib = _import_ib()
    contract, sec_type, exch, mult = _make_contract(coin)
    try:
        client.ib.qualifyContracts(contract)
    except Exception as e:
        return BracketResult(error=f"qualify failed: {e}")

    parent_id = client.ib.client.getReqId()

    parent = ib.Order()
    parent.orderId = parent_id
    parent.action = "BUY"
    parent.orderType = "STP LMT"
    parent.totalQuantity = full_size_int
    parent.auxPrice = entry_trigger
    parent.lmtPrice = entry_limit_cap
    parent.tif = "GTC"
    parent.transmit = False
    if client.account:
        parent.account = client.account

    sl_child = ib.Order()
    sl_child.parentId = parent_id
    sl_child.action = "SELL"
    sl_child.orderType = "STP"
    sl_child.totalQuantity = full_size_int
    sl_child.auxPrice = sl_initial
    sl_child.tif = "GTC"
    sl_child.ocaGroup = oca_group
    sl_child.ocaType = 1
    sl_child.transmit = (half_size_int == 0)
    if client.account:
        sl_child.account = client.account

    tp_child = None
    if half_size_int > 0:
        tp_child = ib.Order()
        tp_child.parentId = parent_id
        tp_child.action = "SELL"
        tp_child.orderType = "LMT"
        tp_child.totalQuantity = half_size_int
        tp_child.lmtPrice = tp1
        tp_child.tif = "GTC"
        tp_child.ocaGroup = oca_group
        tp_child.ocaType = 1
        tp_child.transmit = True
        if client.account:
            tp_child.account = client.account

    try:

        parent_trade = client.ib.placeOrder(contract, parent)
        sl_trade = client.ib.placeOrder(contract, sl_child)
        tp_trade = None
        if tp_child is not None:
            tp_trade = client.ib.placeOrder(contract, tp_child)

        p_oid = parent_trade.order.orderId
        s_oid = sl_trade.order.orderId
        tp_oid = tp_trade.order.orderId if tp_trade else 0

    except Exception as e:
        log.exception("bracket placement failed for %s", coin)
        return BracketResult(error=f"placeOrder failed: {e}")

    deadline = time.time() + _BRACKET_CONFIRM_MAX_WAIT
    parent_ok = False
    sl_ok = False
    while time.time() < deadline:
        client.ib.sleep(_BRACKET_CONFIRM_POLL_INTERVAL)
        p_status = _get_trade_status(client.ib, p_oid)
        s_status = _get_trade_status(client.ib, s_oid)
        log.debug("[%s] bracket confirm: parent=%s(%s) sl=%s(%s)",
                  coin, p_oid, p_status, s_oid, s_status)
        if p_status in _BRACKET_CONFIRMED_PARENT_STATUSES:
            parent_ok = True
        if s_status in _BRACKET_CONFIRMED_SL_STATUSES:
            sl_ok = True
        if parent_ok and sl_ok:
            break

    if not (parent_ok and sl_ok):

        err_msg = (f"bracket confirm failed for {coin}: "
                   f"parent={_get_trade_status(client.ib, p_oid)} "
                   f"sl={_get_trade_status(client.ib, s_oid)}")
        log.critical(err_msg)

        for oid_to_cancel in [p_oid, s_oid] + ([tp_oid] if tp_oid else []):
            try:
                client.cancel_order(coin, oid_to_cancel)
            except Exception as ce:
                log.warning("A2 cleanup cancel oid=%d failed: %s", oid_to_cancel, ce)

        p_status_final = _get_trade_status(client.ib, p_oid)
        if p_status_final in ("Filled", "PartiallyFilled"):
            log.critical("[%s] A2: parent partially filled — emergency market close", coin)
            try:
                place_market_close(client, coin, float(full_size_int), "a2_bracket_confirm_fail")
            except Exception as mc_e:
                log.critical("[%s] A2: emergency market close ALSO failed: %s", coin, mc_e)

        from bot import kill_switch
        kill_switch.trip_reconciler(err_msg)

        return BracketResult(error=err_msg)

    return BracketResult(
        parent_oid=p_oid,
        sl_oid=s_oid,
        tp_oid=tp_oid,
        oca_group=oca_group,
    )

def place_bracket_no_tp(
    ib_client: IBClient,
    pos_key: str,
    entry_trigger: float,
    entry_limit_cap: float,
    sl_initial: float,
    full_size: float,
    signal_bar_ts_ms: int,
    dry_run: bool = False,
    ib_sym: str = "",
    exch: str = "",
    ccy: str = "USD",
    multiplier: float = 0.0,
    contract: Optional[Any] = None,
) -> BracketResult:
    ""
    client = ib_client

    entry_trigger = client.round_price(pos_key, entry_trigger)
    entry_limit_cap = client.round_price(pos_key, entry_limit_cap)
    sl_initial = client.round_price(pos_key, sl_initial)

    full_size_int, err = client._floor_size_for_ib(pos_key, full_size)
    if err:
        return BracketResult(error=err)
    if full_size_int < 1:
        return BracketResult(error=f"{pos_key}: full_size {full_size:.4f} floors to {full_size_int} (< 1 contract min) — skip")

    oca_group = f"tsmom_{pos_key}_{signal_bar_ts_ms}"
    log.info(
        "[%sBRK-NOTP] %s qty=%d trigger=%.4f cap=%.4f sl=%.4f oca=%s%s",
        "DRY-" if dry_run else "", pos_key, full_size_int,
        entry_trigger, entry_limit_cap, sl_initial, oca_group,
        " [pre-qualified contract]" if contract is not None else "",
    )

    if dry_run:
        return BracketResult(dry_run=True, oca_group=oca_group)

    ib = _import_ib()

    if contract is not None:

        log.debug("[%s] place_bracket_no_tp: using pre-qualified contract conId=%s localSymbol=%s",
                  pos_key,
                  getattr(contract, "conId", "?"),
                  getattr(contract, "localSymbol", "?"))
    else:

        if ib_sym and exch:
            mult_val = multiplier if multiplier > 0 else 1.0
            contract, sec_type, exch_used, mult_used = _make_contract_from_signal(ib_sym, exch, ccy, mult_val)
        else:
            contract, sec_type, exch_used, mult_used = _make_contract(pos_key)

        try:
            client.ib.qualifyContracts(contract)
        except Exception as e:
            return BracketResult(error=f"qualify failed for {pos_key} ({ib_sym}@{exch}): {e}")

    ltd_val: str = str(getattr(contract, "lastTradeDateOrContractMonth", "") or "")
    con_id_val: int = int(getattr(contract, "conId", 0) or 0)
    local_symbol_val: str = str(getattr(contract, "localSymbol", "") or "")

    if ib_sym and multiplier > 0:
        qualified_mult_str = str(getattr(contract, "multiplier", "") or "")
        try:
            qualified_mult = float(qualified_mult_str) if qualified_mult_str else 0.0
        except (TypeError, ValueError):
            qualified_mult = 0.0
        if qualified_mult > 0 and abs(qualified_mult - multiplier) > 0.01:
            err_mult = (f"EU multiplier mismatch for {pos_key} ({ib_sym}@{exch}): "
                        f"expected {multiplier} from signal, got {qualified_mult} from qualified contract — "
                        f"aborting order to prevent {qualified_mult/multiplier:.1f}× mis-size")
            log.critical(err_mult)
            return BracketResult(error=err_mult)

    parent_id = client.ib.client.getReqId()

    parent = ib.Order()
    parent.orderId = parent_id
    parent.action = "BUY"
    parent.orderType = "STP LMT"
    parent.totalQuantity = full_size_int
    parent.auxPrice = entry_trigger
    parent.lmtPrice = entry_limit_cap
    parent.tif = "GTC"
    parent.transmit = False
    if client.account:
        parent.account = client.account

    sl_child = ib.Order()
    sl_child.parentId = parent_id
    sl_child.action = "SELL"
    sl_child.orderType = "STP"
    sl_child.totalQuantity = full_size_int
    sl_child.auxPrice = sl_initial
    sl_child.tif = "GTC"
    sl_child.transmit = True
    if client.account:
        sl_child.account = client.account

    try:
        parent_trade = client.ib.placeOrder(contract, parent)
        sl_trade = client.ib.placeOrder(contract, sl_child)
        p_oid = parent_trade.order.orderId
        s_oid = sl_trade.order.orderId
    except Exception as e:
        log.exception("bracket_no_tp placement failed for %s", pos_key)
        return BracketResult(error=f"placeOrder failed: {e}")

    deadline = time.time() + _BRACKET_CONFIRM_MAX_WAIT
    parent_ok = False
    sl_ok = False
    while time.time() < deadline:
        client.ib.sleep(_BRACKET_CONFIRM_POLL_INTERVAL)
        p_status = _get_trade_status(client.ib, p_oid)
        s_status = _get_trade_status(client.ib, s_oid)
        log.debug("[%s] bracket_no_tp confirm: parent=%s(%s) sl=%s(%s)",
                  pos_key, p_oid, p_status, s_oid, s_status)
        if p_status in _BRACKET_CONFIRMED_PARENT_STATUSES:
            parent_ok = True
        if s_status in _BRACKET_CONFIRMED_SL_STATUSES:
            sl_ok = True
        if parent_ok and sl_ok:
            break

    if not (parent_ok and sl_ok):
        err_msg = (f"bracket_no_tp confirm failed for {pos_key}: "
                   f"parent={_get_trade_status(client.ib, p_oid)} "
                   f"sl={_get_trade_status(client.ib, s_oid)}")
        log.critical(err_msg)

        for oid_to_cancel in [p_oid, s_oid]:
            try:
                client.cancel_order(pos_key, oid_to_cancel)
            except Exception as ce:
                log.warning("A2 cleanup cancel oid=%d failed: %s", oid_to_cancel, ce)

        p_status_final = _get_trade_status(client.ib, p_oid)
        if p_status_final in ("Filled", "PartiallyFilled"):
            log.critical("[%s] A2: parent partially filled — emergency market close", pos_key)
            try:
                place_market_close(client, pos_key, float(full_size_int), "a2_bracket_no_tp_confirm_fail")
            except Exception as mc_e:
                log.critical("[%s] A2: emergency market close ALSO failed: %s", pos_key, mc_e)

        from bot import kill_switch
        kill_switch.trip_reconciler(err_msg)

        return BracketResult(error=err_msg)

    return BracketResult(
        parent_oid=p_oid,
        sl_oid=s_oid,
        tp_oid=0,
        oca_group=oca_group,
        ltd=ltd_val,
        con_id=con_id_val,
        local_symbol=local_symbol_val,
    )

def place_stop_sell(
    ib_client: IBClient,
    coin: str,
    qty: float,
    stop_price: float,
    dry_run: bool = False,

    ib_sym: str = "",
    exch: str = "",
    ccy: str = "USD",
    multiplier: float = 0.0,
    contract: Optional[Any] = None,
) -> tuple[int, Optional[str]]:
    ""
    if dry_run:
        log.info("[DRY-STP] %s qty=%.4f stop=%.4f", coin, qty, stop_price)
        return 0, None

    sz_int, floor_err = ib_client._floor_size_for_ib(coin, qty)
    if floor_err:
        return 0, floor_err
    sl_px = ib_client.round_price(coin, stop_price)

    if contract is not None:

        try:
            from bot.exchange_ib import _import_ib
            ib_mod = _import_ib()
            sl_order = ib_mod.StopOrder("SELL", sz_int, sl_px)
            sl_order.tif = "GTC"
            if ib_client.account:
                sl_order.account = ib_client.account
            trade = ib_client.ib.placeOrder(contract, sl_order)
            return int(trade.order.orderId), None
        except Exception as e:
            return 0, f"place_stop_sell pre-qualified contract: {e}"

    if ib_sym and exch:
        try:
            mult_val = multiplier if multiplier > 0 else 1.0
            from bot.exchange_ib import _make_contract_from_signal, _import_ib
            ib_mod = _import_ib()
            _contract, _, _, _ = _make_contract_from_signal(ib_sym, exch, ccy, mult_val)
            try:
                ib_client.ib.qualifyContracts(_contract)
            except Exception as _qe:
                log.warning("place_stop_sell: qualify %s@%s failed: %s — proceeding", ib_sym, exch, _qe)
            sl_order = ib_mod.StopOrder("SELL", sz_int, sl_px)
            sl_order.tif = "GTC"
            if ib_client.account:
                sl_order.account = ib_client.account
            trade = ib_client.ib.placeOrder(_contract, sl_order)
            return int(trade.order.orderId), None
        except Exception as e:
            return 0, f"place_stop_sell EU-micro ({ib_sym}@{exch}): {e}"

    resp = ib_client.trigger_sl(coin, is_buy=False, sz=qty, trigger_px=stop_price)
    if resp.get("status") != "ok":
        err = (resp.get("response", {}).get("data", {}).get("statuses", [{}])[0].get("error", "?"))
        return 0, str(err)
    try:
        oid = int(resp["response"]["data"]["statuses"][0]["resting"]["oid"])
    except (KeyError, TypeError, ValueError):
        oid = 0
    return oid, None

def place_market_close(
    ib_client: IBClient, coin: str, qty: float, reason: str, dry_run: bool = False,

    ib_sym: str = "",
    exch: str = "",
    ccy: str = "USD",
    multiplier: float = 0.0,
    contract: Optional[Any] = None,
) -> bool:
    ""
    if dry_run:
        log.info("[DRY-MKT-CLOSE] %s qty=%.4f reason=%s", coin, qty, reason)
        return True

    if contract is not None:

        try:
            sz_int, floor_err = ib_client._floor_size_for_ib(coin, qty)
            if floor_err:
                log.error("market_close pre-qualified %s qty=%.4f floor failed: %s", coin, qty, floor_err)
                return False
            from bot.exchange_ib import _import_ib
            ib_mod = _import_ib()
            mkt_order = ib_mod.MarketOrder("SELL", sz_int)
            if ib_client.account:
                mkt_order.account = ib_client.account
            trade = ib_client.ib.placeOrder(contract, mkt_order)
            for _ in range(50):
                ib_client.ib.sleep(0.1)
                if trade.orderStatus.status in ("Filled", "Cancelled", "ApiCancelled", "Inactive"):
                    break
            return trade.orderStatus.status in ("Filled",)
        except Exception as e:
            log.error("market_close pre-qualified contract %s failed: %s", coin, e)
            return False

    if ib_sym and exch:
        try:
            mult_val = multiplier if multiplier > 0 else 1.0
            from bot.exchange_ib import _make_contract_from_signal, _import_ib
            ib_mod = _import_ib()
            contract, _, _, _ = _make_contract_from_signal(ib_sym, exch, ccy, mult_val)
            try:
                ib_client.ib.qualifyContracts(contract)
            except Exception as _qe:
                log.warning("place_market_close: qualify %s@%s failed: %s — proceeding", ib_sym, exch, _qe)
            sz_int, floor_err = ib_client._floor_size_for_ib(coin, qty)
            if floor_err:
                log.error("market_close %s qty=%.4f floor failed: %s", coin, qty, floor_err)
                return False
            from bot.exchange_ib import _import_ib
            ib_mod2 = _import_ib()
            mkt_order = ib_mod2.MarketOrder("SELL", sz_int)
            if ib_client.account:
                mkt_order.account = ib_client.account
            trade = ib_client.ib.placeOrder(contract, mkt_order)
            for _ in range(50):
                ib_client.ib.sleep(0.1)
                if trade.orderStatus.status in ("Filled", "Cancelled", "ApiCancelled", "Inactive"):
                    break
            return trade.orderStatus.status in ("Filled",)
        except Exception as e:
            log.error("market_close EU-micro %s (%s@%s) failed: %s", coin, ib_sym, exch, e)
            return False
    resp = ib_client.market_open(coin, is_buy=False, sz=qty)
    ok = resp.get("status") == "ok"
    if not ok:
        log.error("market_close %s qty=%.4f failed: %s", coin, qty, resp)
    return ok

def modify_stop(
    ib_client: IBClient,
    coin: str,
    old_oid: int,
    qty: float,
    new_stop_price: float,
    dry_run: bool = False,

    ib_sym: str = "",
    exch: str = "",
    ccy: str = "USD",
    multiplier: float = 0.0,
    contract: Optional[Any] = None,
) -> tuple[int, Optional[str], int]:
    ""
    if dry_run:
        log.info("[DRY-MOD] %s old_oid=%d → new_stop=%.4f", coin, old_oid, new_stop_price)
        return 0, None, 0

    new_oid, err = place_stop_sell(ib_client, coin, qty, new_stop_price, dry_run=False,
                                   ib_sym=ib_sym, exch=exch, ccy=ccy, multiplier=multiplier,
                                   contract=contract)
    if err or new_oid == 0:

        log.error("[%s] modify_stop: new SL placement FAILED (%s) — keeping old oid=%d", coin, err, old_oid)
        return 0, err or "new SL place returned oid=0", 0

    deadline = time.time() + 2.0
    new_confirmed = False
    while time.time() < deadline:
        ib_client.ib.sleep(0.2)
        st = _get_trade_status(ib_client.ib, new_oid)
        if st in _BRACKET_CONFIRMED_SL_STATUSES:
            new_confirmed = True
            break
        log.debug("[%s] modify_stop: waiting new SL oid=%d status=%s", coin, new_oid, st)

    if not new_confirmed:
        st_final = _get_trade_status(ib_client.ib, new_oid)
        log.error("[%s] modify_stop: new SL oid=%d did not reach Submitted (status=%s) — "
                  "cancelling new, keeping old oid=%d", coin, new_oid, st_final, old_oid)
        try:
            ib_client.cancel_order(coin, new_oid)
        except Exception:
            pass
        return 0, f"new SL oid={new_oid} confirmation timeout (status={st_final})", 0

    for _cancel_attempt in range(3):
        cancel_resp = ib_client.cancel_order(coin, old_oid)
        if cancel_resp.get("status") == "ok":
            break
        log.warning("[%s] cancel old SL oid=%d attempt %d failed: %s — retrying",
                    coin, old_oid, _cancel_attempt + 1, cancel_resp.get("message"))
        time.sleep(0.3)
    else:

        log.error("[%s] modify_stop: old SL oid=%d cancel FAILED after 3 retries — "
                  "TWO SLs active (new oid=%d, old oid=%d); caller MUST persist stale_old_oid",
                  coin, old_oid, new_oid, old_oid)
        from bot import notifier as _notif_or
        _notif_or.send(
            f"STALE SL oid={old_oid} NOT cancelled after 3 retries on {coin} — "
            f"two SELL-STOPs live (new={new_oid}); stale_sl_oids retry queued",
            level="critical",
            coin=coin, old_oid=old_oid, new_oid=new_oid,
        )
        return new_oid, None, old_oid

    log.info("[%s] modify_stop: new oid=%d @ %.4f confirmed; old oid=%d cancelled",
             coin, new_oid, new_stop_price, old_oid)
    return new_oid, None, 0

def cancel(ib_client: IBClient, coin: str, oid: int, dry_run: bool = False) -> bool:
    if dry_run:
        log.info("[DRY-CXL] %s oid=%d", coin, oid)
        return True
    resp = ib_client.cancel_order(coin, oid)
    return resp.get("status") == "ok"
