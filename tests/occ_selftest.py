#!/usr/bin/env python3
"""Self-test for occ_collect.py and occ_analyze.py against a mock OCC server.

The mock serves Volume Query CSVs in OCC's format for a synthetic stock with
Monday/Wednesday/Friday expirations and one holiday. It plants unusual customer
call volume before one event and none before another, then checks that:
  * the collector downloads, resumes and compiles correctly,
  * the analysis flags the planted event and not the clean one,
  * an event day with overlapping scheduled news is marked as such.
Run:  python tests/occ_selftest.py
"""
import datetime as dt
import http.server
import json
import os
import random
import shutil
import subprocess
import sys
import tempfile
import threading
import urllib.parse

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
START, END = dt.date(2026, 1, 5), dt.date(2026, 7, 31)
HOLIDAY = dt.date(2026, 5, 25)
PLANT_EVENT = dt.date(2026, 6, 17)     # Wednesday; customer calls spike the day before
CLEAN_EVENT = dt.date(2026, 4, 15)     # nothing planted
EARN_EVENT = dt.date(2026, 7, 15)      # unscheduled event right after "earnings"
EARNINGS = dt.date(2026, 7, 13)
PLANT_X = 6.0


def trading_days():
    d, out = START - dt.timedelta(days=5), []
    while d <= END + dt.timedelta(days=40):
        if d.weekday() < 5 and d != HOLIDAY:
            out.append(d)
        d += dt.timedelta(days=1)
    return out


TD = trading_days()
TDI = {d: i for i, d in enumerate(TD)}
EXPS = [d for d in TD if d.weekday() in (0, 2, 4)]


def volume(day, exp, acct, side):
    rnd = random.Random("%s|%s|%s|%s" % (day, exp, acct, side))
    k = TDI[exp] - TDI[day]
    base = {"C": 40000, "F": 3000, "M": 45000}[acct] * (0.55 ** k) * (1.1 if side == "C" else 1.0)
    v = base * rnd.lognormvariate(0, 0.25)
    if acct == "C" and side == "C" and TDI[day] == TDI[PLANT_EVENT] - 1 and 0 <= TDI[exp] - TDI[PLANT_EVENT] <= 4:
        v *= PLANT_X
    if TDI[EARNINGS] - 2 <= TDI[day] <= TDI[EARNINGS] and acct == "C":
        v *= 2.5   # busy around earnings, both sides
    return int(v)


def rows_for(day, exp=None):
    if day not in TDI:
        return []
    exps = [exp] if exp is not None else [e for e in EXPS if 0 <= TDI[e] - TDI[day] <= 25]
    out = []
    for e in exps:
        if e not in TDI or e not in EXPS or TDI[e] < TDI[day]:
            continue
        for acct in "CFM":
            for side in "CP":
                v = volume(day, e, acct, side)
                for exch, frac in (("CBOE", 0.6), ("ISE", 0.4)):
                    out.append((int(v * frac), "TEST", "TEST", acct, side, exch, day, e))
                out.append((7, "TEST", "2TEST", acct, side, "AMEX", day, e))
    return out


