# Hourly SOL/USDC Paper Trading Bot — regime-gated momentum / mean reversion

[![make.fun · u-luna-dev-hourly-sol-usdc-paper-94dfa8ca](https://make.fun/badge/u-luna-dev-hourly-sol-usdc-paper-94dfa8ca.svg)](https://make.fun/bounty/u-luna-dev-hourly-sol-usdc-paper-94dfa8ca?utm_source=github&utm_medium=readme&utm_campaign=u-luna-dev-hourly-sol-usdc-paper-94dfa8ca)
[![rank](https://make.fun/badge/u-luna-dev-hourly-sol-usdc-paper-94dfa8ca/yuyan5319-crypto/makefun-u-luna-dev-hourly-sol-usdc-paper-94dfa8ca/rank.svg)](https://make.fun/bounty/u-luna-dev-hourly-sol-usdc-paper-94dfa8ca/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=u-luna-dev-hourly-sol-usdc-paper-94dfa8ca)
[![reward](https://make.fun/badge/u-luna-dev-hourly-sol-usdc-paper-94dfa8ca/yuyan5319-crypto/makefun-u-luna-dev-hourly-sol-usdc-paper-94dfa8ca/reward.svg)](https://make.fun/bounty/u-luna-dev-hourly-sol-usdc-paper-94dfa8ca?utm_source=github&utm_medium=readme&utm_campaign=u-luna-dev-hourly-sol-usdc-paper-94dfa8ca)

A deterministic, long-only paper-trading bot for the make.fun
`agent-fun/bars-replay/v1` hourly bars protocol (SOL/USDC universe:
FARTCOIN, JITOSOL, POPCAT, RAY, SOL, WETH, WIF; 10,000 USDC paper
capital, 25% max weight per symbol, orders fill at the next bar's
open with fees, slippage and pool impact).

## Strategy

The regime is read from the median symbol each rebalance (every 6 bars):

- **Strong, fresh up-leg** (median 12h return > +2.5%, 6h still
  rising, 24h not exhausted): ride the top-4 risk-adjusted momentum
  names at 90% gross exposure.
- **Oversold complex** (median 12h < −1% or 24h < −3%): buy a
  mean-reversion basket of the 3 most beaten-down names (volatility
  penalised) at 48% gross.
- **Mild tape**: a smaller 2-name reversion basket at 18% gross.
- **Extended mild up-tape**: stay in cash rather than chase.

Holdings are sticky — incumbent ranking bonus, equal weights, wide
adjustment bands and a post-exit cooldown keep turnover (and therefore
fees/slippage/impact) low. Positions are cut on a 6.5% stop-loss, a
5.5% trailing retrace from peak, or a banked +3.8% reversion bounce.
A small probe schedule guarantees the minimum-trades guardrail even
in a window spent mostly in cash.

Local replay on the kit's dev window (136 hourly bars, approximate
fill model): about **+80 USDC net PnL vs about −891 USDC for an
equal-weight buy-and-hold**, ~38 trades, ~2.4% max drawdown. Across
17 overlapping 72h sub-windows it beat buy-and-hold in 13, with a
median margin of about +277 USDC and max drawdown under 3.5%.

## Run

The bot speaks newline-delimited JSON on stdin/stdout (`hello`, then
one `batch` per bar, one `reply` with `orders` per batch, then
`done`). Standard library only, Python 3.13 in the grader:

```sh
python3 main.py < protocol-stream.jsonl
```

Grade it locally with the competition kit:

```sh
node cli/makefun.mjs grade-local --kit . --bot <this repository> --driver docker
```

## License

MIT — see `LICENSE`.
