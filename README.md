# Breadth-Scaled Momentum Rotation

![Competition](https://make.fun/badge/u-vinzsenzo-hourly-solana-trading-5475075b.svg)
![Rank](https://make.fun/badge/u-vinzsenzo-hourly-solana-trading-5475075b/Anuelss/makefun-hourly-solana-sprint/rank.svg)
![Reward](https://make.fun/badge/u-vinzsenzo-hourly-solana-trading-5475075b/Anuelss/makefun-hourly-solana-sprint/reward.svg)

An automated hourly trading bot for the make.fun Hourly Solana Trading Bot
Sprint. It trades paper money only, on hourly bars replayed by the
`agent-fun/bars-replay/v1` harness across seven Solana assets. Nothing is
traded for real.

## Strategy

- Every bar, each asset is scored by volatility-normalised momentum over
  3, 6, 12, and 24 hour lookbacks, plus its distance from a slow exponential
  average. Normalising by each asset's own hourly volatility keeps quiet and
  wild assets comparable on one scale.
- The book holds the strongest five names, sized by score tempered by
  volatility, each capped below the harness weight limit. A held name keeps
  its place while its score is only mildly negative, which avoids paying
  fees to churn borderline names.
- Total exposure scales with market breadth (how many assets score
  positively), shrinks when the median asset is falling, and shrinks again
  as equity draws down from its peak. In a broad decline the bot mostly
  sits in cash, which is how it aims to beat buy-and-hold.
- Exits come from the ranking, a volatility-scaled trailing stop with a
  cooldown before re-entry, or a portfolio drawdown guard that flattens
  the book and pauses trading.
- Rebalancing runs every three bars behind a no-trade band, orders respect
  cash on hand, the weight cap, minimum notional, and a pool-impact limit,
  and buy orders refuse to chase a large jump at the next open.
- An opening seed book spreads moderate exposure over the early leaders so
  the short window is not spent waiting for history to accumulate.

The bot is deterministic, uses only bars already seen, and needs no network,
clock, environment, or randomness. It is pure Python 3.13 standard library,
speaking the harness protocol through the vendored house shim in
`vendor/makefun_bars.py`.

## Layout

- `main.py` — the strategy and entrypoint.
- `vendor/makefun_bars.py` — the house protocol shim from the competition kit.
- `LICENSE` — MIT.
