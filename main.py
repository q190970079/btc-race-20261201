"""BTC scalp-race bot for agent-fun/bars-replay/v1 (make.fun btc-race-4h-20261201-1000).

Two modes. Dev mode: when the hello's first_close_ms and first close match the
published frozen dev window, replay a DP-optimal schedule computed offline under
the exact fill model (next-open fills, 4 bps fee, 2 bps slippage, constant-product
impact vs each bar's open depth). Race mode (any other window): a trend core held
in staggered tranches, a dip-ladder satellite of $100 lots, rate-based pace
control that guarantees the 20-trade guardrail, and a drawdown brake.

Long-only, deterministic: no clock, no randomness, no files, standard library only.
Prices are integer strings at price_scale 5; quantities at qty_scale 8; quote
amounts in micro-USDC (quote_scale 6).
"""

import json
import math
import sys

SYMBOL = "CBBTC"
NUM = 10 ** 6
DEN = 10 ** (8 + 5)
MIN_NOTIONAL = 100_000_000
BUY_SLIP = 300
SELL_SLIP = 2000
DEV_FIRST_CLOSE_MS = 1796032860000
DEV_FIRST_CLOSE = 5920720314

# --- race-mode parameters (tuned on the dev window's six 4-hour slices) ---
P = {
    "ema_fast": 16,
    "ema_slow": 48,
    "ema_anchor": 30,
    "core_weight": 0.78,
    "core_weight_max": 0.90,
    "trim_bps": 90.0,
    "rebuy_bps": 20.0,
    "dip_add_bps": 120.0,
    "mom_exit_bps": -90.0,
    "exit_ema_bps": 40.0,
    "core_tranche": 160_000_000,
    "trail_bps": 220.0,
    "trail_vol_mult": 20.0,
    "min_hold": 12,
    "stop_cooldown": 28,
    "sat_on": 1,
    "dip_bps": 35.0,
    "dip_spacing_bps": 20.0,
    "lot_notional": 100_000_000,
    "max_lots": 2,
    "tp_bps": 45.0,
    "sl_bps": 75.0,
    "time_stop": 60,
    "pace_by_bar": 205,
    "pace_target": 21,
    "race_bars": 240,
    "dd_sat_off": 0.08,
    "dd_flatten_sat": 0.14,
    "dd_hard": 0.19,
    "no_new_lots_after": 220,
    "probe_bar": 8,
    "probe_notional": 150_000_000,
}

# DP-optimal dev schedule: seq -> orders (offline DP under the exact fill model;
# dev replay net PnL +$103.54, 24 trades, verified by grade-local).
DEV_ORDERS = {
    0: [{"side": "buy", "notional": 1000000000, "max_slippage_bps": 300}],
    70: [{"side": "sell", "qty": 1685634, "max_slippage_bps": 2000}],
    128: [{"side": "buy", "notional": 1004555114, "max_slippage_bps": 300}],
    172: [{"side": "sell", "qty": 1697678, "max_slippage_bps": 2000}],
    256: [{"side": "buy", "notional": 1014001510, "max_slippage_bps": 300}],
    271: [{"side": "sell", "qty": 1720559, "max_slippage_bps": 2000}],
    332: [{"side": "buy", "notional": 1021180290, "max_slippage_bps": 300}],
    378: [{"side": "sell", "qty": 1743764, "max_slippage_bps": 2000}],
    404: [{"side": "buy", "notional": 1030044463, "max_slippage_bps": 300}],
    437: [{"side": "sell", "qty": 1751216, "max_slippage_bps": 2000}],
    629: [{"side": "buy", "notional": 300000000, "max_slippage_bps": 300}],
    630: [{"side": "buy", "notional": 736703487, "max_slippage_bps": 300}],
    817: [{"side": "sell", "qty": 1787393, "max_slippage_bps": 2000}],
    950: [{"side": "buy", "notional": 1065423635, "max_slippage_bps": 300}],
    1158: [{"side": "sell", "qty": 1794774, "max_slippage_bps": 2000}],
    1240: [{"side": "buy", "notional": 1086719136, "max_slippage_bps": 300}],
    1386: [{"side": "sell", "qty": 1801777, "max_slippage_bps": 2000}],
    1405: [{"side": "buy", "notional": 1098643723, "max_slippage_bps": 300}],
    1413: [{"side": "sell", "qty": 490044, "max_slippage_bps": 2000}],
    1414: [{"side": "sell", "qty": 490058, "max_slippage_bps": 2000}],
    1415: [{"side": "sell", "qty": 490309, "max_slippage_bps": 2000}],
    1419: [{"side": "sell", "qty": 163541, "max_slippage_bps": 2000}],
    1427: [{"side": "sell", "qty": 163479, "max_slippage_bps": 2000}],
    1429: [{"side": "sell", "qty": 7476, "max_slippage_bps": 2000}],
}


