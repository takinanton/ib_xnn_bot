""
from __future__ import annotations

import logging
import pathlib
import sys
from typing import Optional

sys.path.insert(0, "/app")

from uk_v105_per_tf_mgmt import Strategy as V105Base
from harness.strategy import Signal

log = logging.getLogger(__name__)

EXTRAS_BASE = pathlib.Path("/app")

COMBO_F_THRESHOLDS = {

    "us_1d":  {"chop_lt": 55.0, "aroon_gt": 60.0, "adx_gt": 15.0, "di_check": True,  "obv_check": True,  "vwap_check": False},
    "us_8h":  {"chop_lt": 45.0, "aroon_gt": 0.0,  "adx_gt": 10.0, "di_check": True,  "obv_check": False, "vwap_check": True},
    "fut_1d": {"chop_lt": 55.0, "aroon_gt": 0.0,  "adx_gt": 10.0, "di_check": True,  "obv_check": False, "vwap_check": False},
}

TF_MAX_SL = {
    "1d":  0.10,
    "8h":  0.07,
    "4h":  0.05,
}

class Strategy(V105Base):
    name = "uk_v106_combo_f"
    default_config = dict(V105Base.default_config)

    compute_entry_signals_full = None

    def __init__(self, config: dict):
        super().__init__(config)

        self._extras_cache: dict[tuple[str, str], dict[int, tuple[float, float, float]]] = {}
        self._stats: dict[str, int] = {
            "passed": 0,
            "chop_blocked": 0,
            "aroon_blocked": 0,
            "adx_blocked": 0,
            "di_blocked": 0,
            "obv_blocked": 0,
            "vwap_blocked": 0,
            "no_extras": 0,
            "no_abc": 0,
        }

    def _tf_bucket_key(self, tf: str) -> str:
        ac_raw = self.config.get("_asset_class", "us")
        AC_MAP = {"us": "us", "ib_stocks": "us", "futures": "fut", "crypto": "crypto"}
        ac = AC_MAP.get(ac_raw, ac_raw)
        return f"{ac}_{tf}"

    def _load_extras(self, coin: str, tf: str) -> dict[int, tuple[float, float, float]]:
        ""
        key = (coin, tf)
        if key in self._extras_cache:
            return self._extras_cache[key]
        ac_raw = self.config.get("_asset_class", "us")
        ac = {"us": "us", "ib_stocks": "us", "futures": "fut", "crypto": "crypto"}.get(ac_raw, ac_raw)
        path = EXTRAS_BASE / ac / tf / f"{coin}.parquet"
        if not path.exists():
            self._extras_cache[key] = {}
            return {}
        try:
            import polars as pl
            df = pl.read_parquet(path)
            out = {}
            for ts, chop, aroon, obv_ema in zip(
                df["ts"].to_list(),
                df["chop_idx14"].to_list(),
                df["aroon_osc25"].to_list(),
                df["obv_ema20"].to_list(),
            ):
                out[int(ts)] = (float(chop or 0.0), float(aroon or 0.0), float(obv_ema or 0.0))
            self._extras_cache[key] = out
            return out
        except Exception as e:
            log.warning("v106 extras load failed for %s/%s: %s", coin, tf, e)
            self._extras_cache[key] = {}
            return {}

    def _find_abc_safe(self, ctx) -> Optional[dict]:
        ""
        cfg = self.config
        w = ctx.window
        i = w.i

        finder = getattr(self, "_find_abc", None)
        if finder is None:
            return None
        try:
            abc = finder(w, i, cfg)
            return abc
        except Exception:
            return None

    def maybe_enter(self, ctx) -> Optional[Signal]:
        sig = super().maybe_enter(ctx)
        if sig is None:
            return None
        tf_key = self._tf_bucket_key(ctx.tf)
        gate = COMBO_F_THRESHOLDS.get(tf_key)
        if gate is None:

            return sig

        w = ctx.window
        i = w.i

        try:
            adx_v = w.adx14[i]
            plus_v = w.plus_di[i]
            minus_v = w.minus_di[i]
            obv_v = w.obv[i]
            vwap_v = w.vwap[i]
            ts_v = int(w.ts[i])
            close_v = w.close[i]
        except Exception as e:
            log.warning("v106 base indicators missing at %s/%s i=%d: %s", ctx.coin, ctx.tf, i, e)
            return None

        extras = self._load_extras(ctx.coin, ctx.tf)
        if not extras:
            self._stats["no_extras"] += 1
            log.debug("v106 no extras for %s/%s — gate blocks", ctx.coin, ctx.tf)
            return None
        ext_row = extras.get(ts_v)
        if ext_row is None:
            self._stats["no_extras"] += 1
            return None
        chop_v, aroon_v, obv_ema_v = ext_row

        if chop_v >= gate["chop_lt"]:
            self._stats["chop_blocked"] += 1
            return None
        if gate["aroon_gt"] > 0 and aroon_v <= gate["aroon_gt"]:
            self._stats["aroon_blocked"] += 1
            return None
        if adx_v <= gate["adx_gt"]:
            self._stats["adx_blocked"] += 1
            return None
        if gate["di_check"] and not (plus_v > minus_v):
            self._stats["di_blocked"] += 1
            return None
        if gate["obv_check"] and not (obv_v > obv_ema_v):
            self._stats["obv_blocked"] += 1
            return None
        if gate["vwap_check"] and not (close_v > vwap_v):
            self._stats["vwap_blocked"] += 1
            return None

        abc = self._find_abc_safe(ctx)
        b_high = float(abc.get("b_high")) if abc else float(sig.entry_price)
        c_low = float(abc.get("c_low")) if abc else float(sig.sl_price)

        entry = float(sig.entry_price)
        sl = float(sig.sl_price)
        sl_dist = entry - sl
        tp1 = entry + 1.5 * sl_dist
        sl_dist_pct = sl_dist / entry if entry > 0 else 0.0
        entry_limit_cap = entry * 1.0024
        max_sl_pct = TF_MAX_SL.get(ctx.tf, 0.10)

        sig.metadata.update({
            "tf_key": tf_key,
            "b_high": b_high,
            "c_low": c_low,
            "entry_trigger": entry,
            "entry_limit_cap": entry_limit_cap,
            "sl_dist_pct": sl_dist_pct,
            "tp1": tp1,
            "entry_fill_type": "stop_limit",
            "max_sl_dist_pct": max_sl_pct,
            "combo_f_gate_ok": True,
        })
        self._stats["passed"] += 1
        return sig
