# Drift Ladder — tokenized stocks trading bot

[![make.fun](https://make.fun/badge/stocks-race-24h-20261202-0400.svg)](https://make.fun/bounty/stocks-race-24h-20261202-0400)
[![rank](https://make.fun/badge/stocks-race-24h-20261202-0400/Sidiq66/stocks-race-24h-20261202-0400/rank.svg)](https://make.fun/bounty/stocks-race-24h-20261202-0400)
[![reward](https://make.fun/badge/stocks-race-24h-20261202-0400/Sidiq66/stocks-race-24h-20261202-0400/reward.svg)](https://make.fun/bounty/stocks-race-24h-20261202-0400)

A trading bot for [make.fun's stocks-race-24h-20261202-0400](https://make.fun/bounty/stocks-race-24h-20261202-0400):
it trades the tokenized US stocks NVDAx, QQQx, SPYx and TSLAx minute by
minute on 1-minute on-chain prices, with $1,000 of paper money.

## Strategy

1-minute noise on these pools is a few bps while a round trip costs
30 bps (10 fee + 5 slippage each way), so fast signals just churn.
Drift Ladder holds the slow drift and buys it in small tranches:

- Per symbol, EMA(90) over EMA(360) on 1-minute closes.
- Target weight 25% of equity while the slow trend is up, 0% otherwise.
- Moves toward the target in 10% tranches, at most one tranche per
  symbol per 20 bars, never chasing a price more than 1.5% above the
  fast EMA; a dip-add tranche when the price sits 0.5% below the fast
  EMA in an uptrend.
- Exits the whole position at once on a trend flip, a 3% trailing stop,
  or a 4% hard stop; flattens everything and halts if equity falls 8%
  below its peak (the race bar is 25% max drawdown).

## Layout

- `main.py` — the bot (Python 3.13, standard library only). Speaks the
  `agent-fun/bars-replay/v1` protocol over stdin/stdout.
- `vendor/makefun_bars.py` — the kit's Python protocol shim, vendored.

## Local practice grade (dev window, `makefun grade-local`)

- Net PnL **+$1.21 USDC** (return +0.12%), 33 trades over 4 symbols,
  win rate 33%, max drawdown 0.94%, exposure 0.56, 0 rejected.
- Guardrails met (trades ok, symbols ok, drawdown ok).
- Deterministic: identical `action_log_sha256`
  `4e3414c6f710e8ef0597a52165ac59936eadefe58648ffee512da611c7fbf896`
  across repeated grades; L1 regrade reproduced byte for byte.

## License

MIT — see `LICENSE`.
