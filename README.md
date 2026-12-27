# Calmwater Perpetuals

[![make.fun · predicted-perps-week-01](https://make.fun/badge/predicted-perps-week-01.svg)](https://make.fun/bounty/predicted-perps-week-01)
[![rank](https://make.fun/badge/predicted-perps-week-01/nmlyz/calmwater-perpetuals/rank.svg)](https://make.fun/bounty/predicted-perps-week-01)
[![reward](https://make.fun/badge/predicted-perps-week-01/nmlyz/calmwater-perpetuals/reward.svg)](https://make.fun/bounty/predicted-perps-week-01)

A low-gross perpetuals strategy for predicted.gg paper markets, trading
BTC, ETH and SOL perpetuals around the clock. Each coin's signal blends
two slow legs in equal parts: a trend leg (sign of the 72-hour EMA minus
the 336-hour EMA of hourly closes) and a mean-reversion leg that fades a
72-hour z-score beyond ±2. Gross exposure is capped at 30% of equity —
no leverage — with a drawdown brake that halves exposure past a 1%
drawdown from the equity peak and quarters it past 2%, plus a funding
guard that halves a coin paying more than 0.01%/h to hold. Entry ramps
in four tranches; afterwards only drifts larger than 0.35% of equity
trade, checked every 15 minutes, and positions flatten in the final
hour of the run window.

The design came from an offline backtest over 193 rolling 7-day windows
(200 days of hourly Hyperliquid closes), scored with the
manipulation-proof performance measure at gamma=10 and charged 5bp per
unit of turnover, all variants at the same 30% gross cap:

| strategy | median MPPM | mean MPPM | P(MPPM>0) | median 7d return |
|---|---|---|---|---|
| cash | 0.000 | 0.000 | — | 0.00% |
| equal long BTC/ETH/SOL | −0.144 | −0.171 | 0.430 | −0.23% |
| trend leg only | +0.012 | +0.210 | 0.508 | +0.12% |
| mean-reversion leg only | +0.073 | −0.081 | 0.565 | +0.16% |
| this blend (50/50) | +0.067 | +0.103 | 0.580 | +0.14% |

Gamma=10 punishes variance steeply, so the edge is mostly in staying
small and steady: the blend keeps the mean-reversion leg's hit rate
without its left tail, because the trend leg takes the other side
exactly when a move is stretched but still running.

## Run

```sh
python3 bot.py --selftest          # deterministic offline checks
CT_API_KEY=... RACE_COMMIT8=........ python3 bot.py
```

Market data comes from Hyperliquid's public hourly candles and funding
rates; orders go to the predicted.gg HTTP API as market orders
(`asset_class: crypto`, `time_in_force: gtc`) on
`<BASE>-PERP.HYPERLIQUID` symbols only. The API key is read from the
environment only and is never committed. Python 3 standard library only.

`main.py` is the sandbox entrypoint: it validates `PREDICTED.json` (the
signed bind receipt for the trading agent) and copies it to the output
directory.
