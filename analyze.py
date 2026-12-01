#!/usr/bin/env python3
"""
Find unusual short-dated options buying before market-moving events.

Reads what collect.py downloaded and writes a report plus CSV tables to
<data_dir>/report/.  Needs pandas and numpy (pip install pandas numpy).

  python analyze.py config_NVDA.json

How the noise is filtered (all thresholds live in the config file):
  1. Comparable-contract baseline. A contract's daily volume is compared with
     contracts of the same side (call/put), days to expiry and moneyness bin
     on ordinary days over the previous `baseline_days` trading days, using
     only data available before that day. "Extreme" means volume at least
     `extreme_multiple` x the `extreme_quantile` of that baseline, in a cheap
     contract (price <= `max_price`) with at least `min_contract_premium`
     dollars traded. The score of a contract-day is volume / threshold, so a
     single large bet in a normally quiet contract stands out even when far
     bigger, ordinary trading happens near the money.
  2. Scheduled catalysts removed. Days around earnings, CPI, FOMC and
     pre-announced presidential trips are excluded from baselines and from
     signal detection, because speculative buying before them is normal.
  3. Options must lead the stock. A signal needs a contract scoring at least
     `signal_ratio` on a day when the stock had not already moved the bet's
     way (calls: return z < `quiet_stock_z`; puts: return z > -`quiet_stock_z`).
     Buying after the stock moved your way is reaction, not anticipation.
  4. Placebo test. Each event's pre-event buying is ranked against the same
     statistic computed before every ordinary day in the sample, giving an
     empirical p-value.
"""
import argparse
import csv
import datetime as dt
import glob
import json
import math
import os

import numpy as np
import pandas as pd

UNSCHEDULED = ("presidential", "government", "news")


# ----------------------------------------------------------------- loading
def load_config(path):
    with open(path, encoding="utf-8") as f:
        cfg = json.load(f)
    base = os.path.dirname(os.path.abspath(path))
    cfg["_base"] = base
    cfg["_data"] = os.path.join(base, cfg["data_dir"])
    return cfg


def load_underlying(cfg):
    with open(os.path.join(cfg["_data"], "underlying.json"), encoding="utf-8") as f:
        u = pd.DataFrame(json.load(f))
    u["date"] = pd.to_datetime(u["t"], unit="ms").dt.normalize()
    u = u.sort_values("date").reset_index(drop=True)
    u["ret"] = u["c"].pct_change()
    u["dollar_vol"] = u["v"] * u.get("vw", u["c"])
    u["i"] = np.arange(len(u))
    return u[["date", "i", "o", "h", "l", "c", "v", "ret", "dollar_vol"]]


def load_events(cfg, und):
    rows = []
    for rel in cfg.get("events_files", []):
        p = os.path.join(cfg["_base"], rel)
        if os.path.exists(p):
            with open(p, encoding="utf-8") as f:
                rows += [r for r in csv.DictReader(f) if r.get("date")]
    ev = pd.DataFrame(rows)
    if ev.empty:
        return ev
    ev["date"] = pd.to_datetime(ev["date"])
    days = und["date"].values
    # first trading day on or after the event date
    ev["i"] = np.searchsorted(days, ev["date"].values, side="left")
    ev = ev[ev["i"] < len(und)].copy()
    ev["tday"] = und["date"].values[ev["i"].values]
    return ev.reset_index(drop=True)


