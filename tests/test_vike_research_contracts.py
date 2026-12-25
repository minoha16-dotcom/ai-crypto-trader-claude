import csv
from contextlib import contextmanager

import pytest

from backend import database
from backend import vike_research as research
from backend.ml_shadow import RAW_FEATURE_NAMES, FEATURE_NAMES
from backend.vike_live import vike_event_key
from scripts import vike_lr_walk_forward as wfo


def test_event_key_is_deterministic_and_direction_specific():
    base = {
        "symbol": "BTCUSDT", "side": "LONG", "timeframe": "15m",
        "signal_time_ms": 1800000000899999,
        "event_source": "DONCHIAN_20_CLOSED_15M",
    }
    assert research._event_key(base) == research._event_key(dict(base))
    changed = dict(base, side="SHORT")
    assert research._event_key(base) != research._event_key(changed)


@pytest.mark.parametrize(("symbol", "expected"), [
    ("BTCUSDT", "BTC/USDT:USDT"),
    ("DOGEUSDT", "DOGE/USDT:USDT"),
    ("LINKUSDT", "LINK/USDT:USDT"),
])
def test_ccxt_symbol_mapping_handles_variable_base_lengths(symbol, expected):
    assert research._ccxt_symbol(symbol) == expected



def test_shadow_parent_guard_rejects_missing_or_mismatched_opportunity():
    expected = {
        "event_key": "v2|binance_usdm|BINANCE_USDM_PERPETUAL|BTCUSDT|LONG|15m|1800000000899999",
        "source_exchange": "binance_usdm", "market_scope": "BINANCE_USDM_PERPETUAL",
        "symbol": "BTCUSDT", "side": "LONG", "timeframe": "15m",
        "signal_time_ms": 1800000000899999,
        "feature_available_time_ms": 1800000000899999,
        "htf_1h_close_time_ms": 1799999999999,
        "htf_4h_close_time_ms": 1799999999999,
        "entry_price": 100.0,
        "source_candle_key": "binance_usdm|BTCUSDT|15m|1800000000000000",
    }
    class Cursor:
        def __init__(self, row): self.row = row
        def fetchone(self): return self.row
    class DB:
        def __init__(self, row): self.row = row
        def execute(self, sql, params=()):
            assert "FROM vike_opportunity_events WHERE event_key=?" in sql
            assert params == (expected["event_key"],)
            return Cursor(self.row)
    guard_args = {name: value for name, value in expected.items() if name != "timeframe"}
    research._require_opportunity_parent(DB(expected), **guard_args)
    with pytest.raises(RuntimeError, match="Opportunity parent missing or mismatched"):
        research._require_opportunity_parent(DB(None), **guard_args)
    mismatch = dict(expected, side="SHORT")
    with pytest.raises(RuntimeError, match="Opportunity parent missing or mismatched"):
        research._require_opportunity_parent(DB(mismatch), **guard_args)

def test_opportunity_and_shadow_share_the_same_event_key():
    candidate = {
        "symbol": "BTCUSDT", "side": "LONG", "timeframe": "15m",
        "signal_time_ms": 1800000000899999,
        "event_source": "DONCHIAN_20_CLOSED_15M",
    }
    expected = "v2|binance_usdm|BINANCE_USDM_PERPETUAL|BTCUSDT|LONG|15m|1800000000899999"
    assert vike_event_key(candidate) == expected
    assert research._event_key(candidate) == expected



def test_event_identity_isolated_by_exchange_and_market_scope():
    base = {
        "symbol": "BTCUSDT", "side": "LONG", "timeframe": "15m",
        "signal_time_ms": 1800000000899999,
        "source_exchange": "binance_usdm",
        "market_scope": "BINANCE_USDM_PERPETUAL",
    }
    kucoin = dict(base, source_exchange="kucoin_futures",
                  market_scope="KUCOIN_FUTURES_PERPETUAL")
    assert vike_event_key(base) != vike_event_key(kucoin)
    with pytest.raises(ValueError, match="source exchange and market scope"):
        vike_event_key(dict(kucoin, market_scope="BINANCE_USDM_PERPETUAL"))

