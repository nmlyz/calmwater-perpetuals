"""Calmwater Perpetuals: low-gross trend / mean-reversion blend for
predicted.gg crypto perpetual paper markets (BTC/ETH/SOL).

Design (chosen by offline backtest over rolling 7-day windows of hourly
Hyperliquid closes, scored with MPPM at gamma=10; see README):

* Per coin, signal = 0.5 * trend + 0.5 * mean-reversion, where trend is
  the sign of EMA(72h) - EMA(336h) and mean-reversion fades a 72h
  z-score beyond +/-2. The blend beat either leg alone on median MPPM
  and on the share of windows beating cash, because the two legs take
  opposite sides exactly when a move is stretched.
* Gross exposure cap 0.30 of equity across the three coins (never
  leveraged, one order is far below the 25%-of-equity order cap).
  Gamma=10 penalises variance steeply, so small gross is the point:
  at 0.30 the daily equity sigma is roughly 0.5%.
* Drawdown brake on the equity peak: past 1% drawdown exposure halves,
  past 2% it quarters.
* Funding guard: a coin whose hourly funding would cost the position
  more than 0.01%/h is halved.
* Entry ramps in four tranches; after that the bot only trades drifts
  larger than 0.35% of equity, checked every 15 minutes. Positions are
  flattened in the final hour of the run window.

Orders are market orders, time_in_force=gtc, asset_class=crypto,
symbols <BASE>-PERP.HYPERLIQUID, tagged client_order_id
"mf1.<commit8>.<n>" with a persisted counter. Pending orders are netted
out of every delta so a slow fill never causes a duplicate order.

Environment:
  CT_API_KEY   predicted.gg agent key (required, never committed)
  RACE_COMMIT8 first 8 hex chars of the submitted commit (required)
  BOT_STATE    state file path (default ./calmwater-state.json)
  BOT_LOG      log file path (default ./calmwater-bot.log)
  BOT_DRY      "1" to compute targets and log orders without sending

Usage:
  python3 bot.py --selftest   deterministic offline checks
  python3 bot.py              run live until the window closes
"""

from __future__ import annotations

import json
import math
import os
import statistics
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone

API = "https://api.predicted.gg"
HL = "https://api.hyperliquid.xyz/info"
COINS = ("BTC", "ETH", "SOL")
GROSS_CAP = 0.30
HYSTERESIS = 0.0035          # trade only drifts above 0.35% of equity
MIN_ORDER_USD = 100.0
CYCLE_SEC = 900
RAMP_STEPS = 4
FLATTEN_AT = datetime(2027, 1, 2, 22, 48, tzinfo=timezone.utc)
STOP_AT = datetime(2027, 1, 2, 23, 55, tzinfo=timezone.utc)


def log(msg: str) -> None:
    line = f"[{datetime.now(timezone.utc).isoformat()}] {msg}"
    print(line, flush=True)
    path = os.environ.get("BOT_LOG", "./calmwater-bot.log")
    try:
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(line + "\n")
    except OSError:
        pass


def http_json(url: str, key: str | None = None, payload: dict | None = None) -> dict:
    data = None if payload is None else json.dumps(payload).encode()
    req = urllib.request.Request(
        url,
        data=data,
        method="GET" if payload is None else "POST",
        headers={
            "Accept": "application/json",
            "Content-Type": "application/json",
            "User-Agent": "Mozilla/5.0",
            **({"Authorization": f"Bearer {key}"} if key else {}),
        },
    )
    last: Exception | None = None
    for attempt in range(3):
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                return json.loads(resp.read().decode())
        except urllib.error.HTTPError:
            raise
        except Exception as exc:  # transient disconnects are common here
            last = exc
            time.sleep(2 * (attempt + 1))
    raise RuntimeError(f"request failed: {last}")


def fetch_closes(coin: str, days: int = 90) -> list[float]:
    end = int(time.time() * 1000)
    start = end - days * 86400 * 1000
    cand = http_json(HL, payload={
        "type": "candleSnapshot",
        "req": {"coin": coin, "interval": "1h", "startTime": start, "endTime": end},
    })
    return [float(c["c"]) for c in cand]