def load_panel(cfg, und):
    files = glob.glob(os.path.join(cfg["_data"], "aggs", "*.json"))
    if not files:
        raise SystemExit("No downloaded contracts found. Run collect.py first.")
    day_i = {d: i for d, i in zip(und["date"], und["i"])}
    days = und["date"].values
    recs = []
    for fp in files:
        with open(fp, encoding="utf-8") as f:
            js = json.load(f)
        c = js["contract"]
        exp = pd.Timestamp(c["expiration_date"])
        exp_i = int(np.searchsorted(days, exp.to_datetime64(), side="right")) - 1
        f_i = day_i.get(pd.Timestamp(c["from"]))
        if f_i is None:
            f_i = int(np.searchsorted(days, pd.Timestamp(c["from"]).to_datetime64(), side="left"))
        bars = {}
        for b in js.get("results") or []:
            bd = pd.Timestamp(b["t"], unit="ms").normalize()
            if bd in day_i:
                bars[day_i[bd]] = b
        for i in range(f_i, min(exp_i, len(und) - 1) + 1):
            b = bars.get(i, {})
            recs.append((c["ticker"], c["contract_type"], float(c["strike_price"]), exp, exp_i, i,
                         float(b.get("v", 0) or 0), b.get("vw"), b.get("o"), b.get("h"),
                         b.get("l"), b.get("c"), b.get("n", 0)))
    p = pd.DataFrame(recs, columns=["ticker", "side", "K", "exp", "exp_i", "i", "v", "vw",
                                    "o", "h", "l", "c", "n"])
    for col in ("vw", "o", "h", "l", "c"):
        p[col] = pd.to_numeric(p[col], errors="coerce")
    p = p.merge(und[["i", "date"]], on="i", how="left")
    close = und.set_index("i")["c"]
    p["S_prev"] = (p["i"] - 1).map(close)
    p["S_exp"] = p["exp_i"].map(close)
    p["dte"] = p["exp_i"] - p["i"]
    call = p["side"] == "call"
    p["otm"] = np.where(call, p["K"] / p["S_prev"] - 1.0, 1.0 - p["K"] / p["S_prev"])
    p["premium"] = p["v"] * p["vw"].fillna(0) * 100.0
    p["intrinsic_exp"] = np.where(call, (p["S_exp"] - p["K"]).clip(lower=0), (p["K"] - p["S_exp"]).clip(lower=0))
    # best price reachable after the trade day, up to expiry
    p = p.sort_values(["ticker", "i"]).reset_index(drop=True)
    p["fwd_max_h"] = (p.groupby("ticker")["h"]
                      .transform(lambda s: s[::-1].cummax()[::-1].shift(-1)))
    return p


# ------------------------------------------------------------ classification
def classify_days(cfg, und, ev):
    a = cfg["analysis"]
    n = len(und)
    sched = np.zeros(n, dtype=bool)
    sched_label = [""] * n
    quarantine = np.zeros(n, dtype=bool)
    for _, e in ev.iterrows():
        k = e["kind"]
        i = int(e["i"])
        if k in a["exclusion_windows"]:
            lo, hi = a["exclusion_windows"][k]
            for j in range(max(0, i + lo), min(n, i + hi + 1)):
                sched[j] = True
                sched_label[j] = (sched_label[j] + "; " if sched_label[j] else "") + f"{k}: {e['title']}"
        elif k in UNSCHEDULED:
            lo, hi = a["event_quarantine"]
            for j in range(max(0, i + lo), min(n, i + hi + 1)):
                quarantine[j] = True
    return sched, sched_label, quarantine


def stock_z(und, clean, a):
    """Return z of each day's stock return vs prior clean days."""
    r = und["ret"].values
    out = np.full(len(r), np.nan)
    for t in range(len(r)):
        lo = max(0, t - a["baseline_days"])
        pool = [r[j] for j in range(lo, t) if clean[j] and not math.isnan(r[j])]
        if len(pool) >= a["min_baseline_days"] and not math.isnan(r[t]):
            sd = float(np.std(pool, ddof=1))
            out[t] = r[t] / sd if sd > 0 else np.nan
    return out