def test_simulation_horizon_requires_exact_next_48_contiguous_closed_bars():
    entry_time = 1_800_000_000_000
    bars = []
    for index in range(research.HORIZON_BARS):
        open_time = entry_time + 1 + index * research.BAR_MS
        bars.append({
            "open_time_ms": open_time,
            "close_time_ms": open_time + research.BAR_MS - 1,
        })
    now = bars[-1]["close_time_ms"] + 1
    assert research._has_complete_horizon(bars, entry_time, now)

    gap = [dict(bar) for bar in bars]
    gap[20]["open_time_ms"] += research.BAR_MS
    gap[20]["close_time_ms"] += research.BAR_MS
    assert not research._has_complete_horizon(gap, entry_time, now)

    missing_first = bars[1:]
    assert not research._has_complete_horizon(missing_first, entry_time, now)




def test_research_capture_persists_opportunity_and_shadow_with_identical_key(monkeypatch):
    signal_time = research.LIVE_RESEARCH_START_MS + research.BAR_MS - 1
    source_open = signal_time - research.BAR_MS + 1
    candidate = {
        "symbol": "BTCUSDT", "side": "LONG", "timeframe": "15m",
        "market_scope": "BINANCE_USDM_PERPETUAL",
        "signal_time_ms": signal_time, "feature_available_time_ms": signal_time,
        "htf_1h_close_time_ms": (signal_time - signal_time % 3_600_000 + 3_599_999) if (signal_time - signal_time % 3_600_000 + 3_599_999) <= signal_time else (signal_time - signal_time % 3_600_000 - 1),
        "htf_4h_close_time_ms": (signal_time - signal_time % 14_400_000 + 14_399_999) if (signal_time - signal_time % 14_400_000 + 14_399_999) <= signal_time else (signal_time - signal_time % 14_400_000 - 1),
        "raw_features": {
            "ret_1": 0.01, "ret_4": 0.02, "ret_16": 0.03,
            "atr_pct": 0.01, "donchian_width_pct": 0.02,
            "channel_position": 1.2, "volume_ratio": 2.0, "rsi14": 0.6,
            "hour_sin": 0.0, "hour_cos": 1.0,
            "htf_1h_ret_1": 0.01, "htf_1h_ret_4": 0.02,
            "htf_4h_ret_1": 0.03, "htf_4h_ret_4": 0.04,
        },
        "price": 100.0, "atr": 1.0,
        "event_source": "DONCHIAN_20_CLOSED_15M",
    }
    statements = []

    class Cursor:
        rowcount = 1
        def __init__(self, row=None):
            self.row = row
        def fetchone(self):
            return self.row

    class DB:
        def execute(self, sql, params=()):
            normalized = " ".join(sql.lower().split())
            statements.append((normalized, params))
            if normalized.startswith("select close_time_ms,close"):
                return Cursor({"close_time_ms": signal_time, "close": 100.0})
            if "timeframe='1h'" in normalized:
                return Cursor({"close_time_ms": params[2]})
            if "timeframe='4h'" in normalized:
                return Cursor({"close_time_ms": params[2]})
            if normalized.startswith("select event_key,source_exchange,market_scope,symbol,side,timeframe,signal_time_ms"):
                return Cursor({
                    "event_key": params[0], "source_exchange": "binance_usdm",
                    "market_scope": "BINANCE_USDM_PERPETUAL",
                    "symbol": "BTCUSDT", "side": "LONG",
                    "timeframe": "15m", "signal_time_ms": signal_time,
                    "feature_available_time_ms": signal_time,
                    "htf_1h_close_time_ms": int(candidate["htf_1h_close_time_ms"]),
                    "htf_4h_close_time_ms": int(candidate["htf_4h_close_time_ms"]),
                    "entry_price": 100.0,
                    "source_candle_key": "binance_usdm|BTCUSDT|15m|" + str(source_open),
                })
            if normalized.startswith("insert into vike_shadow_observations"):
                return Cursor({"id": 1})
            return Cursor({"id": 1})

    @contextmanager
    def fake_connect():
        yield DB()

    monkeypatch.setattr(research, "ensure_research_schema", lambda: None)
    monkeypatch.setattr(research, "connect", fake_connect)
    monkeypatch.setattr(research.settings, "ml_shadow_mode_enabled", False)
    monkeypatch.setattr(research.settings, "ml_shadow_model_path", "")
    monkeypatch.delenv("ML_SHADOW_MODEL_JSON_BASE64", raising=False)

    result = research.persist_candidates([candidate])
    event_key = research._event_key(candidate)
    opportunity = next(params for sql, params in statements if sql.startswith("insert into vike_opportunity_events"))
    shadow = next(params for sql, params in statements if sql.startswith("insert into vike_shadow_observations"))

    assert opportunity[0] == shadow[0] == event_key
    assert result["inserted"] == 1
    assert result["shadow_observations_inserted"] == 1
    assert result["model_predictions_inserted"] == 0
    source_lookup = next(params for sql, params in statements if sql.startswith("select close_time_ms,close"))
    assert source_lookup[2] == source_open




