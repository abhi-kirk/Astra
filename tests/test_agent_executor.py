"""
Unit tests for src/agent_executor.py — the mirror → guardrails → review → place path.

The broker is a fake (no MCP/network); Supabase writers are monkeypatched. Verifies:
review precedes place, marketable-limit params are correct, agent_trades is logged with
the mirror link, and NOTHING is placed when disabled / paused / in drawdown / blocked / idempotent.
A latched halt is remeasured: still past the limit places nothing, a recovery clears it and trades.
"""

import pytest

from src import agent_executor as ex
from src import config, memory


class FakeBroker:
    def __init__(self, equity=1000.0, positions=None, quote=None,
                 equity_value=None, cash=None, realized=0.0):
        self.equity = equity
        self._positions = positions if positions is not None else {"positions": []}
        # Default equity_value = cost basis of any open positions (i.e. breakeven, P&L-neutral),
        # so position-bearing tests don't accidentally trip the P&L drawdown halt.
        if equity_value is None:
            equity_value = sum(
                float(p.get("quantity") or 0) * float(p.get("average_buy_price") or p.get("average_cost") or 0)
                for p in (self._positions.get("positions") or [])
            )
        self._equity_value = equity_value
        self._cash = cash if cash is not None else equity
        self._realized = realized
        self._quote = quote or {"ask_price": 100.0, "bid_price": 99.0, "last_trade_price": 99.5}
        self.reviews: list[dict] = []
        self.places: list[dict] = []
        self.portfolio_reads = 0

    def get_portfolio(self):
        self.portfolio_reads += 1
        return {"total_value": self.equity, "equity_value": self._equity_value,
                "buying_power": self._cash, "cash": self._cash}

    def get_positions(self):
        return self._positions

    def get_realized_pnl(self):
        return {"total_returns": str(self._realized)}

    def get_quote(self, symbol):
        return self._quote

    def review_order(self, **p):
        # Schema-accurate: review_equity_order has no ref_id param and rejects unknown props.
        if "ref_id" in p:
            from src.agent_broker import BrokerError
            raise BrokerError("review_equity_order rejects unexpected property 'ref_id'")
        self.reviews.append(p)
        return {}

    def place_order(self, **p):
        # place_equity_order is the only call that carries the ref_id idempotency key.
        assert "ref_id" in p, "place_order must receive a ref_id idempotency key"
        self.places.append(p)
        return {"id": "ord-1", "state": "confirmed"}


@pytest.fixture
def wired(monkeypatch, convictions):
    """Monkeypatch every Supabase writer/reader the executor touches. Returns (state, logs)."""
    logs: list[dict] = []
    control = {"paused": False, "halted": False, "halt_reason": None}
    state = {
        "control": control,
        "opened": [{"id": 11, "ticker": "RKLB", "action": "buy", "suggested_position_pct": 0.06}],
        "closed": [],
        "trims": [],
        "today": [],
        "last_buy": None,
        "prev_snapshot": None,
        "features": [],
        "rotation_intent": None,
        "rotation_recent": [],
        "rotation_saved": [],
        "rotation_updates": [],
    }
    monkeypatch.setattr(memory, "get_agent_control", lambda: state["control"])
    monkeypatch.setattr(memory, "get_paper_trades_opened_on", lambda d: state["opened"])
    monkeypatch.setattr(memory, "get_paper_trades_closed_on", lambda d: state["closed"])
    monkeypatch.setattr(memory, "get_paper_trims_on", lambda d: state["trims"])
    monkeypatch.setattr(memory, "get_agent_trades_today", lambda d: state["today"])
    monkeypatch.setattr(memory, "get_last_agent_buy", lambda t: state["last_buy"])
    monkeypatch.setattr(memory, "get_latest_agent_snapshot", lambda: state["prev_snapshot"])
    monkeypatch.setattr(memory, "get_decision_features_on", lambda d: state["features"])
    monkeypatch.setattr(memory, "get_pending_rotation_intent", lambda book="autotrader": state["rotation_intent"])
    monkeypatch.setattr(memory, "get_recent_rotation_intents", lambda limit=40: state["rotation_recent"])

    def _save_intent(row):
        state["rotation_saved"].append(row)
        return len(state["rotation_saved"])

    def _update_intent(intent_id, status, **extra):
        state["rotation_updates"].append({"id": intent_id, "status": status, **extra})

    monkeypatch.setattr(memory, "save_rotation_intent", _save_intent)
    monkeypatch.setattr(memory, "update_rotation_intent", _update_intent)
    monkeypatch.setattr(ex, "_rotation_weight", lambda: 1.0)
    monkeypatch.setattr(memory, "save_agent_account_snapshot", lambda s: None)

    def _halt(h, r=None):
        control["halted"] = h
        control["halt_reason"] = r
    monkeypatch.setattr(memory, "set_agent_halted", _halt)

    def _log(**kw):
        logs.append(kw)
        return len(logs)
    monkeypatch.setattr(memory, "log_agent_trade", _log)

    monkeypatch.setattr(ex, "load_convictions", lambda: convictions)
    monkeypatch.setattr(ex, "_finalize", lambda *a, **k: None)  # no Telegram/DB side effects in tests
    return state, logs


