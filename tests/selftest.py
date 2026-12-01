#!/usr/bin/env python3
"""
End-to-end self-test with synthetic data. No API key or internet needed.

1. Builds a fake market (stock path, weekly options, volumes) with a planted
   insider-style trade before one event, a big pre-earnings run-up (should be
   filtered as scheduled), and an event with no unusual buying.
2. Serves it through a local mock of the Massive API (pagination, one 429).
3. Runs collect.py plan + run against the mock, then analyze.py.
4. Checks that only the planted pattern is flagged.

  python tests/selftest.py
"""
import datetime as dt
import json
import math
import os
import random
import shutil
import subprocess
import sys
import threading
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
WORK = os.path.join(HERE, "_work")
rng = random.Random(7)


# ------------------------------------------------------------ fake market
def ncdf(x):
    return 0.5 * (1 + math.erf(x / math.sqrt(2)))


def bs(S, K, T, side, vol=0.55):
    T = max(T, 0.5 / 252)
    d1 = (math.log(S / K) + 0.5 * vol * vol * T) / (vol * math.sqrt(T))
    d2 = d1 - vol * math.sqrt(T)
    if side == "call":
        return S * ncdf(d1) - K * ncdf(d2)
    return K * ncdf(-d2) - S * ncdf(-d1)


days = []
d0 = dt.date(2026, 1, 2)
while d0 <= dt.date(2026, 11, 30):
    if d0.weekday() < 5:
        days.append(d0)
    d0 += dt.timedelta(days=1)
idx = {d: i for i, d in enumerate(days)}

EVENT_PLANT = dt.date(2026, 10, 19)   # Monday: +25% after planted Friday buying
EVENT_CLEAN = dt.date(2026, 9, 9)     # Wednesday: -9%, no unusual buying
EARNINGS = dt.date(2026, 8, 26)       # Wednesday after close: heavy buying before, +7% next day

S = [180.0]
for i in range(1, len(days)):
    r = rng.gauss(0, 0.022)
    if days[i] == EVENT_PLANT:
        r = 0.25
    if days[i] == EVENT_CLEAN:
        r = -0.09
    if days[i] == EARNINGS + dt.timedelta(days=1):
        r = 0.07
    S.append(S[-1] * (1 + r))

expirations = [d for d in days if d.weekday() in (0, 2, 4)]
strikes = [100 + 5 * k for k in range(61)]  # 100..400
contracts = []
for e in expirations:
    for side in ("call", "put"):
        for K in strikes:
            tk = f"O:NVDA{e.strftime('%y%m%d')}{'C' if side == 'call' else 'P'}{int(K * 1000):08d}"
            contracts.append({"ticker": tk, "contract_type": side, "strike_price": K,
                              "expiration_date": e.isoformat(), "underlying_ticker": "NVDA",
                              "shares_per_contract": 100})
by_ticker = {c["ticker"]: c for c in contracts}

planted_ticker = None
pre = days[idx[EVENT_PLANT] - 1]                       # Friday before
exp_planted = days[idx[EVENT_PLANT]]                    # Monday expiry
K_pl = 5 * math.ceil(S[idx[pre]] * 1.22 / 5)
planted_ticker = f"O:NVDA{exp_planted.strftime('%y%m%d')}C{int(K_pl * 1000):08d}"