def test_acceptance_gate_requires_complete_linked_chain_and_rejects_missing_shadow(monkeypatch, tmp_path):
    db_path = tmp_path / "vike-acceptance.sqlite3"
    monkeypatch.setattr(database.settings, "database_url", f"sqlite:///{db_path}")
    monkeypatch.setattr(research.settings, "ml_shadow_mode_enabled", False)
    monkeypatch.setattr(research.settings, "ml_shadow_model_path", "")
    monkeypatch.delenv("ML_SHADOW_MODEL_JSON_BASE64", raising=False)
    database.init_db()
    research.ensure_research_schema()

    signal_time = research.LIVE_RESEARCH_START_MS + research.BAR_MS - 1
    source_open = signal_time - research.BAR_MS + 1
    h1_close = signal_time - signal_time % 3_600_000 + 3_599_999
    if h1_close > signal_time:
        h1_close -= 3_600_000
    h4_close = signal_time - signal_time % 14_400_000 + 14_399_999
    if h4_close > signal_time:
        h4_close -= 14_400_000
    event_key = f"v2|binance_usdm|BINANCE_USDM_PERPETUAL|BTCUSDT|LONG|15m|{signal_time}"
    symbol = "BTC/USDT:USDT"
    assumptions = {
        "simulation_contract_version": research.SIMULATION_CONTRACT_VERSION,
        "horizon_bars": research.HORIZON_BARS,
        "horizon_minutes": research.HORIZON_BARS * 15,
        "accounting_contract": "GROSS_MINUS_FEES_MINUS_SLIPPAGE_MINUS_SIGNED_FUNDING_COST",
        "funding_r_convention": "SIGNED_COST_POSITIVE_DEBIT_NEGATIVE_CREDIT",
        "exit_bar_definition": "ONE_BASED_BAR_INDEX_FROM_FIRST_CLOSED_POST_SIGNAL_BAR",
    }
    now = int(__import__("time").time() * 1000)
    exit_time = signal_time + research.HORIZON_BARS * research.BAR_MS

    with database.connect() as db:
        db.execute(
            "INSERT INTO vike_market_candles(exchange,symbol,timeframe,open_time_ms,close_time_ms,"
            "open,high,low,close,volume,collected_at_ms) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            ("binance_usdm", symbol, "15m", source_open, signal_time, 100.0, 101.0, 99.0, 100.0, 10.0, now),
        )
        for timeframe, close_time, duration in (
            ("1h", h1_close, 3_600_000), ("4h", h4_close, 14_400_000)
        ):
            open_time = close_time - duration + 1
            db.execute(
                "INSERT INTO vike_market_candles(exchange,symbol,timeframe,open_time_ms,close_time_ms,"
                "open,high,low,close,volume,collected_at_ms) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                ("binance_usdm", symbol, timeframe, open_time, close_time,
                 100.0, 101.0, 99.0, 100.0, 10.0, now),
            )
        db.execute(
            "INSERT INTO vike_opportunity_events(event_key,symbol,side,timeframe,signal_time_ms,"
            "feature_available_time_ms,htf_1h_close_time_ms,htf_4h_close_time_ms,"
            "entry_price,atr,stop_price,target_price,feature_json,source_candle_key,status,created_at_ms) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (event_key, "BTCUSDT", "LONG", "15m", signal_time, signal_time, h1_close, h4_close,
             100.0, 1.0, 98.5, 103.0, "{}", f"binance_usdm|BTCUSDT|15m|{source_open}", "SIMULATED", now),
        )
        db.execute(
            "INSERT INTO vike_shadow_observations(event_key,symbol,side,timeframe,signal_time_ms,"
            "technical_score,features_sha256,model_probability,model_version,artifact_sha256,"
            "observation_status,outcome_status,payload) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (event_key, "BTCUSDT", "LONG", "15m", signal_time, 75.0, "a" * 64,
             None, None, None, "OBSERVED", "PENDING", "{}"),
        )
        db.execute(
            "INSERT INTO vike_paper_simulations(event_key,symbol,side,entry_time_ms,exit_time_ms,"
            "entry_price,exit_price,entry_reference_price,exit_reference_price,stop_price,target_price,"
            "exit_reason,gross_r,fees_r,funding_r,net_r,bars_held,exit_bar,slippage_r,status,assumptions_json,created_at_ms) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (event_key, "BTCUSDT", "LONG", signal_time, exit_time, 100.0, 101.0, 100.0, 101.0, 98.5, 103.0,
             "TIME", 0.6666666666666666, 0.1, 0.0, 0.5666666666666667, 48, 48, 0.0, "CLOSED",
             __import__("json").dumps(assumptions), now),
        )
        db.execute(
            "INSERT INTO vike_matured_labels(event_key,symbol,side,signal_time_ms,feature_json,"
            "gross_r,fees_r,funding_r,net_r,slippage_r,label,exit_reason,matured_at_ms,training_eligible) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (event_key, "BTCUSDT", "LONG", signal_time, "{}", 0.6666666666666666, 0.1, 0.0, 0.5666666666666667, 0.0,
             1, "TIME", now, 0),
        )

    accepted = research.acceptance_report()
    assert accepted["verdict"] == "ACCEPTED"
    assert all(accepted["checks"].values())

    with database.connect() as db:
        db.execute("DELETE FROM vike_shadow_observations WHERE event_key=?", (event_key,))
    rejected = research.acceptance_report()
    assert rejected["verdict"] == "REJECTED"
    assert "every_opportunity_has_shadow" in rejected["blockers"]