# ---------------------------------------------------------------------------
# Dry-run vs live placement
# ---------------------------------------------------------------------------

def test_dry_run_reviews_but_never_places(wired, monkeypatch):
    monkeypatch.setattr(config.agent, "trading_enabled", False)
    _, logs = wired
    fb = FakeBroker()
    summary = ex.run(broker=fb, run_date="2026-07-06T13:00:00")
    assert summary["dry_run"] is True
    assert len(fb.reviews) == 1 and len(fb.places) == 0
    assert logs[-1]["status"] == "dry_run"


def test_live_places_marketable_limit(wired, monkeypatch):
    monkeypatch.setattr(config.agent, "trading_enabled", True)
    _, logs = wired
    fb = FakeBroker()  # equity/buying_power = $1000
    summary = ex.run(broker=fb, run_date="2026-07-06T13:00:00", dry_run=False)
    assert len(fb.reviews) == 1 and len(fb.places) == 1
    p = fb.places[0]
    assert p["symbol"] == "RKLB" and p["side"] == "buy" and p["type"] == "market"
    # Sole buy takes the whole run budget: min(cash − 15% reserve, 40% of cash) = min(850, 400).
    assert p["dollar_amount"] == "400.00"
    assert "quantity" not in p and "ref_id" in p
    logged = logs[-1]
    assert logged["status"] == "submitted"
    assert logged["order_id"] == "ord-1"
    assert logged["mirrors_paper_trade_id"] == 11
    assert summary["placed"][0]["ticker"] == "RKLB"


def test_place_failure_logs_failed_and_continues(wired, monkeypatch):
    """A broker error on one order must be logged as `failed` and NOT abort the run —
    the next mirror is still attempted. (Regression: a place error used to crash the run.)"""
    from src.agent_broker import BrokerError
    monkeypatch.setattr(config.agent, "trading_enabled", True)
    state, logs = wired
    state["opened"] = [
        {"id": 12, "ticker": "RKLB", "action": "buy"},
        {"id": 14, "ticker": "NVDA", "action": "buy"},
    ]

    class OneFailBroker(FakeBroker):
        def place_order(self, **p):
            if p["symbol"] == "RKLB":
                raise BrokerError("API error 400: investor profile required before second trade")
            return super().place_order(**p)

    fb = OneFailBroker()
    summary = ex.run(broker=fb, run_date="2026-07-06T13:00:00", dry_run=False)
    assert summary["failed"] == ["buy:RKLB"]                 # RKLB logged failed, didn't crash
    assert [pl["ticker"] for pl in summary["placed"]] == ["NVDA"]  # run continued to NVDA
    assert any(row["status"] == "failed" and "place_error" in row["rule_checks"] for row in logs)


def test_live_sell_mirror_exits_full_position(wired, monkeypatch):
    monkeypatch.setattr(config.agent, "trading_enabled", True)
    state, _ = wired
    state["opened"] = []
    state["closed"] = [{"id": 22, "ticker": "RKLB", "close_reason": "profit_take"}]
    state["last_buy"] = {"run_date": "2026-01-01T00:00:00"}  # long ago → min-hold ok
    fb = FakeBroker(positions={"positions": [{"symbol": "RKLB", "quantity": 5, "average_cost": 90}]})
    ex.run(broker=fb, run_date="2026-07-06T13:00:00", dry_run=False)
    assert len(fb.places) == 1
    p = fb.places[0]
    assert p["side"] == "sell" and p["type"] == "market" and float(p["quantity"]) == 5.0
    assert "dollar_amount" not in p


def test_live_trim_mirror_sells_fraction_of_holding(wired, monkeypatch):
    """A parabolic trim mirrors the ACTION: sell trim_fraction of the agentic holding, keep the runner."""
    monkeypatch.setattr(config.agent, "trading_enabled", True)
    state, _ = wired
    state["opened"] = []
    state["trims"] = [{"ticker": "RKLB", "fraction": 0.3333, "close_price": 120.0}]
    state["last_buy"] = {"run_date": "2026-01-01T00:00:00"}  # long ago → min-hold ok
    fb = FakeBroker(positions={"positions": [{"symbol": "RKLB", "quantity": 6, "average_cost": 90}]})
    ex.run(broker=fb, run_date="2026-07-06T13:00:00", dry_run=False)
    assert len(fb.places) == 1
    p = fb.places[0]
    assert p["side"] == "sell" and p["type"] == "market"
    assert float(p["quantity"]) == pytest.approx(6 * 0.3333, rel=1e-6)  # partial, not the full 6
    assert "dollar_amount" not in p


