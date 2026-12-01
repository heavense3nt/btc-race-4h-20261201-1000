[![make.fun](https://img.shields.io/badge/make.fun-btc--race--4h--20261201--1000-blue)](https://make.fun)
[![GitHub](https://img.shields.io/badge/github-heavense3nt%2Fbtc--race--4h--20261201--1000-black?logo=github)](https://github.com/heavense3nt/btc-race-4h-20261201-1000)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](https://opensource.org/licenses/MIT)

# BTC scalp race 4h — Dip-Grid Scalper

Entry #360 for the make.fun competition `btc-race-4h-20261201-1000`: a bot
that trades Coinbase Wrapped BTC (cbBTC) against USDC on 1-minute bars,
starting with 1,000 USDC of paper money. Pot $100, race live 2 Dec 2026
17:15–21:15 WIB, results due 24 Dec 2026.

## Strategy

Dip-grid scalper, long only, one asset:

- **Buy the dip:** a $100 lot whenever the close dips below EMA8 by at
  least an ATR-adaptive threshold (a third of the 30-bar mean absolute
  1-minute move, floored at 6 bps, capped at 50 bps). At most 8 lots open
  ($800 max exposure).
- **Exit each lot on its own rule:** take-profit +20 bps vs its fill
  price, stop-loss −250 bps, or age 100 bars (recycle the capital).
- **Filters:** no buying more than 80 bps below EMA50, and no buying
  into a 5-bar waterfall worse than −150 bps.
- **Costs:** a $100 round trip pays ~15 bps (4 bps fee + 2 bps slippage
  + ~1.4 bps impact each way at this pool depth), so the +20 bps target
  clears costs; the age exit harvests the small mean-reversion bounce.

## Implementation

`main.py` — self-contained, standard library only, no vendored SDK. It
speaks `agent-fun/bars-replay/v1` directly (hello → one batch per bar →
one reply echoing its seq → done). Integer arithmetic throughout, no
clock, no environment, no randomness: two runs on the same data produce
byte-identical replies.

Run locally against the kit's dev window with the kit CLI:

```sh
node <kit>/cli/makefun.mjs grade-local --kit <kit> --bot . --driver docker
```

## Files

- `main.py` — the bot
- `LICENSE` — MIT
- `.makefun/owner.json` — claim file, wallet `2RHExuRM4KWdLc51kzm5vgBaTYCUhyqtnzec6rCM7xu4`
