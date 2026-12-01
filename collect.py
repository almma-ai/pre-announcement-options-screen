#!/usr/bin/env python3
"""
Free-tier options data collector for Massive (formerly Polygon.io).

- Uses only the Python standard library (no installs).
- Respects the free plan's limit of 5 API calls per minute.
- Resumable: every response is saved to disk. Stop with Ctrl+C and re-run
  the same command at any time; finished downloads are skipped.
- Downloads contracts near your events first, so analysis can start early.

Commands (run from this folder):
  python collect.py config_NVDA.json plan              # list contracts and estimate run time
  python collect.py config_NVDA.json run --only-events # first pass: contracts around events only
  python collect.py config_NVDA.json run               # everything in the window
  python collect.py config_NVDA.json status            # how much is downloaded
  python collect.py config_NVDA.json minute FILE.csv   # 1-minute bars for flagged contracts

Your API key is read from the MASSIVE_API_KEY environment variable, or you
are asked for it (input hidden). It is sent in a request header and never
written to disk or printed.
"""
import argparse
import csv
import datetime as dt
import getpass
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

UA = "options-signal-template/1.0"


# ----------------------------------------------------------------- utilities
def load_config(path):
    with open(path, encoding="utf-8") as f:
        cfg = json.load(f)
    base = os.path.dirname(os.path.abspath(path))
    cfg["_base"] = base
    cfg["_data"] = os.path.join(base, cfg["data_dir"])
    return cfg


def d(s):
    return dt.date.fromisoformat(s)


def save_json(path, obj):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f)
    os.replace(tmp, path)


def load_json(path):
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def safe_name(option_ticker):
    return option_ticker.replace(":", "_")


def read_events(cfg):
    rows = []
    for rel in cfg.get("events_files", []):
        p = os.path.join(cfg["_base"], rel)
        if not os.path.exists(p):
            print(f"  note: events file not found, skipping: {rel}")
            continue
        with open(p, encoding="utf-8") as f:
            for r in csv.DictReader(f):
                if r.get("date"):
                    rows.append(r)
    return rows


# -------------------------------------------------------------------- client
class Client:
    def __init__(self, key, base_url, calls_per_minute):
        self.key = key
        self.base = base_url.rstrip("/")
        self.interval = 60.0 / float(calls_per_minute)
        self.last = 0.0
        self.calls = 0
        self.auth_mode = "header"  # falls back to query parameter if refused

    def _url(self, path_or_url, params):
        url = path_or_url if path_or_url.startswith("http") else self.base + path_or_url
        params = dict(params or {})
        if self.auth_mode == "query":
            params["apiKey"] = self.key
        if params:
            url += ("&" if "?" in url else "?") + urllib.parse.urlencode(params)
        return url

    def get(self, path_or_url, params=None):
        last_err = None
        for attempt in range(8):
            wait = self.interval - (time.time() - self.last)
            if wait > 0:
                time.sleep(wait)
            self.last = time.time()
            self.calls += 1
            url = self._url(path_or_url, params)
            headers = {"User-Agent": UA}
            if self.auth_mode == "header":
                headers["Authorization"] = f"Bearer {self.key}"
            try:
                with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=60) as r:
                    return json.loads(r.read().decode("utf-8"))
            except urllib.error.HTTPError as e:
                body = e.read().decode("utf-8", errors="replace")[:300].replace(self.key, "***")
                if e.code == 429:
                    wait429 = float(os.environ.get("COLLECT_429_WAIT", "65"))
                    print(f"    rate limit reached, waiting {wait429:.0f} s ...")
                    time.sleep(wait429)
                    continue
                if e.code in (401, 403):
                    if self.auth_mode == "header":
                        self.auth_mode = "query"
                        continue
                    raise SystemExit(f"\nAccess refused (HTTP {e.code}). Check your API key and plan.\n{body}")
                if e.code >= 500:
                    last_err = f"HTTP {e.code}"
                    time.sleep(20 * (attempt + 1))
                    continue
                raise RuntimeError(f"HTTP {e.code}: {body}")
            except (urllib.error.URLError, TimeoutError, ConnectionError, OSError) as e:
                last_err = str(e).replace(self.key, "***")
                time.sleep(20 * (attempt + 1))
                continue
        raise RuntimeError(f"Gave up after retries ({last_err})")