def test_trim_mirror_skipped_when_position_not_held(wired, monkeypatch):
    monkeypatch.setattr(config.agent, "trading_enabled", True)
    state, _ = wired
    state["opened"] = []
    state["trims"] = [{"ticker": "RKLB", "fraction": 0.3333, "close_price": 120.0}]
    fb = FakeBroker()  # no positions → nothing to trim
    summary = ex.run(broker=fb, run_date="2026-07-06T13:00:00", dry_run=False)
    assert len(fb.places) == 0
    assert "sell:RKLB:not_held" in summary["skipped"]


def _losing_book():
    """$1000 cost basis, now worth $800 → unrealized −$200 = −20% of contributed capital."""
    positions = {"positions": [{"symbol": "AMZN", "quantity": "10", "average_buy_price": "100"}]}
    return FakeBroker(equity=800.0, equity_value=800.0, cash=0.0, positions=positions)


# ---------------------------------------------------------------------------
# Pause / halt / drawdown. Pause skips the broker. A halt is remeasured every run.
# ---------------------------------------------------------------------------

def test_paused_skips_everything(wired, monkeypatch):
    monkeypatch.setattr(config.agent, "trading_enabled", True)
    state, _ = wired
    state["control"]["paused"] = True
    state["control"]["halted"] = True  # pause wins, and stays paused through a halt
    fb = FakeBroker()
    summary = ex.run(broker=fb, run_date="2026-07-06T13:00:00", dry_run=False)
    assert summary["skipped"] == ["paused"]
    assert fb.portfolio_reads == 0 and fb.places == []
    assert state["control"]["halted"] is True


def test_drawdown_breach_halts_before_orders(wired, monkeypatch):
    monkeypatch.setattr(config.agent, "trading_enabled", True)
    monkeypatch.setattr(config.agent, "drawdown_halt_pct", -15.0)
    state, _ = wired
    fb = _losing_book()
    summary = ex.run(broker=fb, run_date="2026-07-06T13:00:00", dry_run=False)
    assert summary["halted"] is True
    assert summary["halt_new"] is True
    assert fb.places == []
    assert fb.portfolio_reads == 1
    assert state["control"]["halted"] is True


def test_ongoing_halt_remeasures_and_stays_dark(wired, monkeypatch):
    """A latched halt still reads the account. Still past the limit: no orders, no second alert."""
    monkeypatch.setattr(config.agent, "trading_enabled", True)
    monkeypatch.setattr(config.agent, "drawdown_halt_pct", -15.0)
    state, _ = wired
    state["control"]["halted"] = True
    fb = _losing_book()
    summary = ex.run(broker=fb, run_date="2026-07-06T13:00:00", dry_run=False)
    assert summary["halted"] is True
    assert summary["halt_new"] is False
    assert fb.places == []
    assert fb.portfolio_reads == 1
    assert state["control"]["halted"] is True


def test_recovered_halt_clears_and_trades(wired, monkeypatch):
    """Back inside the limit: clear the flag and mirror today's paper book. Missed sessions stay missed."""
    monkeypatch.setattr(config.agent, "trading_enabled", True)
    monkeypatch.setattr(config.agent, "drawdown_halt_pct", -15.0)
    state, _ = wired
    state["control"]["halted"] = True
    state["control"]["halt_reason"] = "old breach"
    fb = FakeBroker()  # flat cash, drawdown 0%
    summary = ex.run(broker=fb, run_date="2026-07-06T13:00:00", dry_run=False)
    assert summary["halted"] is False
    assert summary["halt_cleared"] is True
    assert state["control"]["halted"] is False
    assert state["control"]["halt_reason"] is None
    assert [p["symbol"] for p in fb.places] == ["RKLB"]


def test_unmeasurable_drawdown_keeps_an_existing_halt(wired, monkeypatch):
    monkeypatch.setattr(config.agent, "trading_enabled", True)
    state, _ = wired
    state["control"]["halted"] = True
    fb = FakeBroker(equity=0.0, equity_value=0.0, cash=0.0, realized=0.0)
    summary = ex.run(broker=fb, run_date="2026-07-06T13:00:00", dry_run=False)
    assert summary["halted"] is True
    assert summary["halt_new"] is False
    assert fb.places == []
    assert state["control"]["halted"] is True


def test_deposit_does_not_false_trigger_halt(wired, monkeypatch):
    """A cash deposit inflates equity but not P&L — the halt must NOT fire (the whole point
    of the P&L-based metric). Positions are flat (+0), plus $5000 of idle deposited cash."""
    monkeypatch.setattr(config.agent, "trading_enabled", True)
    monkeypatch.setattr(config.agent, "drawdown_halt_pct", -15.0)
    state, _ = wired
    positions = {"positions": [{"symbol": "AMZN", "quantity": "10", "average_buy_price": "100"}]}
    # equity_value == cost basis ($1000, flat), + $5000 deposited cash sitting idle.
    fb = FakeBroker(equity=6000.0, equity_value=1000.0, cash=5000.0, positions=positions)
    summary = ex.run(broker=fb, run_date="2026-07-06T13:00:00", dry_run=False)
    assert summary["halted"] is False
    assert state["control"]["halted"] is False


