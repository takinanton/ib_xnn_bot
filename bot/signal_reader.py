""
from __future__ import annotations

import json
import logging
import os
import shutil
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterator

from bot.config import Settings
from bot.state_manager import is_signal_processed

log = logging.getLogger(__name__)

SCHEMA_VERSION = 1

@dataclass(frozen=True)
class IbSignal:
    ""
    coin: str
    side: str
    tf: str
    asset_class: str
    entry_trigger: float
    entry_limit_cap: float
    sl_initial: float
    tp1: float | None
    sl_dist_pct: float
    c_low: float
    b_high: float
    signal_bar_ts_ms: int
    signal_ts_ms: int
    risk_size_hint_pct: float
    max_sl_dist_pct: float
    ttl_sec: int
    source_file: str = ""

    strategy: str = "uk_v106_combo_f"
    ib_sym: str = ""
    exch: str = ""
    ccy: str = "USD"
    multiplier: float = 0.0
    exit_mode: str = "tp1_then_trail"
    atr: float = 0.0
    chandelier_mult: float = 5.0

    def is_expired(self, now_ms: int) -> bool:
        return (now_ms - self.signal_ts_ms) / 1000 > self.ttl_sec

    def validate(self) -> None:
        is_tsmom = (self.strategy == "tsmom_12_1")

        if is_tsmom:
            assert self.side in ("long", "flat"), \
                f"tsmom side must be long|flat — got {self.side} for {self.coin}"
        else:
            assert self.side == "long", f"bot long-only — got side={self.side} for {self.coin}"

        if is_tsmom:
            assert self.exit_mode == "chandelier_atr5", \
                f"tsmom {self.coin} exit_mode must be chandelier_atr5 — got {self.exit_mode}"

        if self.side == "flat":
            return

        assert self.entry_trigger > 0
        assert self.sl_initial > 0
        assert self.sl_initial < self.entry_trigger, \
            f"{self.coin} SL {self.sl_initial} >= entry {self.entry_trigger}"
        assert self.entry_limit_cap >= self.entry_trigger, \
            f"{self.coin} limit_cap {self.entry_limit_cap} < trigger {self.entry_trigger}"

        if not is_tsmom:
            assert self.tp1 is not None and self.tp1 > self.entry_trigger, \
                f"{self.coin} TP1 {self.tp1} <= entry {self.entry_trigger}"

        cap_pct = (self.entry_limit_cap - self.entry_trigger) / self.entry_trigger
        assert cap_pct <= 0.05, f"{self.coin} limit_cap {cap_pct:.4f} too far from trigger"

        assert 0 < self.risk_size_hint_pct <= 0.02, (
            f"{self.coin} risk_size_hint_pct {self.risk_size_hint_pct:.6f} out of range (0, 0.02] "
            f"— emitter bug? Expected values like 0.005 or 0.01"
        )

def scan_inbox(settings: Settings) -> Iterator[IbSignal]:
    ""
    inbox = settings.signal_inbox_dir
    processed = settings.signal_processed_dir
    inbox.mkdir(parents=True, exist_ok=True)
    processed.mkdir(parents=True, exist_ok=True)

    now_ms = int(time.time() * 1000)

    files = sorted(
        p for p in inbox.glob("*.json")
        if not p.name.startswith(".") and not p.name.endswith(".tmp")
    )
    for fp in files:
        try:
            payload = json.loads(fp.read_text())
        except Exception as e:
            log.error("malformed JSON %s: %s — quarantining", fp.name, e)
            _quarantine(fp, processed, suffix="malformed")
            continue

        if payload.get("schema_version") != SCHEMA_VERSION:
            log.error(
                "schema_version mismatch in %s: got %s expected %d — quarantining",
                fp.name, payload.get("schema_version"), SCHEMA_VERSION,
            )
            _quarantine(fp, processed, suffix="schema_mismatch")
            continue

        strat = payload.get("strategy", "")
        if strat not in ("uk_v106_combo_f", "tsmom_12_1"):
            log.warning(
                "unexpected strategy in %s: %s — processing anyway",
                fp.name, strat,
            )

        ac = payload.get("asset_class", "us")
        file_strategy = payload.get("strategy", "uk_v106_combo_f")
        for raw in payload.get("signals", []):
            try:

                tp1_raw = raw.get("tp1")
                tp1_val: float | None = float(tp1_raw) if tp1_raw is not None else None

                sig = IbSignal(
                    coin=raw["coin"],
                    side=raw["side"],
                    tf=raw["tf"],
                    asset_class=ac,
                    entry_trigger=float(raw["entry_trigger"]),
                    entry_limit_cap=float(raw["entry_limit_cap"]),
                    sl_initial=float(raw["sl_initial"]),
                    tp1=tp1_val,
                    sl_dist_pct=float(raw["sl_dist_pct"]),
                    c_low=float(raw["c_low"]),
                    b_high=float(raw["b_high"]),
                    signal_bar_ts_ms=int(raw["signal_bar_ts_ms"]),
                    signal_ts_ms=int(raw["signal_ts_ms"]),
                    risk_size_hint_pct=float(raw["risk_size_hint_pct"]),
                    max_sl_dist_pct=float(raw["max_sl_dist_pct"]),
                    ttl_sec=int(raw["ttl_sec"]),
                    source_file=str(fp),

                    strategy=str(raw.get("strategy", file_strategy)),

                    ib_sym=str(raw.get("ib_sym") or ""),
                    exch=str(raw.get("exch") or ""),
                    ccy=str(raw.get("ccy") or "USD"),
                    multiplier=float(raw["multiplier"]) if raw.get("multiplier") is not None else 0.0,
                    exit_mode=str(raw.get("exit_mode", "tp1_then_trail")),
                    atr=float(raw["atr"]) if raw.get("atr") is not None else 0.0,
                    chandelier_mult=float(raw.get("chandelier_mult", 5.0)),
                )
                sig.validate()
            except Exception as e:
                log.error("invalid signal in %s for %s: %s", fp.name, raw.get("coin"), e)
                continue

            if sig.is_expired(now_ms):
                log.debug("signal %s/%s/%d expired (>%ds old) — skip",
                         sig.coin, sig.tf, sig.signal_bar_ts_ms, sig.ttl_sec)
                continue

            if is_signal_processed(sig.coin, sig.tf, sig.signal_bar_ts_ms):
                log.debug("signal %s/%s/%d already processed — skip",
                          sig.coin, sig.tf, sig.signal_bar_ts_ms)
                continue

            yield sig

        try:
            shutil.move(str(fp), str(processed / fp.name))
        except Exception as e:
            log.error("failed to move %s → processed: %s", fp.name, e)

def _quarantine(fp: Path, processed: Path, suffix: str) -> None:
    ""
    target = processed / f"{fp.stem}.{suffix}{fp.suffix}"
    try:
        shutil.move(str(fp), str(target))
    except Exception as e:
        log.error("quarantine failed for %s: %s", fp.name, e)
