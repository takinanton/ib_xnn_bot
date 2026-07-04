""
import pytest

from bot import state_manager, trader

@pytest.fixture
def tmp_db(tmp_path, monkeypatch):
    db = tmp_path / "trades.db"
    monkeypatch.setattr("bot.config.DB_PATH", db)
    state_manager.init_state_table(db)
    return db

class FakeIB:
    ""

    _RAISE = object()

    def __init__(self, results):

        self._results = results
        self.calls = []

    def cancel_order(self, coin, oid):
        oid = int(oid)
        self.calls.append((coin, oid))
        r = self._results[oid]
        if r is FakeIB._RAISE:
            raise RuntimeError("transient IB cancel error")
        return r

def _seed(coin, oids):

    state_manager.set_state(coin, "1d", {"stale_sl_oids": list(oids), "tp1_hit": False})

def _stale_after(coin):
    return state_manager.get_state(coin, "1d").get("stale_sl_oids")

def test_present_and_cancellable_is_removed(tmp_db):
    ""
    _seed("AAA", [111])
    ib = FakeIB({111: {"status": "ok", "oid": 111}})
    trader.manage_open_positions(ib, None)
    assert _stale_after("AAA") == []
    assert ib.calls == [("AAA", 111)]

def test_not_found_is_dropped_not_retried(tmp_db):
    ""
    _seed("BBB", [222])
    ib = FakeIB({222: {"status": "error", "message": "oid 222 not found"}})
    trader.manage_open_positions(ib, None)
    assert _stale_after("BBB") == []

    ib2 = FakeIB({})
    trader.manage_open_positions(ib2, None)
    assert _stale_after("BBB") == []
    assert ib2.calls == []

def test_present_but_cancel_rejected_is_retained(tmp_db):
    ""
    _seed("CCC", [333])
    ib = FakeIB({333: {"status": "error", "message": "cancel rejected: order is being modified"}})
    trader.manage_open_positions(ib, None)
    assert _stale_after("CCC") == [333]

def test_cancel_exception_is_retained(tmp_db):
    ""
    _seed("DDD", [444])
    ib = FakeIB({444: FakeIB._RAISE})
    trader.manage_open_positions(ib, None)
    assert _stale_after("DDD") == [444]
