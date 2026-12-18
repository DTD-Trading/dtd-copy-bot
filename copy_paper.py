#!/usr/bin/env python3
"""DTD copy-trader: PAPER TRADING ONLY. No real money, no orders, no keys.

Mirrors the open positions of a handful of public Hyperliquid wallets on a
simulated 1,000 USD account. Everything it reads is public data.

Commands:
  python copy_paper.py once      one cycle (what the scheduled job runs)
  python copy_paper.py summary   print the results
  python copy_paper.py reset     start again from scratch (clears the halt too)
"""
import csv, json, os, sys, time, urllib.request, datetime as dt

API = "https://api.hyperliquid.xyz/info"
LEADERBOARD = "https://stats-data.hyperliquid.xyz/Mainnet/leaderboard"

HERE = os.path.dirname(os.path.abspath(__file__))
DATA = os.path.join(HERE, "data")
STATE = os.path.join(DATA, "copy_state.json")
TRADES = os.path.join(DATA, "copy_trades.csv")
EQUITY = os.path.join(DATA, "copy_equity.csv")

START_CAPITAL = 1000.0     # paper account, same size as the post we compare with
N_WALLETS = 8              # how many wallets to follow
MAX_LEV_PER_WALLET = 3.0   # cap on the leverage we copy from one wallet
MAX_GROSS_LEV = 3.0        # cap on our total exposure vs equity
FEE = 0.00045              # 0.045% taker fee per side
SLIP = 0.0003              # 0.03% slippage per side, always against us
REBALANCE = 0.25           # only resize when the target moves by more than 25%
DUST = 0.02                # ignore wallet positions smaller than 2% of their account
KILL_DD = 0.10             # halt everything at a 10% fall from the equity peak
REFRESH_SECS = 7 * 86400   # re-pick wallets weekly
SAVE_SECS = 55 * 60        # write files at most hourly unless a trade happened


def _post(payload, timeout=25):
    req = urllib.request.Request(API, data=json.dumps(payload).encode(),
                                 headers={"Content-Type": "application/json", "User-Agent": "dtd-paper"})
    return json.load(urllib.request.urlopen(req, timeout=timeout))


def _get(url, timeout=90):
    req = urllib.request.Request(url, headers={"User-Agent": "dtd-paper"})
    return json.load(urllib.request.urlopen(req, timeout=timeout))


post, get = _post, _get   # replaced in tests


def fnum(x, d=0.0):
    try:
        return float(x)
    except Exception:
        return d


def utc(ts):
    return dt.datetime.fromtimestamp(ts, dt.timezone.utc).strftime("%Y-%m-%d %H:%M")


def new_state():
    return {"realized": 0.0, "fees": 0.0, "peak": START_CAPITAL, "halted": False, "halt_reason": "",
            "wallets": [], "wallets_at": 0, "positions": {}, "last_save": 0, "started": int(time.time())}


def load():
    if os.path.exists(STATE):
        return json.load(open(STATE))
    return new_state()


# ---------- wallet selection (pure, tested) ----------
def select_wallets(rows, n=N_WALLETS, exclude=()):
    """Pick wallets that are profitable over week, month and all-time, mid-sized,
    active but not high-frequency market makers, and not absurdly lucky."""
    scored = []
    for r in rows:
        try:
            av = fnum(r["accountValue"])
            w = {k: v for k, v in r["windowPerformances"]}
            mroi, wroi, aroi = fnum(w["month"]["roi"]), fnum(w["week"]["roi"]), fnum(w["allTime"]["roi"])
            mvlm = fnum(w["month"]["vlm"])
            addr = r["ethAddress"].lower()
        except Exception:
            continue
        if not (50_000 <= av <= 10_000_000):
            continue
        if not (0.05 <= mroi <= 3.0):      # positive, but not a one-off lottery win
            continue
        if wroi < -0.05 or aroi < 0.2:     # not collapsing now, and a history that is positive
            continue
        if not (1 <= mvlm / av <= 80):     # active, but not a high-frequency bot
            continue
        score = min(mroi, 1.0) + 0.5 * min(max(wroi, -0.05), 0.5) + 0.2 * min(aroi, 3.0)
        scored.append((score, addr))
    scored.sort(reverse=True)
    return [a for _, a in scored if a not in exclude][:n]


def wallet_targets(addr):
    """What a wallet holds right now: {coin: (direction, leverage_ratio)}."""
    st = post({"type": "clearinghouseState", "user": addr})
    av = fnum(st["marginSummary"]["accountValue"])
    if av <= 0:
        return {}
    out = {}
    for ap in st.get("assetPositions", []):
        p = ap["position"]
        szi = fnum(p["szi"])
        ratio = abs(fnum(p["positionValue"])) / av
        if szi == 0 or ratio < DUST:
            continue
        out[p["coin"]] = (1 if szi > 0 else -1, min(ratio, MAX_LEV_PER_WALLET))
    tot = sum(r for _, r in out.values())
    if tot > MAX_LEV_PER_WALLET:                       # cap the wallet's TOTAL, not just each position
        k = MAX_LEV_PER_WALLET / tot
        out = {c: (d, r * k) for c, (d, r) in out.items()}
    return out


