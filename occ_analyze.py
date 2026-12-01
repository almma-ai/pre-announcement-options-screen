#!/usr/bin/env python3
"""Event study on OCC public options volume.

Question: in the days before an unscheduled announcement, was customer volume in
the contracts that expire right after the announcement unusual for this stock?

For an event on trading day j and each pre-event day i = j-h (h = 1..pre_window):
  Y      = customer contracts traded on day i, on one side (calls or puts), in
           expirations from day j through day j + exp_window_tdays
  share  = Y / all customer contracts in this stock traded on day i
           (this adjusts for days when everything in the stock is busy)
  ratio  = share / median share for the same h over the prior `baseline_days`
           clean days (no earnings, macro or event windows)
Event score = the largest ratio over the pre-event days.
p-value     = share of ordinary days whose own score is at least as large
              (a placebo test against days with no catalyst).

Data: occ_collect.py compile output. Source to credit: OCC (theocc.com).
Usage:  python occ_analyze.py config_occ_NVDA.json
"""
import csv
import json
import math
import os
import sys

import numpy as np
import pandas as pd

UNSCHEDULED = ("presidential", "government", "news")
SIDE_NAME = {"C": "calls", "P": "puts"}


def load_config(path):
    with open(path, encoding="utf-8") as f:
        cfg = json.load(f)
    cfg["_base"] = os.path.dirname(os.path.abspath(path))
    cfg.setdefault("roots", [cfg["symbol"]])
    cfg["_dir"] = os.path.join(cfg["_base"], cfg.get("data_dir", "data/occ"), cfg["symbol"])
    return cfg


def load_data(cfg):
    sym = cfg["symbol"]
    p1 = os.path.join(cfg["_dir"], "occ_%s_by_expiration.csv" % sym)
    p2 = os.path.join(cfg["_dir"], "occ_%s_totals.csv" % sym)
    if not (os.path.exists(p1) and os.path.exists(p2)):
        raise SystemExit("Run: python occ_collect.py compile <config> first.")
    bx = pd.read_csv(p1, parse_dates=["date", "expiration"])
    tot = pd.read_csv(p2, parse_dates=["date"])
    bx = bx[bx["root"].isin(cfg["roots"])]
    tot = tot[tot["root"].isin(cfg["roots"])]
    days = pd.DatetimeIndex(sorted(tot["date"].unique()))
    return bx, tot, days


def load_events(cfg, days):
    rows = []
    for rel in cfg.get("events_files", []):
        p = os.path.join(cfg["_base"], rel)
        if os.path.exists(p):
            with open(p, encoding="utf-8") as f:
                rows += [r for r in csv.DictReader(f) if r.get("date")]
    ev = pd.DataFrame(rows)
    if ev.empty:
        return ev
    if "direction" not in ev:
        ev["direction"] = ""
    ev["direction"] = ev["direction"].fillna("").str.strip().str.lower()
    ev["date"] = pd.to_datetime(ev["date"])
    ev["i"] = np.searchsorted(days.values, ev["date"].values, side="left")
    ev = ev[(ev["i"] < len(days)) & (ev["date"] >= days[0])].copy()
    ev["tday"] = days.values[ev["i"].values]
    return ev.reset_index(drop=True)


def windows(cfg, ev, n):
    """Per-day flags: scheduled catalyst window, and which unscheduled events quarantine the day."""
    a = cfg["analysis"]
    sched = np.zeros(n, dtype=bool)
    label = [""] * n
    quar = [set() for _ in range(n)]
    for k, e in ev.iterrows():
        i = int(e["i"])
        if e["kind"] in a["exclusion_windows"]:
            lo, hi = a["exclusion_windows"][e["kind"]]
            for j in range(max(0, i + lo), min(n, i + hi + 1)):
                sched[j] = True
                label[j] = (label[j] + "; " if label[j] else "") + "%s %s" % (e["kind"], e["date"].date())
        elif e["kind"] in UNSCHEDULED:
            lo, hi = a["event_quarantine"]
            for j in range(max(0, i + lo), min(n, i + hi + 1)):
                quar[j].add(k)
    return sched, label, quar


