#!/usr/bin/env python3
"""Collect OCC public options volume for one underlying. Standard library only.

The Options Clearing Corporation (OCC) publishes daily options volume on its
website free of charge, on a rolling two-year window. Its Volume Query report
gives, for one underlying and one trading day, contract volume by option root,
account type (C = customer, F = firm, M = market maker), call or put, and
exchange. Adding an expiration date (contractDt) narrows it to that expiration.

For every trading day in the configured range this script downloads:
  * the day's total (all expirations), and
  * one report per expiration that falls within `horizon_calendar_days`.

Each response is cached as a file, so the run can be stopped and resumed.
A weekday that returns nothing for an expiration within the horizon is not an
expiration date for this underlying, and is not asked about again.

Usage:
  python occ_collect.py probe   config_occ_NVDA.json [YYYY-MM-DD]
  python occ_collect.py plan    config_occ_NVDA.json
  python occ_collect.py run     config_occ_NVDA.json [--max-calls N]
  python occ_collect.py compile config_occ_NVDA.json
  python occ_collect.py status  config_occ_NVDA.json

Be polite: keep seconds_between_calls at 2 or more.
"""
import csv
import datetime as dt
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

BASE_URL = os.environ.get("OCC_BASE_URL", "https://marketdata.theocc.com/volume-query")
DEFAULT_UA = "Mozilla/5.0 (research script occ_collect.py; github.com/almma-ai/pre-announcement-options-screen)"


# ---------------------------------------------------------------- config / paths
def load_config(path):
    with open(path, encoding="utf-8") as f:
        cfg = json.load(f)
    cfg.setdefault("roots", [cfg["symbol"]])
    cfg.setdefault("horizon_calendar_days", 10)
    cfg.setdefault("seconds_between_calls", 2.0)
    cfg.setdefault("data_dir", "data/occ")
    cfg.setdefault("user_agent", DEFAULT_UA)
    if not cfg.get("end"):
        cfg["end"] = (dt.date.today() - dt.timedelta(days=1)).isoformat()
    return cfg


def sym_dir(cfg):
    return os.path.join(cfg["data_dir"], cfg["symbol"])


def raw_path(cfg, day, exp=None):
    name = "total.csv" if exp is None else "exp_%s.csv" % exp.strftime("%Y%m%d")
    return os.path.join(sym_dir(cfg), "raw", day.strftime("%Y%m%d"), name)


def state_path(cfg):
    return os.path.join(sym_dir(cfg), "state.json")


def load_state(cfg):
    p = state_path(cfg)
    if os.path.exists(p):
        with open(p, encoding="utf-8") as f:
            s = json.load(f)
    else:
        s = {}
    s.setdefault("not_expirations", [])
    s.setdefault("calls", 0)
    return s


def save_state(cfg, s):
    os.makedirs(sym_dir(cfg), exist_ok=True)
    tmp = state_path(cfg) + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(s, f, indent=1)
    os.replace(tmp, state_path(cfg))


def d(s):
    return dt.date.fromisoformat(s)


def weekdays(a, b):
    x = a
    while x <= b:
        if x.weekday() < 5:
            yield x
        x += dt.timedelta(days=1)


# ---------------------------------------------------------------- network
def build_url(cfg, day, exp=None):
    q = {
        "reportDate": day.strftime("%Y%m%d"),
        "format": "csv",
        "volumeQueryType": "O",
        "symbolType": "U",
        "symbol": cfg["symbol"],
        "reportType": "D",
        "accountType": "ALL",
        "productKind": "ALL",
        "porc": "BOTH",
    }
    if exp is not None:
        q["contractDt"] = exp.strftime("%Y%m%d")
    return BASE_URL + "?" + urllib.parse.urlencode(q)


class Blocked(Exception):
    pass


def fetch(cfg, url):
    """Return the response text ('' when OCC has no rows). Retries politely."""
    waits = [30, 60, 120]
    for attempt in range(len(waits) + 1):
        req = urllib.request.Request(url, headers={"User-Agent": cfg["user_agent"]})
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                return r.read().decode("utf-8", errors="replace")
        except urllib.error.HTTPError as e:
            if e.code in (401, 403):
                raise Blocked("OCC refused the request (HTTP %d). Stop and check access." % e.code)
            if e.code == 404:
                return ""
            err = "HTTP %d" % e.code
        except (urllib.error.URLError, TimeoutError, ConnectionError) as e:
            err = str(getattr(e, "reason", e))
        if attempt < len(waits):
            print("  %s; waiting %ds before retrying" % (err, waits[attempt]), flush=True)
            time.sleep(waits[attempt])
    raise Blocked("OCC did not answer after several retries (%s). Run again later; finished days are kept." % err)