def get_key():
    key = os.environ.get("MASSIVE_API_KEY", "").strip()
    if not key:
        key = getpass.getpass("Massive API key (input hidden): ").strip()
    if not key:
        raise SystemExit("No API key given.")
    return key


# ---------------------------------------------------------------- data steps
def underlying_from_csv(csv_path):
    """Fallback: a daily price CSV you downloaded yourself (e.g. Nasdaq.com historical quotes).
    Needs columns Date and Close (or Close/Last); Open, High, Low, Volume are optional."""
    def num(x):
        return float(str(x).replace("$", "").replace(",", "").strip() or "nan")
    bars = []
    with open(csv_path, encoding="utf-8-sig") as f:
        for r in csv.DictReader(f):
            r = {k.strip().lower(): v for k, v in r.items()}
            raw = r["date"].strip()
            day = (dt.datetime.strptime(raw, "%m/%d/%Y").date() if "/" in raw else dt.date.fromisoformat(raw[:10]))
            c = num(r.get("close/last") or r.get("close") or r.get("adj close"))
            bars.append({"t": int(dt.datetime(day.year, day.month, day.day, 4, tzinfo=dt.timezone.utc).timestamp() * 1000),
                         "o": num(r.get("open") or c), "h": num(r.get("high") or c), "l": num(r.get("low") or c),
                         "c": c, "v": num(r.get("volume") or 0), "vw": c})
    return sorted(bars, key=lambda b: b["t"])


def fetch_underlying(cfg, client):
    path = os.path.join(cfg["_data"], "underlying.json")
    if os.path.exists(path):
        return load_json(path)
    manual = os.path.join(cfg["_data"], "underlying.csv")
    if os.path.exists(manual):
        res = underlying_from_csv(manual)
        save_json(path, res)
        print(f"Using your price file {manual} ({len(res)} days)")
        return res
    t = cfg["ticker"]
    frm = (d(cfg["start"]) - dt.timedelta(days=120)).isoformat()
    to = (d(cfg["end"]) + dt.timedelta(days=10)).isoformat()
    print(f"Downloading {t} daily prices {frm} .. {to}")
    try:
        js = client.get(f"/v2/aggs/ticker/{t}/range/1/day/{frm}/{to}",
                        {"adjusted": "true", "sort": "asc", "limit": 50000})
    except (SystemExit, RuntimeError) as e:
        raise SystemExit(f"{e}\n\nCould not download {t} stock prices with this key. Workaround: save a daily "
                         f"price CSV covering {frm} .. {to} (for example from Nasdaq.com historical quotes) as\n"
                         f"  {manual}\nand run the command again.")
    res = js.get("results") or []
    if not res:
        raise SystemExit(f"No daily prices returned for {t}. Response status: {js.get('status')}")
    save_json(path, res)
    return res


def trading_days(underlying):
    days = []
    for b in underlying:
        days.append(dt.datetime.fromtimestamp(b["t"] / 1000, dt.timezone.utc).date())
    return days