def test_forward_research_gate_is_after_locked_holdout():
    assert research.LOCKED_START_MS == 1777593600000
    assert research.LIVE_RESEARCH_START_MS == 1793491200000
    assert research.LIVE_RESEARCH_START_MS > research.LOCKED_START_MS


def test_stop_and_target_are_two_to_one_reward_risk():
    entry, atr = 100.0, 2.0
    stop = entry - 1.5 * atr
    target = entry + 3.0 * atr
    assert (target - entry) / (entry - stop) == pytest.approx(2.0)


def _wfo_rows(count=240, symbol="BTCUSDT", side="LONG"):
    rows = []
    for i in range(count):
        ts = 1700000000000 + i * 900000
        rows.append({
            "event_key": f"{symbol}|{side}|{ts}",
            "signal_time_ms": ts,
            "feature_available_time_ms": ts,
            "matured_at_ms": ts + 4 * 900000,
            "features": {name: float((i % 11) / 10) for name in FEATURE_NAMES},
            "label": i % 2,
            "gross_r": 0.12 if i % 3 == 0 else -0.03,
            "fees_r": 0.01, "slippage_r": 0.01, "funding_r": 0.0,
            "net_r": 0.1 if i % 3 == 0 else -0.05,
            "symbol": symbol,
            "side": side,
        })
    return rows


def test_grouped_wfo_reports_each_symbol_and_side():
    rows = _wfo_rows() + _wfo_rows(symbol="ETHUSDT", side="SHORT")
    report = wfo.evaluate(rows)
    assert report["groups_evaluated"] == 2
    assert {(g["symbol"], g["side"]) for g in report["groups"]} == {
        ("BTCUSDT", "LONG"), ("ETHUSDT", "SHORT")
    }


def test_grouped_wfo_rejects_small_symbol_direction_group():
    report = wfo.evaluate_group(_wfo_rows(150), "BTCUSDT", "LONG")
    assert report["verdict"] == "REJECTED_INSUFFICIENT_GROUP_SAMPLES"
    assert report["folds_valid"] == 0


def test_wfo_training_labels_must_mature_before_oos_window_and_failed_fold_blocks_group():
    report = wfo.evaluate_group(_wfo_rows(240), "BTCUSDT", "LONG")
    evaluated = [f for f in report["fold_reports"] if f["verdict"] == "EVALUATED"]
    assert len(evaluated) == 2
    assert report["verdict"] == "REJECTED_INSUFFICIENT_VALID_FOLDS"
    assert report["fold_reports"][0]["verdict"] == "REJECTED_INSUFFICIENT_MATURED_TRAINING_ROWS"
    for fold in evaluated:
        assert fold["train_max_matured_at_ms"] < fold["oos_min_signal_time_ms"]
        assert fold["purge_embargo_ms"] == 48 * 15 * 60 * 1000