def bars_for(c, frm, to):
    out = []
    e = dt.date.fromisoformat(c["expiration_date"])
    K = c["strike_price"]
    side = c["contract_type"]
    for d in days:
        if d < frm or d > to or d > e:
            continue
        i = idx[d]
        T = (idx.get(e, i) - i) / 252
        Sp = S[i]
        px = bs(Sp, K, T, side)
        if px < 0.01:
            px = 0.01
        otm = (K / S[i - 1] - 1) if side == "call" else (1 - K / S[i - 1])
        dte = idx.get(e, i) - i
        lam = 3000 * math.exp(-max(otm, 0) * 12) * (1 + 2 / (dte + 1))
        v = int(lam * math.exp(rng.gauss(0, 0.8)))
        # pre-earnings run-up: everyone buys calls (scheduled, should be filtered)
        if side == "call" and 0 <= idx[EARNINGS] - i <= 2 and 0.03 < otm < 0.2:
            v *= 8
        if c["ticker"] == planted_ticker and d == pre:
            v = int(os.environ.get("PLANT_V", "60000"))
            px = 0.06
        if v == 0:
            continue
        hi = px * (1 + abs(rng.gauss(0, 0.15)))
        lo = px * (1 - min(0.9, abs(rng.gauss(0, 0.15))))
        out.append({"v": v, "vw": round(px, 4), "o": round(px, 4), "c": round(px, 4),
                    "h": round(hi, 4), "l": round(lo, 4), "n": max(1, v // 20),
                    "t": int(dt.datetime(d.year, d.month, d.day, 4, tzinfo=dt.timezone.utc).timestamp() * 1000)})
    return out


def stock_bars(frm, to):
    out = []
    for d in days:
        if frm <= d <= to:
            i = idx[d]
            out.append({"o": S[i], "h": S[i] * 1.01, "l": S[i] * 0.99, "c": S[i], "v": 2.5e8, "vw": S[i],
                        "t": int(dt.datetime(d.year, d.month, d.day, 4, tzinfo=dt.timezone.utc).timestamp() * 1000)})
    return out


# ------------------------------------------------------------- mock API
calls = {"n": 0}


class H(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def send(self, code, obj):
        b = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(b)))
        self.end_headers()
        self.wfile.write(b)

    def do_GET(self):
        calls["n"] += 1
        if self.headers.get("Authorization") != "Bearer test-key":
            return self.send(401, {"status": "ERROR"})
        if calls["n"] == 5:
            return self.send(429, {"status": "ERROR", "error": "rate limit"})
        u = urllib.parse.urlparse(self.path)
        q = dict(urllib.parse.parse_qsl(u.query))
        parts = u.path.split("/")
        if u.path.startswith("/v3/reference/options/contracts"):
            sel = [c for c in contracts if q["expiration_date.gte"] <= c["expiration_date"] <= q["expiration_date.lte"]]
            if q.get("expired") == "false":
                sel = []
            off = int(q.get("cursor", 0))
            lim = int(q.get("limit", 10))
            page = sel[off:off + lim]
            res = {"status": "OK", "results": page}
            if off + lim < len(sel):
                q2 = dict(q, cursor=off + lim)
                res["next_url"] = f"http://{self.headers['Host']}/v3/reference/options/contracts?" + urllib.parse.urlencode(q2)
            return self.send(200, res)
        if u.path.startswith("/v2/aggs/ticker/"):
            tk = urllib.parse.unquote(parts[4])
            span = parts[7]
            frm, to = dt.date.fromisoformat(parts[8]), dt.date.fromisoformat(parts[9])
            if span == "minute":
                return self.send(200, {"status": "OK", "results": [{"v": 10, "vw": 0.06, "t": 0}]})
            if tk == "NVDA":
                return self.send(200, {"status": "OK", "results": stock_bars(frm, to)})
            if tk in by_ticker:
                return self.send(200, {"status": "OK", "results": bars_for(by_ticker[tk], frm, to)})
            return self.send(404, {"status": "NOT_FOUND"})
        return self.send(404, {"status": "NOT_FOUND"})