def fetch_contracts(cfg, client):
    path = os.path.join(cfg["_data"], "contracts.json")
    if os.path.exists(path):
        return load_json(path)
    t = cfg["ticker"]
    out = []
    today = dt.date.today()
    flags = ["true"] + (["false"] if d(cfg["end"]) >= today else [])
    for expired in flags:
        params = {"underlying_ticker": t, "expiration_date.gte": cfg["start"],
                  "expiration_date.lte": cfg["end"], "expired": expired,
                  "limit": 1000}
        js = client.get("/v3/reference/options/contracts", params)
        page = 1
        while True:
            out.extend(js.get("results") or [])
            print(f"  contract list page {page}: {len(out)} contracts so far")
            nxt = js.get("next_url")
            if not nxt:
                break
            js = client.get(nxt)
            page += 1
    keep = {}
    for c in out:
        if c.get("contract_type") not in ("call", "put"):
            continue
        if c.get("underlying_ticker") != t:
            continue
        if int(c.get("shares_per_contract") or 100) != 100:
            continue
        keep[c["ticker"]] = {k: c.get(k) for k in
                             ("ticker", "contract_type", "strike_price", "expiration_date")}
    res = sorted(keep.values(), key=lambda c: (c["expiration_date"], c["contract_type"], c["strike_price"]))
    save_json(path, res)
    return res


def select_contracts(cfg, contracts, underlying, events):
    sel = cfg["selection"]
    days = trading_days(underlying)
    closes = {day: b["c"] for day, b in zip(days, underlying)}
    import bisect
    picked = []
    unsched = [d(e["date"]) for e in events if e.get("kind") in ("presidential", "government", "news")]
    for c in contracts:
        exp = d(c["expiration_date"])
        i = bisect.bisect_right(days, exp) - 1          # last trading day <= expiration
        if i < 0 or i - sel["dte_max"] - 1 < 0:
            continue
        k = float(c["strike_price"])
        if sel.get("strike_step"):
            if abs((k / sel["strike_step"]) - round(k / sel["strike_step"])) > 1e-9:
                continue
        # moneyness on each day of the short-dated window, measured against the prior close
        # (a big move can carry a contract into the band after it starts, so check every day)
        otms = []
        for j in range(i - sel["dte_max"], i + 1):
            s = closes[days[j - 1]]
            otms.append((k / s - 1.0) if c["contract_type"] == "call" else (1.0 - k / s))
        if not any(sel["otm_select_min"] <= o <= sel["otm_select_max"] for o in otms):
            continue
        otm = otms[0]
        frm = days[max(0, i - sel["dte_max"] - 3)]
        near = any(0 <= (exp - e).days <= sel["event_priority_days"] for e in unsched)
        picked.append({**c, "from": frm.isoformat(), "to": exp.isoformat(),
                       "priority": 0 if near else 1, "otm_ref": round(otm, 4)})
    picked.sort(key=lambda c: (c["priority"], c["expiration_date"], c["contract_type"], c["strike_price"]))
    return picked


def agg_path(cfg, option_ticker):
    return os.path.join(cfg["_data"], "aggs", safe_name(option_ticker) + ".json")


# ------------------------------------------------------------------ commands
def cmd_plan(cfg, client, events, quiet=False):
    und = fetch_underlying(cfg, client)
    contracts = fetch_contracts(cfg, client)
    picked = select_contracts(cfg, contracts, und, events)
    save_json(os.path.join(cfg["_data"], "selected.json"), picked)
    todo = [c for c in picked if not os.path.exists(agg_path(cfg, c["ticker"]))]
    todo_ev = [c for c in todo if c["priority"] == 0]
    per = 60.0 / float(cfg["calls_per_minute"])
    if not quiet:
        print(f"\n{cfg['ticker']}: {len(contracts)} contracts expire {cfg['start']} .. {cfg['end']}")
        print(f"Selected (short-dated, 0-{int(cfg['selection']['otm_select_max']*100)}% out of the money): {len(picked)}")
        print(f"  near events (downloaded first): {sum(1 for c in picked if c['priority']==0)}")
        print(f"Still to download: {len(todo)}  (event windows: {len(todo_ev)})")
        print(f"Estimated time at {cfg['calls_per_minute']} calls/min: "
              f"event windows {len(todo_ev)*per/3600:.1f} h, everything {len(todo)*per/3600:.1f} h")
    return picked