def test_wfo_rejects_any_post_cutoff_or_holdout_timestamp(tmp_path):
    path = tmp_path / "labels.csv"
    fields = [
        "event_key", "signal_time_ms", "feature_available_time_ms", "matured_at_ms",
        "training_eligible", "symbol", "side", "label", "gross_r", "fees_r", "slippage_r", "funding_r", "net_r", *RAW_FEATURE_NAMES,
    ]
    row = {
        "signal_time_ms": str(wfo.CUTOFF_MS),
        "feature_available_time_ms": str(wfo.CUTOFF_MS),
        "matured_at_ms": str(wfo.CUTOFF_MS),
        "event_key": "BTCUSDT|LONG|holdout", "training_eligible": "1", "symbol": "BTCUSDT", "side": "LONG",
        "label": "1", "gross_r": "0.52", "fees_r": "0.01", "slippage_r": "0.01", "funding_r": "0", "net_r": "0.5",
        **{name: "0.1" for name in RAW_FEATURE_NAMES},
    }
    with path.open("w", newline="", encoding="utf-8") as stream:
        writer = csv.DictWriter(stream, fieldnames=fields)
        writer.writeheader()
        writer.writerow(row)
    with pytest.raises(ValueError, match="locked holdout or post-cutoff"):
        wfo.load_rows(path)


def test_wfo_excludes_forward_paper_rows_marked_ineligible(tmp_path):
    path = tmp_path / "labels.csv"
    fields = [
        "event_key", "signal_time_ms", "feature_available_time_ms", "matured_at_ms",
        "training_eligible", "symbol", "side", "label", "gross_r", "fees_r", "slippage_r", "funding_r", "net_r", *RAW_FEATURE_NAMES,
    ]
    row = {
        "signal_time_ms": str(wfo.CUTOFF_MS - 10_000),
        "feature_available_time_ms": str(wfo.CUTOFF_MS - 10_000),
        "matured_at_ms": str(wfo.CUTOFF_MS - 1),
        "event_key": "BTCUSDT|LONG|ineligible", "training_eligible": "0", "symbol": "BTCUSDT", "side": "LONG",
        "label": "1", "gross_r": "0.52", "fees_r": "0.01", "slippage_r": "0.01", "funding_r": "0", "net_r": "0.5",
        **{name: "0.1" for name in RAW_FEATURE_NAMES},
    }
    with path.open("w", newline="", encoding="utf-8") as stream:
        writer = csv.DictWriter(stream, fieldnames=fields)
        writer.writeheader()
        writer.writerow(row)
    assert wfo.load_rows(path) == []


def test_v3_simulation_accounting_separates_gross_fees_slippage_and_funding():
    long_case = research._simulation_return_components(
        entry_price=100.0, exit_price=103.0, entry_fill=100.1, exit_fill=102.9,
        side="LONG", risk_per_unit=2.0, fee_rate=0.001, funding_quote=0.2,
    )
    assert long_case["gross_r"] == pytest.approx(1.5)
    assert long_case["fees_r"] == pytest.approx((100.1 + 102.9) * 0.001 / 2.0)
    assert long_case["slippage_r"] == pytest.approx(0.1)
    assert long_case["funding_r"] == pytest.approx(0.1)
    assert long_case["net_r"] == pytest.approx(
        long_case["gross_r"] - long_case["fees_r"] - long_case["slippage_r"] - long_case["funding_r"]
    )

    short_credit = research._simulation_return_components(
        entry_price=100.0, exit_price=98.0, entry_fill=99.9, exit_fill=98.1,
        side="SHORT", risk_per_unit=2.0, fee_rate=0.001, funding_quote=-0.2,
    )
    assert short_credit["gross_r"] == pytest.approx(1.0)
    assert short_credit["funding_r"] == pytest.approx(-0.1)
    assert short_credit["net_r"] > short_credit["gross_r"] - short_credit["fees_r"] - short_credit["slippage_r"]


def test_v3_simulation_accounting_rejects_invalid_risk_and_nonfinite_values():
    with pytest.raises(ValueError, match="risk and fee rate"):
        research._simulation_return_components(
            entry_price=100, exit_price=101, entry_fill=100, exit_fill=101,
            side="LONG", risk_per_unit=0, fee_rate=0.001, funding_quote=0,
        )
    with pytest.raises(ValueError, match="finite"):
        research._simulation_return_components(
            entry_price=float("nan"), exit_price=101, entry_fill=100, exit_fill=101,
            side="LONG", risk_per_unit=1, fee_rate=0.001, funding_quote=0,
        )


