# DTD copy-trader (paper only)

PAPER TRADING ONLY. No real money, no orders, no API keys. Not financial advice.

This bot mirrors the open positions of a handful of public Hyperliquid wallets on a simulated 1,000 USD account, and publishes every result here, wins and losses.

## How it works
- Every ~15 minutes (GitHub may delay this) it reads each followed wallet's open positions from the public Hyperliquid API.
- It copies the same direction and proportional size on the paper account, capped at 3x per wallet and 3x in total.
- Costs are charged against it: 0.045% fee and 0.03% slippage per side. It enters at the price seen when it notices the trade, not the wallet's price, so being late costs it.
- Wallets are re-picked weekly from the public leaderboard: profitable over week, month and all-time, mid-sized, active but not high-frequency bots, and not a one-off lucky month.
- A 10% drawdown from the equity peak closes everything and halts the bot until it is reset by hand.

## Results
See `data/summary.txt`, `data/copy_trades.csv` and `data/copy_equity.csv`.

## Limits (read these)
- A short track record says very little. Early results can look great or terrible by luck.
- Paper results are better than real ones: real orders would fill later and worse.
- Following wallets that just did well can pick ones that are about to stop doing well.
- Past results say nothing about the future.
