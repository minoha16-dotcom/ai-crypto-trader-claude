#!/usr/bin/env python3
"""Restartable OOS portfolio replay with mark-to-market and cross-margin stress.

Research-only. Requires frozen OOS predictions, matching funding-aware labels,
15m mark OHLC, funding settlements, and historically effective maintenance tiers.
No exchange API calls or trading actions are performed.
"""
from __future__ import annotations
import argparse, csv, json, math, random
from collections import defaultdict
from pathlib import Path
from datetime import datetime, timezone

BAR_MS = 900_000
DEV_START_MS = int(datetime(2023, 11, 1, tzinfo=timezone.utc).timestamp() * 1000)
DEV_END_MS = int(datetime(2026, 5, 1, tzinfo=timezone.utc).timestamp() * 1000)
KEY = ("symbol", "side", "signal_time_ms")

def read_csv(path):
    with Path(path).open(newline="", encoding="utf-8-sig") as f:
        return list(csv.DictReader(f))

def num(row, key, *, positive=False, nonnegative=False):
    try: value=float(row[key])
    except (KeyError, TypeError, ValueError) as e: raise ValueError(f"missing/non-numeric {key}") from e
    if not math.isfinite(value) or (positive and value<=0) or (nonnegative and value<0):
        raise ValueError(f"invalid {key}: {value}")
    return value

def bool_value(v):
    return str(v).strip().lower() in ("true","1","yes")

def load_joined(predictions_csv, labels_csv):
    predictions=read_csv(predictions_csv); labels=read_csv(labels_csv)
    required={"symbol","side","signal_time_ms","entry_time_ms","exit_time_ms","net_r","probability","selected","fold"}
    if predictions and not required.issubset(predictions[0]): raise ValueError(f"prediction CSV requires {sorted(required)}")
    pmap={}
    for r in predictions:
        key=(r["symbol"].upper(),r["side"].upper(),int(r["signal_time_ms"]))
        if key in pmap: raise ValueError(f"duplicate prediction key {key}")
        if key[2] < DEV_START_MS or key[2] >= DEV_END_MS: raise ValueError("prediction outside frozen Nov 2023-Apr 2026 development window or reaches locked holdout")
        probability=num(r,"probability")
        if not 0<=probability<=1: raise ValueError("probability outside [0,1]")
        pmap[key]={**r,"symbol":key[0],"side":key[1],"signal_time_ms":key[2],
                   "selected":bool_value(r["selected"]),"probability":probability}
    lmap={}
    for r in labels:
        if r.get("label_status")!="LABELED_FUNDING_AWARE": continue
        key=(r["symbol"].upper(),r["side"].upper(),int(r["signal_time_ms"]))
        if key in lmap: raise ValueError(f"duplicate funding-aware label key {key}")
        lmap[key]=r
    rows=[]
    for key,p in pmap.items():
        if key not in lmap: raise ValueError(f"prediction has no matching funding-aware label: {key}")
        l=lmap[key]
        for k in ("entry_time_ms","exit_time_ms"):
            if int(p[k]) != int(l[k]): raise ValueError(f"prediction/label {k} mismatch for {key}")
        pr=num(p,"net_r"); lr=num(l,"net_r")
        if not math.isclose(pr,lr,rel_tol=0,abs_tol=1e-8): raise ValueError(f"net_r mismatch for {key}")
        entry=num(l,"entry_fill",positive=True); atr=num(l,"atr",positive=True)
        exit_fill=num(l,"exit_fill",positive=True)
        if int(l["entry_time_ms"]) != int(l["signal_time_ms"])+1: raise ValueError("entry is not next-bar open")
        if int(l["exit_time_ms"])<=int(l["entry_time_ms"]): raise ValueError("exit <= entry")
        if int(l["exit_time_ms"]) % BAR_MS != BAR_MS-1: raise ValueError("label exit must be a closed 15m candle timestamp")
        rows.append({**p,"entry_fill":entry,"exit_fill":exit_fill,"atr":atr,
          "net_r":lr,"entry_fee_per_unit":num(l,"entry_fee_per_unit",nonnegative=True),
          "funding_cashflow_per_unit":num(l,"funding_cashflow_per_unit"),
          "funding_events_applied":int(l["funding_events_applied"]),
          "exit_reason":l.get("exit_reason","LABEL_EXIT")})
    if not rows: raise ValueError("no joined OOS rows")
    return sorted(rows,key=lambda r:(int(r["entry_time_ms"]),-r["probability"],r["symbol"],r["side"]))

