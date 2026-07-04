""
import json
import os
import sys
import time
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

import ib_async as iba

from bot.exchange_ib import _FUT_CONTRACTS, _make_contract, _resolve_route

def main():
    ib = iba.IB()
    ib.connect(os.getenv("IB_GATEWAY_HOST", "127.0.0.1"),
               int(os.getenv("IB_GATEWAY_PORT", "0")), clientId=93,
               timeout=30, readonly=True)
    iba.util.logToConsole(level=50)

    bad = []
    for canon, (want_sym, want_exch, want_ccy, want_mult) in sorted(_FUT_CONTRACTS.items()):
        contract, sec_type, exch, mult = _make_contract(canon)
        route = _resolve_route(canon)
        assert sec_type == "FUT" and route[1] == "FUT", canon
        try:
            ib.qualifyContracts(contract)
            det = ib.reqContractDetails(contract)
        except Exception as e:
            bad.append((canon, f"qualify/details raised: {e}"))
            continue
        if not getattr(contract, "conId", 0) or not det:
            bad.append((canon, "did not qualify (conId=0 or no details)"))
            continue
        d = det[0].contract
        got = (d.symbol, d.exchange or want_exch, d.currency, float(d.multiplier or 1))
        if d.symbol != want_sym or d.currency != want_ccy or float(d.multiplier or 1) != want_mult:
            bad.append((canon, f"spec mismatch: got {got} want {(want_sym, want_exch, want_ccy, want_mult)}"))
        else:
            print(f"OK {canon:16s} -> {d.symbol}@{want_exch} {d.currency} x{d.multiplier} conId={contract.conId}")
        time.sleep(0.15)

    ib.disconnect()
    if bad:
        print("\nFAILED entries:")
        for canon, why in bad:
            print(f"  {canon}: {why}")
        sys.exit(1)
    print(f"\nALL {len(_FUT_CONTRACTS)} entries verified against live gateway.")

if __name__ == "__main__":
    main()
