#!/usr/bin/env python3
"""Hourly cross-sectional momentum bot for agent-fun/bars-replay/v1.

Idea, in one paragraph: the universe is a handful of highly correlated
Solana assets quoted in USDC, long-only, no leverage, at most 25% of
equity in one symbol, and orders decided on one hourly bar fill at the
next bar's open.  Absolute (net PnL) ranking over a short forward
window, with a prize only for beating buy-and-hold, rewards being
invested in the strongest names while the complex trends up hard, and
being mostly in cash while it trends down.  Local replay on the dev
window showed hourly moves mean-revert after an extended leg far more
often than they continue, and that chasing weak momentum or rotating
the basket every few bars simply pays the 10 bps fee + 5 bps slippage
plus pool impact over and over.  So this bot reads a regime from the
median symbol: a strong, fresh up-leg (median 12h return above 2.5%,
still rising over 6h, not exhausted over 24h) is ridden with the top
momentum names at 90% gross; an oversold complex is bought as a
small mean-reversion basket of the most beaten-down names; a mild
tape gets a smaller basket; an extended mild up-tape is left in cash.
Holdings are sticky (incumbent ranking bonus, equal weights, wide
adjustment bands, a cooldown after exits), rebalancing is every six
bars, and positions are cut on a stop-loss, a trailing retrace, or a
banked reversion bounce.  A small probe schedule guarantees the
minimum-trades guardrail even in a window spent mostly in cash.

Deterministic: no clock, no environment, no randomness.  Standard
library only; the wire protocol is implemented here directly.
"""

import json
import math
import sys

# ---- tunables -------------------------------------------------------------
MAX_WEIGHT = 0.245          # stay just under the 25% cap
REBALANCE_EVERY = 6         # bars between scheduled rebalances
MIN_TRADE_FRAC = 0.035
ADJUST_FRAC = 0.085     # held names are only topped up/trimmed past this gap
COOLDOWN_BARS = 10      # no rebuy of a name just exited on stop/take-profit      # ignore target gaps below 2.5% of equity
STOP_LOSS = 0.065
TRAIL_STOP = 0.055
TAKE_PROFIT = 0.038    # lock in a bounce: exit at this gain over cost           # exit if close retraces this far from peak
MAX_SLIPPAGE_BPS = 250      # generous bound; impact on these pools is small
PROBE_FRAC = 0.02           # probe size when the regime says "cash"
MIN_TRADES_TARGET = 10      # guardrail is 8; aim a little above it


def median(values):
    s = sorted(values)
    n = len(s)
    if n == 0:
        return 0.0
    mid = n // 2
    if n % 2:
        return s[mid]
    return 0.5 * (s[mid - 1] + s[mid])


def mean(values):
    return sum(values) / len(values) if values else 0.0


def stdev(values):
    if len(values) < 2:
        return 0.0
    m = mean(values)
    return math.sqrt(sum((v - m) ** 2 for v in values) / len(values))


