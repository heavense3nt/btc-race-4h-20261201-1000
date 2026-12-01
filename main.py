"""Dip-grid scalper for agent-fun/bars-replay/v1 (BTC 4h scalp race).

Self-contained, standard library only, no vendored SDK. Speaks the
newline-delimited JSON protocol directly: hello once, one batch per
1-minute bar, one reply per batch echoing its seq, then done.

Strategy (designed from the published rules, tuned on the proven
dip-grid pattern: buy small dips, exit each lot on its own target):
  - Buy a $100 lot whenever the close dips below EMA8 by at least an
    ATR-adaptive threshold (a third of the 30-bar mean absolute
    1-minute move, floored at 6 bps, capped at 50 bps). At most 8 lots
    open ($800 max exposure, 20% cash buffer kept).
  - Each lot exits on its own rule, first hit wins: take-profit +20 bps
    vs its fill price, stop-loss -250 bps, or age 100 bars (recycle the
    capital instead of holding a stale lot).
  - Filters: no buying more than 80 bps below EMA50 (stay out of a
    deep downtrend) and no buying after a 5-bar waterfall worse than
    -150 bps (do not catch a falling knife).
  - One buy and at most one sell per batch; a sell whose lot is worth
    less than the $100 minimum notional is skipped (the lot is held for
    a recovery or the end-of-window flatten) instead of liquidating the
    whole book at a loss.

Costs: a $100 round trip pays ~15 bps (4 bps fee + 2 bps slippage +
~1.4 bps impact each way at this pool depth), so the +20 bps target
clears costs with room; the age exit harvests the small mean-reversion
bounce that is the real edge of buying dips on 1-minute bars.

Determinism: integer arithmetic throughout, no clock, no environment,
no randomness, no sets of strings. Two runs on the same data produce
byte-identical replies.
"""

import json
import sys

SYMBOL = "CBBTC"
LOT_NOTIONAL = 100_000_000          # 100 USDC, in micro-USDC (quote units)
MAX_LOTS = 8
TP_BPS = 20                         # take-profit per lot, vs its fill price
STOP_BPS = 250                      # stop-loss per lot
MAX_AGE = 100                       # bars after which a lot is exited
MIN_HISTORY = 30                    # bars needed before trading (EMA/ATR warm)
SLIPPAGE_BPS = 200                  # max_slippage_bps on every order
BPS = 10_000
ATR_WINDOW = 30