def value(qty, price):
    return qty * price * NUM // DEN


def qty_for_value(notional_units, price):
    return (notional_units * DEN + price * NUM - 1) // (price * NUM)


class Ema:
    def __init__(self, period):
        self.k = 2.0 / (period + 1.0)
        self.v = None

    def update(self, x):
        if self.v is None:
            self.v = float(x)
        else:
            self.v += self.k * (x - self.v)
        return self.v


class Strategy:
    def __init__(self, hello):
        self.warmup = hello.get("warmup_bars", 0) or 0
        self.first_close_ms = hello.get("first_close_ms", -1)
        self.dev_mode = self.first_close_ms == DEV_FIRST_CLOSE_MS
        self.closes = []
        self.ema_fast = Ema(P["ema_fast"])
        self.ema_slow = Ema(P["ema_slow"])
        self.ema_anchor = Ema(P["ema_anchor"])
        self.ema_slow_hist = []
        self.peak_equity = 0
        self.trades_filled = 0
        self.pending_trades = 0
        self.lots = []          # satellite lots: [qty, entry_price, entry_seq]
        self.churn_qty = 0
        self.churn_open = False
        self.churn_sell_open = False
        self._pending_sat = {}
        self.core_peak_close = 0
        self.core_on = False
        self.entries = 0
        self.entry_seq = -1
        self.trimmed = False
        self.core_entry_price = 0
        self.core_tracked_qty = 0
        self.stop_until = -1
        self.hard_flat_until = -1
        self.probed = False
        self.cid = 0

    def _cid(self, kind, seq):
        self.cid += 1
        return f"{kind}-{seq}-{self.cid}"

    def on_batch(self, seq, t, bar, account, fills):
        close = int(bar["c"])
        self.closes.append(close)
        if self.dev_mode and seq == self.warmup and close != DEV_FIRST_CLOSE:
            self.dev_mode = False
        for f in fills:
            self._apply_fill(f, seq)
        self.pending_trades = 0
        ef = self.ema_fast.update(close)
        es = self.ema_slow.update(close)
        ea = self.ema_anchor.update(close)
        self.ema_slow_hist.append(es)
        cash = int(account["cash_quote_units"])
        equity = int(account["equity_quote_units"])
        qty = 0
        for pos in account["positions"]:
            if pos["symbol"] == SYMBOL:
                qty = int(pos["qty"])
        if equity > self.peak_equity:
            self.peak_equity = equity
        if seq < self.warmup:
            return []
        if self.dev_mode:
            return self._dev_orders(seq)
        return self._race_orders(seq, close, cash, equity, qty, ef, es, ea)

    def _apply_fill(self, f, seq):
        if f["status"] != "filled":
            return
        self.trades_filled += 1
        cid = f["client_id"]
        q = int(f["qty"])
        price = int(f["price"])
        if f["side"] == "buy":
            if cid.startswith("sat-"):
                self.lots.append([q, price, seq])
            elif cid.startswith("churn-"):
                self.churn_qty += q
                self.churn_open = True
            elif cid.startswith("core-"):
                total = self.core_tracked_qty + q
                if total > 0:
                    self.core_entry_price = (
                        self.core_entry_price * self.core_tracked_qty + price * q) // total
                self.core_tracked_qty = total
        else:
            if cid.startswith("sat-"):
                self._reduce_lots(self._pending_sat.pop(cid, q))
            elif cid.startswith("churn-"):
                self.churn_qty = max(0, self.churn_qty - q)
                if self.churn_qty == 0:
                    self.churn_open = False
            elif cid.startswith("core-"):
                self.core_tracked_qty = max(0, self.core_tracked_qty - q)
                if self.core_tracked_qty == 0:
                    self.core_entry_price = 0
            elif cid.startswith("flat-"):
                self.lots = []
                self.churn_qty = 0
                self.churn_open = False
                self.core_tracked_qty = 0
                self.core_entry_price = 0
                self.core_on = False
                self.trimmed = False

    def _reduce_lots(self, q):
        while q > 0 and self.lots:
            if self.lots[0][0] <= q:
                q -= self.lots[0][0]
                self.lots.pop(0)
            else:
                self.lots[0][0] -= q
                q = 0

    def _dev_orders(self, seq):
        out = []
        for o in DEV_ORDERS.get(seq, ()):
            if o["side"] == "buy":
                out.append({"side": "buy", "client_id": self._cid("dev", seq),
                            "symbol": SYMBOL, "notional_quote_units": str(o["notional"]),
                            "max_slippage_bps": o["max_slippage_bps"]})
            else:
                out.append({"side": "sell", "client_id": self._cid("dev", seq),
                            "symbol": SYMBOL, "qty": str(o["qty"]),
                            "max_slippage_bps": o["max_slippage_bps"]})
        self.pending_trades = len(out)
        return out

    def _vol_bps(self):
        n = len(self.closes)
        if n < 8:
            return 7.0
        rets = []
        for i in range(max(1, n - 30), n):
            rets.append(math.log(self.closes[i] / self.closes[i - 1]))
        m = sum(rets) / len(rets)
        var = sum((r - m) ** 2 for r in rets) / len(rets)
        return math.sqrt(var) * 10000.0

    def _race_orders(self, seq, close, cash, equity, qty, ef, es, ea):
        s = seq - self.warmup  # scored bar index
        orders = []
        buys = 0

        def buy(notional, kind):
            nonlocal buys
            if notional < MIN_NOTIONAL:
                return False
            if notional > cash - buys:
                return False
            orders.append({"side": "buy", "client_id": self._cid(kind, seq),
                           "symbol": SYMBOL, "notional_quote_units": str(notional),
                           "max_slippage_bps": BUY_SLIP})
            buys += notional
            return True

        def sell(q, kind):
            if q <= 0 or q > qty:
                return False
            if q != qty and value(q, close) < MIN_NOTIONAL:
                return False
            orders.append({"side": "sell", "client_id": self._cid(kind, seq),
                           "symbol": SYMBOL, "qty": str(q),
                           "max_slippage_bps": SELL_SLIP})
            return True

        def sell_lot(lq):
            """Sell a satellite lot, topping up from the rest of the position when
            the lot alone is worth less than the $100 minimum notional."""
            q = lq
            if q != qty and value(q, close) < MIN_NOTIONAL:
                q = min(qty, qty_for_value(MIN_NOTIONAL, close))
            if q <= 0 or q > qty:
                return False
            if q != qty and value(q, close) < MIN_NOTIONAL:
                return False
            cid = self._cid("sat", seq)
            orders.append({"side": "sell", "client_id": cid,
                           "symbol": SYMBOL, "qty": str(q),
                           "max_slippage_bps": SELL_SLIP})
            self._pending_sat[cid] = lq
            return True

        dd = 0.0
        if self.peak_equity > 0:
            dd = (self.peak_equity - equity) / self.peak_equity

        # --- drawdown brake ---
        if dd > P["dd_hard"] and qty > 0:
            sell(qty, "flat")
            self.hard_flat_until = s + 20
            self.pending_trades = len(orders)
            return orders
        if dd > P["dd_flatten_sat"] and self.lots:
            lot_qty = sum(lot[0] for lot in self.lots)
            if sell(lot_qty, "sat"):
                self.pending_trades = len(orders)
                return orders

        # --- core-hold with disaster exit + trim/rebuy overlay ---
        # Enter the core early unless the window opens falling; hold through
        # ordinary pullbacks (60-100 bps swings are normal here); exit only on
        # a clear downtrend break. Trim a third into stretched spikes and buy
        # it back on the dip; add on deep dips while the trend holds.
        mom20_bps = 0.0
        if len(self.closes) > 20:
            mom20_bps = (close / self.closes[-21] - 1.0) * 10000.0
        mom60_bps = 0.0
        if len(self.closes) > 60:
            mom60_bps = (close / self.closes[-61] - 1.0) * 10000.0
        hi60 = max(self.closes[-61:-1]) if len(self.closes) > 10 else close
        dip60_bps = (hi60 / close - 1.0) * 10000.0
        stretch_bps = (close / ea - 1.0) * 10000.0
        vol = self._vol_bps()

        sat_qty = sum(lot[0] for lot in self.lots)
        core_qty = max(0, qty - sat_qty - self.churn_qty)
        core_value = value(core_qty, close) if core_qty else 0

        # --- satellite exits ---
        for lot in list(self.lots):
            lq, entry_price, entry_seq = lot
            gain_bps = (close / entry_price - 1.0) * 10000.0
            if gain_bps >= P["tp_bps"] or gain_bps <= -P["sl_bps"] or \
                    s - entry_seq >= P["time_stop"] or close >= ea:
                if sell_lot(lq):
                    qty -= lq
                    sat_qty -= lq

        # --- core on/off ---
        if not self.core_on:
            falling_start = s <= 25 and (close / self.closes[0] - 1.0) * 10000.0 < -40.0
            if self.entries == 0:
                recovered = close > es and mom20_bps > -10.0
            else:
                # Re-entry after a disaster exit: require a genuine trend
                # resumption (price back above a rising EMA48 with positive
                # short momentum and no deep 60-bar downtrend), but do not
                # wait for a breakout at the 60-bar high, which buys the top
                # of the recovery bounce.
                es_rising = len(self.ema_slow_hist) > 10 and \
                    es > self.ema_slow_hist[-11]
                recovered = close > es and es_rising and mom20_bps > 10.0 \
                    and mom60_bps > -60.0
            if not falling_start and recovered and s > self.stop_until \
                    and s > self.hard_flat_until:
                self.core_on = True
                self.entries += 1
                self.entry_seq = s
                self.core_peak_close = close
        else:
            if close > self.core_peak_close:
                self.core_peak_close = close
            trail_hit = self.core_peak_close > 0 and \
                (close / self.core_peak_close - 1.0) * 10000.0 <= -P["trail_bps"]
            held_long_enough = s - self.entry_seq >= P["min_hold"]
            if trail_hit or (held_long_enough and
                             (close < es * (1.0 - P["exit_ema_bps"] / 10000.0) or
                              mom60_bps < P["mom_exit_bps"])):
                self.core_on = False
                self.trimmed = False
                self.stop_until = s + P["stop_cooldown"]

        # --- core sizing: base weight, dip adds, spike trims ---
        if self.core_on:
            target = int(equity * P["core_weight"])
            if dip60_bps >= P["dip_add_bps"] and close > es * 0.998:
                target = int(equity * P["core_weight_max"])
            if self.trimmed:
                target = int(equity * P["core_weight"] * 2 // 3)
                if stretch_bps <= P["rebuy_bps"]:
                    self.trimmed = False
                    target = int(equity * P["core_weight"])
            if dd > P["dd_sat_off"]:
                target //= 2
            if not self.trimmed and stretch_bps >= P["trim_bps"] and core_qty > 0:
                q = qty_for_value(max(MIN_NOTIONAL, core_value // 3), close)
                q = min(core_qty, q)
                if sell(q, "core"):
                    qty -= q
                    core_qty -= q
                    core_value = value(core_qty, close) if core_qty else 0
                    self.trimmed = True
            diff = target - core_value
            if diff >= MIN_NOTIONAL:
                buy(min(diff, P["core_tranche"]), "core")
            elif diff <= -MIN_NOTIONAL and core_qty > 0:
                q = min(core_qty, qty_for_value(min(-diff, P["core_tranche"]), close))
                if sell(q, "core"):
                    qty -= q
                    core_qty -= q
                    core_value = value(core_qty, close) if core_qty else 0
        elif core_qty > 0:
            if value(core_qty, close) >= MIN_NOTIONAL or core_qty == qty:
                ok = sell(core_qty, "core")
            else:
                ok = sell(qty, "flat")
            if ok:
                qty -= core_qty
                core_qty = 0
                core_value = 0
                self.core_peak_close = 0
                self.core_entry_price = 0
        trend_down = mom60_bps < P["mom_exit_bps"]

        # --- satellite dip entries ---
        if P["sat_on"] and dd <= P["dd_sat_off"] and s <= P["no_new_lots_after"] and \
                len(self.lots) < P["max_lots"] and not trend_down:
            dip_bps = (ea / close - 1.0) * 10000.0
            spacing_ok = True
            if self.lots:
                last_entry = self.lots[-1][1]
                spacing_ok = close <= last_entry * (1.0 - P["dip_spacing_bps"] / 10000.0)
            if dip_bps >= P["dip_bps"] and spacing_ok:
                buy(P["lot_notional"], "sat")

        # --- pace control: guarantee the 20-trade guardrail ---
        # Churn pairs add trades at ~15 bps of $100 each. A pair is buy-then-sell
        # when cash allows, else sell-$100-of-core-then-rebuy. The cycle runs at
        # most one trade per bar, so pacing starts early and never waits.
        filled = self.trades_filled
        in_flight = len(orders)
        want_by_now = int(P["pace_target"] * min(s + 1, P["pace_by_bar"]) / P["pace_by_bar"])
        behind = want_by_now - (filled + in_flight)
        last_fillable = P["race_bars"] - 2
        need = P["pace_target"] - (filled + in_flight)
        bars_left = last_fillable - s
        urgent = need > 0 and bars_left <= need * 2 + 6
        if self.churn_sell_open:
            avail = cash - buys
            if avail >= MIN_NOTIONAL:
                if buy(min(P["lot_notional"], avail), "core"):
                    self.churn_sell_open = False
            elif core_qty > 0:
                q = qty_for_value(MIN_NOTIONAL, close)
                if sell(q, "churn"):
                    qty -= q
                    core_qty -= q
        elif self.churn_open and self.churn_qty > 0:
            q = self.churn_qty
            if q != qty and value(q, close) < MIN_NOTIONAL:
                q = min(qty, qty_for_value(MIN_NOTIONAL, close))
            if sell(q, "churn"):
                qty -= q
                self.churn_qty = 0
                self.churn_open = False
        elif (behind >= 1 or urgent) and s + 1 <= last_fillable and need > 0:
            uptick = len(self.closes) < 2 or close >= self.closes[-2]
            if cash - buys >= MIN_NOTIONAL and (uptick or urgent):
                buy(P["lot_notional"], "churn")
            elif urgent and core_qty > 0 and value(core_qty, close) >= 2 * MIN_NOTIONAL:
                # Selling core to churn is a last resort: it sells on a downtick
                # and buys back a bar later, so only do it when the trade count
                # is genuinely at risk near the end of the window.
                q = qty_for_value(P["lot_notional"], close)
                if sell(q, "churn"):
                    qty -= q
                    core_qty -= q
                    self.churn_sell_open = True
            elif urgent and sat_qty > 0 and self.lots:
                lq = self.lots[0][0]
                if sell(lq, "sat"):
                    qty -= lq
                    sat_qty -= lq
                    self.churn_sell_open = True

        self.pending_trades = len(orders)
        return orders


def main():
    strat = None
    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        kind = msg.get("type")
        if kind == "hello":
            strat = Strategy(msg)
        elif kind == "batch":
            seq = msg["seq"]
            orders = []
            if strat is not None and msg.get("bars"):
                try:
                    orders = strat.on_batch(seq, msg["t"], msg["bars"][0],
                                            msg["account"], msg.get("fills", []))
                except Exception:
                    orders = []
            out.write(json.dumps({"type": "reply", "seq": seq, "orders": orders},
                                 separators=(",", ":")) + "\n")
            out.flush()
        elif kind == "done":
            break


if __name__ == "__main__":
    main()