def test_realized_loss_counts_after_positions_closed(wired, monkeypatch):
    """Realized losses still halt when flat: capital_base = total_equity − net_pnl
    reconstructs the contributed $1000 from $800 cash + $200 realized loss (no stored baseline)."""
    monkeypatch.setattr(config.agent, "trading_enabled", True)
    monkeypatch.setattr(config.agent, "drawdown_halt_pct", -15.0)
    state, _ = wired
    # Now flat (no positions), but −$200 realized on prior closes → −20% of contributed capital.
    fb = FakeBroker(equity=800.0, equity_value=0.0, cash=800.0, realized=-200.0)
    summary = ex.run(broker=fb, run_date="2026-07-06T13:00:00", dry_run=False)
    assert summary["halted"] is True
    assert state["control"]["halted"] is True


# ---------------------------------------------------------------------------
# Guardrail block + idempotency
# ---------------------------------------------------------------------------

def test_guardrail_block_logs_but_does_not_place(wired, monkeypatch):
    monkeypatch.setattr(config.agent, "trading_enabled", True)
    state, logs = wired
    state["opened"] = [{"id": 1, "ticker": "TSLA", "action": "buy", "suggested_position_pct": 0.04}]
    fb = FakeBroker()
    summary = ex.run(broker=fb, run_date="2026-07-06T13:00:00", dry_run=False)
    assert fb.places == []
    assert summary["blocked"] == ["buy:TSLA"]
    assert logs[-1]["status"] == "blocked"
    assert "HARD EXCLUSION" in logs[-1]["rule_checks"]["block_reason"]


def test_idempotent_skip_when_already_placed(wired, monkeypatch):
    monkeypatch.setattr(config.agent, "trading_enabled", True)
    state, _ = wired
    state["today"] = [{"ticker": "RKLB", "side": "buy", "status": "submitted"}]
    fb = FakeBroker()
    summary = ex.run(broker=fb, run_date="2026-07-06T13:00:00", dry_run=False)
    assert fb.places == []
    assert "buy:RKLB" in summary["skipped"]


# ---------------------------------------------------------------------------
# Account-read failure (expired token) must be a LOUD abort, not a silent no-op
# ---------------------------------------------------------------------------

def test_account_read_failure_aborts_loudly(wired, monkeypatch):
    """An unreadable agentic account (e.g. expired OAuth token) must set `aborted`, run
    `_finalize` (Telegram alert + failed service health), and never look like success."""
    monkeypatch.setattr(config.agent, "trading_enabled", True)
    finalized: list[dict] = []
    monkeypatch.setattr(ex, "_finalize", lambda summary, *a, **k: finalized.append(summary))

    from src.agent_broker import BrokerError

    class DeadBroker(FakeBroker):
        def get_portfolio(self):
            raise BrokerError("OAuth flow error — token expired")

    summary = ex.run(broker=DeadBroker(), run_date="2026-07-06T13:00:00", dry_run=False)
    assert summary["aborted"] == "account_read_failed"
    assert finalized and finalized[0] is summary  # alert path was exercised


def test_notify_agent_alerts_on_abort(monkeypatch):
    from src import notify
    sent: list[str] = []
    monkeypatch.setattr(notify, "send", lambda text: sent.append(text) or True)
    assert notify.notify_agent({"aborted": "account_read_failed"}) is True
    assert len(sent) == 1 and "bootstrap" in sent[0].lower()


def test_notify_agent_rich_activity(monkeypatch):
    """A live run alert carries per-order size + fill, block reasons, surfaced skips,
    and the sleeve footer (equity / P&L / cash / deploy)."""
    from src import notify
    sent: list[str] = []
    monkeypatch.setattr(notify, "send", lambda text: sent.append(text) or True)
    ok = notify.notify_agent({
        "dry_run": False,
        "placed": [
            {"ticker": "NVDA", "side": "buy", "dollars": 63.0, "shares": None, "status": "filled"},
            {"ticker": "RKLB", "side": "sell", "dollars": None, "shares": 12, "status": "submitted"},
        ],
        "blocked": ["buy:AMD"],
        "block_reasons": {"buy:AMD": "position cap reached"},
        "skipped": ["buy:GOOGL:unfunded", "buy:MSFT"],  # unfunded surfaced, idempotent hidden
        "account": {"equity": 1014.0, "net_pnl_pct": 1.4, "drawdown_pct": 0.0,
                    "cash_pct": 12.0, "budget": 70.0},
    })
    assert ok is True
    msg = sent[0]
    assert "NVDA" in msg and "63" in msg and "filled" in msg   # size + fill
    assert "RKLB" in msg and "12 sh" in msg                    # sell shares
    assert "AMD" in msg and "position cap reached" in msg      # block reason
    assert "GOOGL" in msg and "budget" in msg                  # surfaced skip
    assert "MSFT" not in msg                                   # idempotent skip hidden
    assert "1,014" in msg and "P&L" in msg and "deployed" in msg  # sleeve footer