# ---------- paper account ----------
def unrealized(state, mids):
    u = 0.0
    for p in state["positions"].values():
        px = fnum(mids.get(p["coin"]))
        if px:
            u += p["dir"] * p["qty"] * (px - p["entry"])
    return u


def equity(state, mids):
    return START_CAPITAL + state["realized"] - state["fees"] + unrealized(state, mids)


def log_trade(row):
    os.makedirs(DATA, exist_ok=True)
    new = not os.path.exists(TRADES)
    with open(TRADES, "a", newline="") as f:
        w = csv.writer(f)
        if new:
            w.writerow(["opened_utc", "closed_utc", "wallet", "coin", "side", "qty", "entry", "exit",
                        "pnl_usd_net", "hours_held", "reason"])
        w.writerow(row)


def close_pos(state, key, qty, px, ts, reason):
    p = state["positions"][key]
    qty = min(qty, p["qty"])
    exit_px = px * (1 - SLIP * p["dir"])
    pnl = p["dir"] * qty * (exit_px - p["entry"])
    fee_exit = FEE * qty * exit_px
    state["realized"] += pnl
    state["fees"] += fee_exit
    net = pnl - fee_exit - FEE * qty * p["entry"]      # entry fee was already charged when opened
    log_trade([utc(p["opened"]), utc(ts), p["wallet"][:6] + ".." + p["wallet"][-4:], p["coin"],
               "LONG" if p["dir"] > 0 else "SHORT", round(qty, 6), round(p["entry"], 6), round(exit_px, 6),
               round(net, 4), round((ts - p["opened"]) / 3600, 2), reason])
    if qty >= p["qty"] - 1e-12:
        del state["positions"][key]
    else:
        p["qty"] -= qty
    return True


def open_pos(state, key, wallet, coin, direction, notional, px, ts):
    entry = px * (1 + SLIP * direction)
    qty = notional / entry
    state["fees"] += FEE * qty * entry
    if key in state["positions"]:                       # adding to an existing position
        p = state["positions"][key]
        tot = p["qty"] + qty
        p["entry"] = (p["entry"] * p["qty"] + entry * qty) / tot
        p["qty"] = tot
    else:
        state["positions"][key] = {"wallet": wallet, "coin": coin, "dir": direction, "qty": qty,
                                   "entry": entry, "opened": ts}
    return True


def step(state, mids, targets, dropped, ts):
    """Move the paper account toward the wallets' positions. Returns True if any trade happened.
    targets: {wallet: {coin: (dir, ratio)}} for wallets we could read this cycle.
    dropped: wallets no longer followed (their positions are closed)."""
    traded = False
    if state["halted"]:
        return False
    eq = equity(state, mids)
    n = max(len(state["wallets"]), 1)
    per_wallet = eq / n
    want = {}
    for wallet, coins in targets.items():
        for coin, (d, ratio) in coins.items():
            want[wallet + "|" + coin] = (wallet, coin, d, per_wallet * ratio)
    gross = sum(v[3] for v in want.values())
    cap = MAX_GROSS_LEV * eq
    if gross > cap > 0:
        scale = cap / gross
        want = {k: (w, c, d, nv * scale) for k, (w, c, d, nv) in want.items()}
    for key in list(state["positions"].keys()):
        p = state["positions"][key]
        px = fnum(mids.get(p["coin"]))
        if not px:
            continue
        if p["wallet"] in dropped:
            traded |= close_pos(state, key, p["qty"], px, ts, "wallet dropped")
            continue
        if p["wallet"] not in targets:       # could not read this wallet this cycle: leave it alone
            continue
        w = want.get(key)
        if w is None:
            traded |= close_pos(state, key, p["qty"], px, ts, "wallet closed")
        elif w[2] != p["dir"]:
            traded |= close_pos(state, key, p["qty"], px, ts, "wallet flipped")
        else:
            cur = p["qty"] * px
            if cur > 0 and abs(w[3] - cur) / cur > REBALANCE:
                if w[3] < cur:
                    traded |= close_pos(state, key, (cur - w[3]) / px, px, ts, "wallet reduced")
                else:
                    traded |= open_pos(state, key, p["wallet"], p["coin"], p["dir"], w[3] - cur, px, ts)
    for key, (wallet, coin, d, notional) in want.items():
        px = fnum(mids.get(coin))
        if key not in state["positions"] and px and notional > 5:
            traded |= open_pos(state, key, wallet, coin, d, notional, px, ts)
    return traded


