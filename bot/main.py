""
from __future__ import annotations

import logging
import os
import signal
import sys
import time
from logging.handlers import RotatingFileHandler

from bot import journal, kill_switch, notifier, reconciler, signal_reader, state_manager, trader, universe
from bot.config import REPO_ROOT, Settings
from bot.exchange_ib import IBClient

_STOP = False

def _setup_logging(level: str = "INFO") -> None:
    log_dir = REPO_ROOT / "data" / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    handler = RotatingFileHandler(
        log_dir / "bot.log", maxBytes=20_000_000, backupCount=10,
    )
    fmt = "%(asctime)s [%(levelname)s] %(name)s: %(message)s"
    handler.setFormatter(logging.Formatter(fmt))
    root = logging.getLogger()
    root.setLevel(getattr(logging, level.upper(), logging.INFO))
    root.addHandler(handler)

    stream = logging.StreamHandler(sys.stderr)
    stream.setFormatter(logging.Formatter(fmt))
    root.addHandler(stream)

def _install_sigterm() -> None:
    def _handler(signum, frame):
        global _STOP
        logging.warning("SIGTERM/SIGINT received — stopping after current cycle")
        _STOP = True

    signal.signal(signal.SIGTERM, _handler)
    signal.signal(signal.SIGINT, _handler)

def _heartbeat(ib_client: IBClient) -> dict:
    ""
    try:
        equity = ib_client.account_value()
        positions = ib_client.open_positions()
        return {"equity": equity, "n_positions": len(positions), "ok": True}
    except Exception as e:
        return {"equity": 0.0, "n_positions": 0, "ok": False, "error": str(e)}

def startup_reconcile(ib_client: IBClient, settings: Settings) -> bool:
    ""
    logging.info("A5 startup reconcile: running reconciler before main loop")
    try:
        rep = reconciler.run(ib_client, settings)
    except Exception:
        logging.exception("startup reconcile raised — treating as critical, halting")
        kill_switch.trip_reconciler("startup_reconcile raised exception")
        return False

    if rep.critical:
        logging.critical(
            "A5 startup reconcile found %d critical issue(s): %s — halting",
            len(rep.critical), rep.critical[:3],
        )

        return False

    if rep.drifts:
        logging.warning("A5 startup reconcile: %d drift(s) found (healed=%d): %s",
                        len(rep.drifts), len(rep.auto_healed), rep.drifts[:3])
    else:
        logging.info("A5 startup reconcile: clean (no drifts)")
    return True

def run_once(ib_client: IBClient, settings: Settings) -> None:
    ""
    hb = _heartbeat(ib_client)
    if not hb["ok"]:
        logging.error("heartbeat: %s", hb)
        return

    kr = kill_switch.check(hb["equity"], settings)
    if kr.halt:
        logging.warning("HALTED — %s (equity=%.2f peak=%.2f dd=%.2f%%)",
                        kr.reason, kr.current_equity, kr.peak_equity, kr.dd_pct * 100)

        trader.manage_open_positions(ib_client, settings)
        return

    placed = 0
    seen = 0
    deferred = 0

    committed_notional: float = 0.0

    for sig in signal_reader.scan_inbox(settings):
        seen += 1

        is_exit_sig = (sig.strategy == "tsmom_12_1" and sig.side == "flat")
        if (not is_exit_sig) and placed >= settings.max_new_entries_per_cycle:
            deferred += 1

            state_manager.mark_signal_processed(sig.coin, sig.tf, sig.signal_bar_ts_ms, "skipped_entry_cap")
            logging.info(
                "B1: max_new_entries_per_cycle=%d reached — dropping ENTRY %s/%s/%d (deferred=%d)",
                settings.max_new_entries_per_cycle, sig.coin, sig.tf, sig.signal_bar_ts_ms, deferred,
            )
            continue

        try:

            ok = trader.execute_signal(sig, ib_client, settings,
                                       committed_notional=committed_notional)
            if ok:
                placed += 1

                try:
                    actual_notional = float(ok)
                    if actual_notional > 0:
                        committed_notional += actual_notional
                        logging.debug("B2: accumulated notional += %.0f → total=%.0f",
                                      actual_notional, committed_notional)
                    else:
                        logging.error("B2: execute_signal returned ok but notional=%.4f (unexpected) "
                                      "— notional accumulation skipped", actual_notional)
                except (TypeError, ValueError) as _nb2_err:
                    logging.error("B2: cannot convert ok=%r to float for notional accumulation: %s "
                                  "— notional accumulation skipped", ok, _nb2_err)
        except Exception:
            logging.exception("execute_signal raised for %s/%s/%d",
                              sig.coin, sig.tf, sig.signal_bar_ts_ms)
            state_manager.mark_signal_processed(sig.coin, sig.tf, sig.signal_bar_ts_ms, "error")

    if seen:
        logging.info("cycle: %d signals seen, %d placed, %d deferred (cap=%d)",
                     seen, placed, deferred, settings.max_new_entries_per_cycle)

    try:
        trader.manage_open_positions(ib_client, settings)
    except Exception:
        logging.exception("manage_open_positions raised")

def main() -> int:
    _setup_logging(os.getenv("LOG_LEVEL", "INFO"))
    _install_sigterm()

    settings = Settings.from_env()
    settings.validate()
    logging.info(
        "boot: trading_mode=%s dry_run=%s acct=%s port=%d cycle=%ds",
        settings.trading_mode, settings.dry_run, settings.ib_account,
        settings.ib_port, settings.main_cycle_sec,
    )

    journal.init_db()
    state_manager.init_state_table()

    ucount = len(universe.load_universe(settings))
    if ucount == 0:
        logging.critical("empty universe — run scripts/build_universe_v106.py first; ABORT")
        return 1
    logging.info("universe loaded: %d symbols", ucount)

    universe.register_tsmom_entries()
    logging.info("TSMOM universe entries registered")

    ib_client = IBClient(settings)
    logging.info("IB connected — server v%s acct=%s",
                 ib_client.ib.client.serverVersion(), ib_client.account or "(default)")

    def _on_status(trade):
        try:
            trader.on_fill_event(trade, ib_client, settings)
        except Exception:
            logging.exception("on_fill_event raised")

    ib_client.ib.orderStatusEvent += _on_status

    if not startup_reconcile(ib_client, settings):
        logging.critical("startup reconcile critical — aborting main loop; operator must clear sentinel")
        notifier.send("bot STARTUP RECONCILE CRITICAL — halted",
                      level="critical", dry_run=settings.dry_run)
        try:
            ib_client.ib.disconnect()
        except Exception:
            pass
        return 1

    notifier.send(
        f"bot STARTED — {settings.trading_mode} acct={settings.ib_account}",
        level="warning",
        dry_run=settings.dry_run, risk_pct=settings.risk_pct,
        dd_halt=settings.dd_halt_pct, mm_cap=settings.max_mm_pct,
    )

    logging.info("entering main loop")
    while not _STOP:
        t0 = time.time()
        try:
            run_once(ib_client, settings)
        except Exception:
            logging.exception("run_once raised")

        elapsed = time.time() - t0
        sleep_for = max(0.5, settings.main_cycle_sec - elapsed)

        for _ in range(int(sleep_for * 10)):
            if _STOP:
                break
            time.sleep(0.1)

    logging.info("clean exit")
    notifier.send(
        f"bot STOPPED — clean shutdown ({settings.trading_mode})",
        level="warning",
    )
    try:
        ib_client.ib.disconnect()
    except Exception:
        pass
    return 0

if __name__ == "__main__":
    sys.exit(main())