def test_notify_agent_halt_carries_sleeve(monkeypatch):
    from src import notify
    sent: list[str] = []
    monkeypatch.setattr(notify, "send", lambda text: sent.append(text) or True)
    assert notify.notify_agent({
        "halted": True, "halt_new": True, "placed": [],
        "account": {"equity": 800.0, "net_pnl_pct": -20.0, "drawdown_pct": -20.0, "cash_pct": 90.0},
    }) is True
    assert "HALTED" in sent[0] and "20" in sent[0]
    assert "resumes" in sent[0]


def test_notify_agent_stays_quiet_while_halt_continues(monkeypatch):
    from src import notify
    sent: list[str] = []
    monkeypatch.setattr(notify, "send", lambda text: sent.append(text) or True)
    assert notify.notify_agent({"halted": True, "halt_new": False, "placed": []}) is False
    assert sent == []


def test_notify_agent_reports_halt_clearing(monkeypatch):
    from src import notify
    sent: list[str] = []
    monkeypatch.setattr(notify, "send", lambda text: sent.append(text) or True)
    assert notify.notify_agent({
        "halt_cleared": True, "placed": [],
        "account": {"equity": 5250.0, "net_pnl_pct": -7.9, "drawdown_pct": -7.9, "cash_pct": 16.0},
    }) is True
    assert "resumed" in sent[0] and "equity" in sent[0]


# ---------------------------------------------------------------------------
# Mirror-source filters: close_reason + exploration
# ---------------------------------------------------------------------------

def test_blocked_close_is_not_mirrored_as_sell(wired, monkeypatch):
    """A `blocked` paper-close comes from a buy-side rule on the MAIN portfolio
    (averaging-down cap, theme/position limit) — it must never sell the agentic position."""
    monkeypatch.setattr(config.agent, "trading_enabled", True)
    state, logs = wired
    state["opened"] = []
    state["closed"] = [{"id": 22, "ticker": "RKLB", "close_reason": "blocked"}]
    fb = FakeBroker(positions={"positions": [{"symbol": "RKLB", "quantity": 5, "average_cost": 90}]})
    summary = ex.run(broker=fb, run_date="2026-07-06T13:00:00", dry_run=False)
    assert fb.reviews == [] and fb.places == []
    assert summary["placed"] == [] and logs == []


def test_signal_inactive_close_is_mirrored_as_sell(wired, monkeypatch):
    monkeypatch.setattr(config.agent, "trading_enabled", True)
    state, _ = wired
    state["opened"] = []
    state["closed"] = [{"id": 22, "ticker": "RKLB", "close_reason": "signal_inactive"}]
    state["last_buy"] = {"run_date": "2026-01-01T00:00:00"}
    fb = FakeBroker(positions={"positions": [{"symbol": "RKLB", "quantity": 5, "average_cost": 90}]})
    ex.run(broker=fb, run_date="2026-07-06T13:00:00", dry_run=False)
    assert len(fb.places) == 1 and fb.places[0]["side"] == "sell"


def test_exploration_paper_buy_reaches_real_money(wired, monkeypatch):
    """The Autotrader mirrors the brain 1:1 — an exploration paper buy reaches real money
    even for a name outside any conviction allowlist (PL). The brain, not the executor,
    decides what to trade."""
    monkeypatch.setattr(config.agent, "trading_enabled", True)
    state, logs = wired
    state["opened"] = [{
        "id": 33, "ticker": "PL", "action": "buy",
        "signal_data": {"action": "buy", "source": "exploration"},
    }]
    fb = FakeBroker()
    summary = ex.run(broker=fb, run_date="2026-07-06T13:00:00", dry_run=False)
    assert len(fb.places) == 1 and fb.places[0]["symbol"] == "PL"
    assert summary["placed"][0]["ticker"] == "PL"
    assert logs[-1]["mirrors_paper_trade_id"] == 33


# ---------------------------------------------------------------------------
# Sleeve sizing + pacing (Option 1 + reserve floor)
# ---------------------------------------------------------------------------

class TestSleeveBudget:
    def test_per_run_cap_binds(self, monkeypatch):
        monkeypatch.setattr(config.agent, "reserve_floor_pct", 0.30)
        monkeypatch.setattr(config.agent, "max_deploy_per_run_pct", 0.25)
        # min(1000 − 300 reserve, 250 per-run) = 250.
        assert ex._sleeve_budget(1000.0, 1000.0) == 250.0

    def test_reserve_floor_binds(self, monkeypatch):
        monkeypatch.setattr(config.agent, "reserve_floor_pct", 0.30)
        monkeypatch.setattr(config.agent, "max_deploy_per_run_pct", 0.25)
        # Cash $350 on a $1000 sleeve: floor allows only $50, below the $87.50 per-run cap.
        assert ex._sleeve_budget(350.0, 1000.0) == 50.0

    def test_below_floor_deploys_nothing(self, monkeypatch):
        monkeypatch.setattr(config.agent, "reserve_floor_pct", 0.30)
        assert ex._sleeve_budget(200.0, 1000.0) == 0.0

    def test_zero_inputs_safe(self):
        assert ex._sleeve_budget(0.0, 1000.0) == 0.0
        assert ex._sleeve_budget(None, None) == 0.0