def kill_switch(state, mids, ts):
    eq = equity(state, mids)
    state["peak"] = max(state["peak"], eq)
    dd = (state["peak"] - eq) / state["peak"]
    if dd >= KILL_DD and not state["halted"]:
        for key in list(state["positions"].keys()):
            px = fnum(mids.get(state["positions"][key]["coin"]))
            if px:
                close_pos(state, key, state["positions"][key]["qty"], px, ts, "kill switch")
        state["halted"] = True
        state["halt_reason"] = "10%% drawdown kill switch at %s UTC" % utc(ts)
        return True
    return False


def save(state, mids, ts, force=False):
    if not force and ts - state["last_save"] < SAVE_SECS:
        return False
    os.makedirs(DATA, exist_ok=True)
    eq = equity(state, mids)
    dd = (state["peak"] - eq) / state["peak"] * 100
    new = not os.path.exists(EQUITY)
    with open(EQUITY, "a", newline="") as f:
        w = csv.writer(f)
        if new:
            w.writerow(["utc", "equity_usd", "drawdown_pct", "open_positions"])
        w.writerow([utc(ts), round(eq, 2), round(dd, 2), len(state["positions"])])
    state["last_save"] = ts
    json.dump(state, open(STATE + ".tmp", "w"), indent=1)
    os.replace(STATE + ".tmp", STATE)
    open(os.path.join(DATA, "summary.txt"), "w").write(summary_text(state, mids))
    return True


def summary_text(state, mids=None):
    rows = list(csv.DictReader(open(TRADES))) if os.path.exists(TRADES) else []
    eqs = list(csv.DictReader(open(EQUITY))) if os.path.exists(EQUITY) else []
    n = len(rows)
    wins = sum(fnum(r["pnl_usd_net"]) > 0 for r in rows)
    net = sum(fnum(r["pnl_usd_net"]) for r in rows)
    hold = sum(fnum(r["hours_held"]) for r in rows) / n if n else 0
    cur = fnum(eqs[-1]["equity_usd"]) if eqs else START_CAPITAL
    maxdd = max((fnum(r["drawdown_pct"]) for r in eqs), default=0.0)
    ret = (cur - START_CAPITAL) / START_CAPITAL * 100
    ratio = "n/a" if maxdd <= 0 else "%.2f" % (ret / maxdd)
    started = utc(state["started"])
    out = ["DTD copy-trader - PAPER ONLY (no real money). Not financial advice.",
           "Started: %s UTC | updated: %s UTC" % (started, utc(state["last_save"] or time.time())),
           "Equity: %.2f USD on a %.0f USD paper account (%+.1f%%)" % (cur, START_CAPITAL, ret),
           "Closed trades: %d | win rate %s | average hold %.1f h | net on closed trades %+.2f USD (after fees and slippage)" %
           (n, ("%.0f%%" % (wins / n * 100)) if n else "n/a", hold, net),
           "Worst fall from peak: %.1f%% | return / worst fall: %s" % (maxdd, ratio),
           "Open positions: %d | wallets followed: %d" % (len(state["positions"]), len(state["wallets"]))]
    if state["halted"]:
        out.append("HALTED: " + state["halt_reason"])
    return "\n".join(out) + "\n"


def run_once():
    ts = int(time.time())
    state = load()
    mids = post({"type": "allMids"})
    dropped = set()
    if not state["halted"] and (not state["wallets"] or ts - state["wallets_at"] > REFRESH_SECS):
        try:
            rows = get(LEADERBOARD)["leaderboardRows"]
            picked = select_wallets(rows)
            if picked:
                dropped = set(state["wallets"]) - set(picked)
                state["wallets"], state["wallets_at"] = picked, ts
                print("wallets refreshed: %d followed, %d dropped" % (len(picked), len(dropped)))
        except Exception as e:
            print("wallet refresh failed, keeping old list: %r" % (e,))
    targets = {}
    for w in state["wallets"]:
        try:
            targets[w] = wallet_targets(w)
        except Exception as e:
            print("could not read %s: %r" % (w[:8], e))
    traded = step(state, mids, targets, dropped, ts)
    halted_now = kill_switch(state, mids, ts)
    saved = save(state, mids, ts, force=(traded or halted_now or state["last_save"] == 0))
    print("cycle %s UTC: traded=%s saved=%s equity=%.2f positions=%d%s" %
          (utc(ts), traded, saved, equity(state, mids), len(state["positions"]),
           " HALTED" if state["halted"] else ""))


if __name__ == "__main__":
    mode = sys.argv[1] if len(sys.argv) > 1 else "once"
    if mode == "once":
        run_once()
    elif mode == "summary":
        print(summary_text(load()))
    elif mode == "reset":
        for p in (STATE, TRADES, EQUITY):
            if os.path.exists(p):
                os.remove(p)
        print("reset done")
    else:
        print(__doc__)