def main():
    shutil.rmtree(WORK, ignore_errors=True)
    os.makedirs(os.path.join(WORK, "events"))
    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()

    with open(os.path.join(ROOT, "config_NVDA.json"), encoding="utf-8") as f:
        cfg = json.load(f)
    cfg.update({"start": "2026-06-01", "end": "2026-11-20", "data_dir": "data/NVDA",
                "base_url": f"http://127.0.0.1:{port}", "calls_per_minute": 600000,
                "events_files": ["events/test_events.csv"]})
    with open(os.path.join(WORK, "config_test.json"), "w", encoding="utf-8") as f:
        json.dump(cfg, f, indent=2)
    with open(os.path.join(WORK, "events", "test_events.csv"), "w", encoding="utf-8") as f:
        f.write("date,kind,time_et,title,source,confidence,notes\n")
        f.write(f"{EVENT_PLANT},presidential,pre-market,Planted event,test,high,\n")
        f.write(f"{EVENT_CLEAN},news,pre-market,Clean event,test,high,\n")
        f.write(f"{EARNINGS},earnings,after-close,Earnings,test,high,\n")

    env = dict(os.environ, MASSIVE_API_KEY="test-key", COLLECT_429_WAIT="0.2")
    py = sys.executable
    cfgp = os.path.join(WORK, "config_test.json")
    for args in (["plan"], ["run", "--only-events"], ["status"], ["run"], ["status"]):
        r = subprocess.run([py, os.path.join(ROOT, "collect.py"), cfgp, *args], env=env,
                           capture_output=True, text=True)
        print(f"$ collect {' '.join(args)}\n" + "\n".join(r.stdout.strip().splitlines()[-4:]))
        if r.returncode != 0:
            print(r.stderr)
            raise SystemExit("collect.py failed")
    r = subprocess.run([py, os.path.join(ROOT, "analyze.py"), cfgp], capture_output=True, text=True)
    print(r.stdout, r.stderr[-2000:])
    if r.returncode != 0:
        raise SystemExit("analyze.py failed")
    r = subprocess.run([py, os.path.join(ROOT, "collect.py"), cfgp, "minute",
                        os.path.join(WORK, "data", "NVDA", "report", "flagged_for_minute.csv")],
                       env=env, capture_output=True, text=True)
    print("$ collect minute\n" + r.stdout.strip().splitlines()[-1])

    import csv
    rep = os.path.join(WORK, "data", "NVDA", "report")
    ev = {row["title"]: row for row in csv.DictReader(open(os.path.join(rep, "event_results.csv"), encoding="utf-8"))}
    sig = list(csv.DictReader(open(os.path.join(rep, "signal_days.csv"), encoding="utf-8")))
    pre = list(csv.DictReader(open(os.path.join(rep, "pre_event_contracts.csv"), encoding="utf-8")))
    ok = True
    def check(cond, msg):
        nonlocal ok
        print(("PASS " if cond else "FAIL ") + msg)
        ok &= bool(cond)
    check(float(ev["Planted event"]["p_value"]) < 0.05, f"planted event p-value small ({ev['Planted event']['p_value']})")
    check(float(ev["Clean event"]["p_value"]) > 0.2, f"clean event p-value not small ({ev['Clean event']['p_value']})")
    check(any(r["option_ticker"] == planted_ticker and r["flagged"] == "True" for r in pre),
          f"planted contract {planted_ticker} flagged")
    check(any(r["date"].startswith(str(pre_day)) for r in sig for pre_day in [days[idx[EVENT_PLANT] - 1]]),
          "planted day appears as a signal day")
    earn_window = {str(days[idx[EARNINGS] + k]) for k in range(-3, 2)}
    check(not any(r["date"][:10] in earn_window for r in sig), "pre-earnings run-up not reported as a signal")

    # backtest: the planted bet bought the same day pays off; bought the next morning (after the news) it doesn't
    tr = list(csv.DictReader(open(os.path.join(rep, "trades.csv"), encoding="utf-8")))
    same = [r for r in tr if r["option_ticker"] == planted_ticker and r["mode"] == "same_day" and r["filled"] == "True"]
    check(bool(same) and float(same[0]["net_return"]) > 5,
          f"planted bet, same-day entry, after costs: {float(same[0]['net_return']):+.0%}" if same else "planted bet traded same day")
    nxt = [r for r in tr if r["option_ticker"] == planted_ticker and r["mode"] == "next_day"]
    check(bool(nxt) and (nxt[0]["filled"] == "False" or float(nxt[0]["net_return"]) < float(same[0]["net_return"])),
          "next-day entry captures less (the news is already out)")
    verdict = json.load(open(os.path.join(rep, "verdict.json"), encoding="utf-8"))
    check(verdict["verdict"] == "FAIL" and verdict["checks"][0]["result"] == "FAIL",
          "one planted bet is not enough cases, so the overall verdict is FAIL")
    rpt = open(os.path.join(rep, "report.md"), encoding="utf-8").read()
    check("Would following these bets work?" in rpt, "report includes the pass/fail table")

    # partial download (event windows only): must not invent scores or p-values
    part = os.path.join(WORK, "data_partial", "NVDA")
    os.makedirs(os.path.join(part, "aggs"))
    full = os.path.join(WORK, "data", "NVDA")
    for fn in ("underlying.json", "contracts.json", "selected.json"):
        shutil.copy(os.path.join(full, fn), part)
    for c in json.load(open(os.path.join(full, "selected.json"), encoding="utf-8")):
        if c["priority"] == 0:
            fn = c["ticker"].replace(":", "_") + ".json"
            shutil.copy(os.path.join(full, "aggs", fn), os.path.join(part, "aggs", fn))
    cfg["data_dir"] = "data_partial/NVDA"
    with open(os.path.join(WORK, "config_partial.json"), "w", encoding="utf-8") as f:
        json.dump(cfg, f)
    r = subprocess.run([py, os.path.join(ROOT, "analyze.py"), os.path.join(WORK, "config_partial.json")],
                       capture_output=True, text=True)
    check(r.returncode == 0, "analyzer runs on a partial download")
    rp = open(os.path.join(part, "report", "report.md"), encoding="utf-8").read()
    evp = list(csv.DictReader(open(os.path.join(part, "report", "event_results.csv"), encoding="utf-8")))
    check("Baselines are not available yet" in rp and all(e["p_value"] == "" for e in evp),
          "partial download shows a warning and no p-values")
    print("\nALL CHECKS PASSED" if ok else "\nSOME CHECKS FAILED")
    srv.shutdown()
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