class TestAllocateBuys:
    """Whole-lot allocation (docs/capital_rotation.md §11): the budget buys entire positions of
    at least `min_position_usd`, repairs sub-minimum holdings first, and defers the rest."""

    @pytest.fixture(autouse=True)
    def _min_lot(self, monkeypatch):
        monkeypatch.setattr(config.agent, "min_position_usd", 50.0)

    def test_surplus_splits_by_weight_above_the_minimum(self):
        buys = [{"ticker": "NVDA", "weight": 0.08}, {"ticker": "PL", "weight": 0.04}]
        ex._allocate_buys(buys, budget=300.0, slots=6)
        by = {b["ticker"]: b["dollars"] for b in buys}
        # Each gets the $50 floor; the $200 surplus splits 2:1 → 183.33 / 116.67.
        assert by["NVDA"] == 183.33 and by["PL"] == 116.67
        assert by["NVDA"] > by["PL"]  # conviction ordering preserved

    def test_slots_defer_lowest_conviction(self):
        buys = [{"ticker": "NVDA", "weight": 0.08}, {"ticker": "PL", "weight": 0.04}]
        ex._allocate_buys(buys, budget=300.0, slots=1)
        by = {b["ticker"]: b["dollars"] for b in buys}
        assert by["NVDA"] == 300.0 and by["PL"] == 0.0

    def test_equal_split_when_weights_absent(self):
        buys = [{"ticker": "A"}, {"ticker": "B"}]
        ex._allocate_buys(buys, budget=200.0, slots=6)
        assert all(b["dollars"] == 100.0 for b in buys)

    def test_zero_budget_funds_nothing(self):
        buys = [{"ticker": "A", "weight": 0.05}]
        ex._allocate_buys(buys, budget=0.0, slots=6)
        assert buys[0]["dollars"] == 0.0

    # ── whole lots, never dust ────────────────────────────────────────────────
    def test_budget_funds_whole_lots_not_fragments(self):
        """The regression this whole change exists for: an $84 budget across 6 names used to
        become six ~$14 lots. It must now fund one real position and defer the rest."""
        buys = [{"ticker": t, "weight": w} for t, w in
                [("A", 0.08), ("B", 0.04), ("C", 0.04), ("D", 0.015), ("E", 0.015), ("F", 0.015)]]
        ex._allocate_buys(buys, budget=84.32, slots=6)
        funded = [b for b in buys if b["dollars"] > 0]
        assert len(funded) == 1 and funded[0]["ticker"] == "A"
        assert funded[0]["dollars"] == 84.32

    def test_never_emits_a_sub_minimum_lot(self):
        buys = [{"ticker": t, "weight": 0.05} for t in "ABCDEF"]
        ex._allocate_buys(buys, budget=175.0, slots=6)
        assert all(b["dollars"] == 0.0 or b["dollars"] >= 50.0 for b in buys)
        assert sum(1 for b in buys if b["dollars"] > 0) == 3  # floor(175/50)

    def test_budget_below_one_lot_funds_nothing(self):
        buys = [{"ticker": "A", "weight": 0.05}]
        ex._allocate_buys(buys, budget=49.99, slots=6)
        assert buys[0]["dollars"] == 0.0

    # ── top-up repair pass ────────────────────────────────────────────────────
    def test_subminimum_holding_is_topped_up_to_the_floor(self):
        buys = [{"ticker": "HSAI", "weight": 0.015}]
        positions = {"HSAI": {"shares": 0.398, "avg_cost": 15.5}}  # ≈ $6.17
        ex._allocate_buys(buys, budget=300.0, slots=6, positions=positions)
        assert buys[0]["dollars"] == pytest.approx(43.83, abs=0.01)  # exactly the shortfall
        assert buys[0]["topup"] == pytest.approx(43.83, abs=0.01)

    def test_topups_precede_new_entries(self):
        """Repair the book before widening it — even when the new name has higher conviction."""
        buys = [{"ticker": "NEW", "weight": 0.09}, {"ticker": "TER", "weight": 0.015}]
        positions = {"TER": {"shares": 0.0507, "avg_cost": 316.51}}  # ≈ $16.04
        ex._allocate_buys(buys, budget=60.0, slots=1, positions=positions)
        by = {b["ticker"]: b["dollars"] for b in buys}
        assert by["TER"] == pytest.approx(33.96, abs=0.01)
        assert by["NEW"] == 0.0  # single slot consumed by the repair

    def test_healthy_holding_is_not_treated_as_a_topup(self):
        buys = [{"ticker": "NVDA", "weight": 0.08}]
        positions = {"NVDA": {"shares": 0.909, "avg_cost": 206.98}}  # ≈ $188, well above floor
        ex._allocate_buys(buys, budget=200.0, slots=6, positions=positions)
        assert "topup" not in buys[0]
        assert buys[0]["dollars"] == 200.0  # normal add-lot, full budget

    def test_topup_skipped_when_budget_cannot_cover_it(self):
        buys = [{"ticker": "CRDO", "weight": 0.02}]
        positions = {"CRDO": {"shares": 0.0153, "avg_cost": 211.76}}  # ≈ $3.23, needs ~$46.77
        ex._allocate_buys(buys, budget=20.0, slots=6, positions=positions)
        assert buys[0]["dollars"] == 0.0  # a partial top-up would just make more dust

    def test_repair_then_deploy_remaining_on_new_lots(self):
        buys = [{"ticker": "TER", "weight": 0.015}, {"ticker": "NEW", "weight": 0.09}]
        positions = {"TER": {"shares": 0.0507, "avg_cost": 316.51}}  # needs ≈ $33.96
        ex._allocate_buys(buys, budget=150.0, slots=6, positions=positions)
        by = {b["ticker"]: b["dollars"] for b in buys}
        assert by["TER"] == pytest.approx(33.96, abs=0.01)
        assert by["NEW"] == pytest.approx(116.04, abs=0.01)  # the whole remainder, ≥ $50

    def test_unheld_ticker_is_never_a_topup(self):
        """A name the sleeve doesn't hold is a new entry, not a repair — even though its
        position value reads as $0."""
        buys = [{"ticker": "IRDM", "weight": 0.04}]
        ex._allocate_buys(buys, budget=120.0, slots=6, positions={"NVDA": {"shares": 1, "avg_cost": 200}})
        assert "topup" not in buys[0]
        assert buys[0]["dollars"] == 120.0