def build_matrix(bx, days, account, kmax):
    """M[side][i, k] = account volume on day i in expirations k trading days ahead."""
    ext = list(days)
    x = days[-1]
    while len(ext) < len(days) + 40:
        x = x + pd.Timedelta(days=1)
        if x.weekday() < 5:
            ext.append(x)
    ext = pd.DatetimeIndex(ext)
    day_i = {d: i for i, d in enumerate(days)}
    b = bx[bx["account"] == account].copy()
    b["i"] = b["date"].map(day_i)
    b = b.dropna(subset=["i"])
    b["i"] = b["i"].astype(int)
    b["e"] = np.searchsorted(ext.values, b["expiration"].values, side="right") - 1
    b["k"] = b["e"] - b["i"]
    b = b[(b["k"] >= 0) & (b["k"] <= kmax)]
    M = {}
    for s in ("C", "P"):
        m = np.zeros((len(days), kmax + 1))
        g = b[b["side"] == s].groupby(["i", "k"])["volume"].sum()
        for (i, k), v in g.items():
            m[i, k] += v
        M[s] = m
    # how many trading days ahead each day's downloads reach (expirations seen)
    reach = b.groupby("i")["k"].max().reindex(range(len(days))).fillna(-1).astype(int).values
    return M, reach


def rolling_ratio(x, clean, nb, nmin):
    """x / median of x over the prior nb clean days (NaN if too few)."""
    out = np.full(len(x), np.nan)
    pool = []
    for t in range(len(x)):
        if len(pool) >= nmin:
            med = float(np.median(pool[-nb:]))
            if med > 0 and not math.isnan(x[t]):
                out[t] = x[t] / med
        if clean[t] and not math.isnan(x[t]):
            pool.append(x[t])
    return out


def rolling_z(x, clean, nb, nmin):
    out = np.full(len(x), np.nan)
    pool = []
    for t in range(len(x)):
        if len(pool) >= nmin:
            w = np.array(pool[-nb:])
            sd = w.std(ddof=1)
            if sd > 0 and not math.isnan(x[t]):
                out[t] = (x[t] - w.mean()) / sd
        if clean[t] and not math.isnan(x[t]):
            pool.append(x[t])
    return out