def load_marks(manifest_path):
    manifest=json.loads(Path(manifest_path).read_text(encoding="utf-8"))
    marks={}
    for item in manifest.get("symbols",[]):
        symbol=item["symbol"].upper()
        mark_path=Path(item["mark_csv"])
        if not mark_path.is_absolute(): mark_path=Path(manifest_path).resolve().parent/mark_path
        if symbol in marks: raise ValueError(f"duplicate mark manifest symbol {symbol}")
        rows=read_csv(mark_path)
        data={}
        required={"open_time_ms","close_time_ms","mark_open","mark_high","mark_low","mark_close"}
        for row in rows:
            if not required.issubset(row): raise ValueError(f"mark CSV {item['mark_csv']} schema requires {sorted(required)}")
            t=int(row["open_time_ms"]); ct=int(row["close_time_ms"])
            if t%BAR_MS or ct!=t+BAR_MS-1: raise ValueError(f"invalid 15m mark candle timestamp {symbol}:{t}")
            o,h,l,c=[num(row,k,positive=True) for k in ("mark_open","mark_high","mark_low","mark_close")]
            if h<max(o,l,c) or l>min(o,l,c): raise ValueError(f"invalid mark OHLC {symbol}:{t}")
            if t in data: raise ValueError(f"duplicate mark candle {symbol}:{t}")
            data[t]={"open":o,"high":h,"low":l,"close":c,"close_time_ms":ct}
        marks[symbol]=data
    return marks

def load_funding(path):
    rows=read_csv(path); out=defaultdict(list)
    required={"symbol","funding_time_ms","funding_rate","mark_price"}
    if rows and not required.issubset(rows[0]): raise ValueError(f"funding CSV requires {sorted(required)}")
    seen=set()
    for r in rows:
        t=int(r["funding_time_ms"]); rate=num(r,"funding_rate"); mark_price=num(r,"mark_price",positive=True)
        if t%BAR_MS: raise ValueError(f"funding timestamp must align to 15m UTC open: {t}")
        key=(r["symbol"].upper(),t)
        if key in seen: raise ValueError(f"duplicate funding settlement {key}")
        seen.add(key)
        out[key[0]].append((t,rate,mark_price))
    for s in out: out[s].sort()
    return out

def load_brackets(path):
    data=json.loads(Path(path).read_text(encoding="utf-8"))
    out={}
    for item in data.get("symbols",[]):
        symbol=item["symbol"].upper()
        tiers=[]
        for b in item.get("brackets",[]):
            tier={k:float(b[k]) for k in ("notional_floor","notional_cap","maint_margin_ratio","cum")}
            tier["effective_start_ms"]=int(b["effective_start_ms"])
            tier["effective_end_ms"]=int(b["effective_end_ms"])
            if tier["notional_floor"]<0 or tier["notional_cap"]<=tier["notional_floor"] or not 0<tier["maint_margin_ratio"]<1 or tier["cum"]<0 or tier["effective_end_ms"]<=tier["effective_start_ms"]:
                raise ValueError(f"invalid dated maintenance tier for {symbol}")
            tiers.append(tier)
        out[symbol]=tiers
    return out

def tier_for(brackets, symbol, t, notional):
    matches=[b for b in brackets.get(symbol,[]) if b["effective_start_ms"]<=t<b["effective_end_ms"] and b["notional_floor"]<=notional<b["notional_cap"]]
    if len(matches)!=1: raise ValueError(f"expected exactly one effective maintenance tier for {symbol} at {t}, notional={notional}; found {len(matches)}")
    return matches[0]

