"""Track record: every signal the screener showed, and what happened after it, by the stated plan.

Plan replayed on closed daily candles after the signal day:
  stop first (conservative if a day touches both), then sell a third at each target,
  move the stop to entry after target 1, and sell the rest on a daily close below the
  20 day average. Fees of 0.2% per round trip are taken off every result.
Results are recomputed from the raw candles on every run, so they cannot drift.
"""
import csv
import json
import sys
from datetime import datetime, timedelta, timezone

FEE = 0.002
DAY_MS = 86_400_000


def signal_date(generated_utc):
    """A scan at day D reads the candle that closed at the start of D, so the signal day is D minus 1."""
    d = datetime.strptime(generated_utc[:10], "%Y-%m-%d") - timedelta(days=1)
    return d.strftime("%Y-%m-%d")


def add_signals(trades, signals, generated_utc):
    """Add new signals to the ledger. One entry per coin per signal day."""
    sd = signal_date(generated_utc)
    have = {t["id"] for t in trades}
    added = []
    for s in signals or []:
        tid = f"{s['symbol']}-{sd}"
        if tid in have:
            continue
        t = {"id": tid, "symbol": s["symbol"], "pair": s.get("pair", s["symbol"] + "USDT"), "type": s.get("type", "Breakout"),
             "signal_date": sd, "entry": s["price"], "stop": s["stop"],
             "targets": ((s.get("plan") or {}).get("targets") or None)}
        trades.append(t)
        have.add(tid)
        added.append(t)
    return added


def _ms(day):
    return int(datetime.strptime(day, "%Y-%m-%d").replace(tzinfo=timezone.utc).timestamp() * 1000)