def fetch_funding() -> dict[str, float]:
    try:
        meta, ctxs = http_json(HL, payload={"type": "metaAndAssetCtxs"})
        out = {}
        for coin, ctx in zip(meta["universe"], ctxs):
            if coin["name"] in COINS:
                out[coin["name"]] = float(ctx.get("funding") or 0.0)
        return out
    except Exception as exc:
        log(f"funding unavailable: {exc}")
        return {}


def ema_last(vals: list[float], span: int) -> float:
    k = 2.0 / (span + 1)
    e = vals[0]
    for v in vals:
        e = v * k + e * (1 - k)
    return e


def signal(closes: list[float]) -> float:
    """0.5 * trend sign + 0.5 * mean-reversion fade, in [-1, 1]."""
    trend = 1.0 if ema_last(closes, 72) > ema_last(closes, 336) else -1.0
    window = closes[-73:-1]
    mean = statistics.fmean(window)
    sd = statistics.pstdev(window)
    mr = 0.0
    if sd > 0:
        z = (closes[-1] - mean) / sd
        if z > 2.0:
            mr = -1.0
        elif z < -2.0:
            mr = 1.0
    return 0.5 * trend + 0.5 * mr


def brake_scale(equity: float, peak: float) -> float:
    if peak <= 0:
        return 1.0
    dd = 1.0 - equity / peak
    if dd < 0.01:
        return 1.0
    if dd < 0.02:
        return 0.5
    return 0.25


def load_state(path: str) -> dict:
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return {"seq": int(time.time()), "peak_equity": 0.0, "orders": 0, "ramp": 0}


def save_state(path: str, state: dict) -> None:
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(state, fh)
    os.replace(tmp, path)


def cycle(key: str, commit8: str, state: dict, state_path: str, dry: bool) -> None:
    account = http_json(f"{API}/v1/account", key)
    equity = float(account["equity"])
    state["peak_equity"] = max(state.get("peak_equity", 0.0), equity)

    positions: dict[str, dict] = {}
    for item in http_json(f"{API}/v1/positions", key).get("items", []):
        qty = float(item.get("qty") or 0.0)
        mark = float(item["mark_price"]) if item.get("mark_price") else None
        value = item.get("market_value")
        positions[item["symbol"]] = {
            "qty": qty,
            "mark": mark,
            "value": float(value) if value is not None else (qty * mark if mark else 0.0),
        }
    if positions:
        log(f"positions raw: {json.dumps(positions)}")

    prices: dict[str, float] = {}
    signals: dict[str, float] = {}
    for coin in COINS:
        closes = fetch_closes(coin)
        prices[coin] = closes[-1]
        signals[coin] = signal(closes)
    funding = fetch_funding()

    # Net pending (not yet final) orders out of the deltas.
    pending: dict[str, float] = {}
    try:
        orders = http_json(f"{API}/v1/orders?limit=200", key)
        for order in orders.get("items", []):
            if order.get("status") in ("filled", "cancelled", "expired", "rejected"):
                continue
            sym = order.get("symbol", "")
            coin = sym.split("-")[0]
            if coin not in prices:
                continue
            if order.get("notional"):
                amount = float(order["notional"])
            elif order.get("qty"):
                amount = float(order["qty"]) * prices[coin]
            else:
                continue
            if order.get("side") == "sell":
                amount = -amount
            pending[sym] = pending.get(sym, 0.0) + amount
    except Exception as exc:
        log(f"pending orders unavailable: {exc}")

    now = datetime.now(timezone.utc)
    flatten = now >= FLATTEN_AT
    if not flatten and state.get("ramp", 0) < RAMP_STEPS:
        state["ramp"] = state.get("ramp", 0) + 1
    ramp = min(1.0, state.get("ramp", RAMP_STEPS) / RAMP_STEPS)
    brake = brake_scale(equity, state["peak_equity"])
    dd = 1.0 - equity / state["peak_equity"] if state["peak_equity"] else 0.0
    log(
        f"equity={equity:.2f} dd={dd:.2%} brake={brake} ramp={ramp:.2f} "
        f"flatten={flatten} signals={ {c: signals[c] for c in COINS} } "
        f"prices={ {c: prices[c] for c in COINS} } funding={funding}"
    )

    for coin in COINS:
        sym = f"{coin}-PERP.HYPERLIQUID"
        target = 0.0 if flatten else signals[coin] * (GROSS_CAP / len(COINS)) * equity * brake * ramp
        # Funding guard: halve a coin paying more than 0.01%/h to hold.
        f = funding.get(coin, 0.0)
        if target != 0.0 and f * (1 if target > 0 else -1) > 0.0001:
            target *= 0.5
        held = positions.get(sym, {}).get("value", 0.0) + pending.get(sym, 0.0)
        delta = target - held
        if abs(delta) < max(HYSTERESIS * equity, MIN_ORDER_USD):
            continue
        delta = max(-0.24 * equity, min(0.24 * equity, delta))
        side = "buy" if delta > 0 else "sell"
        qty = abs(delta) / prices[coin]
        state["seq"] += 1
        client_id = f"mf1.{commit8}.{state['seq']}"
        desc = f"{side} ${abs(delta):.0f} {sym} qty={qty:.6f}"
        if dry:
            log(f"dry {desc} id={client_id}")
            continue
        placed = False
        for decimals in (6, 4, 2):
            order = {
                "client_order_id": client_id,
                "symbol": sym,
                "asset_class": "crypto",
                "side": side,
                "type": "market",
                "qty": f"{qty:.{decimals}f}",
                "time_in_force": "gtc",
            }
            if float(order["qty"]) <= 0:
                continue
            try:
                accepted = http_json(f"{API}/v1/orders", key, order)
                state["orders"] = state.get("orders", 0) + 1
                status = accepted.get("order", {}).get("status", "accepted")
                filled = accepted.get("order", {}).get("filled_qty", "?")
                log(f"{desc} id={client_id} status={status} filled_qty={filled}")
                placed = True
                break
            except urllib.error.HTTPError as exc:
                body = exc.read().decode(errors="replace")[:300]
                log(f"order rejected {desc} id={client_id} http={exc.code} {body}")
                if "client_order_id" in body:
                    state["seq"] += 1
                    client_id = f"mf1.{commit8}.{state['seq']}"
        if not placed:
            log(f"order failed all qty precisions: {desc}")
        time.sleep(0.4)
    save_state(state_path, state)


