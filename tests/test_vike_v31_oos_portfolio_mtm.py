from __future__ import annotations
import csv
from collections import defaultdict
from pathlib import Path
import pytest

from scripts.vike_v31_oos_portfolio_mtm import (
    BAR_MS, load_joined, tier_for, simulate,
)

def tier(start=0,end=10**15,cap=1_000_000,mmr=.005,cum=0):
    return {"effective_start_ms":start,"effective_end_ms":end,
            "notional_floor":0.0,"notional_cap":float(cap),
            "maint_margin_ratio":float(mmr),"cum":float(cum)}

def row(entry=0, exit_close=BAR_MS-1, net_r=1.0, side="LONG", symbol="BTCUSDT"):
    return {"symbol":symbol,"side":side,"signal_time_ms":entry-1,
      "entry_time_ms":entry,"exit_time_ms":exit_close,"probability":.8,
      "selected":True,"fold":"fold_1","net_r":net_r,"entry_fill":100.0,
      "exit_fill":101.0,"atr":1.0,"entry_fee_per_unit":0.0,
      "funding_cashflow_per_unit":0.0,"funding_events_applied":0,
      "exit_reason":"take_profit"}

def candle(t, o=100,h=101,l=99,c=100):
    return {"open":o,"high":h,"low":l,"close":c,"close_time_ms":t+BAR_MS-1}

def simulate_rows(rows, marks, funding=None, *, risk=.01, max_open=4):
    return simulate(rows,marks,funding or defaultdict(list),
      {"BTCUSDT":[tier()],"ETHUSDT":[tier()]},
      starting_equity=10000,risk_fraction=risk,leverage=5,max_open=max_open,
      max_per_symbol=1,max_portfolio_risk=.02,max_gross_leverage=3,
      max_margin_utilization=.8,liquidation_fee_bps=10,
      funding_status="hash-attested / not independently settlement-reconciled")

def test_tier_requires_one_point_in_time_notional_match():
    assert tier_for({"BTCUSDT":[tier()]}, "BTCUSDT", 10, 1000)["maint_margin_ratio"] == .005
    with pytest.raises(ValueError, match="found 0"):
        tier_for({"BTCUSDT":[tier(start=100)]}, "BTCUSDT", 10, 1000)

def test_exit_close_timestamp_is_mapped_to_its_bar_open_and_net_r_realized():
    r=row()
    result=simulate_rows([r],{"BTCUSDT":{0:candle(0,c=101)}})
    assert result["trades_closed"]==1
    assert result["ending_equity"]==pytest.approx(10100)
    assert result["closed"][0]["exit_time_ms"]==BAR_MS-1

def test_mark_to_market_captures_intratrade_drawdown_even_if_trade_wins():
    r=row(exit_close=2*BAR_MS-1,net_r=.5)
    marks={"BTCUSDT":{0:candle(0,c=100),BAR_MS:candle(BAR_MS,o=100,h=101,l=90,c=90),
                      2*BAR_MS:candle(2*BAR_MS,o=90,h=101,l=89,c=100)}}
    result=simulate_rows([r],marks)
    curve=result["equity_curve"]
    assert min(x["equity"] for x in curve) < 10000
    assert result["ending_equity"]==pytest.approx(10050)
    assert any(x["upnl"] < 0 for x in curve)

def test_funding_settlement_is_applied_at_timestamp_then_reconciled_to_label_net_r():
    r=row(exit_close=2*BAR_MS-1,net_r=.25)
    marks={"BTCUSDT":{0:candle(0),BAR_MS:candle(BAR_MS,o=101,h=102,l=100,c=101),
                      2*BAR_MS:candle(2*BAR_MS,o=101,h=102,l=100,c=101)}}
    r["funding_events_applied"]=1
    r["funding_cashflow_per_unit"]=-.101
    r["exit_reason"]="time_exit"
    funding=defaultdict(list); funding["BTCUSDT"]=[(BAR_MS,.001,101.0)]
    result=simulate_rows([r],marks,funding)
    assert result["ending_equity"]==pytest.approx(10025)
    assert result["closed"][0]["realized_pnl"]==pytest.approx(25)

def test_portfolio_limits_skip_later_same_timestamp_signal():
    a=row(); b=row(symbol="ETHUSDT"); b["probability"]=.7
    result=simulate_rows([a,b],{"BTCUSDT":{0:candle(0,c=100)},
       "ETHUSDT":{0:candle(0,c=100)}},max_open=1)
    assert result["trades_closed"]==1
    assert result["skipped"]["max_open"]==1

def test_loader_rejects_locked_holdout_prediction(tmp_path:Path):
    pred=tmp_path/"pred.csv"; labels=tmp_path/"labels.csv"
    with pred.open("w",newline="") as f:
        w=csv.DictWriter(f,fieldnames=["symbol","side","signal_time_ms","entry_time_ms","exit_time_ms","net_r","probability","selected","fold"])
        w.writeheader(); w.writerow({"symbol":"BTCUSDT","side":"LONG","signal_time_ms":1777593600000,
          "entry_time_ms":1777593600001,"exit_time_ms":1777594499999,"net_r":1,"probability":.8,"selected":"true","fold":"fold_3"})
    labels.write_text("",encoding="utf-8")
    with pytest.raises(ValueError,match="locked holdout"):
        load_joined(pred,labels)