def cmd_run(cfg, client, events, only_events=False, max_calls=None):
    picked = cmd_plan(cfg, client, events)
    todo = [c for c in picked if not os.path.exists(agg_path(cfg, c["ticker"]))]
    if only_events:
        todo = [c for c in todo if c["priority"] == 0]
    if max_calls:
        todo = todo[:max_calls]
    per = 60.0 / float(cfg["calls_per_minute"])
    print(f"\nDownloading daily bars for {len(todo)} contracts. Ctrl+C to pause; re-run to resume.\n")
    t0 = time.time()
    for n, c in enumerate(todo, 1):
        js = client.get(f"/v2/aggs/ticker/{c['ticker']}/range/1/day/{c['from']}/{c['to']}",
                        {"adjusted": "true", "sort": "asc", "limit": 50000})
        save_json(agg_path(cfg, c["ticker"]), {"contract": c, "results": js.get("results") or []})
        if n % 10 == 0 or n == len(todo):
            left = (len(todo) - n) * per / 3600
            print(f"  {n}/{len(todo)} done, about {left:.1f} h left  (last: {c['ticker']})")
    print(f"\nFinished {len(todo)} contracts in {(time.time()-t0)/3600:.2f} h.")


def cmd_status(cfg):
    p = os.path.join(cfg["_data"], "selected.json")
    if not os.path.exists(p):
        print("Nothing planned yet. Run the plan command first.")
        return
    picked = load_json(p)
    done = [c for c in picked if os.path.exists(agg_path(cfg, c["ticker"]))]
    ev = [c for c in picked if c["priority"] == 0]
    ev_done = [c for c in ev if os.path.exists(agg_path(cfg, c["ticker"]))]
    print(f"Downloaded {len(done)}/{len(picked)} contracts (event windows {len(ev_done)}/{len(ev)}).")


def cmd_minute(cfg, client, csv_path):
    with open(csv_path, encoding="utf-8") as f:
        rows = [r for r in csv.DictReader(f)]
    print(f"Downloading 1-minute bars for {len(rows)} contract-days")
    for r in rows:
        tk, day = r["option_ticker"], r["date"]
        p = os.path.join(cfg["_data"], "minute", f"{safe_name(tk)}_{day}.json")
        if os.path.exists(p):
            continue
        js = client.get(f"/v2/aggs/ticker/{tk}/range/1/minute/{day}/{day}",
                        {"adjusted": "true", "sort": "asc", "limit": 50000})
        save_json(p, {"option_ticker": tk, "date": day, "results": js.get("results") or []})
        print(f"  {tk} {day}: {len(js.get('results') or [])} bars")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("config")
    ap.add_argument("command", choices=["plan", "run", "status", "minute"])
    ap.add_argument("file", nargs="?", help="CSV of option_ticker,date for the minute command")
    ap.add_argument("--only-events", action="store_true", help="download only contracts near events")
    ap.add_argument("--max-calls", type=int, default=None, help="stop after this many contracts")
    a = ap.parse_args()
    cfg = load_config(a.config)
    if a.command == "status":
        return cmd_status(cfg)
    events = read_events(cfg)
    client = Client(get_key(), cfg.get("base_url", "https://api.massive.com"), cfg.get("calls_per_minute", 4.8))
    try:
        if a.command == "plan":
            cmd_plan(cfg, client, events)
        elif a.command == "run":
            cmd_run(cfg, client, events, a.only_events, a.max_calls)
        elif a.command == "minute":
            if not a.file:
                raise SystemExit("Give the CSV file: python collect.py CONFIG minute FILE.csv")
            cmd_minute(cfg, client, a.file)
    except KeyboardInterrupt:
        print("\nPaused. Re-run the same command to resume.")
    print(f"API calls this session: {client.calls}")


if __name__ == "__main__":
    main()
