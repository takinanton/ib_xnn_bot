""
from __future__ import annotations

import argparse
import math
import pathlib
import time

import numpy as np
import polars as pl

ROOT = pathlib.Path("/app")
OHLC_DIRS = {
    "us":  ROOT / "data" / "canonical" / "ohlc_us",
    "fut": ROOT / "data" / "canonical" / "ohlc_fut",
    "crypto": ROOT / "data" / "canonical" / "ohlc",
}
OUT_BASE = ROOT / "data" / "indicators_v106_extra"

def compute_extras(df: pl.DataFrame) -> pl.DataFrame:
    ""
    df = df.sort("ts")
    ts = df["ts"].to_numpy()
    close = df["close"].to_numpy().astype(np.float64)
    high = df["high"].to_numpy().astype(np.float64)
    low = df["low"].to_numpy().astype(np.float64)
    volume = df["volume"].to_numpy().astype(np.float64)
    n = len(close)

    n_chop = 14
    prev_close = np.concatenate([[close[0]], close[:-1]])
    tr = np.maximum.reduce([
        high - low,
        np.abs(high - prev_close),
        np.abs(low - prev_close),
    ])
    chop_idx14 = np.full(n, 50.0)
    log10_n = math.log10(n_chop)
    for i in range(n_chop - 1, n):
        s = tr[i - n_chop + 1 : i + 1].sum()
        hh = high[i - n_chop + 1 : i + 1].max()
        ll = low[i - n_chop + 1 : i + 1].min()
        rng = hh - ll
        if rng > 0 and s > 0:
            chop_idx14[i] = 100.0 * math.log10(s / rng) / log10_n

    n_aroon = 25
    aroon_osc = np.zeros(n)
    for i in range(n_aroon - 1, n):
        wh = high[i - n_aroon + 1 : i + 1]
        wl = low[i - n_aroon + 1 : i + 1]
        idx_h = int(np.argmax(wh))
        idx_l = int(np.argmin(wl))
        aroon_up = (idx_h / (n_aroon - 1)) * 100.0
        aroon_down = (idx_l / (n_aroon - 1)) * 100.0
        aroon_osc[i] = aroon_up - aroon_down

    delta = close - prev_close
    sign = np.where(delta > 0, 1.0, np.where(delta < 0, -1.0, 0.0))
    obv = np.cumsum(sign * volume)

    alpha = 2.0 / (20.0 + 1.0)
    obv_ema20 = np.empty(n)
    obv_ema20[0] = obv[0]
    for i in range(1, n):
        obv_ema20[i] = alpha * obv[i] + (1.0 - alpha) * obv_ema20[i - 1]

    out = pl.DataFrame({
        "ts": ts,
        "chop_idx14": chop_idx14,
        "aroon_osc25": aroon_osc,
        "obv_ema20": obv_ema20,
    })
    return out

def process_one(ac: str, tf: str, coin: str) -> int:
    src_dir = OHLC_DIRS[ac]
    src = src_dir / tf / f"{coin}.parquet"
    if not src.exists():
        return 0
    df = pl.read_parquet(src)
    if df.height < 30:
        return 0
    try:
        out = compute_extras(df)
    except Exception as e:
        print(f"  [FAIL] {ac}/{tf}/{coin}: {e}", flush=True)
        return 0
    dst_dir = OUT_BASE / ac / tf
    dst_dir.mkdir(parents=True, exist_ok=True)
    dst = dst_dir / f"{coin}.parquet"
    tmp = dst.with_suffix(".parquet.tmp")
    out.write_parquet(tmp, compression="snappy", statistics=True)
    tmp.rename(dst)
    return out.height

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--ac", default="us,fut", help="comma-separated asset classes: us,fut,crypto")
    ap.add_argument("--tfs", default="1d,8h", help="comma-separated timeframes")
    ap.add_argument("--symbols", default="", help="comma-separated symbols (default: all)")
    args = ap.parse_args()

    acs = [s.strip() for s in args.ac.split(",") if s.strip()]
    tfs = [s.strip() for s in args.tfs.split(",") if s.strip()]
    sym_filter = {s.strip() for s in args.symbols.split(",") if s.strip()}

    print(f"v106 extras: ac={acs} tfs={tfs} sym_filter={len(sym_filter) or 'ALL'}", flush=True)
    t0 = time.time()
    total = 0
    for ac in acs:
        src_dir = OHLC_DIRS.get(ac)
        if src_dir is None or not src_dir.exists():
            print(f"[{ac}] no source dir at {src_dir}, skip", flush=True)
            continue
        for tf in tfs:
            tf_dir = src_dir / tf
            if not tf_dir.exists():
                print(f"[{ac}/{tf}] no source dir, skip", flush=True)
                continue
            coins = sorted([p.stem for p in tf_dir.glob("*.parquet")])
            if sym_filter:
                coins = [c for c in coins if c in sym_filter]
            t_tf = time.time()
            rows = 0
            for coin in coins:
                rows += process_one(ac, tf, coin)
            dt = time.time() - t_tf
            print(f"[{time.time()-t0:6.0f}s] {ac:>6s}/{tf:>3s}: {len(coins)} coins, {rows:,} rows, {dt:.1f}s", flush=True)
            total += rows
    print(f"\nDone in {time.time()-t0:.1f}s. Total {total:,} extras rows.", flush=True)

if __name__ == "__main__":
    main()
