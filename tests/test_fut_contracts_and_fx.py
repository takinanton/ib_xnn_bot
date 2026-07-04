""
import json
import time
import types
from pathlib import Path

import pytest

from bot import exchange_ib
from bot.exchange_ib import IBClient, _FUT_CONTRACTS, _FX_FALLBACK, canon_coin

REPO = Path(__file__).resolve().parent.parent

def _fut_universe():
    p = REPO / "data" / "ib_fut_149.json"
    if not p.exists():
        pytest.skip("data/ib_fut_149.json not present")
    return {s["sym"]: s for s in json.loads(p.read_text())["symbols"] if isinstance(s, dict)}

def test_fut_contracts_multiplier_matches_universe_json():
    uni = _fut_universe()
    for canon, (_ib_sym, _exch, ccy, mult) in _FUT_CONTRACTS.items():
        assert canon in uni, f"{canon} mapped but absent from ib_fut_149.json"
        assert float(uni[canon]["multiplier"]) == mult, (
            f"{canon}: map multiplier {mult} != universe {uni[canon]['multiplier']} — "
            "sizing would disagree with the strategy's point-value assumption"
        )
        assert uni[canon]["currency"] == ccy, f"{canon}: ccy mismatch vs universe JSON"

def test_fut_contracts_ccy_has_fallback():

    for canon, (_ib_sym, _exch, ccy, _mult) in _FUT_CONTRACTS.items():
        assert ccy in _FX_FALLBACK, f"{canon}: ccy {ccy} missing from _FX_FALLBACK"

def test_fut_contracts_ib_syms_do_not_collide_with_identity_namespaces():

    identity = set(exchange_ib._FUT_EXCH) | set(exchange_ib._STOCKS)
    identity |= set(exchange_ib._CRYPTO_FUT_MAP.values())
    uni_p = REPO / "data" / "top_820_no_crypto.json"
    if uni_p.exists():
        identity |= {x["sym"] for x in json.loads(uni_p.read_text()).get("symbols", [])}
    for canon, (ib_sym, _e, _c, _m) in _FUT_CONTRACTS.items():
        assert ib_sym not in identity, (
            f"{canon}: ib_sym {ib_sym} collides with an identity-keyed namespace — "
            "reverse aliasing would be ambiguous; pick a different sleeve or drop"
        )
        assert len(ib_sym) >= 2, f"{canon}: 1-char ib_sym {ib_sym} is a stock-ticker hazard"

def test_fut_contracts_specs_unique():

    syms = [spec[0] for spec in _FUT_CONTRACTS.values()]
    assert len(syms) == len(set(syms)), "duplicate ib_sym in _FUT_CONTRACTS"
    pairs = [(s[0], s[1]) for s in _FUT_CONTRACTS.values()]
    assert len(pairs) == len(set(pairs)), "duplicate (ib_sym, exch) in _FUT_CONTRACTS"

def test_fx_fallback_values_above_spot_direction():

    assert _FX_FALLBACK["CHF"] >= 1.30
    assert _FX_FALLBACK["EUR"] >= 1.16
    assert _FX_FALLBACK["GBP"] >= 1.40
    assert _FX_FALLBACK["JPY"] >= 0.007

class _FakeTicker:
    def __init__(self, px):
        self._px = px

    def marketPrice(self):
        return self._px

class _FakeIB:
    ""

    def __init__(self, known, quotes):
        self.known = known
        self.quotes = quotes
        self.md_requests = []

    def qualifyContracts(self, c):
        if c.pair() in self.known:
            c.conId = 42
            return [c]
        return []

    def reqMktData(self, c, *a, **k):
        self.md_requests.append(c.pair())
        return _FakeTicker(self.quotes.get(c.pair(), float("nan")))

    def cancelMktData(self, c):
        pass

    def sleep(self, _s):
        pass

def _bare_client(fake_ib):
    cl = object.__new__(IBClient)
    cl.ib = fake_ib
    cl._fx_cache = {}
    cl._fx_qualified = {}
    cl._fx_fallback_warned = set()
    cl._ensure_connected = lambda: None
    return cl

def test_fx_direct_pair_qualifies_and_quotes():
    fake = _FakeIB(known={"EURUSD"}, quotes={"EURUSD": 1.1551})
    cl = _bare_client(fake)
    assert cl.fx_to_usd("EUR") == pytest.approx(1.1551)

    assert cl.fx_to_usd("EUR") == pytest.approx(1.1551)
    assert fake.md_requests == ["EURUSD"]

def test_fx_inverse_pair_returns_reciprocal():

    fake = _FakeIB(known={"USDJPY"}, quotes={"USDJPY": 153.8})
    cl = _bare_client(fake)
    assert cl.fx_to_usd("JPY") == pytest.approx(1.0 / 153.8)
    assert fake.md_requests == ["USDJPY"]

def test_fx_fallback_is_loud_once(monkeypatch):
    sent = []
    monkeypatch.setattr("bot.notifier.send",
                        lambda msg, level="info", **kw: sent.append((msg, level)))
    fake = _FakeIB(known=set(), quotes={})
    cl = _bare_client(fake)
    assert cl.fx_to_usd("CHF", ttl=0.0) == _FX_FALLBACK["CHF"]
    assert cl.fx_to_usd("CHF", ttl=0.0) == _FX_FALLBACK["CHF"]
    warns = [s for s in sent if "fx_to_usd(CHF)" in s[0]]
    assert len(warns) == 1 and warns[0][1] == "warning"

def test_fx_quote_nan_falls_back_loud(monkeypatch):

    sent = []
    monkeypatch.setattr("bot.notifier.send",
                        lambda msg, level="info", **kw: sent.append(msg))
    fake = _FakeIB(known={"EURUSD"}, quotes={})
    cl = _bare_client(fake)
    assert cl.fx_to_usd("EUR", ttl=0.0) == _FX_FALLBACK["EUR"]
    assert any("fx_to_usd(EUR)" in m for m in sent)

def test_canon_coin_translates_aliases_and_is_identity_elsewhere():
    assert canon_coin("TOPX") == "OSE_TOPIX"
    assert canon_coin("MNTPX") == "OSE_TOPIXM"
    for plain in ("MES", "NVDA", "GC", "DAX"):
        assert canon_coin(plain) == plain

def test_reverse_map_covers_every_fut_contract():

    for canon, (ib_sym, _e, _c, _m) in _FUT_CONTRACTS.items():
        assert canon_coin(ib_sym) == canon

def test_fill_event_routes_ib_symbol_to_canonical_state(tmp_path, monkeypatch):
    from bot import journal, state_manager, trader

    db = tmp_path / "trades.db"
    monkeypatch.setattr("bot.config.DB_PATH", db)
    monkeypatch.setenv("DRY_RUN", "1")
    journal.init_db(db)
    state_manager.init_state_table(db)
    state_manager.set_state("OSE_TOPIX", "1d", {
        "parent_oid": 7001, "sl_oid": 7002, "tp_oid": 7003,
        "full_size": 1.0, "entry_price": 0.0,
    })

    trade = types.SimpleNamespace(
        order=types.SimpleNamespace(orderId=7001),
        contract=types.SimpleNamespace(symbol="TOPX"),
        orderStatus=types.SimpleNamespace(status="Filled", filled=1.0, avgFillPrice=3940.0),
    )

    trader.on_fill_event(trade, ib_client=None, settings=None)

    st = state_manager.get_state("OSE_TOPIX", "1d")
    assert st is not None
    assert st.get("entry_price") == pytest.approx(3940.0)
    assert st.get("_pending_sl_verify") is True