def write_atomic(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8", newline="") as f:
        f.write(text)
    os.replace(tmp, path)


def has_rows(text):
    lines = [ln for ln in text.strip().splitlines() if ln.strip()]
    return len(lines) > 1


# ---------------------------------------------------------------- parsing
def parse(text):
    """Rows as dicts: root, account, side, exchange, actdate, exp, qty."""
    lines = [ln for ln in text.strip().splitlines() if ln.strip()]
    if len(lines) < 2:
        return []
    rdr = csv.reader(lines)
    head = [h.strip().lower() for h in next(rdr)]
    ix = {h: i for i, h in enumerate(head) if h}
    need = ["quantity", "symbol", "actype", "porc"]
    missing = [n for n in need if n not in ix]
    if missing:
        raise ValueError("Unexpected OCC columns %s (missing %s)" % (head, missing))
    out = []
    for row in rdr:
        if not row or not row[ix["quantity"]].strip():
            continue

        def g(name):
            i = ix.get(name)
            return row[i].strip() if i is not None and i < len(row) else ""

        out.append({
            "root": g("symbol"),
            "account": g("actype"),
            "side": g("porc"),
            "exchange": g("exchange"),
            "actdate": g("actdate"),
            "exp": g("contractdate"),
            "qty": int(float(g("quantity"))),
        })
    return out


def mdy(s):
    return dt.datetime.strptime(s, "%m/%d/%Y").date()


# ---------------------------------------------------------------- commands
def requests_for_day(cfg, day, not_exp):
    yield None
    for e in weekdays(day, day + dt.timedelta(days=cfg["horizon_calendar_days"])):
        if e.isoformat() not in not_exp:
            yield e


def cmd_probe(cfg, day):
    url = build_url(cfg, day)
    print("GET", url)
    text = fetch(cfg, url)
    lines = text.strip().splitlines()
    print("Rows:", max(len(lines) - 1, 0))
    for ln in lines[:8]:
        print("  ", ln)
    rows = parse(text)
    roots = sorted({r["root"] for r in rows})
    print("Option roots:", ", ".join(roots) or "(none)")
    tot = {}
    for r in rows:
        if r["root"] in cfg["roots"]:
            k = (r["account"], r["side"])
            tot[k] = tot.get(k, 0) + r["qty"]
    for (a, s), q in sorted(tot.items()):
        print("  %s %s %s: %s contracts" % (",".join(cfg["roots"]),
              {"C": "customer", "F": "firm", "M": "market maker"}.get(a, a),
              {"C": "calls", "P": "puts"}.get(s, s), format(q, ",")))
    print("OK: the download works." if rows else "No rows: holiday, weekend or no access.")


def cmd_plan(cfg):
    days = list(weekdays(d(cfg["start"]), d(cfg["end"])))
    # NVDA-style chains list several expirations a week; assume about 4 inside the horizon.
    est = len(days) * (1 + 4) + len(days) // 3
    secs = est * cfg["seconds_between_calls"]
    st = load_state(cfg)
    print("%s, %s to %s: %d weekdays." % (cfg["symbol"], cfg["start"], cfg["end"], len(days)))
    print("Roughly %d requests, about %.0f minutes at %.1f s each (fewer if some are cached)." % (
        est, secs / 60, cfg["seconds_between_calls"]))
    print("Requests made so far:", st["calls"])


def cmd_run(cfg, max_calls=None):
    st = load_state(cfg)
    not_exp = set(st["not_expirations"])
    days = list(weekdays(d(cfg["start"]), d(cfg["end"])))
    made = 0
    t0 = time.time()
    last_call = 0.0
    try:
        for n, day in enumerate(days, 1):
            day_total_path = raw_path(cfg, day)
            for exp in requests_for_day(cfg, day, not_exp):
                p = raw_path(cfg, day, exp)
                if os.path.exists(p):
                    text = open(p, encoding="utf-8").read()
                else:
                    if max_calls is not None and made >= max_calls:
                        raise KeyboardInterrupt("max-calls reached")
                    wait = cfg["seconds_between_calls"] - (time.time() - last_call)
                    if wait > 0:
                        time.sleep(wait)
                    text = fetch(cfg, build_url(cfg, day, exp))
                    last_call = time.time()
                    write_atomic(p, text)
                    made += 1
                    st["calls"] += 1
                if exp is None:
                    if not has_rows(text):
                        break  # holiday or no data for this day: skip its expirations
                elif not has_rows(text):
                    not_exp.add(exp.isoformat())
            if n % 5 == 0 or n == len(days):
                st["not_expirations"] = sorted(not_exp)
                save_state(cfg, st)
                el = time.time() - t0
                print("  %s  day %d/%d  requests this run: %d  (%.0f min)" % (
                    day.isoformat(), n, len(days), made, el / 60), flush=True)
    except KeyboardInterrupt as e:
        print("Stopped:", e or "by user")
    except Blocked as e:
        print("Stopped:", e)
    finally:
        st["not_expirations"] = sorted(not_exp)
        save_state(cfg, st)
    print("Requests this run: %d. Total so far: %d." % (made, st["calls"]))
    print("Next: python occ_collect.py compile %s" % sys.argv[2])


def cmd_compile(cfg):
    """Write two tidy files for the analysis, summing over exchanges.

    occ_<SYM>_by_expiration.csv: date, expiration, root, account, side, volume
    occ_<SYM>_totals.csv:        date, root, account, side, volume
    """
    base = os.path.join(sym_dir(cfg), "raw")
    if not os.path.isdir(base):
        print("Nothing downloaded yet.")
        return
    by_exp, totals, days_seen, problems = {}, {}, set(), 0
    for dname in sorted(os.listdir(base)):
        ddir = os.path.join(base, dname)
        if not os.path.isdir(ddir):
            continue
        day = dt.datetime.strptime(dname, "%Y%m%d").date()
        for fname in sorted(os.listdir(ddir)):
            if not fname.endswith(".csv"):
                continue
            text = open(os.path.join(ddir, fname), encoding="utf-8").read()
            rows = parse(text)
            if fname == "total.csv" and rows:
                days_seen.add(day)
            for r in rows:
                if r["actdate"] and mdy(r["actdate"]) != day:
                    problems += 1
                    continue
                if fname == "total.csv":
                    k = (day, r["root"], r["account"], r["side"])
                    totals[k] = totals.get(k, 0) + r["qty"]
                else:
                    exp = dt.datetime.strptime(fname[4:12], "%Y%m%d").date()
                    if r["exp"] and mdy(r["exp"]) != exp:
                        problems += 1
                        continue
                    k = (day, exp, r["root"], r["account"], r["side"])
                    by_exp[k] = by_exp.get(k, 0) + r["qty"]
    sym = cfg["symbol"]
    p1 = os.path.join(sym_dir(cfg), "occ_%s_by_expiration.csv" % sym)
    p2 = os.path.join(sym_dir(cfg), "occ_%s_totals.csv" % sym)
    with open(p1, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["date", "expiration", "root", "account", "side", "volume"])
        for (day, exp, root, a, s), v in sorted(by_exp.items()):
            w.writerow([day.isoformat(), exp.isoformat(), root, a, s, v])
    with open(p2, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["date", "root", "account", "side", "volume"])
        for (day, root, a, s), v in sorted(totals.items()):
            w.writerow([day.isoformat(), root, a, s, v])
    print("Trading days with data: %d (%s to %s)" % (
        len(days_seen), min(days_seen) if days_seen else "-", max(days_seen) if days_seen else "-"))
    print("Wrote", p1)
    print("Wrote", p2)
    if problems:
        print("Note: %d rows had a date that did not match the request and were skipped." % problems)


def cmd_status(cfg):
    st = load_state(cfg)
    base = os.path.join(sym_dir(cfg), "raw")
    n_days = len(os.listdir(base)) if os.path.isdir(base) else 0
    print("%s: %d days started, %d requests made, %d weekdays found not to be expirations." % (
        cfg["symbol"], n_days, st["calls"], len(st["not_expirations"])))


def main(argv):
    if len(argv) < 3 or argv[1] not in ("probe", "plan", "run", "compile", "status"):
        print(__doc__)
        return 2
    cfg = load_config(argv[2])
    cmd = argv[1]
    if cmd == "probe":
        day = d(argv[3]) if len(argv) > 3 else d(cfg["end"])
        cmd_probe(cfg, day)
    elif cmd == "plan":
        cmd_plan(cfg)
    elif cmd == "run":
        mc = None
        if "--max-calls" in argv:
            mc = int(argv[argv.index("--max-calls") + 1])
        cmd_run(cfg, mc)
    elif cmd == "compile":
        cmd_compile(cfg)
    else:
        cmd_status(cfg)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
