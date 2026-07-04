""
from __future__ import annotations

import json
import logging
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional

from bot.config import ASSET_CLASS_FUT, ASSET_CLASS_US, Settings

log = logging.getLogger(__name__)

@dataclass(frozen=True)
class UniverseEntry:
    coin: str
    asset_class: str
    sec_type: str

_lock = threading.RLock()
_universe: dict[str, UniverseEntry] = {}

def _load_one(path: Path, asset_class: str, sec_type: str) -> dict[str, UniverseEntry]:
    if not path.exists():
        log.warning("universe file missing: %s — returning empty", path)
        return {}
    data = json.loads(path.read_text())
    out = {}
    for x in data.get("symbols", []):
        coin = x["sym"]
        out[coin] = UniverseEntry(coin=coin, asset_class=asset_class, sec_type=sec_type)
    log.info("loaded %d symbols from %s (%s/%s)", len(out), path.name, asset_class, sec_type)
    return out

def load_universe(settings: Settings) -> dict[str, UniverseEntry]:
    ""
    global _universe
    with _lock:
        us = _load_one(settings.universe_us_path, ASSET_CLASS_US, "STK")
        fut = _load_one(settings.universe_fut_path, ASSET_CLASS_FUT, "FUT")
        merged: dict[str, UniverseEntry] = {**us, **fut}
        if not merged:
            log.error("BOTH universe files empty/missing — bot CANNOT trade")
        _universe = merged
        return merged

def get_entry(coin: str) -> Optional[UniverseEntry]:
    with _lock:
        return _universe.get(coin)

def is_known(coin: str) -> bool:
    with _lock:
        return coin in _universe

def asset_class_of(coin: str, fallback: str = "us") -> str:
    e = get_entry(coin)
    return e.asset_class if e else fallback

def all_coins() -> list[str]:
    with _lock:
        return list(_universe.keys())

_TSMOM_CONTRACTS: dict[str, dict] = {
    "MES":    {"exch": "CME",   "ccy": "USD", "mult": 5.0},
    "MNQ":    {"exch": "CME",   "ccy": "USD", "mult": 2.0},
    "M2K":    {"exch": "CME",   "ccy": "USD", "mult": 5.0},
    "MYM":    {"exch": "CBOT",  "ccy": "USD", "mult": 0.5},
    "DAX":    {"exch": "EUREX", "ccy": "EUR", "mult": 1.0},
    "SMI":    {"exch": "EUREX", "ccy": "CHF", "mult": 1.0},
    "ESTX50": {"exch": "EUREX", "ccy": "EUR", "mult": 1.0},
    "CAC40":  {"exch": "MONEP", "ccy": "EUR", "mult": 1.0},
}

def register_tsmom_entries() -> None:
    ""
    with _lock:
        for ib_sym, meta in _TSMOM_CONTRACTS.items():
            if ib_sym not in _universe:
                _universe[ib_sym] = UniverseEntry(
                    coin=ib_sym,
                    asset_class=ASSET_CLASS_FUT,
                    sec_type="FUT",
                )
    log.info("registered %d TSMOM micro contracts in universe", len(_TSMOM_CONTRACTS))