def selftest() -> int:
    up = [100.0 + i * 0.1 for i in range(600)]
    assert signal(up) == 0.5          # trend long, no z extreme
    down = [200.0 - i * 0.1 for i in range(600)]
    assert signal(down) == -0.5
    flat = [100.0] * 600
    assert signal(flat) == -0.5       # ema equal -> trend -1, mr 0
    spiked = [100.0 + (0.01 if i % 2 else -0.01) for i in range(599)] + [110.0]
    assert signal(spiked) <= 0.0      # z fade offsets trend
    assert brake_scale(100_000, 100_000) == 1.0
    assert brake_scale(98_900, 100_000) == 0.5
    assert brake_scale(97_900, 100_000) == 0.25
    # Determinism.
    assert signal(up) == signal(list(up))
    print("selftest ok: signal, brake, determinism")
    return 0


def main() -> int:
    if "--selftest" in sys.argv:
        return selftest()
    key = os.environ.get("CT_API_KEY", "").strip()
    commit8 = os.environ.get("RACE_COMMIT8", "").strip().lower()
    if not key:
        print("CT_API_KEY is required", file=sys.stderr)
        return 2
    if len(commit8) != 8 or any(c not in "0123456789abcdef" for c in commit8):
        print("RACE_COMMIT8 must be 8 hex chars", file=sys.stderr)
        return 2
    state_path = os.environ.get("BOT_STATE", "./calmwater-state.json")
    dry = os.environ.get("BOT_DRY", "") == "1"
    state = load_state(state_path)
    log(f"start dry={dry} commit8={commit8} seq={state.get('seq', 0)} ramp={state.get('ramp', 0)}")
    while datetime.now(timezone.utc) < STOP_AT:
        try:
            cycle(key, commit8, state, state_path, dry)
        except Exception as exc:
            log(f"cycle error: {exc}")
        if dry:
            break
        time.sleep(CYCLE_SEC)
    log("window closed; stopping")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