def test_incremental_simulation_closes_on_early_barrier_without_waiting_for_48():
    entry_time = 1_800_000_000_000
    event = {"signal_time_ms": entry_time, "side": "LONG", "stop_price": 98.5, "target_price": 103.0}
    bars = []
    for index in range(10):
        open_time = entry_time + 1 + index * research.BAR_MS
        bars.append({
            "open_time_ms": open_time,
            "close_time_ms": open_time + research.BAR_MS - 1,
            "high": 101.0, "low": 99.0, "close": 100.0,
        })
    bars[-1]["low"] = 98.0
    result = research._evaluate_simulation_bars(event, bars, bars[-1]["close_time_ms"] + 1)
    assert result["state"] == "CLOSED"
    assert result["exit_price"] == 98.5
    assert result["exit_reason"] == "STOP"
    assert result["exit_time_ms"] == bars[-1]["close_time_ms"]
    assert result["bars_held"] == 10
    assert result["observed_bars"] == 10
    assert result["last_contiguous_bar"] == bars[-1]


def test_incremental_simulation_keeps_47_bars_pending_and_does_not_bridge_gaps():
    entry_time = 1_800_000_000_000
    event = {"signal_time_ms": entry_time, "side": "LONG", "stop_price": 98.5, "target_price": 103.0}
    bars = []
    for index in range(47):
        open_time = entry_time + 1 + index * research.BAR_MS
        bars.append({
            "open_time_ms": open_time,
            "close_time_ms": open_time + research.BAR_MS - 1,
            "high": 101.0, "low": 99.0, "close": 100.0,
        })
    now = bars[-1]["close_time_ms"] + 1
    assert research._evaluate_simulation_bars(event, bars, now)["reason"] == "HORIZON_INCOMPLETE"
    gap = [dict(bar) for bar in bars]
    gap[12]["open_time_ms"] += research.BAR_MS
    gap[12]["close_time_ms"] += research.BAR_MS
    gap_result = research._evaluate_simulation_bars(event, gap, now)
    assert gap_result["state"] == "PENDING"
    assert gap_result["reason"] == "DATA_GAP"
    assert gap_result["observed_bars"] == 12
    assert gap_result["last_contiguous_bar"] == bars[11]


def test_incremental_simulation_uses_time_exit_only_at_bar_48():
    entry_time = 1_800_000_000_000
    event = {"signal_time_ms": entry_time, "side": "LONG", "stop_price": 98.5, "target_price": 103.0}
    bars = []
    for index in range(research.HORIZON_BARS):
        open_time = entry_time + 1 + index * research.BAR_MS
        bars.append({
            "open_time_ms": open_time,
            "close_time_ms": open_time + research.BAR_MS - 1,
            "high": 101.0, "low": 99.0, "close": 100.5,
        })
    result = research._evaluate_simulation_bars(event, bars, bars[-1]["close_time_ms"] + 1)
    assert result["state"] == "CLOSED"
    assert result["exit_reason"] == "TIME"
    assert result["bars_held"] == 48
    assert result["exit_time_ms"] == bars[-1]["close_time_ms"]


@pytest.mark.parametrize(
    ("reason", "bars_held", "exit_bar", "expected"),
    [
        ("TIME", 47, 47, False),
        ("TIME", 48, 48, True),
        ("STOP", 3, 3, True),
        ("TARGET", 12, 12, True),
        ("TARGET", 48, 47, False),
        ("OTHER", 48, 48, False),
        ("TIME", 49, 49, False),
    ],
)
def test_simulation_exit_maturity_guard(reason, bars_held, exit_bar, expected):
    assert research._simulation_exit_is_mature(reason, bars_held, exit_bar) is expected


