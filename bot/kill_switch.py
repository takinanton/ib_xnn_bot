""
from __future__ import annotations

import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from bot.config import REPO_ROOT, Settings
from bot.journal import get_state, set_state

log = logging.getLogger(__name__)

KILL_SENTINEL = REPO_ROOT / "data" / "KILL"
RECONCILER_HALT_SENTINEL = REPO_ROOT / "data" / "RECONCILER_HALT"

@dataclass
class KillResult:
    halt: bool
    reason: str
    current_equity: float = 0.0
    peak_equity: float = 0.0
    dd_pct: float = 0.0

def check(current_equity: float, settings: Settings) -> KillResult:
    ""
    if KILL_SENTINEL.exists():
        return KillResult(halt=True, reason=f"manual kill sentinel @ {KILL_SENTINEL}")

    if RECONCILER_HALT_SENTINEL.exists():
        return KillResult(halt=True, reason=f"reconciler halt sentinel @ {RECONCILER_HALT_SENTINEL}")

    peak_raw = get_state("equity_peak")
    peak = float(peak_raw) if peak_raw else current_equity
    if current_equity > peak:
        set_state("equity_peak", str(current_equity))
        peak = current_equity

    dd_pct = (peak - current_equity) / peak if peak > 0 else 0.0

    if settings.dd_halt_pct > 0 and dd_pct >= settings.dd_halt_pct:
        return KillResult(
            halt=True,
            reason=f"DD halt: equity {current_equity:.2f} from peak {peak:.2f} ({dd_pct:.2%} >= {settings.dd_halt_pct:.2%})",
            current_equity=current_equity, peak_equity=peak, dd_pct=dd_pct,
        )

    return KillResult(
        halt=False, reason="ok",
        current_equity=current_equity, peak_equity=peak, dd_pct=dd_pct,
    )

def trip_manual(reason: str = "") -> None:
    ""
    KILL_SENTINEL.parent.mkdir(parents=True, exist_ok=True)
    KILL_SENTINEL.write_text(f"tripped: {reason}\n")
    log.warning("manual kill switch tripped: %s", reason)

def trip_reconciler(reason: str = "") -> None:
    ""
    RECONCILER_HALT_SENTINEL.parent.mkdir(parents=True, exist_ok=True)
    RECONCILER_HALT_SENTINEL.write_text(f"tripped: {reason}\n")
    log.critical("reconciler halt sentinel tripped: %s", reason)

def is_halted() -> bool:
    return KILL_SENTINEL.exists() or RECONCILER_HALT_SENTINEL.exists()