def equity_state(cash, positions, marks, brackets, t, adverse=False, price_field=None):
    upnl=0.0; maintenance=0.0; notional=0.0; initial=0.0
    for p in positions:
        bar=marks[p["symbol"]].get(t)
        if bar is None: raise ValueError(f"missing mark candle for open position {p['symbol']} at {t}")
        if price_field=="open": price=bar["open"]
        elif adverse: price=bar["low"] if p["side"]=="LONG" else bar["high"]
        else: price=bar["close"]
        direction=1 if p["side"]=="LONG" else -1
        upnl += direction*p["qty"]*(price-p["entry_fill"])
        n=abs(p["qty"]*price); notional+=n; initial+=n/p["leverage"]
        b=tier_for(brackets,p["symbol"],t,n)
        maintenance+=max(n*b["maint_margin_ratio"]-b["cum"],0.0)
    return {"equity":cash+upnl,"upnl":upnl,"maintenance":maintenance,
            "initial_margin":initial,"gross_notional":notional,
            "gross_leverage":notional/max(cash+upnl,1e-12)}

def simulate(rows, marks, funding, brackets, *, starting_equity, risk_fraction,
             leverage, max_open, max_per_symbol, max_portfolio_risk,
             max_gross_leverage, max_margin_utilization, liquidation_fee_bps,
             funding_status):
    selected=sorted(rows,key=lambda r:(int(r["entry_time_ms"]),-r["probability"],r["symbol"],r["side"]))
    # Need complete mark coverage for each held bar; fail closed rather than forward-fill.
    if not selected:
        return {"ending_equity":float(starting_equity),"total_return_pct":0.0,
                "liquidated":False,"trades_closed":0,"skipped":{},
                "closed":[],"equity_curve":[],"funding_status":funding_status}
    first=min(int(r["entry_time_ms"]) for r in selected)
    last=max(int(r["exit_time_ms"])-(BAR_MS-1) for r in selected)
    if first%BAR_MS or last%BAR_MS or last<first: raise ValueError("entry/exit timeline is not 15m aligned")
    timeline=list(range(first,last+1,BAR_MS))
    entries=defaultdict(list); exits=defaultdict(list); fund=defaultdict(list)
    curve=[{"time_ms":first-BAR_MS,"phase":"initial","equity":float(starting_equity),"cash":float(starting_equity),
            "upnl":0.0,"maintenance":0.0,"initial_margin":0.0,"gross_notional":0.0,"gross_leverage":0.0}]
    for r in selected:
        entries[int(r["entry_time_ms"])].append(r)
        exits[int(r["exit_time_ms"])-(BAR_MS-1)].append(r)
    for sym,events in funding.items():
        for t,rate,mark_price in events:
            if t in timeline: fund[t].append((sym,rate,mark_price))
    cash=float(starting_equity); positions=[]; closed=[]; skipped=defaultdict(int); liquidated=False
    entry_fee_cash={}; funding_cash={}; funding_count=defaultdict(int)
    for t in timeline:
        # Funding settlement at its timestamp uses the archived settlement mark price.
        for sym,rate,settlement_mark in fund.get(t,[]):
            active=[p for p in positions if p["symbol"]==sym]
            if not active: continue
            for p in active:
                direction=1 if p["side"]=="LONG" else -1
                exit_open=int(p["exit_time_ms"])-(BAR_MS-1)
                reason=str(p.get("exit_reason","")).lower()
                if t==exit_open and reason in ("stop_loss","take_profit"): continue
                amount=-direction*p["qty"]*settlement_mark*rate
                cash+=amount; funding_cash[p["key"]]=funding_cash.get(p["key"],0.0)+amount
                funding_count[p["key"]]+=1
        # Close label-defined exits after funding and mark risk checks at this candle.
        if positions:
            state=equity_state(cash,positions,marks,brackets,t,adverse=True)
            if state["equity"]<=state["maintenance"]:
                # Cross-account stress liquidation: close every open leg at adverse mark with fee.
                for p in list(positions):
                    bar=marks[p["symbol"]][t]; price=bar["low"] if p["side"]=="LONG" else bar["high"]
                    direction=1 if p["side"]=="LONG" else -1
                    gross=direction*p["qty"]*(price-p["entry_fill"])
                    fee=abs(p["qty"]*price)*liquidation_fee_bps/10000
                    cash+=gross-fee
                    closed.append({**p,"exit_time_ms":t,"exit_price":price,"realized_pnl":gross-fee,
                                   "exit_reason":"PORTFOLIO_MAINTENANCE_BREACH","liquidation_fee":fee})
                positions=[]; liquidated=True
                curve.append({"time_ms":t,"phase":"liquidation","equity":cash,"cash":cash,"upnl":0.0,"maintenance":0.0,"initial_margin":0.0,"gross_notional":0.0,"gross_leverage":0.0})
                break
        # Enter signals at the bar open; a label exit is realized at that candle's close.
        for r in entries.get(t,[]):
            if liquidated: break
            if len(positions)>=max_open: skipped["max_open"]+=1; continue
            if sum(p["symbol"]==r["symbol"] for p in positions)>=max_per_symbol: skipped["symbol_limit"]+=1; continue
            state=equity_state(cash,positions,marks,brackets,t,adverse=False,price_field="open") if positions else {"equity":cash,"initial_margin":0.0,"gross_notional":0.0}
            if state["equity"]<=0: skipped["nonpositive_equity"]+=1; continue
            risk_cash=state["equity"]*risk_fraction
            stop_distance=1.5*r["atr"]
            qty=risk_cash/stop_distance
            notional=qty*r["entry_fill"]
            if (sum(p["risk_cash"] for p in positions)+risk_cash)>state["equity"]*max_portfolio_risk+1e-12:
                skipped["risk_cap"]+=1; continue
            if (state["gross_notional"]+notional)>state["equity"]*max_gross_leverage+1e-12:
                skipped["gross_exposure_cap"]+=1; continue
            if (state["initial_margin"]+notional/leverage)>state["equity"]*max_margin_utilization+1e-12:
                skipped["initial_margin_cap"]+=1; continue
            key=(r["symbol"],r["side"],int(r["signal_time_ms"]))
            fee=r["entry_fee_per_unit"]*qty
            cash-=fee
            entry_fee_cash[key]=-fee
            funding_cash[key]=0.0
            positions.append({**r,"key":key,"qty":qty,"risk_cash":risk_cash,"leverage":leverage,
                "notional_at_entry":notional,"entry_fee_cash":-fee,"funding_cash":0.0})
            # The frozen label includes settlement at entry_time_ms; apply that timestamp to the new leg too.
            for fund_symbol,fund_rate,fund_mark in fund.get(t,[]):
                if fund_symbol!=r["symbol"]: continue
                exit_open=int(r["exit_time_ms"])-(BAR_MS-1)
                reason=str(r.get("exit_reason","")).lower()
                if t==exit_open and reason in ("stop_loss","take_profit"): continue
                direction=1 if r["side"]=="LONG" else -1
                amount=-direction*qty*fund_mark*fund_rate
                cash+=amount; funding_cash[key]=funding_cash.get(key,0.0)+amount
                funding_count[key]+=1
        # Stress the new entries against this bar's adverse mark extremes before close MTM.
        if positions:
            state=equity_state(cash,positions,marks,brackets,t,adverse=True)
            if state["equity"]<=state["maintenance"]:
                for p in list(positions):
                    bar=marks[p["symbol"]][t]; price=bar["low"] if p["side"]=="LONG" else bar["high"]
                    direction=1 if p["side"]=="LONG" else -1
                    gross=direction*p["qty"]*(price-p["entry_fill"])
                    fee=abs(p["qty"]*price)*liquidation_fee_bps/10000
                    cash+=gross-fee
                    closed.append({**p,"exit_time_ms":t,"exit_price":price,"realized_pnl":gross-fee,
                                   "exit_reason":"ENTRY_BAR_MAINTENANCE_BREACH","liquidation_fee":fee})
                positions=[]; liquidated=True
                curve.append({"time_ms":t,"phase":"liquidation","equity":cash,"cash":cash,"upnl":0.0,"maintenance":0.0,
                              "initial_margin":0.0,"gross_notional":0.0,"gross_leverage":0.0})
                break
        # Update mark-to-market at the candle close. Exact mark candle is required for each open leg.
        if positions:
            state=equity_state(cash,positions,marks,brackets,t,adverse=False)
            if state["equity"]<=0:
                for p in list(positions):
                    bar=marks[p["symbol"]][t]; price=bar["low"] if p["side"]=="LONG" else bar["high"]
                    direction=1 if p["side"]=="LONG" else -1
                    gross=direction*p["qty"]*(price-p["entry_fill"])
                    fee=abs(p["qty"]*price)*liquidation_fee_bps/10000
                    cash+=gross-fee
                    closed.append({**p,"exit_time_ms":t,"exit_price":price,"realized_pnl":gross-fee,
                                   "exit_reason":"EQUITY_NONPOSITIVE_STRESS_LIQUIDATION","liquidation_fee":fee})
                positions=[]; liquidated=True
                curve.append({"time_ms":t,"equity":cash,"cash":cash,"upnl":0.0,"maintenance":0.0,
                              "initial_margin":0.0,"gross_notional":0.0,"gross_leverage":0.0})
                break
            curve.append({"time_ms":t,"phase":"mark_close",**state,"cash":cash})
        else:
            curve.append({"time_ms":t,"phase":"mark_close","equity":cash,"cash":cash,"upnl":0.0,"maintenance":0.0,"initial_margin":0.0,"gross_notional":0.0,"gross_leverage":0.0})
        for r in exits.get(t,[]):
            p=next((x for x in positions if x["key"]==(r["symbol"],r["side"],int(r["signal_time_ms"]))),None)
            if p is None: continue
            if funding_count[p["key"]] != int(r["funding_events_applied"]):
                raise ValueError(f"funding event count mismatch for {p['key']}: simulated={funding_count[p['key']]} label={r['funding_events_applied']}")
            simulated_funding_per_unit=funding_cash.get(p["key"],0.0)/p["qty"]
            if not math.isclose(simulated_funding_per_unit,float(r["funding_cashflow_per_unit"]),rel_tol=0,abs_tol=1e-8):
                raise ValueError(f"funding cashflow mismatch for {p['key']}: simulated={simulated_funding_per_unit} label={r['funding_cashflow_per_unit']}")
            total_net=r["net_r"]*p["risk_cash"]
            already=entry_fee_cash.get(p["key"],0.0)+funding_cash.get(p["key"],0.0)
            cash+=total_net-already
            positions.remove(p)
            closed.append({**p,"exit_time_ms":int(r["exit_time_ms"]),"exit_price":r["exit_fill"],"realized_pnl":total_net,
                           "exit_reason":r.get("exit_reason","LABEL_EXIT"),"net_r":r["net_r"]})
            if curve:
                post=equity_state(cash,positions,marks,brackets,t,adverse=False) if positions else {
                    "equity":cash,"upnl":0.0,"maintenance":0.0,"initial_margin":0.0,
                    "gross_notional":0.0,"gross_leverage":0.0}
                curve.append({"time_ms":t,"phase":"post_exit",**post,"cash":cash})
    if positions and not liquidated:
        raise ValueError("simulation ended with open positions; mark coverage/exit processing incomplete")
    return {"ending_equity":cash,"total_return_pct":(cash/starting_equity-1)*100,
      "liquidated":liquidated,"trades_closed":len(closed),"skipped":dict(skipped),
      "closed":closed,"equity_curve":curve,"funding_status":funding_status}