def test_higher_conviction_buy_gets_more_dollars(wired, monkeypatch):
    """End-to-end: two same-day buys split the paced budget by conviction weight."""
    monkeypatch.setattr(config.agent, "trading_enabled", True)
    state, _ = wired
    state["opened"] = [
        {"id": 41, "ticker": "NVDA", "action": "buy", "suggested_position_pct": 0.08},
        {"id": 42, "ticker": "PL", "action": "buy", "suggested_position_pct": 0.04},
    ]
    # $2000 cash → run budget $800. Each name gets the $200 floor; the $400 surplus
    # splits 2:1 by conviction weight.
    fb = FakeBroker(equity=2000.0)
    ex.run(broker=fb, run_date="2026-07-06T13:00:00", dry_run=False)
    dollars = {p["symbol"]: float(p["dollar_amount"]) for p in fb.places}
    assert dollars["NVDA"] > dollars["PL"]
    assert dollars["NVDA"] == pytest.approx(466.67, abs=0.01)
    assert dollars["PL"] == pytest.approx(333.33, abs=0.01)


# ---------------------------------------------------------------------------
# Daily cap counts only placed orders
# ---------------------------------------------------------------------------

def test_blocked_and_dry_run_rows_do_not_consume_daily_cap(wired, monkeypatch):
    """Morning dry-run rehearsals and blocked attempts logged in agent_trades must not
    starve the live run out of its trades/day budget."""
    monkeypatch.setattr(config.agent, "trading_enabled", True)
    monkeypatch.setattr(config.agent, "max_trades_per_day", 3)
    state, _ = wired
    state["today"] = [
        {"ticker": "RKLB", "side": "buy", "status": "dry_run"},
        {"ticker": "NVDA", "side": "buy", "status": "blocked"},
        {"ticker": "ASTS", "side": "buy", "status": "blocked"},
    ]
    fb = FakeBroker()
    summary = ex.run(broker=fb, run_date="2026-07-06T13:00:00", dry_run=False)
    assert len(fb.places) == 1
    assert summary["placed"][0]["ticker"] == "RKLB"


def test_placed_rows_still_consume_daily_cap(wired, monkeypatch):
    """Placed orders consume the daily trade budget, so the sleeve funds no further buys —
    RKLB gets no run allocation and is skipped (unfunded), never sent to the broker."""
    monkeypatch.setattr(config.agent, "trading_enabled", True)
    monkeypatch.setattr(config.agent, "max_trades_per_day", 3)
    state, _ = wired
    state["today"] = [
        {"ticker": "NVDA", "side": "buy", "status": "submitted"},
        {"ticker": "ASTS", "side": "buy", "status": "filled"},
        {"ticker": "GOOGL", "side": "buy", "status": "pending"},
    ]
    fb = FakeBroker()
    summary = ex.run(broker=fb, run_date="2026-07-06T13:00:00", dry_run=False)
    assert fb.places == []
    assert summary["skipped"] == ["buy:RKLB:unfunded"]