class H(http.server.BaseHTTPRequestHandler):
    calls = 0

    def log_message(self, *a):
        pass

    def do_GET(self):
        H.calls += 1
        q = dict(urllib.parse.parse_qsl(urllib.parse.urlparse(self.path).query))
        day = dt.datetime.strptime(q["reportDate"], "%Y%m%d").date()
        exp = dt.datetime.strptime(q["contractDt"], "%Y%m%d").date() if "contractDt" in q else None
        rows = rows_for(day, exp)
        if exp is None:  # totals: sum over expirations per root/acct/side/exchange
            agg = {}
            for r in rows:
                k = r[1:6]
                agg[k] = agg.get(k, 0) + r[0]
            text = "quantity,underlying,symbol,actype,porc,exchange,actdate\r\n" + "".join(
                "%d,%s,%s,%s,%s,%s,%s,\r\n" % ((v,) + k + (day.strftime("%m/%d/%Y"),)) for k, v in agg.items())
        else:
            text = "quantity,underlying,symbol,actype,porc,exchange,actdate,contractDate\r\n" + "".join(
                "%d,%s,%s,%s,%s,%s,%s,%s\r\n" % (r[0], r[1], r[2], r[3], r[4], r[5],
                                                  r[6].strftime("%m/%d/%Y"), r[7].strftime("%m/%d/%Y")) for r in rows)
        body = (text if rows else "").encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def main():
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    work = tempfile.mkdtemp(prefix="occtest_")
    try:
        os.makedirs(os.path.join(work, "events"))
        with open(os.path.join(work, "events", "TEST.csv"), "w") as f:
            f.write("date,kind,time_et,direction,title,source,confidence,notes\n")
            f.write("%s,presidential,pre-market,up,Planted event,x,high,\n" % PLANT_EVENT)
            f.write("%s,government,pre-market,,Clean event,x,high,\n" % CLEAN_EVENT)
            f.write("%s,news,pre-market,,Event after earnings,x,high,\n" % EARN_EVENT)
        with open(os.path.join(work, "events", "TEST_sched.csv"), "w") as f:
            f.write("date,kind,time_et,title,source,confidence,notes\n")
            f.write("%s,earnings,after-close,Earnings,x,high,\n" % EARNINGS)
        cfg = {
            "symbol": "TEST", "roots": ["TEST"], "start": str(START), "end": str(END),
            "horizon_calendar_days": 12, "seconds_between_calls": 0, "data_dir": "data/occ",
            "events_files": ["events/TEST.csv", "events/TEST_sched.csv"],
            "analysis": {"account": "C", "pre_window": 3, "exp_window_tdays": 4, "baseline_days": 40,
                         "min_baseline_days": 15, "flag_ratio": 2.0, "alpha": 0.05,
                         "exclusion_windows": {"earnings": [-3, 1], "macro": [0, 0],
                                               "scheduled_presidential": [-2, 1]},
                         "event_quarantine": [-3, 1]},
        }
        cpath = os.path.join(work, "config.json")
        json.dump(cfg, open(cpath, "w"), indent=1)
        env = dict(os.environ, OCC_BASE_URL="http://127.0.0.1:%d/volume-query" % srv.server_address[1])

        def run(*args):
            r = subprocess.run([sys.executable] + list(args), cwd=work, env=env,
                               capture_output=True, text=True)
            if r.returncode != 0:
                print(r.stdout, r.stderr)
                raise SystemExit("FAILED: %s" % " ".join(args))
            return r.stdout

        checks = []

        def check(name, ok):
            checks.append((name, ok))
            print(("PASS " if ok else "FAIL ") + name)

        col = os.path.join(ROOT, "occ_collect.py")
        ana = os.path.join(ROOT, "occ_analyze.py")
        out = run(col, "probe", cpath, "2026-03-04")
        check("probe reads rows", "OK: the download works." in out)

        run(col, "run", cpath, "--max-calls", "150")
        first = H.calls
        run(col, "run", cpath)
        total_calls = H.calls
        run(col, "run", cpath)
        check("resume: partial run then finish", first <= 151 + 1 and total_calls > first)
        check("rerun makes no new requests", H.calls == total_calls)
        st = json.load(open(os.path.join(work, "data/occ/TEST/state.json")))
        check("non-expiration weekdays learned", len(st["not_expirations"]) > 20)
        check("holiday handled", (os.path.getsize(os.path.join(work, "data/occ/TEST/raw/%s/total.csv"
                                                                 % HOLIDAY.strftime("%Y%m%d"))) == 0))
        run(col, "compile", cpath)
        import csv as _csv
        bx = list(_csv.DictReader(open(os.path.join(work, "data/occ/TEST/occ_TEST_by_expiration.csv"))))
        d0, e0 = dt.date(2026, 3, 4), dt.date(2026, 3, 6)
        want = sum(int(volume(d0, e0, "C", "C") * f) for f in (0.6, 0.4))
        got = [int(r["volume"]) for r in bx if r["date"] == str(d0) and r["expiration"] == str(e0)
               and r["root"] == "TEST" and r["account"] == "C" and r["side"] == "C"]
        check("compile sums exchanges", got == [want])

        out = run(ana, cpath)
        import pandas as pd
        res = pd.read_csv(os.path.join(work, "data/occ/TEST/report/event_results.csv"))
        plant = res[res["trading_day"] == str(PLANT_EVENT)]
        clean = res[res["trading_day"] == str(CLEAN_EVENT)]
        earn = res[res["trading_day"] == str(EARN_EVENT)]
        check("planted event tested on calls only (direction up)", list(plant["side"]) == ["calls"])
        check("planted event flagged (ratio ~%.0fx)" % PLANT_X,
              bool(plant["unusual"].iloc[0]) and plant["ratio_adjusted"].iloc[0] > 3)
        check("planted event peak is the day before",
              plant["peak_day"].iloc[0] == str(TD[TDI[PLANT_EVENT] - 1]))
        check("clean event not flagged", not clean["unusual"].any())
        check("clean event tested on both sides (direction unknown)", sorted(clean["side"]) == ["calls", "puts"])
        check("event after earnings marked as overlapping", earn["confounders"].str.contains("earnings").all())
        check("report written", os.path.exists(os.path.join(work, "data/occ/TEST/report/report.md")))
        bad = [n for n, ok in checks if not ok]
        print("\n%d/%d checks passed." % (len(checks) - len(bad), len(checks)))
        return 1 if bad else 0
    finally:
        srv.shutdown()
        shutil.rmtree(work, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