def block_bootstrap(curve,reps=2000,block_days=28,seed=20261201):
    # Sample contiguous 15m equity-return blocks, preserving short-range dependence.
    points=sorted({int(x["time_ms"])//BAR_MS:x["equity"] for x in curve}.items())
    if len(points)<block_days*24*4: return {"status":"INSUFFICIENT_MARK_BARS","n_bars":len(points)}
    np_returns=[0.0]
    for i in range(1,len(points)):
        prev=points[i-1][1]; curr=points[i][1]
        np_returns.append(curr/prev-1 if prev>0 else -1.0)
    block=block_days*24*4; n=len(np_returns); rng=random.Random(seed); totals=[]
    for _ in range(reps):
        sample=[]
        while len(sample)<n:
            start=rng.randrange(n)
            sample.extend(np_returns[(start+j)%n] for j in range(block))
        eq=1.0
        for ret in sample[:n]: eq*=max(0.0,1+ret)
        totals.append((eq-1)*100)
    totals.sort()
    return {"status":"OK","method":"CIRCULAR_15M_BLOCK_BOOTSTRAP","block_days":block_days,
      "repetitions":reps,"return_pct_ci95":[totals[int(.025*(reps-1))],totals[int(.975*(reps-1))]]}

def main():
    ap=argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--predictions",required=True,type=Path); ap.add_argument("--labels",required=True,type=Path)
    ap.add_argument("--mark-manifest",required=True,type=Path); ap.add_argument("--funding-csv",required=True,type=Path)
    ap.add_argument("--brackets-manifest",required=True,type=Path); ap.add_argument("--output-dir",required=True,type=Path)
    ap.add_argument("--starting-equity",type=float,default=10000)
    ap.add_argument("--risk-per-trade",type=float,default=.005)
    ap.add_argument("--leverage",type=float,required=True)
    ap.add_argument("--max-open",type=int,default=4); ap.add_argument("--max-per-symbol",type=int,default=1)
    ap.add_argument("--max-portfolio-risk",type=float,default=.02); ap.add_argument("--max-gross-leverage",type=float,default=3.0)
    ap.add_argument("--max-margin-utilization",type=float,default=.8); ap.add_argument("--liquidation-fee-bps",type=float,default=10)
    ap.add_argument("--funding-status",default="hash-attested / not independently settlement-reconciled")
    ap.add_argument("--bootstrap-reps",type=int,default=2000); ap.add_argument("--block-days",type=int,default=28)
    a=ap.parse_args()
    if (not math.isfinite(a.starting_equity) or a.starting_equity<=0
        or not 0<a.risk_per_trade<1 or a.leverage<1 or a.max_open<1 or a.max_per_symbol<1
        or not a.risk_per_trade<=a.max_portfolio_risk<1
        or a.max_gross_leverage<1 or not 0<a.max_margin_utilization<=1
        or a.liquidation_fee_bps<0 or a.bootstrap_reps<100 or a.block_days<1):
        ap.error("invalid capital, risk, leverage, exposure, margin, fee or bootstrap settings")
    rows=load_joined(a.predictions,a.labels); marks=load_marks(a.mark_manifest)
    funding=load_funding(a.funding_csv); brackets=load_brackets(a.brackets_manifest)
    for r in rows:
        if r["symbol"] not in marks or r["symbol"] not in brackets: raise ValueError(f"missing marks/brackets for {r['symbol']}")
    a.output_dir.mkdir(parents=True,exist_ok=True)
    report={"schema_version":1,"locked_holdout_accessed":False,
      "funding_status":a.funding_status,"selection":"existing OOS selected flag; no threshold retuning",
      "assumptions":{"margin_mode":"CROSSED portfolio maintenance stress approximation",
        "qty":"risk_cash / (1.5 * ATR); ATR and net_r use label's frozen 1.5 ATR R unit",
        "net_pnl_at_label_exit":"net_r * risk_cash; net_r includes round-trip costs and applied funding",
        "intratrade_equity":"mark-price OHLC UPNL plus funding settlements; entry fee deducted at entry",
        "maintenance":"sum(max(notional*MMR-cum,0)) using dated point-in-time tier manifest",
        "liquidation":"if adverse candle extreme makes equity <= maintenance, close all legs at adverse extreme plus configured liquidation fee",
        "limits":"max open, per-symbol, aggregate R risk, gross leverage and initial-margin utilization",
        "limitations":["bar-level liquidation stress is conservative but not exchange tick engine",
          "must provide complete 15m mark bars, dated maintenance tiers and funding archive",
          "funding archive remains hash-attested and not independently settlement-reconciled",
          "not live trading; no holdout used"]}}
    strategies={"selected":[r for r in rows if r["selected"]],"all_oos":[r for r in rows]}
    for name,sub in strategies.items():
        sim=simulate(sub,marks,funding,brackets,starting_equity=a.starting_equity,risk_fraction=a.risk_per_trade,
          leverage=a.leverage,max_open=a.max_open,max_per_symbol=a.max_per_symbol,
          max_portfolio_risk=a.max_portfolio_risk,max_gross_leverage=a.max_gross_leverage,
          max_margin_utilization=a.max_margin_utilization,liquidation_fee_bps=a.liquidation_fee_bps,
          funding_status=a.funding_status)
        curve=sim.pop("equity_curve"); closed=sim.pop("closed")
        sim["block_bootstrap"]=block_bootstrap(curve,a.bootstrap_reps,a.block_days)
        if curve:
            eq=[float(x["equity"]) for x in curve]
            peaks=[]; peak=eq[0]
            for value in eq:
                peak=max(peak,value); peaks.append(peak)
            sim["max_drawdown_pct"]=min((value/p-1 for value,p in zip(eq,peaks)),default=0.0)*100
            sim["max_gross_leverage_observed"]=max((float(x.get("gross_leverage",0)) for x in curve),default=0.0)
            sim["max_maintenance_to_equity_pct"]=max((float(x.get("maintenance",0))/float(x["equity"])*100 for x in curve if float(x["equity"])>0),default=0.0)
        per_group=defaultdict(lambda:{"trades":0,"realized_pnl":0.0,"net_r_sum":0.0,"net_r_count":0,"liquidations":0})
        for trade in closed:
            g=per_group[(trade["symbol"],trade["side"])]
            g["trades"]+=1; g["realized_pnl"]+=float(trade["realized_pnl"])
            if trade.get("net_r") is not None:
                g["net_r_sum"]+=float(trade["net_r"]); g["net_r_count"]+=1
            if "LIQUIDATION" in str(trade.get("exit_reason","")): g["liquidations"]+=1
        sim["per_symbol_direction"]={}
        for (symbol,side),g in sorted(per_group.items()):
            sim["per_symbol_direction"][f"{symbol}:{side}"]={
                "trades":g["trades"],"realized_pnl":g["realized_pnl"],
                "mean_net_r":g["net_r_sum"]/g["net_r_count"] if g["net_r_count"] else None,
                "liquidations":g["liquidations"]}
        report[name]=sim
        with (a.output_dir/f"{name}_equity_curve.csv").open("w",newline="",encoding="utf-8") as f:
            w=csv.DictWriter(f,fieldnames=sorted({k for row in curve for k in row}));w.writeheader();w.writerows(curve)
        with (a.output_dir/f"{name}_trades.csv").open("w",newline="",encoding="utf-8") as f:
            w=csv.DictWriter(f,fieldnames=sorted({k for row in closed for k in row}));w.writeheader();w.writerows(closed)
        folds={}
        for fold in sorted({r["fold"] for r in sub}):
            fm=simulate([r for r in sub if r["fold"]==fold],marks,funding,brackets,
              starting_equity=a.starting_equity,risk_fraction=a.risk_per_trade,leverage=a.leverage,
              max_open=a.max_open,max_per_symbol=a.max_per_symbol,max_portfolio_risk=a.max_portfolio_risk,
              max_gross_leverage=a.max_gross_leverage,max_margin_utilization=a.max_margin_utilization,
              liquidation_fee_bps=a.liquidation_fee_bps,funding_status=a.funding_status)
            fold_curve=fm["equity_curve"]
            fold_eq=[float(x["equity"]) for x in fold_curve]
            fold_peak=fold_eq[0] if fold_eq else a.starting_equity
            fold_dd=0.0
            for value in fold_eq:
                fold_peak=max(fold_peak,value)
                fold_dd=min(fold_dd,value/fold_peak-1 if fold_peak>0 else -1.0)
            folds[fold]={k:v for k,v in fm.items() if k not in ("closed","equity_curve")}
            folds[fold]["max_drawdown_pct"]=fold_dd*100
            folds[fold]["max_gross_leverage_observed"]=max((float(x.get("gross_leverage",0)) for x in fold_curve),default=0.0)
        report[name]["per_fold"]=folds
    (a.output_dir/"portfolio_mtm_report.json").write_text(json.dumps(report,indent=2,allow_nan=False)+"\n",encoding="utf-8")
    print(json.dumps({k:v for k,v in report.items() if k in ("selected","all_oos","funding_status")},indent=2))
if __name__=="__main__": main()