def run(cfg):
    a = cfg["analysis"]
    H, W = a["pre_window"], a["exp_window_tdays"]
    nb, nmin = a["baseline_days"], a["min_baseline_days"]
    bx, tot, days = load_data(cfg)
    n = len(days)
    ev = load_events(cfg, days)
    sched, slabel, quar = windows(cfg, ev, n)
    clean = np.array([not sched[i] and not quar[i] for i in range(n)])

    acct = a.get("account", "C")
    M, reach = build_matrix(bx, days, acct, H + W + 2)
    t = tot[tot["account"] == acct].groupby("date")["volume"].sum().reindex(days).fillna(0).values

    # per h: Y_h(i, side) = sum_{k=h}^{h+W} M[i, k]; NaN where downloads do not reach far enough
    stats = {}
    for h in range(1, H + 1):
        ok = reach >= h + W
        for s in ("C", "P"):
            y = M[s][:, h:h + W + 1].sum(axis=1)
            y = np.where(ok, y, np.nan)
            share = np.where(t > 0, y / np.where(t > 0, t, 1), np.nan)
            share = np.where(ok, share, np.nan)
            stats[(h, s)] = {
                "y": y,
                "share": share,
                "r_raw": rolling_ratio(y, clean, nb, nmin),
                "r_adj": rolling_ratio(share, clean, nb, nmin),
            }
        yc, yp = stats[(h, "C")]["y"], stats[(h, "P")]["y"]
        cs = np.where((yc + yp) > 0, yc / np.where((yc + yp) > 0, yc + yp, 1), np.nan)
        stats[(h, "cs")] = {"z": rolling_z(cs, clean, nb, nmin), "v": cs}

    def score(j, s, key="r_adj"):
        best, bh = np.nan, None
        for h in range(1, H + 1):
            i = j - h
            if i < 0:
                continue
            v = stats[(h, s)][key][i]
            if not math.isnan(v) and (math.isnan(best) or v > best):
                best, bh = v, h
        return best, bh

    # placebo: ordinary days whose own pre-window and next day are all clean
    plac = {"C": [], "P": []}
    for j in range(H, n - 1):
        if all(clean[j - H:j + 2]):
            for s in ("C", "P"):
                v, _ = score(j, s)
                if not math.isnan(v):
                    plac[s].append(v)

    out = []
    unsched = ev[ev["kind"].isin(UNSCHEDULED)]
    for k, e in unsched.iterrows():
        j = int(e["i"])
        sides = {"up": ["C"], "down": ["P"]}.get(e["direction"], ["C", "P"])
        # confounders in the pre-window: scheduled windows, or another event's quarantine
        conf = set()
        for i in range(max(0, j - H), j):
            if sched[i]:
                conf.add(slabel[i])
            for other in quar[i]:
                if other != k:
                    conf.add("%s %s" % (ev.loc[other, "kind"], ev.loc[other, "date"].date()))
        for s in sides:
            r_adj, h_adj = score(j, s, "r_adj")
            r_raw, _ = score(j, s, "r_raw")
            pool = plac[s]
            p = (1 + sum(1 for v in pool if v >= r_adj)) / (1 + len(pool)) if not math.isnan(r_adj) and pool else np.nan
            csz = np.nan
            if h_adj is not None:
                z = stats[(h_adj, "cs")]["z"][j - h_adj]
                csz = z if s == "C" else -z
            day = days[j - h_adj].date().isoformat() if h_adj else ""
            yv = stats[(h_adj, s)]["y"][j - h_adj] if h_adj else np.nan
            out.append({
                "event_date": e["date"].date().isoformat(),
                "trading_day": pd.Timestamp(e["tday"]).date().isoformat(),
                "kind": e["kind"],
                "direction": e["direction"] or "unknown",
                "side": SIDE_NAME[s],
                "title": e["title"],
                "peak_day": day,
                "peak_contracts": yv,
                "ratio_adjusted": r_adj,
                "ratio_raw": r_raw,
                "side_share_z": csz,
                "p_value": p,
                "placebo_days": len(pool),
                "confounders": "; ".join(sorted(conf)),
            })
    res = pd.DataFrame(out)
    return {"days": days, "res": res, "stats": stats, "clean": clean, "plac": plac,
            "t": t, "M": M, "ev": ev, "sched": sched, "quar": quar}


def fmt(x, nd=2):
    if x is None or (isinstance(x, float) and math.isnan(x)):
        return "n/a"
    return "%.*f" % (nd, x)