def test_simulation_waits_for_48_bars_without_barrier_exit_and_tracks_only_contiguous_prefix():
    entry = 1_800_000_000_000
    event = {"signal_time_ms": entry, "side": "LONG", "stop_price": 98.5, "target_price": 103.0}
    bars = []
    for index in range(35):
        opened = entry + 1 + index * research.BAR_MS
        bars.append({
            "open_time_ms": opened, "close_time_ms": opened + research.BAR_MS - 1,
            "high": 101.0, "low": 99.0, "close": 100.0,
        })
    pending = research._evaluate_simulation_bars(event, bars, bars[-1]["close_time_ms"] + 1)
    assert pending["state"] == "PENDING"
    assert pending["reason"] == "HORIZON_INCOMPLETE"
    assert pending["observed_bars"] == 35
    assert pending["last_contiguous_bar"] == bars[-1]

    # A later row after a missing interval must never advance mark_time or bars_observed.
    broken = [dict(bar) for bar in bars]
    broken[10]["open_time_ms"] += research.BAR_MS
    broken[10]["close_time_ms"] += research.BAR_MS
    gap = research._evaluate_simulation_bars(event, broken, broken[-1]["close_time_ms"] + 1)
    assert gap["state"] == "PENDING"
    assert gap["reason"] == "DATA_GAP"
    assert gap["observed_bars"] == 10
    assert gap["last_contiguous_bar"] == bars[9]


def test_simulation_only_closes_on_valid_barrier_or_full_48_bar_horizon():
    entry = 1_800_000_000_000
    event = {"signal_time_ms": entry, "side": "LONG", "stop_price": 98.5, "target_price": 103.0}
    bars = []
    for index in range(47):
        opened = entry + 1 + index * research.BAR_MS
        bars.append({
            "open_time_ms": opened, "close_time_ms": opened + research.BAR_MS - 1,
            "high": 101.0, "low": 99.0, "close": 100.0,
        })
    assert research._evaluate_simulation_bars(event, bars, bars[-1]["close_time_ms"] + 1)["state"] == "PENDING"
    opened = entry + 1 + 47 * research.BAR_MS
    bars.append({
        "open_time_ms": opened, "close_time_ms": opened + research.BAR_MS - 1,
        "high": 101.0, "low": 99.0, "close": 100.5,
    })
    complete = research._evaluate_simulation_bars(event, bars, bars[-1]["close_time_ms"] + 1)
    assert complete["state"] == "CLOSED"
    assert complete["exit_reason"] == "TIME"
    assert complete["bars_held"] == 48


def test_wfo_preserves_original_event_key_and_accounting_components():
    rows = _wfo_rows(240)
    report = wfo.evaluate_group(rows, "BTCUSDT", "LONG")
    events = [e for fold in report["fold_reports"] if fold["verdict"] == "EVALUATED" for e in fold["oos_events"]]
    assert events
    original = {r["event_key"]: r for r in rows}
    for event in events:
        source = original[event["event_key"]]
        assert event["gross_r"] == source["gross_r"]
        assert event["fees_r"] == source["fees_r"]
        assert event["slippage_r"] == source["slippage_r"]
        assert event["funding_r"] == source["funding_r"]
        assert event["net_r"] == source["net_r"]


def test_wfo_load_rows_rejects_accounting_mismatch_and_duplicate_keys(tmp_path):
    fields = ["event_key", "signal_time_ms", "feature_available_time_ms", "matured_at_ms",
              "training_eligible", "symbol", "side", "label", "gross_r", "fees_r",
              "slippage_r", "funding_r", "net_r", *RAW_FEATURE_NAMES]
    base = {"event_key": "evt-1", "signal_time_ms": "1700000000000",
            "feature_available_time_ms": "1700000000000", "matured_at_ms": "1700000000001",
            "training_eligible": "1", "symbol": "BTCUSDT", "side": "LONG", "label": "1",
            "gross_r": "0.12", "fees_r": "0.01", "slippage_r": "0.01",
            "funding_r": "0", "net_r": "0.10", **{name: "0.1" for name in RAW_FEATURE_NAMES}}
    path = tmp_path / "accounting.csv"
    with path.open("w", newline="", encoding="utf-8") as stream:
        writer = csv.DictWriter(stream, fieldnames=fields); writer.writeheader()
        writer.writerow({**base, "net_r": "0.11"})
    with pytest.raises(ValueError, match="NET_R_ACCOUNTING_MISMATCH"):
        wfo.load_rows(path)
    with path.open("w", newline="", encoding="utf-8") as stream:
        writer = csv.DictWriter(stream, fieldnames=fields); writer.writeheader()
        writer.writerow(base); writer.writerow({**base, "signal_time_ms": "1700000000900"})
    with pytest.raises(ValueError, match="DUPLICATE_EVENT_KEY"):
        wfo.load_rows(path)