# ------------------------------------------------------------------ analysis
def run(cfg):
    a = cfg["analysis"]
    out_dir = os.path.join(cfg["_data"], "report")
    os.makedirs(out_dir, exist_ok=True)

    und = load_underlying(cfg)
    ev = load_events(cfg, und)
    p = load_panel(cfg, und)
    sched, sched_label, quarantine = classify_days(cfg, und, ev)

    # universe: short-dated, out of the money
    U = p[(p["dte"] >= a["dte_min"]) & (p["dte"] <= a["dte_max"]) &
          (p["otm"] >= a["otm_min"]) & (p["otm"] <= a["otm_max"])].copy()
    U["otm_bin"] = pd.cut(U["otm"], bins=a["otm_bins"], include_lowest=True).astype(str)
    U["cell"] = U["side"] + "|" + U["dte"].astype(str) + "|" + U["otm_bin"]

    # days with too little data (e.g. after an --only-events download) are not used for baselines
    per_day = U.groupby("i").size().reindex(und["i"], fill_value=0).values
    has_data = per_day >= 20
    clean = (~sched) & (~quarantine) & has_data
    und["stock_z"] = stock_z(und, clean, a)

    # comparable-contract baseline, computed day by day from prior clean days only
    U["thresh"] = np.nan
    U["z"] = np.nan
    U["logv"] = np.log1p(U["v"])
    for t in sorted(U["i"].unique()):
        lo = t - a["baseline_days"]
        pool_days = [j for j in range(max(0, lo), t) if clean[j]]
        if len(pool_days) < a["min_baseline_days"]:
            continue
        pool = U[U["i"].isin(pool_days)]
        g = pool.groupby("cell")
        # a cell needs enough ordinary observations before its extreme quantile means anything
        q = g["v"].quantile(a["extreme_quantile"]).where(g.size() >= a.get("min_cell_obs", 20))
        mu = g["logv"].mean()
        sd = g["logv"].std()
        m = U["i"] == t
        cells = U.loc[m, "cell"]
        U.loc[m, "thresh"] = (cells.map(q).clip(lower=1) * a["extreme_multiple"]).values
        U.loc[m, "z"] = ((U.loc[m, "logv"] - cells.map(mu)) / cells.map(sd).replace(0, np.nan)).values

    U["ratio"] = U["v"] / U["thresh"]
    U["eligible"] = (U["premium"] >= a["min_contract_premium"]) & (U["vw"] <= a["max_price"]) & (U["v"] > 0)
    U["score"] = U["ratio"].where(U["eligible"])
    U["flag"] = U["eligible"] & (U["ratio"] >= 1.0)

    # per day and side
    idx = pd.MultiIndex.from_product([und["i"], ["call", "put"]], names=["i", "side"])
    fl = U[U["flag"]]
    D = pd.DataFrame(index=idx)
    D["flag_premium"] = fl.groupby(["i", "side"])["premium"].sum()
    D["flag_n"] = fl.groupby(["i", "side"]).size()
    D["universe_premium"] = U.groupby(["i", "side"])["premium"].sum()
    D["max_score"] = U.groupby(["i", "side"])["score"].max()
    D = D.fillna({"flag_premium": 0.0, "flag_n": 0, "universe_premium": 0.0, "max_score": 0.0}).reset_index()
    D["flag_n"] = D["flag_n"].astype(int)
    D = D.merge(und[["i", "date", "c", "ret", "stock_z"]], on="i", how="left")
    D["scheduled"] = D["i"].map(lambda j: bool(sched[j]))
    D["has_data"] = D["i"].map(lambda j: bool(has_data[j]))
    D["signal"] = ((D["max_score"] >= a["signal_ratio"]) & not_reacting(D["side"], D["stock_z"], a["quiet_stock_z"])
                   & (~D["scheduled"]) & D["has_data"])

    # forward moves for every day: next 1-3 trading days, in stock-return z units
    sz = und["stock_z"].values
    def fwd_best(j, sign):
        vals = [sz[k] * sign for k in range(j + 1, min(len(sz), j + 4)) if not math.isnan(sz[k])]
        return max(vals) if vals else np.nan
    D["fwd_move_z"] = [fwd_best(j, 1 if s == "call" else -1) for j, s in zip(D["i"], D["side"])]

    # events within the next 3 trading days of each day
    ev_by_i = {}
    for _, e in ev[ev["kind"].isin(UNSCHEDULED)].iterrows():
        ev_by_i.setdefault(int(e["i"]), []).append(f"{e['kind']}: {e['title']}")
    D["next_event"] = [next((f"{und['date'][k].date()} {t}" for k in range(j + 1, j + 4)
                             for t in ev_by_i.get(k, [])), "") for j in D["i"]]

    pw = a["pre_window"]
    base_ok = set(U.loc[U["thresh"].notna(), "i"].unique())
    # A bet counts toward an event only if (1) its contract expires on or after the event day, so it
    # could profit from it, and (2) the stock had not already moved the bet's way that day (that
    # would be reaction, not anticipation).
    szmap = und.set_index("i")["stock_z"]
    U["stock_z"] = U["i"].map(szmap)
    U["not_reacting"] = not_reacting(U["side"], U["stock_z"], a["quiet_stock_z"])
    Ue = U[U["score"].notna() & U["not_reacting"]]
    by_day = {k: g for k, g in Ue.groupby("i")}
    by_day_all = {k: g for k, g in U[U["flag"]].groupby("i")}
    def pre_rows(j, side, src):
        parts = [src[k] for k in range(j - pw, j) if k in src]
        if not parts:
            return None
        g = pd.concat(parts)
        return g[(g["side"] == side) & (g["exp_i"] >= j)]
    def pre_stat(j, side):
        """Strongest single contract (volume / threshold) in the days before j that could profit from j."""
        g = pre_rows(j, side, by_day)
        return float(g["score"].max()) if g is not None and len(g) else 0.0
    def pre_prem(j, side):
        g = pre_rows(j, side, by_day_all)
        return float(g["premium"].sum()) if g is not None and len(g) else 0.0

    # placebo pool: ordinary days whose whole window is clean and has a baseline
    placebo = []
    for j in range(len(und)):
        if j - pw < 0 or j + 1 >= len(und):
            continue
        if not all(clean[k] for k in range(j - pw, j + 2)):
            continue
        if any(math.isnan(sz[k]) for k in range(j - pw, j + 1)):
            continue
        side = "call" if und["ret"][j] > 0 else "put"
        placebo.append(pre_stat(j, side))
    placebo = np.array(placebo)

    # event results
    er = []
    flagged_rows = []
    for _, e in ev[ev["kind"].isin(UNSCHEDULED)].iterrows():
        j = int(e["i"])
        r = und["ret"][j]
        side = "call" if r > 0 else "put"
        has_base = any(k in base_ok for k in range(j - pw, j))
        s = pre_stat(j, side) if has_base else np.nan
        s_other = pre_stat(j, "put" if side == "call" else "call") if has_base else np.nan
        s_prem = pre_prem(j, side)
        pval = ((1 + int((placebo >= s).sum())) / (1 + len(placebo))
                if (len(placebo) >= 20 and has_base) else np.nan)
        conf_labels = sorted({sched_label[k] for k in range(max(0, j - pw), min(len(und), j + 2)) if sched[k]})
        conf = bool(conf_labels)
        cover = all(has_data[k] for k in range(max(0, j - pw), j))
        pre = U[(U["i"] >= j - pw) & (U["i"] < j) & (U["side"] == side) & (U["v"] > 0) & (U["exp_i"] >= j)]
        top = pre.sort_values(["ratio", "premium"], ascending=False, na_position="last").head(5)
        tops = []
        for _, c in top.iterrows():
            tops.append(f"{c['ticker']} {c['date'].date()} v={int(c['v'])} @{c['vw']:.2f}"
                        + (f" x{c['ratio']:.1f}" if pd.notna(c['ratio']) else ""))
            flagged_rows.append({"event_date": str(e["tday"])[:10], "option_ticker": c["ticker"],
                                 "date": str(c["date"].date()), "side": c["side"], "strike": c["K"],
                                 "expiry": str(c["exp"].date()), "dte": int(c["dte"]),
                                 "otm_pct": round(100 * c["otm"], 1), "volume": int(c["v"]),
                                 "vwap": c["vw"], "premium": round(c["premium"]),
                                 "vs_threshold": round(c["ratio"], 2) if pd.notna(c["ratio"]) else "",
                                 "flagged": bool(c["flag"]),
                                 "best_multiple_after": round(c["fwd_max_h"] / c["vw"], 1) if c["vw"] and pd.notna(c["fwd_max_h"]) else "",
                                 "multiple_at_expiry": round(c["intrinsic_exp"] / c["vw"], 1) if c["vw"] and pd.notna(c["intrinsic_exp"]) else ""})
        er.append({"event_day": str(e["tday"])[:10], "kind": e["kind"], "title": e["title"],
                   "stock_move_pct": round(100 * r, 2) if pd.notna(r) else "",
                   "move_z": round(sz[j], 1) if not math.isnan(sz[j]) else "",
                   "side_checked": side,
                   "pre_max_score": round(s, 2) if pd.notna(s) else "",
                   "other_side_max_score": round(s_other, 2) if pd.notna(s_other) else "",
                   "pre_flag_premium": round(s_prem),
                   "p_value": round(pval, 3) if pd.notna(pval) else "",
                   "confounded_by_schedule": conf, "scheduled_in_window": " | ".join(conf_labels),
                   "data_complete": cover,
                   "top_pre_event_contracts": " | ".join(tops)})
    ER = pd.DataFrame(er)

    # signal days and their track record
    S = D[D["signal"]].sort_values("max_score", ascending=False).copy()
    base = D[(~D["scheduled"]) & D["has_data"] & D["stock_z"].notna()]
    base_rate = float((base["fwd_move_z"] >= 2).mean()) if len(base) else np.nan
    hit_rate = float((S["fwd_move_z"] >= 2).mean()) if len(S) else np.nan

    # biggest swings (original question): entry at the day's average price, best later high
    T = p[(p["v"] > 0) & (p["premium"] >= a["swing_min_premium"]) & (p["dte"] >= 1) &
          p["vw"].notna() & (p["vw"] > 0) & p["fwd_max_h"].notna()].copy()
    T["multiple"] = T["fwd_max_h"] / T["vw"]
    T = T.sort_values("multiple", ascending=False).drop_duplicates("ticker").head(a["top_n"])
    T["near_event"] = [next((f"{und['date'][k].date()} {t}" for k in range(j, j + 4)
                             for t in ev_by_i.get(k, [])), "") for j in T["i"]]
    T["scheduled_nearby"] = [("; ".join(sorted(set(sched_label[k] for k in range(j, min(len(und), j + 4)) if sched_label[k]))))
                             for j in T["i"]]

    # ------------------------------------------------------------- outputs
    D.to_csv(os.path.join(out_dir, "daily_by_side.csv"), index=False)
    ER.to_csv(os.path.join(out_dir, "event_results.csv"), index=False)
    S.to_csv(os.path.join(out_dir, "signal_days.csv"), index=False)
    pd.DataFrame(flagged_rows).to_csv(os.path.join(out_dir, "pre_event_contracts.csv"), index=False)
    T[["ticker", "side", "K", "exp", "date", "dte", "otm", "v", "vw", "premium", "fwd_max_h", "multiple",
       "near_event", "scheduled_nearby"]].to_csv(os.path.join(out_dir, "biggest_swings.csv"), index=False)
    minute = {(r["option_ticker"], r["date"]) for r in flagged_rows}
    # for news that broke during the session, the event day itself also needs a minute-level look
    for _, e in ev[ev["kind"].isin(UNSCHEDULED)].iterrows():
        if str(e.get("time_et", "")).strip().lower() in ("pre-market", "weekend", "after-close"):
            continue
        j = int(e["i"])
        side = "call" if und["ret"][j] > 0 else "put"
        day = U[(U["i"] == j) & (U["side"] == side) & (U["v"] > 0)]
        for _, c in day.sort_values(["ratio", "premium"], ascending=False, na_position="last").head(5).iterrows():
            minute.add((c["ticker"], str(c["date"].date())))
    minute = sorted(minute)
    with open(os.path.join(out_dir, "flagged_for_minute.csv"), "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["option_ticker", "date"])
        w.writerows(minute)

    trades, grid, checks, verdict, bt = backtest(cfg, U, p, D, a)
    trades.to_csv(os.path.join(out_dir, "trades.csv"), index=False)
    grid.to_csv(os.path.join(out_dir, "tuning_grid.csv"), index=False)
    with open(os.path.join(out_dir, "verdict.json"), "w", encoding="utf-8") as f:
        json.dump({"verdict": verdict, "checks": [{"check": c[0], "result": c[1], "detail": c[2]} for c in checks]},
                  f, indent=2)

    write_report(cfg, out_dir, und, U, D, ER, S, T, placebo, base_rate, hit_rate, has_data,
                 checks=checks, verdict=verdict, bt=bt)
    print(f"Report written to {out_dir}")
    return ER, S, T


# ------------------------------------------------------------------ backtest
BT_DEFAULTS = {"spread_penalty": 0.15, "tick": 0.01, "take_profit_multiple": 3.0, "stake": 1000,
               "split_date": "2026-09-01", "grid_signal_ratio": [2, 3, 5, 8],
               "grid_quiet_z": [1.5, 2.0, 3.0], "min_train_trades": 5,
               "min_cases": 20, "min_lift": 2.0, "max_p": 0.05}


def binom_tail(k, n, b):
    """P(X >= k) for X ~ Binomial(n, b)."""
    if n == 0 or b is None or math.isnan(b):
        return float("nan")
    b = min(max(b, 1e-12), 1 - 1e-12)
    return float(sum(math.comb(n, x) * b ** x * (1 - b) ** (n - x) for x in range(k, n + 1)))


def not_reacting(side, stock_z, quiet_z):
    """True unless the stock already moved the bet's way that day (calls on a big up day,
    puts on a big down day). A day with no baseline yet counts as reacting (excluded)."""
    sign = np.where(side == "call", 1.0, -1.0)
    return pd.Series((stock_z * sign) < quiet_z, index=side.index) & stock_z.notna()


def signal_mask(D, ratio, quiet_z):
    return ((D["max_score"] >= ratio) & not_reacting(D["side"], D["stock_z"], quiet_z)
            & (~D["scheduled"]) & D["has_data"])


def simulate(sig, U, bars, bt):
    """One trade per signal day and side: the highest-scoring cheap contract that day.
    same_day = buy at that day's closing trade (what intraday data would allow);
    next_day = buy at the next day's opening trade (what end-of-day data allows).
    Exit: first later day whose average price is >= take_profit_multiple x cost, else expiry value.
    Buying pays the spread penalty; selling gives it up."""
    pen, tick, tp = bt["spread_penalty"], bt["tick"], bt["take_profit_multiple"]
    elig = U[U["score"].notna()]
    rows = []
    for _, sday in sig.iterrows():
        t, side = int(sday["i"]), sday["side"]
        cand = elig[(elig["i"] == t) & (elig["side"] == side)]
        if cand.empty:
            continue
        c = cand.loc[cand["score"].idxmax()]
        b = bars.get(c["ticker"])
        if b is None:
            continue
        for mode in ("same_day", "next_day"):
            if mode == "same_day":
                ei, px = t, b.loc[t, "c"] if t in b.index else np.nan
            else:
                ei = t + 1
                px = b.loc[ei, "o"] if (ei in b.index and b.loc[ei, "v"] > 0) else np.nan
            rec = {"signal_date": str(sday["date"].date()), "mode": mode, "option_ticker": c["ticker"],
                   "side": side, "strike": c["K"], "expiry": str(c["exp"].date()), "score": round(c["score"], 2),
                   "fwd_move_z": sday["fwd_move_z"], "next_event": sday["next_event"]}
            if pd.isna(px) or px <= 0 or ei > c["exp_i"]:
                rows.append({**rec, "filled": False})
                continue
            cost = px * (1 + pen) + tick
            exit_px, exit_how, exit_day = None, "expiry", c["exp"]
            for k in range(ei + 1, int(c["exp_i"]) + 1):
                if k in b.index and b.loc[k, "v"] > 0 and pd.notna(b.loc[k, "vw"]):
                    sell = b.loc[k, "vw"] * (1 - pen) - tick
                    if sell >= tp * cost:
                        exit_px, exit_how, exit_day = sell, "take_profit", b.loc[k, "date"]
                        break
            if exit_px is None:
                intrinsic = c["intrinsic_exp"]
                exit_px = max(0.0, intrinsic * (1 - pen) - tick) if intrinsic > 0 else 0.0
            rows.append({**rec, "filled": True, "entry_price": round(px, 4), "cost": round(cost, 4),
                         "exit": exit_how, "exit_date": str(pd.Timestamp(exit_day).date()),
                         "exit_value": round(exit_px, 4), "net_return": exit_px / cost - 1})
    return pd.DataFrame(rows)


def perf(trades, mode, stake):
    if len(trades) == 0 or "mode" not in trades.columns:
        return {"n": 0}
    t = trades[(trades["mode"] == mode) & (trades["filled"] == True)]
    if len(t) == 0:
        return {"n": 0}
    r = t["net_return"].astype(float)
    best = r.max()
    return {"n": int(len(r)), "win_rate": float((r > 0).mean()), "mean": float(r.mean()),
            "median": float(r.median()), "mean_without_best": float(r.drop(r.idxmax()).mean()) if len(r) > 1 else float("nan"),
            "pnl": float((r * stake).sum()), "best": float(best)}


def backtest(cfg, U, p, D, a):
    bt = {**BT_DEFAULTS, **cfg.get("backtest", {})}
    bars = {tk: g.set_index("i") for tk, g in p.groupby("ticker")}
    split = pd.Timestamp(bt["split_date"])

    # checks 1-3: thresholds fixed in advance (the config values), whole sample
    sig = D[signal_mask(D, a["signal_ratio"], a["quiet_stock_z"])]
    trades = simulate(sig, U, bars, bt)
    base = D[(~D["scheduled"]) & D["has_data"] & D["stock_z"].notna() & D["fwd_move_z"].notna()]
    b_rate = float((base["fwd_move_z"] >= 2).mean()) if len(base) else float("nan")
    sv = sig[sig["fwd_move_z"].notna()]
    n, k = len(sv), int((sv["fwd_move_z"] >= 2).sum())
    hit = k / n if n else float("nan")
    lift = hit / b_rate if (n and b_rate and b_rate > 0) else float("nan")
    pval = binom_tail(k, n, b_rate) if n else float("nan")
    same = perf(trades, "same_day", bt["stake"])
    nxt = perf(trades, "next_day", bt["stake"])

    # check 4: tune on the first part, test once on the rest
    train_D, test_D = D[D["date"] < split], D[D["date"] >= split]
    grid = []
    for r in bt["grid_signal_ratio"]:
        for qz in bt["grid_quiet_z"]:
            tr = simulate(train_D[signal_mask(train_D, r, qz)], U, bars, bt)
            pf = perf(tr, "same_day", bt["stake"])
            grid.append({"signal_ratio": r, "quiet_stock_z": qz, **{f"train_{kk}": vv for kk, vv in pf.items()}})
    G = pd.DataFrame(grid)
    ok = G[G["train_n"] >= bt["min_train_trades"]] if len(G) else G
    chosen, test_pf, test_hit, test_base = None, {"n": 0}, float("nan"), float("nan")
    if len(ok):
        chosen = ok.sort_values(["train_mean", "train_n"], ascending=False).iloc[0]
        tsig = test_D[signal_mask(test_D, chosen["signal_ratio"], chosen["quiet_stock_z"])]
        test_pf = perf(simulate(tsig, U, bars, bt), "same_day", bt["stake"])
        tv = tsig[tsig["fwd_move_z"].notna()]
        test_hit = float((tv["fwd_move_z"] >= 2).mean()) if len(tv) else float("nan")
        tb = test_D[(~test_D["scheduled"]) & test_D["has_data"] & test_D["fwd_move_z"].notna()]
        test_base = float((tb["fwd_move_z"] >= 2).mean()) if len(tb) else float("nan")

    def yes(x):
        return "PASS" if x else "FAIL"

    def pc(x):
        return "n/a" if x is None or (isinstance(x, float) and math.isnan(x)) else f"{x:+.0%}"
    checks = [
        ("1. Enough cases", yes(n >= bt["min_cases"]),
         f"{n} flagged day(s) (need {bt['min_cases']})"),
        ("2. Better than chance", yes(n > 0 and lift >= bt["min_lift"] and pval < bt["max_p"]),
         f"big move after {hit:.0%} of flagged days vs {b_rate:.0%} of ordinary days "
         f"(lift {lift:.1f}x, need {bt['min_lift']}x; p = {pval:.3f}, need < {bt['max_p']})" if n else "no flagged days"),
        ("3. Profitable after costs", yes(same.get("n", 0) > 0 and same["mean"] > 0 and same["mean_without_best"] > 0),
         (f"same-day entry: {same['n']} trade(s), average {pc(same['mean'])}, without the best trade "
          f"{pc(same['mean_without_best'])}, wins {same['win_rate']:.0%}; next-day entry: "
          + (f"{nxt['n']} trade(s), average {pc(nxt['mean'])}" if nxt.get("n") else "no fills"))
         if same.get("n") else "no trades"),
        ("4. Holds on unseen data", yes(test_pf.get("n", 0) > 0 and test_pf["mean"] > 0 and test_hit > test_base),
         (f"tuned on data before {bt['split_date']} (ratio {chosen['signal_ratio']}, quiet z {chosen['quiet_stock_z']}); "
          f"after it: {test_pf['n']} trade(s), average {pc(test_pf['mean'])}, big move after {test_hit:.0%} vs {test_base:.0%}")
         if chosen is not None and test_pf.get("n") else
         (f"not enough trades before {bt['split_date']} to tune (need {bt['min_train_trades']})" if chosen is None
          else "no trades after the split date")),
    ]
    verdict = "PASS" if all(c[1] == "PASS" for c in checks) else "FAIL"
    return trades, G, checks, verdict, bt


def fmt_money(x):
    return f"${x:,.0f}"


def md_table(df, cols, headers):
    lines = ["| " + " | ".join(headers) + " |", "|" + "---|" * len(headers)]
    for _, r in df.iterrows():
        lines.append("| " + " | ".join(str(r[c]) for c in cols) + " |")
    return "\n".join(lines)


def write_report(cfg, out_dir, und, U, D, ER, S, T, placebo, base_rate, hit_rate, has_data,
                 checks=None, verdict=None, bt=None):
    a = cfg["analysis"]
    in_win = (und["date"] >= pd.Timestamp(cfg["start"])) & (und["date"] <= pd.Timestamp(cfg["end"]))
    cov = float(has_data[in_win.values].mean()) if in_win.any() else 0.0
    L = [f"# Pre-event options activity: {cfg['ticker']}",
         f"Window {cfg['start']} to {cfg['end']}. Contracts analysed: {U['ticker'].nunique():,}. "
         f"Trading days with enough data: {cov:.0%}. Ordinary days in the placebo pool: {len(placebo)}.", ""]
    if len(placebo) < 20:
        L += ["**Baselines are not available yet.** Too few ordinary days have data (this is normal after an "
              "`--only-events` download). Scores and p-values stay blank until the full download finishes; "
              "the tables below show raw activity only.", ""]
    if checks:
        L += ["## Would following these bets work?",
              f"**Overall: {verdict}.** All four checks must pass before paying for intraday data. "
              f"Costs assumed: buying pays {bt['spread_penalty']:.0%} + ${bt['tick']:.2f} over the trade price, "
              f"selling gives up the same. Exit: sell once the price reaches {bt['take_profit_multiple']:g}x cost, "
              "otherwise hold to expiry. Every trade counts, including the ones that expire worthless.", "",
              "| Check | Result | Detail |", "|---|---|---|"]
        L += [f"| {c[0]} | {c[1]} | {c[2]} |" for c in checks]
        L += ["", "Same-day entry assumes you see the buying during the day (needs intraday data) and buy at that "
              "day's last trade. Next-day entry is what end-of-day free data allows. Trades: `trades.csv`; "
              "tuning results: `tuning_grid.csv`.", ""]
    L += [
         "## Events",
         "`Strongest contract` is the largest volume, relative to its extreme-volume threshold, of any cheap "
         "short-dated out-of-the-money contract on the side that would profit from the event's move, in the "
         f"{a['pre_window']} trading days before it. Only contracts expiring on or after the event day count "
         "(they could profit from it), and only days when the stock had not already moved the bet's way "
         "(1.0 = at the threshold). `Confounded` means a scheduled catalyst fell in that window (details in "
         "`event_results.csv`). `p` is the share of ordinary days "
         "with at least as strong a reading beforehand (lower = more unusual). `Flagged $` is the money spent "
         "on contracts above their threshold.", ""]
    if len(ER):
        E2 = ER.copy()
        E2["pre_flag_premium"] = E2["pre_flag_premium"].map(fmt_money)
        L.append(md_table(E2, ["event_day", "kind", "stock_move_pct", "side_checked", "pre_max_score",
                               "pre_flag_premium", "p_value", "confounded_by_schedule", "data_complete"],
                          ["Day", "Kind", "Move %", "Side", "Strongest contract", "Flagged $", "p",
                           "Confounded", "Data OK"]))
        L += ["", "Top pre-event contracts for each event are in `event_results.csv` and `pre_event_contracts.csv`."]
    L += ["", "## Signal days (any date)",
          f"Days when some cheap short-dated contract traded at least {a['signal_ratio']}x its extreme-volume "
          "threshold, the stock had not already moved the bet's way, and no scheduled catalyst was near.", ""]
    if len(S):
        S2 = S.head(a["top_n"]).copy()
        S2["date"] = S2["date"].dt.date
        S2["flag_premium"] = S2["flag_premium"].map(fmt_money)
        S2["fwd_move_z"] = S2["fwd_move_z"].round(1)
        S2["max_score"] = S2["max_score"].round(1)
        L.append(md_table(S2, ["date", "side", "max_score", "flag_premium", "flag_n", "fwd_move_z", "next_event"],
                          ["Day", "Side", "Strongest contract", "Flagged $", "Contracts", "Best move next 3 days (z)",
                           "Event next 3 days"]))
    else:
        L.append("No signal days at the current thresholds.")
    L += ["", f"Signal days followed by a move of 2+ standard deviations in their direction within 3 days: "
          f"{hit_rate:.0%} (all ordinary days: {base_rate:.0%})." if not math.isnan(hit_rate) else
          f"Base rate of 2+ standard-deviation moves within 3 days: {base_rate:.0%}.", "",
          "## Biggest swings",
          "Best later price divided by the average price paid that day, one row per contract.", ""]
    if len(T):
        T2 = T.copy()
        T2["date"] = T2["date"].dt.date
        T2["exp"] = T2["exp"].dt.date
        T2["multiple"] = T2["multiple"].round(0).astype(int).map(lambda x: f"{x:,}x")
        T2["vw"] = T2["vw"].round(2)
        T2["premium"] = T2["premium"].map(fmt_money)
        L.append(md_table(T2, ["ticker", "date", "vw", "premium", "multiple", "near_event", "scheduled_nearby"],
                          ["Contract", "Bought", "Avg price", "Traded", "Best multiple", "Event within 3 days", "Scheduled nearby"]))
    L += ["", "## Limits",
          "- Free data has daily volume, not open interest, so it cannot show whether trades opened new positions.",
          "- Buyer identities are not public; this can flag timing, not people.",
          "- Few events means low statistical power; treat p-values as screening, not proof.",
          "- For news that broke during trading hours, run the minute pass (`flagged_for_minute.csv`) to see whether buying came before the headline."]
    with open(os.path.join(out_dir, "report.md"), "w", encoding="utf-8") as f:
        f.write("\n".join(L) + "\n")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("config")
    a = ap.parse_args()
    run(load_config(a.config))


if __name__ == "__main__":
    main()
