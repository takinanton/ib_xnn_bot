""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

REPO_ROOT = Path(__file__).resolve().parent.parent
DB_PATH = REPO_ROOT / "data" / "trades.db"

TF_MS = {
    "1m": 60_000, "5m": 300_000, "15m": 900_000, "30m": 1_800_000,
    "1h": 3_600_000, "2h": 7_200_000, "4h": 14_400_000,
    "8h": 28_800_000, "12h": 43_200_000, "1d": 86_400_000, "1w": 604_800_000,
}

ASSET_CLASS_US = "us"
ASSET_CLASS_FUT = "fut"

def _env(name: str, default: str) -> str:
    v = os.getenv(name)
    return v if v is not None and v != "" else default

def _env_int(name: str, default: int) -> int:
    return int(_env(name, str(default)))

def _env_float(name: str, default: float) -> float:
    return float(_env(name, str(default)))

def _env_bool(name: str, default: bool) -> bool:
    v = _env(name, "1" if default else "0").lower()
    return v in ("1", "true", "yes", "on")

@dataclass(frozen=True)
class Settings:

    ib_host: str
    ib_port: int
    ib_client_id: int
    ib_account: str
    ib_market_data_type: int

    trading_mode: str
    dry_run: bool

    risk_pct: float
    max_leverage_stock: int
    max_leverage_fut: int

    dd_halt_pct: float
    max_pct_nav_per_name: float

    trail_sl_min_delta_pct: float

    min_excess_liq_pct: float
    max_mm_pct: float
    max_bp_use_pct: float

    signal_inbox_dir: Path
    signal_processed_dir: Path
    universe_us_path: Path
    universe_fut_path: Path

    signal_ttl_sec: int

    rth_pre_close_cutoff_min: int

    main_cycle_sec: int
    position_cache_ttl_sec: int
    mark_price_ttl_sec: int

    kill_sentinel_path: Path = REPO_ROOT / "data" / "KILL"

    ignore_phantom_coins: tuple[str, ...] = ()

    max_new_entries_per_cycle: int = 8

    max_open_positions: int = 30

    roll_days_before_expiry: int = 2

    roll_enabled: bool = True

    @classmethod
    def from_env(cls) -> "Settings":
        return cls(
            ib_host=_env("IB_GATEWAY_HOST", "127.0.0.1"),
            ib_port=_env_int("IB_GATEWAY_PORT", 0),
            ib_client_id=_env_int("IB_CLIENT_ID", 11),
            ib_account=_env("IB_ACCOUNT", ""),
            ib_market_data_type=_env_int("IB_MARKET_DATA_TYPE", 3),
            trading_mode=_env("TRADING_MODE", "paper"),
            dry_run=_env_bool("DRY_RUN", True),
            risk_pct=_env_float("RISK_PCT", 0.005),
            max_leverage_stock=_env_int("MAX_LEVERAGE_STOCK", 4),
            max_leverage_fut=_env_int("MAX_LEVERAGE_FUT", 8),
            dd_halt_pct=_env_float("DD_HALT_PCT", 0.40),
            max_pct_nav_per_name=_env_float("MAX_PCT_NAV_PER_NAME", 0.25),
            trail_sl_min_delta_pct=_env_float("TRAIL_SL_MIN_DELTA_PCT", 0.005),
            min_excess_liq_pct=_env_float("MIN_EXCESS_LIQ_PCT", 0.05),
            max_mm_pct=_env_float("MAX_MM_PCT", 0.95),
            max_bp_use_pct=_env_float("MAX_BP_USE_PCT", 0.50),
            ignore_phantom_coins=tuple(
                c.strip().upper() for c in _env("IGNORE_PHANTOM_COINS", "").split(",") if c.strip()
            ),
            max_new_entries_per_cycle=_env_int("MAX_NEW_ENTRIES_PER_CYCLE", 8),
            max_open_positions=_env_int("MAX_OPEN_POSITIONS", 30),
            roll_days_before_expiry=_env_int("ROLL_DAYS_BEFORE_EXPIRY", 2),
            roll_enabled=_env_bool("ROLL_ENABLED", True),
            signal_inbox_dir=Path(_env("SIGNAL_INBOX_DIR", "data/signals_inbox")),
            signal_processed_dir=Path(_env("SIGNAL_PROCESSED_DIR", "data/signals_processed")),
            universe_us_path=Path(_env("UNIVERSE_US_PATH", "data/top_820_no_crypto.json")),
            universe_fut_path=Path(_env("UNIVERSE_FUT_PATH", "data/ib_fut_149.json")),
            signal_ttl_sec=_env_int("SIGNAL_TTL_SEC", 86400),
            rth_pre_close_cutoff_min=_env_int("RTH_PRE_CLOSE_CUTOFF_MIN", 30),
            main_cycle_sec=_env_int("MAIN_CYCLE_SEC", 10),
            position_cache_ttl_sec=_env_int("POSITION_CACHE_TTL_SEC", 30),
            mark_price_ttl_sec=_env_int("MARK_PRICE_TTL_SEC", 60),
        )

    def validate(self) -> None:
        assert self.trading_mode in ("paper", "live"), f"bad trading_mode={self.trading_mode}"
        assert 0 < self.risk_pct < 0.05, f"risk_pct sanity: {self.risk_pct}"
        assert 0 < self.dd_halt_pct < 1.0
        assert self.ib_client_id != 0, "clientId=0 is reserved by IBC master"
        assert self.signal_inbox_dir.parent.exists() or self.signal_inbox_dir.parent == Path("."), \
            f"signal_inbox_dir parent missing: {self.signal_inbox_dir}"
