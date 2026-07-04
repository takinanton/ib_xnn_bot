""
import json
import os
import re
import sys
import time
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

import ib_async as iba

FX_EXCLUDED = {
    "CME_6E", "CME_6J", "CME_6B", "CME_6A", "CME_6C", "CME_6S", "CME_6N",
    "CME_6M", "CME_6L", "CME_6Z", "CME_MINI_M6E", "CME_MINI_E7", "CME_MINI_J7",
    "CME_MINI_M6A", "CME_MINI_M6B", "KRX_USD", "SGX_IU",
    "BMFBOVESPA_JAP", "BMFBOVESPA_CHL", "BMFBOVESPA_WDO", "BMFBOVESPA_DOL",
}

EXCH_CANDIDATES = {
    "CME": ["CME"], "CME_MINI": ["CME"],
    "CBOT": ["CBOT"], "CBOT_MINI": ["CBOT"],
    "NYMEX": ["NYMEX"], "NYMEX_MINI": ["NYMEX"],
    "COMEX": ["COMEX"], "COMEX_MINI": ["COMEX"],
    "ICEUS": ["NYBOT"],
    "ICEEUR": ["IPE", "ICEEU", "ICEEUSOFT"],
    "EUREX": ["EUREX"],
    "EURONEXT": ["MONEP", "FTA", "IDEM", "MATIF", "ENEXT.BE"],
    "OSE": ["OSE.JPN"],
    "HKEX": ["HKFE"],
    "KRX": ["KSE"],
    "SGX": ["SGX"],
    "CBOE": ["CFE"],
    "BMFBOVESPA": ["B3"],
}

SYM_ALIASES = {
    "TOPIX": ["TOPX"], "TOPIXM": ["MNTPX"],
    "NK225": ["N225"], "NK225M": ["N225M"], "NK225MC": ["N225MC", "MNTNK"],
    "JN400": ["JPNK400", "JN400"],
    "K2I": ["K200", "KOSPI200"], "MKI": ["MK200", "K200M"],
    "KQI": ["KSDQ150", "KQ150"], "XI3": ["KRX300"], "BM3": ["KTB3", "3KTB"],
    "QGI": ["KQGLOBAL"],
    "HHI": ["HHI.HK", "HHI"], "HTI": ["HTECH", "HTI"], "MCH": ["MCH.HK", "MCH"],
    "MCA": ["MCA", "A50"],
    "NK": ["SGXNK", "NK"], "CN": ["XINA50", "CN"], "FCH": ["FCH"],
    "TWN": ["TWN"], "SGP": ["SGP"],
    "BRN": ["COIL", "BRN"], "ULS": ["GOIL", "ULS"], "RC": ["RC", "D"],
    "C": ["C", "CC"], "Z": ["Z"], "Y2": ["Y2", "MID"], "R": ["R", "GLT"],
    "I": ["I", "EURIBOR"], "SO3": ["SO3", "SONIA"],
    "VX": ["VIX", "VX"],
    "MICR": ["MICR", "MIBMIC"], "MIN": ["MIN", "MINI"],
}

STOPWORDS = {"futures", "future", "index", "mini", "micro", "e-mini", "in",
             "usd", "the", "of", "fut", "stnd", "-"}

def _tokens(s):
    return {t for t in re.split(r"[^a-z0-9]+", (s or "").lower()) if t and t not in STOPWORDS}

def probe():
    uni = json.loads((REPO / "data" / "ib_fut_149.json").read_text())["symbols"]
    ib = iba.IB()
    host = os.getenv("IB_GATEWAY_HOST", "127.0.0.1")
    port = int(os.getenv("IB_GATEWAY_PORT", "0"))
    ib.connect(host, port, clientId=92, timeout=30, readonly=True)
    iba.util.logToConsole(level=50)

    results = {}
    for entry in uni:
        canon = entry["sym"]
        if entry.get("type") != "future":
            continue
        root, tv_exch = entry["root"], entry["exchange"]
        want_ccy, want_mult = entry["currency"], float(entry["multiplier"])
        desc = entry.get("description", "")
        if canon in FX_EXCLUDED:
            results[canon] = {"status": "excluded_fx"}
            continue

        exchs = EXCH_CANDIDATES.get(tv_exch, [tv_exch])
        sym_cands = list(dict.fromkeys(SYM_ALIASES.get(root, []) + [root]))
        found = None
        tried = []

        def try_pair(sym_c, exch_c, ccy_c):
            c = iba.ContFuture(sym_c, exch_c, currency=ccy_c)
            try:
                ib.qualifyContracts(c)
            except Exception:
                return None
            if not getattr(c, "conId", 0):
                return None
            try:
                det = ib.reqContractDetails(c)
            except Exception:
                det = []
            if not det:
                return None
            d = det[0]
            return {
                "ib_sym": c.symbol, "exch": exch_c,
                "ccy": d.contract.currency,
                "mult": float(d.contract.multiplier or 1),
                "con_id": int(c.conId),
                "trading_class": d.contract.tradingClass,
                "min_tick": float(d.minTick or 0),
                "long_name": d.longName,
            }

        for sym_c in sym_cands:
            for exch_c in exchs:
                for ccy_c in dict.fromkeys([want_ccy, "USD"]):
                    tried.append(f"{sym_c}@{exch_c}/{ccy_c}")
                    r = try_pair(sym_c, exch_c, ccy_c)
                    if r:
                        found = r
                        break
                if found:
                    break
            if found:
                break

        if not found:
            want_toks = _tokens(desc) | {root.lower()}
            cands = []
            for query in (root, " ".join(list(_tokens(desc))[:3]) or desc[:20]):
                try:
                    time.sleep(1.1)
                    matches = ib.reqMatchingSymbols(query) or []
                except Exception:
                    matches = []
                for m in matches:
                    cd = m.contract
                    if "FUT" not in (m.derivativeSecTypes or []) and cd.secType != "FUT":
                        continue
                    overlap = len(_tokens(getattr(cd, "description", "") or cd.symbol) & want_toks)
                    cands.append((overlap, cd.symbol, cd.currency))
                if cands:
                    break
            cands.sort(reverse=True)
            for _ov, sym_c, ccy_c in cands[:5]:
                for exch_c in exchs:
                    tried.append(f"match:{sym_c}@{exch_c}/{ccy_c}")
                    r = try_pair(sym_c, exch_c, ccy_c or want_ccy)
                    if r:
                        found = r
                        break
                if found:
                    break

        if not found:
            results[canon] = {"status": "not_found", "tried": tried}
        else:
            ok_mult = found["mult"] == want_mult
            ok_ccy = found["ccy"] == want_ccy
            found["status"] = ("verified" if (ok_mult and ok_ccy)
                               else "mult_mismatch" if not ok_mult
                               else "ccy_mismatch")
            found["want_mult"], found["want_ccy"] = want_mult, want_ccy
            results[canon] = found
        time.sleep(0.25)

    ib.disconnect()
    out = Path("/app/fut_probe_results.json")
    out.write_text(json.dumps(results, indent=1))
    n = {}
    for v in results.values():
        n[v["status"]] = n.get(v["status"], 0) + 1
    print(json.dumps({"summary": n, "out": str(out)}))

if __name__ == "__main__":
    probe()