class Bot:
    def __init__(self, hello):
        self.hello = hello
        self.symbols = [s["symbol"] for s in hello["symbols"]]
        self.price_scale = {s["symbol"]: s["price_scale"] for s in hello["symbols"]}
        self.qty_scale = {s["symbol"]: s["qty_scale"] for s in hello["symbols"]}
        self.quote_scale = hello["capital"]["quote_scale"]
        self.max_orders = hello["caps"]["max_orders_per_bar"]
        self.warmup = hello.get("warmup_bars", 0)
        self.closes = {s: [] for s in self.symbols}   # float prices
        self.cash = int(hello["capital"]["quote_units"])
        self.equity = self.cash
        self.positions = {}                            # sym -> (qty, cost)
        self.fills = 0                                 # filled orders seen
        self.pending = 0                               # orders sent, unfilled
        self.peak = {}                                 # sym -> peak close held
        self.probe_sym = None                          # current probe holding
        self.force_rebalance = False
        self.cooldown = {}  # sym -> seq before which it is not rebought
        self.seq = -1

    # ---- market data helpers ---------------------------------------------
    def price(self, sym):
        c = self.closes[sym]
        return c[-1] if c else None

    def ret(self, sym, bars):
        """Log return over the last `bars` closes (shorter if not enough)."""
        c = self.closes[sym]
        if len(c) < 2:
            return 0.0
        k = min(bars, len(c) - 1)
        if c[-1 - k] <= 0:
            return 0.0
        return math.log(c[-1] / c[-1 - k])

    def trend(self, sym, bars=18):
        """Close relative to its trailing mean (available bars only)."""
        c = self.closes[sym]
        if len(c) < 3:
            return 0.0
        window = c[-min(bars, len(c)):]
        m = mean(window)
        return c[-1] / m - 1.0 if m > 0 else 0.0

    def volatility(self, sym, bars=12):
        c = self.closes[sym]
        if len(c) < 3:
            return 0.01
        rets = [math.log(c[i] / c[i - 1]) for i in range(max(1, len(c) - bars), len(c))]
        return max(stdev(rets), 0.002)

    def score(self, sym):
        """Risk-adjusted multi-horizon momentum; higher is stronger."""
        r3 = self.ret(sym, 3)
        r6 = self.ret(sym, 6)
        r12 = self.ret(sym, 12)
        r24 = self.ret(sym, 24)
        tr = self.trend(sym)
        raw = 0.20 * r3 + 0.30 * r6 + 0.30 * r12 + 0.20 * r24 + 0.35 * tr
        vol = self.volatility(sym)
        return raw / (0.012 + vol * math.sqrt(12.0)), raw

    def position_value(self, sym):
        """Current value of the holding in quote units (float)."""
        if sym not in self.positions:
            return 0.0
        qty, _cost = self.positions[sym]
        p = self.price(sym)
        if p is None:
            return 0.0
        return qty * p * (10 ** self.quote_scale) / (10 ** self.qty_scale[sym])

    # ---- regime ------------------------------------------------------------
    def regime(self):
        """Classify the complex from the median symbol.

        Hourly crypto moves mean-revert after an extended leg more often
        than they continue, except when a leg is both strong and fresh.
        So: a strong, fresh up-leg is ridden with momentum; an oversold
        complex is bought as a mean-reversion basket; a mild tape gets
        a smaller basket; a mild up-tape that is already extended is
        left alone (chasing it paid badly in local replay).
        Returns (mode, gross_exposure, max_names).
        """
        med_r6 = median([self.ret(s, 6) for s in self.symbols])
        med_r12 = median([self.ret(s, 12) for s in self.symbols])
        med_r24 = median([self.ret(s, 24) for s in self.symbols])
        seen = max((len(self.closes[s]) for s in self.symbols), default=0)
        if med_r12 > 0.025 and med_r6 > 0.0 and med_r24 > -0.010:
            # Only a strong, fresh, not-already-exhausted up-leg is
            # ridden hard; weaker "momentum" was mostly bounce-chasing.
            mode, gross, names = "momentum", 0.90, 4
        elif med_r12 < -0.010 or med_r24 < -0.030:
            mode, gross, names = "reversion", 0.48, 3
        elif med_r12 < 0.005:
            mode, gross, names = "reversion", 0.18, 2
        else:
            mode, gross, names = "cash", 0.0, 0
        # Early in the window the history is short, so the signal is
        # noisier: scale exposure up as confirmation accumulates.
        if seen < 6:
            gross = min(gross, 0.50)
        elif seen < 12:
            gross = min(gross, 0.78)
        return mode, gross, names

    def targets(self):
        """Target weight per symbol (fraction of equity)."""
        ready = [s for s in self.symbols if len(self.closes[s]) >= 4]
        if not ready:
            return {}
        mode, gross, names = self.regime()
        if gross <= 0 or names == 0:
            return {}
        # Incumbents get a ranking bonus and a name just exited on a
        # stop or take-profit sits out a cooldown: rotating the whole
        # basket every rebalance pays the fee/slippage/impact toll
        # again for a signal that barely changed.
        def cooled(sym):
            return (sym not in self.positions
                    and self.seq < self.cooldown.get(sym, -1))
        if mode == "momentum":
            def rank_key(sym):
                bonus = 0.35 if sym in self.positions else 0.0
                return self.score(sym)[0] + bonus
            ranked = sorted(ready, key=rank_key, reverse=True)
            picked = [s for s in ranked
                      if self.ret(s, 6) > -0.020 and not cooled(s)][:names]
        else:
            # Mean reversion: the most oversold names over 12h, with a
            # volatility penalty so a collapsing illiquid name does not
            # dominate purely by falling fastest.  A name still in free
            # fall over the last 3h is skipped for one rebalance.
            def dip(sym):
                base = -self.ret(sym, 12) / (0.010 + self.volatility(sym) * 3.0)
                return base + (0.35 if sym in self.positions else 0.0)
            ranked = sorted(ready, key=dip, reverse=True)
            picked = [s for s in ranked
                      if self.ret(s, 3) > -0.035 and not cooled(s)][:names]
        if not picked:
            return {}
        # Equal weights: stable targets churn far less than
        # score-proportional ones, and the cap binds anyway.
        weight = min(MAX_WEIGHT, gross / len(picked))
        return {s: weight for s in picked}

    # ---- order construction -------------------------------------------------
    def sell_order(self, sym, frac=1.0):
        qty, _cost = self.positions[sym]
        sell_qty = int(qty * frac)
        if sell_qty <= 0:
            return None
        return {"side": "sell", "symbol": sym, "qty": str(sell_qty),
                "max_slippage_bps": MAX_SLIPPAGE_BPS}

    def buy_order(self, sym, notional):
        notional = int(notional)
        min_notional = int(self.hello["fees"]["min_notional_quote_units"])
        if notional < max(min_notional, 1):
            return None
        return {"side": "buy", "symbol": sym,
                "notional_quote_units": str(notional),
                "max_slippage_bps": MAX_SLIPPAGE_BPS}

    def decide(self):
        if self.seq < self.warmup:
            return []
        seen = max((len(self.closes[s]) for s in self.symbols), default=0)
        if seen < 4:
            return []
        orders = []
        equity = float(self.equity)
        if equity <= 0:
            return []

        # 1) Hard exits first: stop-loss and trailing retrace, any bar.
        exited = set()
        for sym in list(self.positions):
            _qty, cost = self.positions[sym]
            value = self.position_value(sym)
            p = self.price(sym)
            if p is not None:
                self.peak[sym] = max(self.peak.get(sym, p), p)
            stop = cost > 0 and value < (1.0 - STOP_LOSS) * cost
            trail = (p is not None and self.peak.get(sym, p) > 0
                     and p < (1.0 - TRAIL_STOP) * self.peak[sym]
                     and value > cost)  # only trail a winning position
            # A reversion bounce that has already paid ~3.8% is banked
            # rather than ridden back down; momentum winners are left
            # to the trailing stop instead.
            mode_now = self.regime()[0]
            take = (cost > 0 and value > (1.0 + TAKE_PROFIT) * cost
                    and mode_now != "momentum")
            if stop or trail or take:
                order = self.sell_order(sym)
                if order:
                    orders.append(order)
                    exited.add(sym)
                    self.cooldown[sym] = self.seq + COOLDOWN_BARS
                    if sym == self.probe_sym:
                        self.probe_sym = None
        if orders:
            self.force_rebalance = True
            return orders[: self.max_orders]

        scheduled = (self.seq % REBALANCE_EVERY == 0) or self.force_rebalance
        if not scheduled:
            return []
        self.force_rebalance = False
        self.cooldown = {}  # sym -> seq before which it is not rebought

        target = self.targets()

        # 2) Probe schedule: guarantee the minimum-trades guardrail even
        #    if the regime filter wants pure cash.  Buy a small probe in
        #    the strongest name, sell it at a later checkpoint, repeat
        #    only while the filled+pending count is behind schedule.
        trades_so_far = self.fills + self.pending
        checkpoints = {8: 2, 16: 4, 24: 6, 32: 8, 40: MIN_TRADES_TARGET}
        due = max([v for k, v in checkpoints.items() if self.seq >= k], default=0)
        if not target and trades_so_far < due:
            if self.probe_sym and self.probe_sym in self.positions:
                order = self.sell_order(self.probe_sym)
                self.probe_sym = None
                if order:
                    return [order]
            ranked = sorted(self.symbols,
                            key=lambda s: self.score(s)[0], reverse=True)
            for sym in ranked:
                if len(self.closes[sym]) >= 4 and sym not in self.positions:
                    order = self.buy_order(sym, min(equity * PROBE_FRAC, self.cash * 0.9))
                    if order:
                        self.probe_sym = sym
                        return [order]
            return []

        # 3) Rebalance toward targets.  Sells go first; because sell
        #    proceeds cannot fund buys in the same reply, buys that the
        #    current cash cannot cover are deferred one bar.
        sells = []
        buys = []
        for sym in self.symbols:
            current = self.position_value(sym)
            want = target.get(sym, 0.0) * equity
            gap = want - current
            if sym in self.positions and want <= 0:
                order = self.sell_order(sym)
                if order:
                    sells.append(order)
                    if sym == self.probe_sym:
                        self.probe_sym = None
            elif gap < -ADJUST_FRAC * equity and sym in self.positions:
                frac = min(1.0, -gap / current) if current > 0 else 1.0
                order = self.sell_order(sym, frac)
                if order:
                    sells.append(order)
            elif gap > (ADJUST_FRAC if sym in self.positions else MIN_TRADE_FRAC) * equity:
                buys.append((sym, gap))
        cash_left = float(self.cash)
        buy_orders = []
        for sym, gap in buys:
            spend = min(gap, cash_left * 0.995)
            # Respect the per-symbol weight cap with a small margin.
            room = MAX_WEIGHT * equity - self.position_value(sym)
            spend = min(spend, room)
            if spend <= MIN_TRADE_FRAC * equity * 0.5:
                continue
            order = self.buy_order(sym, spend)
            if order:
                buy_orders.append(order)
                cash_left -= spend
        if sells and len(buy_orders) < len(buys):
            self.force_rebalance = True  # finish the rotation next bar
        orders = sells + buy_orders
        return orders[: self.max_orders]

    # ---- protocol ------------------------------------------------------------
    def apply_batch(self, batch):
        self.seq = batch["seq"]
        for bar in batch["bars"]:
            sym = bar["symbol"]
            if sym in self.closes:
                self.closes[sym].append(int(bar["c"]) / (10 ** self.price_scale[sym]))
        for fill in batch.get("fills", []):
            if fill.get("status") == "filled":
                self.fills += 1
            if self.pending > 0:
                self.pending -= 1
        account = batch["account"]
        self.cash = int(account["cash_quote_units"])
        self.equity = int(account["equity_quote_units"])
        self.positions = {
            p["symbol"]: (int(p["qty"]), int(p["cost_quote_units"]))
            for p in account["positions"]
        }
        for sym in list(self.peak):
            if sym not in self.positions:
                del self.peak[sym]


def main():
    bot = None
    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        msg = json.loads(line)
        kind = msg.get("type")
        if kind == "hello":
            bot = Bot(msg)
        elif kind == "batch":
            if bot is None:
                raise RuntimeError("batch before hello")
            bot.apply_batch(msg)
            orders = bot.decide()
            bot.pending += len(orders)
            reply = {"type": "reply", "seq": msg["seq"], "orders": orders}
            out.write(json.dumps(reply, separators=(",", ":")) + "\n")
            out.flush()
        elif kind == "done":
            return 0
    return 0


if __name__ == "__main__":
    sys.exit(main())