def write_outputs(cfg, R):
    a = cfg["analysis"]
    od = os.path.join(cfg["_dir"], "report")
    os.makedirs(od, exist_ok=True)
    res = R["res"].copy()
    ntests = len(res)
    alpha = a.get("alpha", 0.05)
    bonf = alpha / ntests if ntests else alpha
    if ntests:
        res["unusual"] = (res["p_value"] < alpha) & (res["ratio_adjusted"] >= a["flag_ratio"])
        res["unusual_after_multiple_testing"] = (res["p_value"] < bonf) & (res["ratio_adjusted"] >= a["flag_ratio"])
        res["clean_window"] = res["confounders"] == ""
    res.to_csv(os.path.join(od, "event_results.csv"), index=False)

    days, st, t = R["days"], R["stats"], R["t"]
    daily = pd.DataFrame({"date": days.date, "clean_day": R["clean"], "customer_contracts_all": t})
    for s in ("C", "P"):
        daily["customer_%s_next_1_to_5_days" % SIDE_NAME[s]] = R["M"][s][:, 1:6].sum(axis=1)
        daily["ratio_adjusted_h1_%s" % SIDE_NAME[s]] = st[(1, s)]["r_adj"]
    daily.to_csv(os.path.join(od, "daily_customer_volume.csv"), index=False)
    pd.DataFrame({"side": ["calls"] * len(R["plac"]["C"]) + ["puts"] * len(R["plac"]["P"]),
                  "score": R["plac"]["C"] + R["plac"]["P"]}).to_csv(os.path.join(od, "placebo_scores.csv"), index=False)

    flagged = int(res["unusual"].sum()) if ntests else 0
    flagged_mt = int(res["unusual_after_multiple_testing"].sum()) if ntests else 0
    verdict = {
        "symbol": cfg["symbol"],
        "data_from": str(days[0].date()), "data_to": str(days[-1].date()),
        "trading_days": int(len(days)),
        "tests": ntests, "alpha": alpha, "bonferroni_alpha": bonf,
        "flagged": flagged, "flagged_after_multiple_testing": flagged_mt,
        "placebo_days_calls": len(R["plac"]["C"]), "placebo_days_puts": len(R["plac"]["P"]),
        "source": "OCC public options volume data (theocc.com)",
    }
    with open(os.path.join(od, "verdict.json"), "w", encoding="utf-8") as f:
        json.dump(verdict, f, indent=1)

    L = []
    L.append("# Customer options volume before unscheduled news: %s" % cfg["symbol"])
    L.append("")
    L.append("Source: OCC public options volume data (theocc.com), %s to %s, %d trading days. "
             "Customer accounts only (OCC account type C)." % (days[0].date(), days[-1].date(), len(days)))
    L.append("")
    L.append("**Question.** On the %d trading days before each announcement, was customer volume in the "
             "contracts expiring from the announcement day through %d trading days later unusual for this stock?"
             % (a["pre_window"], a["exp_window_tdays"]))
    L.append("")
    L.append("**How it is measured.** For each pre-announcement day, those contracts' share of all customer "
             "volume in the stock that day, divided by the median share on the prior %d ordinary days "
             "(earnings, macro releases and other news windows left out). A ratio of 1 is normal; 3 means three "
             "times the usual share. The p-value compares the event's highest ratio with the same score on "
             "%d ordinary days (calls) and %d (puts)."
             % (a["baseline_days"], len(R["plac"]["C"]), len(R["plac"]["P"])))
    L.append("")
    L.append("**Result.** %d tests (event and side). Unusual at p < %.2f with a ratio of at least %.1f: %d. "
             "Still unusual after adjusting for the number of tests (p < %.4f): %d."
             % (ntests, alpha, a["flag_ratio"], flagged, bonf, flagged_mt))
    L.append("")
    if ntests:
        L.append("| Event day | Kind | Side | Peak day | Ratio (adjusted) | Ratio (raw) | p-value | Pre-window overlaps |")
        L.append("|---|---|---|---|---|---|---|---|")
        for _, r in res.sort_values(["trading_day", "side"]).iterrows():
            L.append("| %s | %s | %s | %s | %s | %s | %s | %s |" % (
                r["trading_day"], r["kind"], r["side"], r["peak_day"] or "n/a",
                fmt(r["ratio_adjusted"]), fmt(r["ratio_raw"]), fmt(r["p_value"], 3),
                r["confounders"] or "none"))
        L.append("")
        L.append("Events:")
        for _, r in res.drop_duplicates("trading_day").sort_values("trading_day").iterrows():
            L.append("- %s (%s): %s" % (r["trading_day"], r["direction"], r["title"]))
        L.append("")
    L.append("**Reading it.** A high ratio says customers put an unusual share of their trading into contracts "
             "that pay off right after the news. It does not say who traded, whether they bought or sold, or at "
             "what strike. Days marked with overlaps had other scheduled or unscheduled news in the pre-window, "
             "so unusual volume there may be a reaction to that news rather than anticipation.")
    L.append("")
    L.append("**Limits.** Daily totals only: no strikes, prices or trade times, so activity in the hour "
             "before an intraday announcement cannot be separated from the reaction after it. Unscheduled news "
             "before May 2026 is not catalogued, so some baseline days may include news. Results are statistical "
             "flags for further reporting, not evidence of wrongdoing.")
    with open(os.path.join(od, "report.md"), "w", encoding="utf-8") as f:
        f.write("\n".join(L) + "\n")
    print("\n".join(L))
    print("\nFiles in", od)


def main(argv):
    if len(argv) < 2:
        print(__doc__)
        return 2
    cfg = load_config(argv[1])
    R = run(cfg)
    write_outputs(cfg, R)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