def replay(t, candles, today_ms):
    """candles: daily rows [open_time_ms, o, h, l, c] oldest first, closed candles only.
    Returns the result fields for trade t."""
    i = next((k for k, x in enumerate(candles) if x[0] == _ms(t["signal_date"])), None)
    out = {"status": "no data", "exit_date": "", "exit_reason": "", "result_pct": None, "r": None, "days": None,
           "targets_hit": 0, "last_price": None}
    if i is None:
        return out
    entry, stop = t["entry"], t["stop"]
    risk = (entry - stop) / entry if entry > stop else None
    targets = t.get("targets")
    if not targets:
        import market
        c = [{"o": x[1], "h": x[2], "l": x[3], "c": x[4], "v": 0} for x in candles[: i + 1]]
        if len(c) >= 50:
            targets = market.plan(c, market.metrics(c), {"price": entry, "stop": stop}).get("targets")
        t["targets"] = targets
    targets = sorted(targets or [])
    left, pnl, st, hit, reason, exit_day = 1.0, 0.0, stop, 0, "", None
    closes = [x[4] for x in candles]
    for j in range(i + 1, len(candles)):
        _, o, h, l, c = candles[j][:5]
        if l <= st:
            px = min(st, o)
            pnl += left * (px / entry - 1)
            left, reason, exit_day = 0.0, ("stop" if st < entry else "stop at entry after TP1"), j
            break
        while hit < len(targets) and h >= targets[hit]:
            pnl += (1 / len(targets)) * (targets[hit] / entry - 1)
            left -= 1 / len(targets)
            hit += 1
            if hit == 1:
                st = max(st, entry)
        if left <= 1e-9:
            left, reason, exit_day = 0.0, "all targets", j
            break
        if j >= 19:
            ma20 = sum(closes[j - 19:j + 1]) / 20
            if c < ma20:
                pnl += left * (c / entry - 1)
                left, reason, exit_day = 0.0, "close below 20 day average", j
                break
    last = candles[-1][4]
    if left > 0:
        res = pnl + left * (last / entry - 1) - FEE
        out.update(status="open", result_pct=round(res * 100, 2), last_price=last,
                   days=(today_ms - candles[i][0]) // DAY_MS)
    else:
        res = pnl - FEE
        out.update(status="closed", exit_reason=reason, result_pct=round(res * 100, 2), last_price=last,
                   exit_date=datetime.fromtimestamp(candles[exit_day][0] / 1000, timezone.utc).strftime("%Y-%m-%d"),
                   days=exit_day - i)
    out["targets_hit"] = hit
    out["r"] = round(res / risk, 2) if risk else None
    return out


def candles_for(fetch, pair, start_day, now_ms):
    """Closed daily candles from 90 days before the signal (for the 20 day average) to now."""
    start = _ms(start_day) - 90 * DAY_MS  # enough history to rebuild targets for signals saved before targets existed
    rows = fetch("/api/v3/klines", {"symbol": pair, "interval": "1d", "startTime": start, "limit": 1000})
    return [[r[0], float(r[1]), float(r[2]), float(r[3]), float(r[4])] for r in rows if r[6] < now_ms]


def update(trades, fetch, now_ms=None):
    now_ms = now_ms or int(datetime.now(timezone.utc).timestamp() * 1000)
    for t in trades:
        try:
            t["result"] = replay(t, candles_for(fetch, t["pair"], t["signal_date"], now_ms), now_ms)
        except Exception as e:  # one coin failing must not stop the rest
            print("track skip", t["id"], e, file=sys.stderr)
    return trades


LOG_COLS = ["Signal date", "Coin", "Type", "Entry", "Stop", "Stop %", "TP1", "TP2", "TP3", "Status", "Exit date",
            "Exit reason", "Targets hit", "Result % after fees", "R multiple", "Days held", "Last price"]


def write_log(trades, path="signals_log.csv"):
    rows = []
    for t in sorted(trades, key=lambda x: (x["signal_date"], x["symbol"])):
        r = t.get("result") or {}
        tg = [float(f"{v:.6g}") for v in (t.get("targets") or [])] + [None, None, None]
        rows.append([t["signal_date"], t["symbol"], t["type"], t["entry"], t["stop"],
                     round((t["stop"] / t["entry"] - 1) * 100, 2), tg[0], tg[1], tg[2], r.get("status", ""),
                     r.get("exit_date", ""), r.get("exit_reason", ""), r.get("targets_hit", ""),
                     r.get("result_pct"), r.get("r"), r.get("days"), r.get("last_price")])
    with open(path, "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(LOG_COLS)
        w.writerows([["" if v is None else v for v in row] for row in rows])
    return rows


MONTH_COLS = ["Coin", "Month", "Close", "Change %", "6 month average", "Trend"]


def monthly_rows(fetch, symbols, months=12):
    """Closed monthly candles per coin: close, change, and trend vs the 6 month average of closes."""
    rows = []
    now = datetime.now(timezone.utc)
    this_month = now.strftime("%Y-%m")
    for s in symbols:
        try:
            k = fetch("/api/v3/klines", {"symbol": s + "USDT", "interval": "1M", "limit": months + 7})
        except Exception as e:
            print("monthly skip", s, e, file=sys.stderr)
            continue
        k = [r for r in k if datetime.fromtimestamp(r[0] / 1000, timezone.utc).strftime("%Y-%m") != this_month]
        closes = [float(r[4]) for r in k]
        for j in range(len(k)):
            if j < len(k) - months:
                continue
            m = datetime.fromtimestamp(k[j][0] / 1000, timezone.utc).strftime("%Y-%m-01")  # first day: Sheets reads it as a date
            chg = round((closes[j] / closes[j - 1] - 1) * 100, 2) if j > 0 else ""
            avg6 = sum(closes[j - 5:j + 1]) / 6 if j >= 5 else None
            trend = ("Up" if closes[j] > avg6 else "Down") if avg6 else ""
            rows.append([s, m, closes[j], chg, round(avg6, 8) if avg6 else "", trend])
    return rows


def write_monthly(rows, path="coin_monthly.csv"):
    with open(path, "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(MONTH_COLS)
        w.writerows(rows)


def load(path="track.json"):
    try:
        return json.load(open(path))
    except Exception:
        return []


def save(trades, path="track.json"):
    json.dump(trades, open(path, "w"), indent=1)