# ---------------------------------------------------------------------------
# A run where nothing got placed must never read as success
# ---------------------------------------------------------------------------

def test_all_placements_failed_is_visible(wired, monkeypatch):
    """Every place_order rejected → `failed` populated and `placed` empty. Previously this
    combination sent no Telegram alert and exited 0, so a fully-failed run looked green."""
    monkeypatch.setattr(config.agent, "trading_enabled", True)
    from src.agent_broker import BrokerError

    class AllFailBroker(FakeBroker):
        def place_order(self, **p):
            raise BrokerError("API error 500: order service unavailable")

    summary = ex.run(broker=AllFailBroker(), run_date="2026-07-06T13:00:00", dry_run=False)
    assert summary["failed"] and not summary["placed"]


def test_notify_agent_reports_failed_placements(monkeypatch):
    from src import notify
    sent: list[str] = []
    monkeypatch.setattr(notify, "send", lambda text: sent.append(text) or True)
    ok = notify.notify_agent({"dry_run": False, "placed": [], "blocked": [],
                              "failed": ["buy:NVDA", "sell:RKLB"]})
    assert ok is True
    assert "NVDA" in sent[0] and "RKLB" in sent[0] and "FAILED" in sent[0]
    assert "no orders placed" in sent[0].lower()


def test_notify_agent_still_quiet_on_empty_run(monkeypatch):
    """The no-op guard must survive the new `failed` branch — routine quiet runs stay quiet."""
    from src import notify
    monkeypatch.setattr(notify, "send", lambda text: (_ for _ in ()).throw(AssertionError("sent")))
    assert notify.notify_agent({"placed": [], "blocked": [], "failed": []}) is False


def test_unfunded_new_name_sells_a_weaker_holding(wired, monkeypatch):
    """$150 of deployable cash cannot buy a $200 lot. The sleeve sells part of a weaker
    holding and records the buy for the next session. It does not buy today (unsettled cash)."""
    from src import notify
    monkeypatch.setattr(config.agent, "trading_enabled", True)
    state, _logs = wired
    state["opened"] = [{"id": 21, "ticker": "NBIS", "action": "buy", "suggested_position_pct": 0.04}]
    state["features"] = [
        {"ticker": "NBIS", "action": "buy", "score_buy": 0.90, "features": {"current_price": 40.0}},
        {"ticker": "ASTS", "action": "hold", "score_buy": 0.40, "features": {"current_price": 40.0}},
    ]
    fb = FakeBroker(
        equity=5000.0, equity_value=4100.0, cash=900.0,
        positions={"positions": [{
            "symbol": "ASTS", "quantity": 10, "average_cost": 40,
            "shares_available_for_sells": 10,
        }]},
    )
    summary = ex.run(broker=fb, run_date="2026-10-30T13:00:00", dry_run=False)
    sells = [p for p in fb.places if p["side"] == "sell"]
    assert len(sells) == 1 and sells[0]["symbol"] == "ASTS"
    assert float(sells[0]["quantity"]) == pytest.approx(1.375, abs=0.001)
    assert not any(p["side"] == "buy" for p in fb.places)
    assert state["rotation_saved"][0]["buy_ticker"] == "NBIS"
    assert state["rotation_saved"][0]["sell_ticker"] == "ASTS"
    assert state["rotation_saved"][0]["status"] == "pending"
    line = notify._fmt_placed(summary["placed"][-1])
    assert "SOLD ASTS to fund NBIS" in line


def test_settled_rotation_buys_the_next_session(wired, monkeypatch):
    """The day after the sale, the named buy is placed and the intent is closed.
    No new paper lot is required — that lot already exists."""
    monkeypatch.setattr(config.agent, "trading_enabled", True)
    state, _logs = wired
    state["opened"] = []
    state["features"] = [
        {"ticker": "NBIS", "action": "buy", "score_buy": 0.90, "features": {"current_price": 40.0}},
    ]
    from datetime import datetime, timedelta, timezone
    state["rotation_intent"] = {
        "id": 7, "book": "autotrader", "status": "pending",
        "buy_ticker": "NBIS", "sell_ticker": "ASTS",
        "margin": 0.30, "incumbent_score": 0.40, "challenger_score": 0.90,
        "expected_proceeds": 55,
        # The fill is due the session after the sale. A fixed calendar date expires
        # once the wall clock passes the intent's time-to-live.
        "created_at": (datetime.now(timezone.utc) - timedelta(days=1)).isoformat(),
    }
    fb = FakeBroker(equity=5000.0, equity_value=0.0, cash=1100.0)
    summary = ex.run(broker=fb, run_date="2026-10-30T13:00:00", dry_run=False)
    buys = [p for p in fb.places if p["side"] == "buy"]
    assert len(buys) == 1 and buys[0]["symbol"] == "NBIS" and buys[0]["dollar_amount"] == "200.00"
    assert state["rotation_updates"][0]["status"] == "filled"
    assert summary["placed"][0]["ticker"] == "NBIS"
