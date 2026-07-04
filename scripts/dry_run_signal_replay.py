""
from __future__ import annotations

import argparse
import json
import logging
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from bot import journal, signal_reader, state_manager, trader, universe
from bot.config import Settings

log = logging.getLogger("dry_run")

def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--signals", help="single signals.json file to replay")
    ap.add_argument("--all-inbox", action="store_true", help="replay everything in signals_inbox")
    ap.add_argument("--connect-ib", action="store_true",
                    help="actually connect to IB Gateway (for equity/account_value); else mock $0")
    args = ap.parse_args()

    logging.basicConfig(level="INFO", format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")

    os.environ["DRY_RUN"] = "1"
    settings = Settings.from_env()
    assert settings.dry_run, "DRY_RUN must be 1 — refusing to fire orders in replay"

    journal.init_db()
    state_manager.init_state_table()
    universe.load_universe(settings)

    ib_client = None
    if args.connect_ib:
        from bot.exchange_ib import IBClient
        ib_client = IBClient(settings)
        log.info("connected to IB; equity=%.2f", ib_client.account_value())
    else:
        ib_client = _MockIB(equity=100_000.0)

    signals = []
    if args.signals:
        signals = _load_one(args.signals)
    elif args.all_inbox:
        signals = list(signal_reader.scan_inbox(settings))
    else:
        log.error("provide --signals <file> or --all-inbox")
        return 1

    log.info("replaying %d signals (dry-run, would_do log only)", len(signals))
    placed = 0
    for sig in signals:
        try:
            ok = trader.execute_signal(sig, ib_client, settings)
            if ok:
                placed += 1
        except Exception:
            log.exception("execute_signal raised on %s/%s", sig.coin, sig.tf)

    log.info("replay done: %d/%d would_place", placed, len(signals))
    return 0

def _load_one(path: str) -> list:
    ""
    from bot.signal_reader import IbSignal, SCHEMA_VERSION
    p = Path(path)
    payload = json.loads(p.read_text())
    if payload.get("schema_version") != SCHEMA_VERSION:
        log.warning("schema mismatch in %s", p.name)
    ac = payload.get("asset_class", "us")
    out = []
    for raw in payload.get("signals", []):
        try:
            sig = IbSignal(
                coin=raw["coin"], side=raw["side"], tf=raw["tf"], asset_class=ac,
                entry_trigger=float(raw["entry_trigger"]),
                entry_limit_cap=float(raw["entry_limit_cap"]),
                sl_initial=float(raw["sl_initial"]),
                tp1=float(raw["tp1"]),
                sl_dist_pct=float(raw["sl_dist_pct"]),
                c_low=float(raw["c_low"]),
                b_high=float(raw["b_high"]),
                signal_bar_ts_ms=int(raw["signal_bar_ts_ms"]),
                signal_ts_ms=int(raw["signal_ts_ms"]),
                risk_size_hint_pct=float(raw["risk_size_hint_pct"]),
                max_sl_dist_pct=float(raw["max_sl_dist_pct"]),
                ttl_sec=int(raw["ttl_sec"]),
                source_file=str(p),
            )
            sig.validate()
            out.append(sig)
        except Exception as e:
            log.error("invalid signal %s: %s", raw.get("coin"), e)
    return out

class _MockIB:
    ""
    def __init__(self, equity: float = 100_000.0):
        self._equity = equity

    def account_value(self) -> float:
        return self._equity

    def asset(self, coin: str):
        from bot.exchange_ib import AssetMeta

        return AssetMeta(name=coin, sz_decimals=0, max_leverage=4, multiplier=1.0,
                         min_tick=0.01, exchange="SMART", sec_type="STK")

    def round_price(self, coin: str, px: float) -> float:
        return round(px / 0.01) * 0.01

if __name__ == "__main__":
    sys.exit(main())