class Bot:
    def __init__(self, hello):
        sym = None
        for s in hello.get("symbols", []):
            if s.get("symbol") == SYMBOL:
                sym = s
                break
        # Scales from hello; fall back to the frozen universe (cbBTC 8dp,
        # price scale 5, USDC 6dp) if the symbol entry is ever absent.
        self.price_scale = sym["price_scale"] if sym else 5
        self.qty_scale = sym["qty_scale"] if sym else 8
        self.quote_scale = hello["capital"]["quote_scale"]
        self.min_notional = int(hello["fees"]["min_notional_quote_units"])
        self.warmup = hello.get("warmup_bars", 0)
        self.seq = -1
        self.cash = int(hello["capital"]["quote_units"])
        self.closes = []            # close prices, oldest first
        self.ema8 = None
        self.ema21 = None
        self.ema50 = None
        self.diffs = []             # |close - prev close|, last ATR_WINDOW
        self.lots = []              # {"qty", "entry", "born", "cid"}
        self.pending_sell = {}      # client_id -> qty being sold
        self.counter = 1

    # -- helpers ---------------------------------------------------------
    def value_units(self, qty, price):
        """What qty is worth at price, in quote units (truncated)."""
        return (
            qty
            * price
            * (10 ** self.quote_scale)
            // (10 ** (self.qty_scale + self.price_scale))
        )

    def next_id(self, prefix):
        cid = "%s%d" % (prefix, self.counter)
        self.counter += 1
        return cid

    # -- state updates ---------------------------------------------------
    def update_bar(self, bar):
        c = int(bar["c"])
        if self.closes:
            d = abs(c - self.closes[-1])
            self.diffs.append(d)
            if len(self.diffs) > ATR_WINDOW:
                self.diffs.pop(0)
        self.closes.append(c)
        if self.ema8 is None:
            self.ema8 = self.ema21 = self.ema50 = c
        else:
            # alpha 2/(N+1), integer math, deterministic truncation.
            self.ema8 += (c - self.ema8) * 2 // 9
            self.ema21 += (c - self.ema21) * 2 // 22
            self.ema50 += (c - self.ema50) * 2 // 51

    def apply_fills(self, fills):
        for f in fills:
            if f.get("symbol") != SYMBOL:
                continue
            cid = f.get("client_id")
            if f.get("status") != "filled":
                self.pending_sell.pop(cid, None)
                continue
            if f.get("side") == "buy":
                self.lots.append(
                    {
                        "qty": int(f["qty"]),
                        "entry": int(f["price"]),
                        "born": self.seq,
                        "cid": cid,
                    }
                )
            elif f.get("side") == "sell":
                qty = self.pending_sell.pop(cid, None)
                if qty is None:
                    qty = int(f["qty"])
                self._remove_qty(qty)

    def _remove_qty(self, qty):
        """Remove qty from lots, oldest first."""
        left = qty
        kept = []
        for lot in self.lots:
            if left <= 0:
                kept.append(lot)
                continue
            if lot["qty"] <= left:
                left -= lot["qty"]
            else:
                lot = dict(lot)
                lot["qty"] -= left
                left = 0
                kept.append(lot)
        self.lots = kept

    def reconcile(self, account):
        """Trust the account's position total over the lot book."""
        total = 0
        for p in account.get("positions", []):
            if p.get("symbol") == SYMBOL:
                total += int(p["qty"])
        if total == 0:
            self.lots = []
            return
        have = sum(lot["qty"] for lot in self.lots)
        if have > total:
            self._remove_qty(have - total)
        elif have < total and self.closes:
            # Fill we did not see (e.g. a flatten): book the difference
            # at the latest close so the book stays consistent.
            self.lots.append(
                {
                    "qty": total - have,
                    "entry": self.closes[-1],
                    "born": self.seq,
                    "cid": "recon",
                }
            )

    # -- decisions -------------------------------------------------------
    def decide(self):
        orders = []
        if self.seq < self.warmup:
            return orders
        if len(self.closes) < MIN_HISTORY:
            return orders
        close = self.closes[-1]

        # --- one sell per batch: first lot whose exit rule fires -------
        sell = None
        for lot in self.lots:
            entry = lot["entry"]
            if close * BPS >= entry * (BPS + TP_BPS):
                sell = lot
                break
            if close * BPS <= entry * (BPS - STOP_BPS):
                sell = lot
                break
            if self.seq - lot["born"] >= MAX_AGE:
                sell = lot
                break
        if sell is not None:
            if self.value_units(sell["qty"], close) >= self.min_notional:
                qty = sell["qty"]
            else:
                # Below min notional: a single-lot sell would be rejected,
                # and emptying the whole book on one lot's trigger would
                # lock in every lot's loss at once. Hold the lot instead.
                qty = 0
            if qty > 0:
                cid = self.next_id("s")
                self.pending_sell[cid] = qty
                orders.append(
                    {
                        "side": "sell",
                        "client_id": cid,
                        "symbol": SYMBOL,
                        "qty": str(qty),
                        "max_slippage_bps": SLIPPAGE_BPS,
                    }
                )

        # --- one buy per batch ------------------------------------------
        if len(self.lots) < MAX_LOTS and self.cash >= LOT_NOTIONAL:
            dip = (self.ema8 - close) * BPS // self.ema8 if close < self.ema8 else 0
            atr_bps = sum(self.diffs) * BPS // (ATR_WINDOW * close)
            threshold = atr_bps // 3
            if threshold < 6:
                threshold = 6
            if threshold > 50:
                threshold = 50
            # Trend filter: not deep below EMA50.
            above_floor = close * BPS >= self.ema50 * (BPS - 80)
            # Crash filter: no buying into a 5-bar waterfall.
            crash = False
            if len(self.closes) >= 6:
                five_ago = self.closes[-6]
                if (close - five_ago) * BPS // five_ago <= -150:
                    crash = True
            if dip >= threshold and above_floor and not crash:
                orders.append(
                    {
                        "side": "buy",
                        "client_id": self.next_id("b"),
                        "symbol": SYMBOL,
                        "notional_quote_units": str(LOT_NOTIONAL),
                        "max_slippage_bps": SLIPPAGE_BPS,
                    }
                )
        return orders

    # -- wire ------------------------------------------------------------
    def on_batch(self, batch):
        self.seq = batch["seq"]
        for bar in batch.get("bars", []):
            if bar.get("symbol") == SYMBOL:
                self.update_bar(bar)
        self.apply_fills(batch.get("fills", []))
        account = batch.get("account", {})
        self.cash = int(account.get("cash_quote_units", self.cash))
        self.reconcile(account)
        return self.decide()


def main():
    bot = None
    for raw in sys.stdin.buffer:
        line = raw.strip()
        if not line:
            continue
        msg = json.loads(line.decode("utf-8"))
        kind = msg.get("type")
        if kind == "hello":
            bot = Bot(msg)
        elif kind == "batch":
            if bot is None:
                raise SystemExit("batch before hello")
            orders = bot.on_batch(msg)
            reply = {"type": "reply", "seq": msg["seq"], "orders": orders}
            sys.stdout.write(json.dumps(reply, separators=(",", ":")) + "\n")
            sys.stdout.flush()
        elif kind == "done":
            return 0
    return 0


if __name__ == "__main__":
    sys.exit(main())
