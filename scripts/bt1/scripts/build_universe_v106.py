""
from __future__ import annotations

import argparse
import json
import pathlib
import time
from datetime import datetime, timedelta, timezone

import polars as pl

ROOT = pathlib.Path("/app")
META = ROOT / "data" / "canonical" / "meta"
OHLC_US_1D = ROOT / "data" / "canonical" / "ohlc_us" / "1d"

CRYPTO_EXCLUDE_US = {

    "COIN", "MSTR", "STRF", "STRK", "HUT", "IREN", "GLXY", "MARA", "RIOT",
    "CLSK", "BITF", "WULF", "HIVE", "BTBT", "CIFR", "CAN", "BTDR", "GREE",
    "CORZ", "APLD", "DGHI",

    "BITO", "IBIT", "FBTC", "GBTC", "ETHE", "ETHA", "ETH", "BITX", "ETHU",
    "EETH", "BTCO", "BRRR", "HODL", "ARKB", "BITB", "EZBC", "BTCW", "DEFI",
}

PTP_EXCLUDE = {
    "MPLX", "EPD", "ET", "MMP", "ETP", "PAA", "WES", "WPT", "ARLP", "BSM",
    "CEQP", "DKL", "DCP", "ENLC", "ENB",
    "GEL", "HEP", "HMLP", "MMP", "NEP", "NS", "OKE",
    "PSXP", "SHLX", "SUN", "TGE", "USAC", "WMB",
}

CRYPTO_EXCLUDE_FUT = {"CME_BTC", "CME_ETH", "CME_MBT", "BTC", "ETH", "MBT"}

def compute_5y_advusd(coin: str) -> float:
    ""
    p = OHLC_US_1D / f"{coin}.parquet"
    if not p.exists():
        return 0.0
    try:
        df = pl.read_parquet(p)
        if df.height == 0:
            return 0.0
        five_yr_ago_ms = int((datetime.now(timezone.utc) - timedelta(days=5 * 365)).timestamp() * 1000)
        recent = df.filter(pl.col("ts") >= five_yr_ago_ms)
        if recent.height < 30:
            recent = df
        cv = (recent["close"] * recent["volume"]).mean()
        return float(cv or 0.0)
    except Exception:
        return 0.0

def build_us(target_n: int = 820) -> dict:
    src_path = META / "us_universe_top1000.json"
    src = json.loads(src_path.read_text())

    raw = src.get("candidates", src.get("symbols", []))
    print(f"loaded {len(raw)} from {src_path.name}", flush=True)

    pool = []
    skipped_crypto = []
    skipped_ptp = []
    skipped_preferred = []
    skipped_no_parquet = []
    for x in raw:
        sym = x.get("sym") if isinstance(x, dict) else x
        if not sym:
            continue

        if "/" in sym:
            skipped_preferred.append(sym)
            continue
        if sym in CRYPTO_EXCLUDE_US:
            skipped_crypto.append(sym)
            continue
        if sym in PTP_EXCLUDE:
            skipped_ptp.append(sym)
            continue

        p = OHLC_US_1D / f"{sym}.parquet"
        if not p.exists():
            skipped_no_parquet.append(sym)
            continue
        pool.append(sym)
    print(
        f"after exclude: {len(pool)} "
        f"(crypto={len(skipped_crypto)} ptp={len(skipped_ptp)} "
        f"preferred={len(skipped_preferred)} no_parquet={len(skipped_no_parquet)})",
        flush=True,
    )

    print(f"computing 5y ADV for {len(pool)} symbols...", flush=True)
    t0 = time.time()
    scored = []
    for i, sym in enumerate(pool):
        adv = compute_5y_advusd(sym)
        scored.append((sym, adv))
        if (i + 1) % 100 == 0:
            print(f"  [{i+1}/{len(pool)}] {time.time()-t0:.0f}s", flush=True)
    scored.sort(key=lambda x: x[1], reverse=True)
    print(f"ranked in {time.time()-t0:.0f}s", flush=True)

    top = scored[:target_n]
    min_adv = top[-1][1] if top else 0
    print(f"top_{target_n}: min ADV = ${min_adv:,.0f}/day", flush=True)

    out = {
        "schema_version": 1,
        "generated_ts_ms": int(time.time() * 1000),
        "asset_class": "us",
        "target_n": target_n,
        "count": len(top),
        "min_adv_usd": min_adv,
        "excludes": {
            "crypto": sorted(skipped_crypto),
            "ptp": sorted(skipped_ptp),
        },
        "symbols": [{"sym": s, "type": "stock", "adv_5y_usd": adv} for s, adv in top],
    }
    return out

def build_fut() -> dict:
    ""
    src_path = META / "ib_futures_universe.json"
    src = json.loads(src_path.read_text())
    raw = src.get("tickers", src.get("symbols", []))
    print(f"loaded {len(raw)} futures from {src_path.name}", flush=True)

    kept = []
    excluded_crypto = []
    excluded_no_parquet = []
    for x in raw:
        if isinstance(x, str):
            ticker = x
            exchange = ""
            root = x
            descr = ""
            tv = x
            mult = None
            currency = "USD"
        else:
            ticker = x.get("ticker", "")
            exchange = x.get("exchange", "")
            root = x.get("root", ticker.replace("1!", ""))
            descr = x.get("description", "")
            tv = x.get("tv_symbol", f"{exchange}:{ticker}")
            mult = x.get("multiplier")
            currency = x.get("currency", "USD")

        sym = f"{exchange}_{root}".upper().replace(" ", "")

        u_root = root.upper()
        u_descr = descr.upper()
        if (u_root in CRYPTO_EXCLUDE_FUT or "BITCOIN" in u_descr or "ETHER" in u_descr or
                "CRYPTO" in u_descr or "MICRO BITCOIN" in u_descr or "MICRO ETHER" in u_descr):
            excluded_crypto.append(sym)
            continue

        p = ROOT / "data" / "canonical" / "ohlc_fut" / "1d" / f"{sym}.parquet"
        if not p.exists():
            excluded_no_parquet.append(sym)
            continue

        kept.append({
            "sym": sym,
            "type": "future",
            "tv_symbol": tv,
            "exchange": exchange,
            "root": root,
            "description": descr,
            "currency": currency,
            "multiplier": mult,
        })

    print(
        f"futures: kept={len(kept)} excluded_crypto={len(excluded_crypto)} no_parquet={len(excluded_no_parquet)}",
        flush=True,
    )

    out = {
        "schema_version": 1,
        "generated_ts_ms": int(time.time() * 1000),
        "asset_class": "fut",
        "count": len(kept),
        "excludes": {
            "crypto": sorted(excluded_crypto),
            "no_parquet": sorted(excluded_no_parquet),
        },
        "symbols": kept,
    }
    return out

def atomic_write_json(path: pathlib.Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, indent=2))
    tmp.rename(path)
    print(f"wrote {path}", flush=True)

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--target-n", type=int, default=820)
    args = ap.parse_args()

    us = build_us(target_n=args.target_n)
    atomic_write_json(META / "top_820_no_crypto.json", us)

    fut = build_fut()
    atomic_write_json(META / "ib_fut_149.json", fut)

    print(f"\nDone. US={us['count']} FUT={fut['count']}", flush=True)

if __name__ == "__main__":
    main()
